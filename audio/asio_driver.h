#pragma once

#include <windows.h>
#include <atomic>
#include <cstring>
#include <thread>

#include "audio_threads.h"
#include "pcm_clock.h"

// Minimal ABI-compatible ASIO COM interface definitions (Steinberg ASIO 2.x).
namespace spice_pw_asio {
    constexpr char DRIVER_NAME[] = "Spice2x PipeWire";
    constexpr wchar_t DRIVER_NAME_W[] = L"Spice2x PipeWire";
    constexpr GUID DRIVER_CLSID = {
        0xfcd0d65e, 0x6ffd, 0x4d19, { 0x9c, 0x96, 0xb4, 0xff, 0x17, 0x6f, 0xbb, 0x81 }
    };
    constexpr wchar_t DRIVER_CLSID_W[] = L"{FCD0D65E-6FFD-4D19-9C96-B4FF176FBB81}";

    using AsioBool = long;
    using AsioError = long;
    using AsioSampleRate = double;

    constexpr AsioBool AsioFalse = 0;
    constexpr AsioBool AsioTrue = 1;

    constexpr AsioError ASE_OK = 0;
    constexpr AsioError ASE_Success = 0x3f4847a0;
    constexpr AsioError ASE_NotPresent = -1000;
    constexpr AsioError ASE_HWMalfunction = -999;
    constexpr AsioError ASE_InvalidParameter = -998;
    constexpr AsioError ASE_InvalidMode = -997;
    constexpr AsioError ASE_NoClock = -994;

    constexpr long ASIOSTInt32LSB = 18;
    constexpr long kAsioSupportsTimeInfo = 5;
    constexpr long kAsioCanTimeInfo = 1;
    constexpr unsigned long kSystemTimeValid = 1;
    constexpr unsigned long kSamplePositionValid = 2;
    constexpr unsigned long kSampleRateValid = 4;

    struct ASIO64Bit {
        unsigned long hi;
        unsigned long lo;
    };

    struct ASIOClockSource {
        long index;
        long associatedChannel;
        long associatedGroup;
        AsioBool isCurrentSource;
        char name[32];
    };

    struct ASIOChannelInfo {
        long channel;
        AsioBool isInput;
        AsioBool isActive;
        long channelGroup;
        long type;
        char name[32];
    };

    struct ASIOBufferInfo {
        AsioBool isInput;
        long channelNum;
        void *buffers[2];
    };

    struct AsioTimeInfo {
        double speed;
        ASIO64Bit systemTime;
        ASIO64Bit samplePosition;
        AsioSampleRate sampleRate;
        unsigned long flags;
        char reserved[12];
    };

    struct AsioTimeCode {
        double speed;
        ASIO64Bit timeCodeSamples;
        unsigned long flags;
        char future[64];
    };

    struct AsioTime {
        long reserved[4];
        AsioTimeInfo timeInfo;
        AsioTimeCode timeCode;
    };

    struct AsioCallbacks {
        void (*bufferSwitch)(long doubleBufferIndex, AsioBool directProcess);
        void (*sampleRateDidChange)(AsioSampleRate sRate);
        long (*asioMessage)(long selector, long value, void *message, double *opt);
        AsioTime *(*bufferSwitchTimeInfo)(AsioTime *params, long doubleBufferIndex, AsioBool directProcess);
    };

