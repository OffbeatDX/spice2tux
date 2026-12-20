#pragma once

#include <chrono>
#include <cstdint>
#ifdef _WIN32
#include <windows.h>
#endif

#include "pcm_ring.h"

// Paces the Wine mixer thread from the shared PipeWire ring buffer.
// If the native PipeWire reader stalls (e.g. device switch or suspend), keeps
// game callbacks advancing at real-time block cadence while discarding unread
// blocks instead of overwriting the ring, and resumes immediately once the
// reader drains again.
template<class Clock = std::chrono::steady_clock>
class BasicPcmClock {
    typename Clock::time_point next {};

public:
    enum class Tick {
        Wait,
        Write,
        Discard,
    };

#ifdef _WIN32
    static void pause(bool full = false) {
        using DelayFn = LONG (NTAPI *)(BOOLEAN, PLARGE_INTEGER);
        static const auto delay = reinterpret_cast<DelayFn>(
            reinterpret_cast<void *>(GetProcAddress(GetModuleHandleW(L"ntdll.dll"), "NtDelayExecution")));
        LARGE_INTEGER interval;
        interval.QuadPart = full ? -5500 : -2000;
        if (delay) {
            delay(FALSE, &interval);
        } else {
            Sleep(1);
        }
    }
#else
    static void pause(bool = false) {}
#endif

    // Check ring occupancy at `now`. Returns:
    //  - Tick::Write   when the ring has room below target
    //  - Tick::Wait    when full but within the stall grace window
    //  - Tick::Discard when the consumer has been stalled for >= 250 ms
    Tick poll_at(const pcm_ring *ring, typename Clock::time_point now, bool &should_pause_full) {
        // Always read consumed BEFORE written (via pcm_queued) to avoid
        // unsigned underflow when both endpoints advance concurrently.
        const uint32_t used = pcm_queued(ring);
        const uint32_t target = pcm_target(ring, pcm_load(&ring->request));
        should_pause_full = false;
        if (used <= target) {
            next = {};
            return Tick::Write;
        }
        if (next == typename Clock::time_point{}) {
            next = now + std::chrono::milliseconds(250);
        }
        if (now < next) {
            should_pause_full = (used > target + 32u);
            return Tick::Wait;
        }
        const auto period = std::chrono::nanoseconds(
            static_cast<int64_t>(ring->block) * 1000000000LL / static_cast<int64_t>(ring->rate));
        if (now - next > period) {
            next = now;
        }
        next += period;
        return Tick::Discard;
    }

    Tick poll(const pcm_ring *ring) {
        bool full = false;
        const Tick tick = poll_at(ring, Clock::now(), full);
        if (tick == Tick::Wait) {
            pause(full);
        }
        return tick;
    }
};

using PcmClock = BasicPcmClock<>;
