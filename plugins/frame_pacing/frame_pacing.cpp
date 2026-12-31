// LDJ reads the controls at the start of a frame, does its work, and only then sleeps until it's nearly time to
// present. What the player pressed during that sleep has to wait for the next frame. This moves the sleep to
// before the controls are read, which shows them about 4 ms sooner at 120 Hz.
//
// M39 and KFC have no such sleep. They wait inside Present instead, which delays the notes on the screen: they're placed
// right after Present returns, and shown when the screen takes the next picture. So wait at the same point there.
//
// spice2x loads it with -k. In LDJ it replaces two of bm2dx.dll's imports: SleepEx, which the game only calls right before
// Present, and PeekMessageA, the first thing it calls after. frame_pacer.h decides how long to wait. When frames
// aren't regular or need all their time, the game sleeps as usual. In M39 and KFC it replaces PeekMessageA too, and
// follows Direct3D from the game's import to the main screen's Present.
//
// KFC only uses vsync if the main screen offers 1080x1920 at 120 Hz, which a monitor that isn't rotated doesn't. Without
// that mode it waits for its own timer before Present, which leaves no time to wait here. So offer it. The screen never
// changes to it, because spice2x runs the game in a window.
#define _WIN32_WINNT 0x0602
#include <windows.h>
#include <d3d9.h>

#include <atomic>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>

#include "frame_pacer.h"

namespace {
    using DelayFn = LONG (NTAPI *)(BOOLEAN, PLARGE_INTEGER);

    // Linux wakes a thread up to 0.05 ms after its timer, and Wine needs a moment too.
    constexpr FramePacer::ns wake_delay = 50'000;

    decltype(&SleepEx) sleep_orig = nullptr;
    decltype(&PeekMessageA) peek_orig = nullptr;
    DelayFn delay = nullptr;
    LONGLONG ticks_per_second = 1;
    const void *presenter = nullptr;     // Where the game's only SleepEx call returns to.

    int screen_rate = 0;                 // Only for a game that doesn't sleep.
    bool offer_portrait = false;         // Only for KFC at 120 Hz.
    bool hooked = false;

    // Only the thread that presents changes this. The lock is for the one that reads it when the game closes.
    FramePacer pacer;
    SRWLOCK pacer_lock = SRWLOCK_INIT;

    struct Lock {
        Lock() { AcquireSRWLockExclusive(&pacer_lock); }
        ~Lock() { ReleaseSRWLockExclusive(&pacer_lock); }
        Lock(const Lock &) = delete;
        Lock &operator=(const Lock &) = delete;
    };

    FramePacer copy_pacer() {
        Lock lock;
        return pacer;
    }

    // Only the thread that presents uses these.
    const void *loop_start = nullptr;    // Where the main loop's PeekMessageA call returns to.
    bool presented = false;
    FramePacer::ns returned = 0;         // When Present did, if the game doesn't sleep.
    std::atomic<DWORD> game_thread { 0 };

    FramePacer::ns now() {
        LARGE_INTEGER ticks;
        QueryPerformanceCounter(&ticks);
        constexpr LONGLONG second = 1'000'000'000;
        return ticks.QuadPart / ticks_per_second * second + ticks.QuadPart % ticks_per_second * second / ticks_per_second;
    }

    // Needs the lock.
    void set_game_thread() {
        const DWORD thread = GetCurrentThreadId();
        if (game_thread.load(std::memory_order_relaxed) != thread) {
            pacer = FramePacer(screen_rate);
            game_thread.store(thread, std::memory_order_relaxed);
        }
    }

    DWORD WINAPI hooked_sleep(DWORD ms, BOOL alertable) {
        if (__builtin_return_address(0) == presenter) {
            Lock lock;
            set_game_thread();
            presented = true;
            if (pacer.before_present(now(), ms)) {
                return 0;
            }
        }
        return sleep_orig(ms, alertable);
    }

    BOOL WINAPI hooked_peek(LPMSG message, HWND window, UINT first, UINT last, UINT remove) {
        if (game_thread.load(std::memory_order_relaxed) == GetCurrentThreadId()) {
            // The game calls this elsewhere in a frame too. After a sleep it's always the main loop. When a frame
            // was too slow for one, go by the place it's called from. That can be another plugin's hook, which looks
            // the same for every call, so go by the time too.
            const void *caller = __builtin_return_address(0);
            const auto start = now();
            if (presented || (presenter && caller == loop_start && pacer.slow_frame_over(start))) {
                loop_start = caller;
                presented = false;
                FramePacer::ns until;
                {
                    Lock lock;
                    until = presenter ? pacer.frame_start(start) : pacer.frame_start(start, returned);
                }
                if (until) {
                    LARGE_INTEGER wait;
                    wait.QuadPart = -(until - start - wake_delay) / 100;
                    if (wait.QuadPart < 0) {
                        delay(FALSE, &wait);
                    }
                    Lock lock;
                    pacer.wait_done(now());
                }
            }
        }
        return peek_orig(message, window, first, last, remove);
    }