    struct IAsio : public IUnknown {
        virtual AsioBool __thiscall init(void *sysHandle) = 0;
        virtual void __thiscall getDriverName(char *name) = 0;
        virtual long __thiscall getDriverVersion() = 0;
        virtual void __thiscall getErrorMessage(char *string) = 0;
        virtual AsioError __thiscall start() = 0;
        virtual AsioError __thiscall stop() = 0;
        virtual AsioError __thiscall getChannels(long *numInputChannels, long *numOutputChannels) = 0;
        virtual AsioError __thiscall getLatencies(long *inputLatency, long *outputLatency) = 0;
        virtual AsioError __thiscall getBufferSize(long *minSize, long *maxSize, long *preferredSize, long *granularity) = 0;
        virtual AsioError __thiscall canSampleRate(AsioSampleRate sampleRate) = 0;
        virtual AsioError __thiscall getSampleRate(AsioSampleRate *sampleRate) = 0;
        virtual AsioError __thiscall setSampleRate(AsioSampleRate sampleRate) = 0;
        virtual AsioError __thiscall getClockSources(ASIOClockSource *clocks, long *numSources) = 0;
        virtual AsioError __thiscall setClockSource(long reference) = 0;
        virtual AsioError __thiscall getSamplePosition(ASIO64Bit *sPos, ASIO64Bit *tStamp) = 0;
        virtual AsioError __thiscall getChannelInfo(ASIOChannelInfo *info) = 0;
        virtual AsioError __thiscall createBuffers(ASIOBufferInfo *bufferInfos, long numChannels, long bufferSize, AsioCallbacks *callbacks) = 0;
        virtual AsioError __thiscall disposeBuffers() = 0;
        virtual AsioError __thiscall controlPanel() = 0;
        virtual AsioError __thiscall future(long selector, void *opt) = 0;
        virtual AsioError __thiscall outputReady() = 0;
    };

    inline pcm_ring *map_ring_env(const wchar_t *env_name) {
        const auto ntdll = GetModuleHandleW(L"ntdll.dll");
        if (!ntdll || !GetProcAddress(ntdll, "wine_get_version")) {
            return nullptr;
        }
        wchar_t path[1024] {};
        const DWORD len = GetEnvironmentVariableW(env_name, path, 1024);
        if (!len || len >= 1024) {
            return nullptr;
        }
        HANDLE file = CreateFileW(path, GENERIC_READ | GENERIC_WRITE,
                FILE_SHARE_READ | FILE_SHARE_WRITE, nullptr, OPEN_EXISTING, 0, nullptr);
        if (file == INVALID_HANDLE_VALUE) {
            return nullptr;
        }
        LARGE_INTEGER bytes {};
        HANDLE section = GetFileSizeEx(file, &bytes) && bytes.QuadPart >= static_cast<LONGLONG>(sizeof(pcm_ring))
            ? CreateFileMappingW(file, nullptr, PAGE_READWRITE, 0, 0, nullptr)
            : nullptr;
        CloseHandle(file);
        if (!section) {
            return nullptr;
        }
        auto *ring = static_cast<pcm_ring *>(MapViewOfFile(section, FILE_MAP_WRITE, 0, 0, sizeof(pcm_ring)));
        CloseHandle(section);
        return ring;
    }

    class Driver final : public IAsio {
        pcm_ring *ring;
        std::atomic<ULONG> refs { 1 };
        std::atomic<bool> active { false };
        std::thread pump;
        AsioCallbacks callbacks {};
        bool time_info = false;
        bool configured[2] {};
        int32_t planar[2][2][PCM_MAX_BLOCK] {};
        std::atomic<uint64_t> position { 0 };
        std::atomic<uint64_t> timestamp { 0 };
        std::atomic<unsigned> sequence { 0 };

        explicit Driver(pcm_ring *r) : ring(r) {}

        ~Driver() {
            stop();
            clear_priority_ring(ring);
            UnmapViewOfFile(ring);
        }

        void render() {
            PcmClock clock;
            LARGE_INTEGER frequency {};
            QueryPerformanceFrequency(&frequency);
            SetThreadPriority(GetCurrentThread(), THREAD_PRIORITY_HIGHEST);
            request_priority();
            stereo_frame scratch[PCM_MAX_BLOCK];
            const uint32_t block = ring->block;
            uint64_t frame = 0;
            long index = 0;
            while (active.load(std::memory_order_relaxed)) {
                const auto tick = clock.poll(ring);
                if (tick == PcmClock::Tick::Wait) {
                    continue;
                }
                LARGE_INTEGER counter {};
                QueryPerformanceCounter(&counter);
                const uint64_t t = static_cast<uint64_t>(counter.QuadPart);
                const uint64_t hz = static_cast<uint64_t>(frequency.QuadPart);
                const uint64_t ns = hz ? ((t / hz) * 1000000000ULL + (t % hz) * 1000000000ULL / hz) : 0;

                ++sequence;
                position.store(frame, std::memory_order_relaxed);
                timestamp.store(ns, std::memory_order_relaxed);
                ++sequence;

                std::memset(planar[0][index], 0, block * sizeof(int32_t));
                std::memset(planar[1][index], 0, block * sizeof(int32_t));
                if (time_info) {
                    AsioTime info {};
                    getSamplePosition(&info.timeInfo.samplePosition, &info.timeInfo.systemTime);
                    info.timeInfo.sampleRate = rate();
                    info.timeInfo.flags = kSystemTimeValid | kSamplePositionValid | kSampleRateValid;
                    callbacks.bufferSwitchTimeInfo(&info, index, AsioTrue);
                } else {
                    callbacks.bufferSwitch(index, AsioTrue);
                }

                if (tick == PcmClock::Tick::Write) {
                    for (uint32_t i = 0; i < block; ++i) {
                        scratch[i] = { planar[0][index][i], planar[1][index][i] };
                    }
                    pcm_push(ring, scratch, block);
                }
                frame += block;
                index ^= 1;
            }
        }

