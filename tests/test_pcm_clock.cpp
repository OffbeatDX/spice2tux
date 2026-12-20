#include <cassert>
#include <chrono>
#include <cstring>
#include "pcm_clock.h"

struct FakeClock {
    using duration = std::chrono::nanoseconds;
    using time_point = std::chrono::time_point<FakeClock, duration>;
    static inline time_point current {};
    static time_point now() { return current; }
};

int main() {
    pcm_ring ring {};
    ring.magic = PCM_MAGIC;
    ring.rate = 44100;
    ring.quantum = 32;
    ring.block = 64;
    ring.reserve = PCM_DEFAULT_RESERVE;
    pcm_store(&ring.request, 32);

    BasicPcmClock<FakeClock> clock;
    bool full = false;

    // Empty ring -> Write immediately.
    assert(clock.poll_at(&ring, FakeClock::time_point{}, full) == BasicPcmClock<FakeClock>::Tick::Write);
    assert(!full);

    // Fill above target (target = max(128, 32+64) = 128).
    pcm_store(&ring.written, 200);
    pcm_store(&ring.consumed, 0);
    const auto t0 = FakeClock::time_point{std::chrono::milliseconds(1000)};
    assert(clock.poll_at(&ring, t0, full) == BasicPcmClock<FakeClock>::Tick::Wait);
    assert(full); // 200 > 128 + 32

    // Still waiting inside 250 ms grace window.
    assert(clock.poll_at(&ring, t0 + std::chrono::milliseconds(200), full) == BasicPcmClock<FakeClock>::Tick::Wait);

    // After 250 ms stalled consumer -> Discard keeps mixer callbacks advancing.
    assert(clock.poll_at(&ring, t0 + std::chrono::milliseconds(250), full) == BasicPcmClock<FakeClock>::Tick::Discard);

    // Consumer resumes and drains below target -> immediate recovery to Write.
    pcm_store(&ring.consumed, 150);
    assert(clock.poll_at(&ring, t0 + std::chrono::milliseconds(251), full) == BasicPcmClock<FakeClock>::Tick::Write);

    // Wraparound boundary: consumed near UINT32_MAX, written wrapped past 0.
    pcm_store(&ring.consumed, UINT32_MAX - 10u);
    pcm_store(&ring.written, 20u); // 31 frames queued (<= 128)
    assert(pcm_queued(&ring) == 31u);
    assert(clock.poll_at(&ring, t0 + std::chrono::milliseconds(260), full) == BasicPcmClock<FakeClock>::Tick::Write);

    return 0;
}