    template<class T>
    bool replace(ULONGLONG *address, T *&original, T *hook) {
        DWORD old_protect = 0;
        if (!VirtualProtect(address, sizeof(*address), PAGE_READWRITE, &old_protect)) {
            return false;
        }
        original = reinterpret_cast<T *>(*address);
        *address = reinterpret_cast<ULONGLONG>(hook);
        VirtualProtect(address, sizeof(*address), old_protect, &old_protect);
        return true;
    }

    // Replaces a method for all objects of the same class. Only once, because another plugin can replace it after that
    // and call this one. The game's main thread makes all of these calls.
    template<class T>
    void replace_method(void *object, int index, T *&original, T *hook) {
        if (!original) {
            replace(*static_cast<ULONGLONG **>(object) + index, original, hook);
        }
    }

    // The places of these methods in their interfaces.
    constexpr int enum_adapter_modes = 7, create_device_ex = 20, get_swap_chain = 14, swap_chain_present = 3;
    using EnumAdapterModesFn = HRESULT WINAPI(IDirect3D9Ex *, UINT, D3DFORMAT, UINT, D3DDISPLAYMODE *);
    using CreateDeviceExFn = HRESULT WINAPI(IDirect3D9Ex *, UINT, D3DDEVTYPE, HWND, DWORD, D3DPRESENT_PARAMETERS *,
                                            D3DDISPLAYMODEEX *, IDirect3DDevice9Ex **);
    using GetSwapChainFn = HRESULT WINAPI(IDirect3DDevice9Ex *, UINT, IDirect3DSwapChain9 **);
    using PresentFn = HRESULT WINAPI(IDirect3DSwapChain9 *, const RECT *, const RECT *, HWND, const RGNDATA *, DWORD);
    decltype(&Direct3DCreate9Ex) create_orig = nullptr;
    EnumAdapterModesFn *enum_modes_orig = nullptr;
    CreateDeviceExFn *create_device_orig = nullptr;
    GetSwapChainFn *get_swap_chain_orig = nullptr;
    PresentFn *present_orig = nullptr;
    std::atomic<IDirect3DSwapChain9 *> main_screen { nullptr };

    HRESULT WINAPI hooked_present(IDirect3DSwapChain9 *chain, const RECT *source, const RECT *dest, HWND window,
                                  const RGNDATA *dirty, DWORD flags) {
        const bool is_main = chain == main_screen.load(std::memory_order_relaxed);
        if (is_main) {
            Lock lock;
            set_game_thread();
            pacer.before_present(now());
        }
        const HRESULT result = present_orig(chain, source, dest, window, dirty, flags);
        if (is_main && result == D3D_OK) {  // Otherwise it may not have waited for the screen.
            returned = now();
            presented = true;
        }
        return result;
    }

    HRESULT WINAPI hooked_get_swap_chain(IDirect3DDevice9Ex *device, UINT index, IDirect3DSwapChain9 **chain) {
        const HRESULT result = get_swap_chain_orig(device, index, chain);
        if (SUCCEEDED(result) && !index && chain && *chain) {
            replace_method(*chain, swap_chain_present, present_orig, hooked_present);
            main_screen.store(*chain, std::memory_order_relaxed);
        }
        return result;
    }

    HRESULT WINAPI hooked_create_device(IDirect3D9Ex *d3d, UINT adapter, D3DDEVTYPE type, HWND window, DWORD flags,
                                        D3DPRESENT_PARAMETERS *params, D3DDISPLAYMODEEX *mode,
                                        IDirect3DDevice9Ex **device) {
        const HRESULT result = create_device_orig(d3d, adapter, type, window, flags, params, mode, device);
        if (SUCCEEDED(result) && device && *device) {
            replace_method(*device, get_swap_chain, get_swap_chain_orig, hooked_get_swap_chain);
        }
        return result;
    }

    // The game looks for its favourite mode in the whole list first, so it doesn't matter which one this replaces.
    HRESULT WINAPI hooked_enum_modes(IDirect3D9Ex *d3d, UINT adapter, D3DFORMAT format, UINT index, D3DDISPLAYMODE *mode) {
        const HRESULT result = enum_modes_orig(d3d, adapter, format, index, mode);
        if (SUCCEEDED(result) && !adapter && !index && mode) {
            mode->Width = 1080;
            mode->Height = 1920;
            mode->RefreshRate = 120;
        }
        return result;
    }