    public:
        static Driver *open() {
            pcm_ring *r = map_ring_env(L"SPICE_ASIO_RING");
            if (!r) {
                return nullptr;
            }
            if (pcm_load(&r->magic) != PCM_MAGIC || !pcm_block_valid(r->block) ||
                    r->reserve < 2u * PCM_MIN_BLOCK || r->reserve > PCM_CAPACITY / 2u || !pcm_rate_valid(r->rate)) {
                UnmapViewOfFile(r);
                return nullptr;
            }
            set_priority_ring(r);
            for (const wchar_t *name : { L"bm2dx.dll", L"popn.dll", L"soundvoltex.dll" }) {
                watch_mixer(GetModuleHandleW(name));
            }
            return new Driver(r);
        }

        uint32_t rate() const { return ring->rate; }

        HRESULT STDMETHODCALLTYPE QueryInterface(REFIID iid, void **out) override {
            if (!out) {
                return E_POINTER;
            }
            *out = nullptr;
            if (!IsEqualIID(iid, IID_IUnknown) && !IsEqualIID(iid, DRIVER_CLSID)) {
                return E_NOINTERFACE;
            }
            *out = static_cast<IAsio *>(this);
            AddRef();
            return S_OK;
        }

        ULONG STDMETHODCALLTYPE AddRef() override { return ++refs; }

        ULONG STDMETHODCALLTYPE Release() override {
            const ULONG left = --refs;
            if (!left) {
                delete this;
            }
            return left;
        }

        AsioBool __thiscall init(void *) override { return AsioTrue; }
        void __thiscall getDriverName(char *out) override { if (out) std::strcpy(out, DRIVER_NAME); }
        long __thiscall getDriverVersion() override { return 2; }
        void __thiscall getErrorMessage(char *out) override { if (out) *out = 0; }

        AsioError __thiscall start() override {
            if (active || (!configured[0] && !configured[1])) {
                return ASE_InvalidMode;
            }
            for (int i = 0; i < 100 && pcm_load(&ring->running) == 2u; ++i) {
                Sleep(1);
            }
            if (pcm_load(&ring->running) != 0u) {
                return ASE_HWMalfunction;
            }
            std::memset(planar, 0, sizeof(planar));
            active = true;
            try {
                pump = std::thread(&Driver::render, this);
            } catch (const std::system_error &) {
                active = false;
                return ASE_HWMalfunction;
            }
            pcm_store(&ring->running, 1u);
            return ASE_OK;
        }

        AsioError __thiscall stop() override {
            if (!active) {
                return ASE_OK;
            }
            if (pump.get_id() == std::this_thread::get_id()) {
                return ASE_InvalidMode;
            }
            active = false;
            pump.join();
            pcm_store(&ring->running, 2u);
            return ASE_OK;
        }

        AsioError __thiscall getChannels(long *in, long *out) override {
            if (!in || !out) {
                return ASE_InvalidParameter;
            }
            *in = 0;
            *out = 2;
            return ASE_OK;
        }

        AsioError __thiscall getLatencies(long *in, long *out) override {
            if (!in || !out) {
                return ASE_InvalidParameter;
            }
            *in = 0;
            *out = static_cast<long>(pcm_target(ring, pcm_load(&ring->request)) + pcm_load(&ring->output_delay));
            return ASE_OK;
        }

        AsioError __thiscall getBufferSize(long *lo, long *hi, long *pref, long *gran) override {
            if (!lo || !hi || !pref || !gran) {
                return ASE_InvalidParameter;
            }
            *lo = *hi = *pref = static_cast<long>(ring->block);
            *gran = 0;
            return ASE_OK;
        }

        AsioError __thiscall canSampleRate(AsioSampleRate value) override {
            return value == static_cast<AsioSampleRate>(rate()) ? ASE_OK : ASE_NoClock;
        }

        AsioError __thiscall getSampleRate(AsioSampleRate *value) override {
            if (!value) {
                return ASE_InvalidParameter;
            }
            *value = static_cast<AsioSampleRate>(rate());
            return ASE_OK;
        }

        AsioError __thiscall setSampleRate(AsioSampleRate value) override {
            return canSampleRate(value);
        }

        AsioError __thiscall getClockSources(ASIOClockSource *clocks, long *n) override {
            if (!clocks || !n || *n < 1) {
                return ASE_InvalidParameter;
            }
            *clocks = { 0, -1, -1, AsioTrue, "PipeWire" };
            *n = 1;
            return ASE_OK;
        }

        AsioError __thiscall setClockSource(long i) override {
            return i == 0 ? ASE_OK : ASE_InvalidParameter;
        }

        AsioError __thiscall getSamplePosition(ASIO64Bit *pos, ASIO64Bit *stamp) override {
            if (!pos || !stamp) {
                return ASE_InvalidParameter;
            }
            for (;;) {
                const unsigned seq = sequence.load();
                const uint64_t frame = position.load(std::memory_order_relaxed);
                const uint64_t ns = timestamp.load(std::memory_order_relaxed);
                std::atomic_thread_fence(std::memory_order_acquire);  // Both before the check below.
                if ((seq & 1u) || seq != sequence.load()) {
                    continue;
                }
                *pos = { static_cast<unsigned long>(frame >> 32), static_cast<unsigned long>(frame) };
                *stamp = { static_cast<unsigned long>(ns >> 32), static_cast<unsigned long>(ns) };
                return ASE_OK;
            }
        }

        AsioError __thiscall getChannelInfo(ASIOChannelInfo *info) override {
            if (!info || info->isInput || info->channel < 0 || info->channel > 1) {
                return ASE_InvalidParameter;
            }
            info->isActive = configured[info->channel] ? AsioTrue : AsioFalse;
            info->channelGroup = 0;
            info->type = ASIOSTInt32LSB;
            std::strcpy(info->name, info->channel ? "Right" : "Left");
            return ASE_OK;
        }

        AsioError __thiscall createBuffers(ASIOBufferInfo *info, long n, long size, AsioCallbacks *cb) override {
            if (active || configured[0] || configured[1]) {
                return ASE_InvalidMode;
            }
            if (!info || n < 1 || n > 2 || size != static_cast<long>(ring->block) || !cb) {
                return ASE_InvalidParameter;
            }
            for (long i = 0; i < n; ++i) {
                if (info[i].isInput || info[i].channelNum < 0 || info[i].channelNum > 1 ||
                        (i && info[i].channelNum == info[0].channelNum)) {
                    return ASE_InvalidParameter;
                }
            }
            time_info = cb->bufferSwitchTimeInfo && cb->asioMessage &&
                cb->asioMessage(kAsioSupportsTimeInfo, 0, nullptr, nullptr) == 1;
            if (!time_info && !cb->bufferSwitch) {
                return ASE_InvalidParameter;
            }
            callbacks = *cb;
            for (long i = 0; i < n; ++i) {
                const long ch = info[i].channelNum;
                configured[ch] = true;
                for (int j = 0; j < 2; ++j) {
                    info[i].buffers[j] = planar[ch][j];
                }
            }
            return ASE_OK;
        }

        AsioError __thiscall disposeBuffers() override {
            if (stop() != ASE_OK) {
                return ASE_InvalidMode;
            }
            configured[0] = false;
            configured[1] = false;
            callbacks = {};
            return ASE_OK;
        }

        AsioError __thiscall controlPanel() override { return ASE_NotPresent; }

        AsioError __thiscall future(long selector, void *) override {
            return selector == kAsioCanTimeInfo ? ASE_Success : ASE_NotPresent;
        }

        AsioError __thiscall outputReady() override { return ASE_NotPresent; }
    };
}