    HRESULT WINAPI hooked_create(UINT version, IDirect3D9Ex **d3d) {
        const HRESULT result = create_orig(version, d3d);
        if (SUCCEEDED(result) && d3d && *d3d) {
            replace_method(*d3d, create_device_ex, create_device_orig, hooked_create_device);
            if (offer_portrait) {
                replace_method(*d3d, enum_adapter_modes, enum_modes_orig, hooked_enum_modes);
            }
        }
        return result;
    }

    // Where the game keeps the address of an imported function.
    ULONGLONG *find_import(unsigned char *base, const IMAGE_NT_HEADERS64 *nt, const char *name) {
        const auto &dir = nt->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_IMPORT];
        if (!dir.VirtualAddress) {
            return nullptr;
        }
        for (auto *desc = reinterpret_cast<const IMAGE_IMPORT_DESCRIPTOR *>(base + dir.VirtualAddress);
                desc->Name; ++desc) {
            if (!desc->OriginalFirstThunk || !desc->FirstThunk) {
                continue;
            }
            auto *names = reinterpret_cast<const IMAGE_THUNK_DATA64 *>(base + desc->OriginalFirstThunk);
            auto *addresses = reinterpret_cast<IMAGE_THUNK_DATA64 *>(base + desc->FirstThunk);
            for (; names->u1.AddressOfData; ++names, ++addresses) {
                if (!IMAGE_SNAP_BY_ORDINAL64(names->u1.Ordinal) &&
                        !std::strcmp(reinterpret_cast<const IMAGE_IMPORT_BY_NAME *>(
                            base + names->u1.AddressOfData)->Name, name)) {
                    return &addresses->u1.Function;
                }
            }
        }
        return nullptr;
    }

    // Finds the presenter's sleep. Returns where it returns to, or null unless it's the only SleepEx call and its
    // time was just rounded down from a double: cvttsd2si rcx, xmm; xor edx, edx; call [SleepEx].
    const void *find_presenter(unsigned char *base, const IMAGE_NT_HEADERS64 *nt, const ULONGLONG *sleep_import) {
        static constexpr unsigned char convert[] = { 0xf2, 0x48, 0x0f, 0x2c };
        static constexpr unsigned char no_alert[] = { 0x33, 0xd2 };
        const unsigned char *found = nullptr;
        const auto *section = IMAGE_FIRST_SECTION(nt);
        for (unsigned i = 0; i < nt->FileHeader.NumberOfSections; ++i, ++section) {
            if (!(section->Characteristics & IMAGE_SCN_MEM_EXECUTE) || section->Misc.VirtualSize < 16) {
                continue;
            }
            const unsigned char *code = base + section->VirtualAddress + 7;
            const unsigned char *end = base + section->VirtualAddress + section->Misc.VirtualSize - 6;
            while ((code = static_cast<const unsigned char *>(std::memchr(code, 0xff, end - code)))) {
                LONG offset;
                std::memcpy(&offset, code + 2, sizeof(offset));
                if (code[1] == 0x15 && code + 6 + offset == reinterpret_cast<const unsigned char *>(sleep_import)) {
                    if (found || std::memcmp(code - 7, convert, sizeof(convert)) ||
                            std::memcmp(code - 2, no_alert, sizeof(no_alert))) {
                        return nullptr;
                    }
                    found = code + 6;
                }
                if (++code >= end) {
                    break;
                }
            }
        }
        return found;
    }

    bool hook_game() {
        const HMODULE ntdll = GetModuleHandleW(L"ntdll.dll");
        if (!ntdll || !GetProcAddress(ntdll, "wine_get_version")) {
            return false;
        }
        delay = reinterpret_cast<DelayFn>(reinterpret_cast<void *>(GetProcAddress(ntdll, "NtDelayExecution")));
        auto *base = reinterpret_cast<unsigned char *>(GetModuleHandleW(L"bm2dx.dll"));
        const bool sleeps = base;
        for (const wchar_t *name : { L"popn.dll", L"soundvoltex.dll" }) {
            if (!base) {
                base = reinterpret_cast<unsigned char *>(GetModuleHandleW(name));
            }
        }
        LARGE_INTEGER frequency;
        if (!delay || !base || !QueryPerformanceFrequency(&frequency) || frequency.QuadPart <= 0) {
            return false;
        }
        ticks_per_second = frequency.QuadPart;
        const auto *dos = reinterpret_cast<const IMAGE_DOS_HEADER *>(base);
        const auto *nt = reinterpret_cast<const IMAGE_NT_HEADERS64 *>(base + dos->e_lfanew);
        if (dos->e_magic != IMAGE_DOS_SIGNATURE || nt->Signature != IMAGE_NT_SIGNATURE ||
                nt->OptionalHeader.Magic != IMAGE_NT_OPTIONAL_HDR64_MAGIC) {
            return false;
        }
        ULONGLONG *peek_import = find_import(base, nt, "PeekMessageA");
        if (!sleeps) {
            const char *rate = std::getenv("SPICE_SCREEN_RATE");
            screen_rate = rate ? std::atoi(rate) : 0;
            if (screen_rate != 60 && screen_rate != 120) {
                return false;
            }
            offer_portrait = screen_rate == 120 && base == reinterpret_cast<unsigned char *>(
                GetModuleHandleW(L"soundvoltex.dll"));
            ULONGLONG *create_import = find_import(base, nt, "Direct3DCreate9Ex");
            if (!peek_import || !create_import) {
                std::fputs("SpicePacing: this version of the game isn't supported\n", stderr);
                return false;
            }
            // Without the Direct3D hook, the other one never does anything.
            return replace(peek_import, peek_orig, hooked_peek) &&
                replace(create_import, create_orig, hooked_create);
        }
        ULONGLONG *sleep_import = find_import(base, nt, "SleepEx");
        if (!sleep_import || !peek_import || !(presenter = find_presenter(base, nt, sleep_import))) {
            std::fputs("SpicePacing: this version of the game isn't supported\n", stderr);
            return false;
        }
        // Without the sleep hook, the other one never does anything.
        return replace(peek_import, peek_orig, hooked_peek) &&
            replace(sleep_import, sleep_orig, hooked_sleep);
    }
}

BOOL WINAPI DllMain(HINSTANCE inst, DWORD reason, LPVOID) {
    if (reason == DLL_PROCESS_ATTACH) {
        DisableThreadLibraryCalls(inst);
        hooked = hook_game();
    }
    return TRUE;
}

// The start of spice2x's plugin interface (spicesdk.h, version 0), only used to log how it went.
static struct {
    uint32_t size;
    int(__cdecl *log)(int level, const char *module, const char *message);
    void *others[12];
} sdk;

// The time of day, to compare with the rest of the log.
static SYSTEMTIME time_of_day(FILETIME file, FramePacer::ns ago) {
    ULARGE_INTEGER time;
    time.LowPart = file.dwLowDateTime;
    time.HighPart = file.dwHighDateTime;
    time.QuadPart -= static_cast<ULONGLONG>(ago / 100);
    file.dwLowDateTime = time.LowPart;
    file.dwHighDateTime = time.HighPart;
    SYSTEMTIME utc {}, local {};
    FileTimeToSystemTime(&file, &utc);
    SystemTimeToTzSpecificLocalTime(nullptr, &utc, &local);
    return local;
}

// spice2x calls this when the game closes. It then ends the process without unloading DLLs.
static void __cdecl stop() {
    static constexpr const char *causes[FramePacer::causes] = {
        "long frame", "slow frame", "late frame", "early frame", "uneven frames", "no time left",
    };
    const FramePacer last = copy_pacer();
    const auto end = now();
    FILETIME end_time;
    GetSystemTimeAsFileTime(&end_time);
    const FramePacer::Stats &stats = last.stats();
    char text[256];
    std::snprintf(text, sizeof(text), "%llu of %llu frames read the controls later, by %.1f ms on average, and %llu were late",
            static_cast<unsigned long long>(stats.waited), static_cast<unsigned long long>(stats.frames),
            stats.waited ? static_cast<double>(stats.wait_total) / static_cast<double>(stats.waited) / 1e6 : 0,
            static_cast<unsigned long long>(stats.missed));
    sdk.log(1, "SpicePacing", text);
    int size = std::snprintf(text, sizeof(text), "pauses:");
    for (int i = 0; i < FramePacer::causes; ++i) {
        size += std::snprintf(text + size, sizeof(text) - size, "%s %llu %s", i ? "," : "",
                static_cast<unsigned long long>(last.pause_count(static_cast<FramePacer::Cause>(i))), causes[i]);
    }
    sdk.log(1, "SpicePacing", text);
    for (std::uint32_t i = 0; i < last.pauses(); ++i) {
        const FramePacer::Pause &pause = last.pause(i);
        const SYSTEMTIME at = time_of_day(end_time, end - pause.start);
        std::snprintf(text, sizeof(text), "paused at %02u:%02u:%02u.%03u for %u frames: %s (%.2f ms, work %.2f ms)",
                at.wHour, at.wMinute, at.wSecond, at.wMilliseconds, pause.frames, causes[static_cast<int>(pause.cause)],
                static_cast<double>(pause.interval) / 1e6, static_cast<double>(pause.work) / 1e6);
        sdk.log(1, "SpicePacing", text);
    }
}

extern "C" __declspec(dllexport) int __cdecl spice_sdk_entry_point(
        int(__cdecl *init)(uint32_t version, void(__cdecl *destroy)(), void *sdk)) {
    sdk.size = sizeof(sdk);
    return hooked && !init(0, stop, &sdk);
}
