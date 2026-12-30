#pragma once

// Wine runs the threads that make the sound at an ordinary priority, whatever the game asks for. A busy PC then
// starts them late and the sound breaks up. This side gives them names, and the native bridge raises the priority of
// the threads with these names.
#include <windows.h>
#include <atomic>
#include <cstring>
#include <cwchar>

#include "pcm_ring.h"

namespace spice_pw_asio {
    inline SRWLOCK priority_lock = SRWLOCK_INIT;
    inline pcm_ring *priority_ring = nullptr;
    inline thread_local bool is_mixer = false;

    inline void set_priority_ring(pcm_ring *ring) {
        AcquireSRWLockExclusive(&priority_lock);
        priority_ring = ring;
        ReleaseSRWLockExclusive(&priority_lock);
    }

    inline void clear_priority_ring(const pcm_ring *ring) {
        AcquireSRWLockExclusive(&priority_lock);
        if (priority_ring == ring) {
            priority_ring = nullptr;
        }
        ReleaseSRWLockExclusive(&priority_lock);
    }

    // Ask the bridge to raise the priority of the calling thread.
    inline void request_priority() {
        using DescribeFn = HRESULT (WINAPI *)(HANDLE, PCWSTR);
        static const auto describe = reinterpret_cast<DescribeFn>(reinterpret_cast<void *>(
            GetProcAddress(GetModuleHandleW(L"kernel32.dll"), "SetThreadDescription")));
        AcquireSRWLockShared(&priority_lock);
        if (priority_ring && describe) {
            wchar_t name[16];
            std::swprintf(name, 16, L"" PCM_THREAD_NAME, priority_ring->thread_tag & 0xfffffu);
            if (SUCCEEDED(describe(GetCurrentThread(), name))) {
                __atomic_fetch_add(&priority_ring->priority_requests, 1u, __ATOMIC_ACQ_REL);
            }
        }
        ReleaseSRWLockShared(&priority_lock);
    }

    using SetCharacteristicsFn = HANDLE (WINAPI *)(LPCSTR, LPDWORD);
    using SleepFn = void (WINAPI *)(DWORD);
    inline SetCharacteristicsFn set_characteristics_orig = nullptr;
    inline SleepFn sleep_orig = nullptr;

    inline HANDLE WINAPI hooked_set_characteristics(LPCSTR task, LPDWORD index) {
        const HANDLE result = set_characteristics_orig(task, index);
        if (task && !lstrcmpiA(task, "Pro Audio")) {
            is_mixer = true;
            request_priority();
        }
        return result;
    }

    // The mixer waits for a list with Sleep(0). At a real-time priority that never lets the thread run that holds the
    // list if both share a CPU, so really sleep.
    inline void WINAPI hooked_sleep(DWORD ms) {
        if (!ms && is_mixer) {
            using DelayFn = LONG (NTAPI *)(BOOLEAN, PLARGE_INTEGER);
            static const auto delay = reinterpret_cast<DelayFn>(reinterpret_cast<void *>(
                GetProcAddress(GetModuleHandleW(L"ntdll.dll"), "NtDelayExecution")));
            LARGE_INTEGER interval;
            interval.QuadPart = -500;
            if (delay) {
                delay(FALSE, &interval);
                return;
            }
        }
        sleep_orig(ms);
    }

    // The slot through which a module calls `function` of `library`, if it does.
    inline ULONGLONG *import_slot(HMODULE module, const char *library, const char *function) {
        auto *base = reinterpret_cast<unsigned char *>(module);
        const auto *dos = reinterpret_cast<const IMAGE_DOS_HEADER *>(base);
        if (dos->e_magic != IMAGE_DOS_SIGNATURE) {
            return nullptr;
        }
        const auto *nt = reinterpret_cast<const IMAGE_NT_HEADERS64 *>(base + dos->e_lfanew);
        if (nt->Signature != IMAGE_NT_SIGNATURE || nt->OptionalHeader.Magic != IMAGE_NT_OPTIONAL_HDR64_MAGIC) {
            return nullptr;
        }
        const auto &dir = nt->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_IMPORT];
        if (!dir.VirtualAddress) {
            return nullptr;
        }
        const auto *entry = reinterpret_cast<const IMAGE_IMPORT_DESCRIPTOR *>(base + dir.VirtualAddress);
        for (; entry->Name; ++entry) {
            if (!entry->OriginalFirstThunk || !entry->FirstThunk ||
                    lstrcmpiA(reinterpret_cast<const char *>(base + entry->Name), library)) {
                continue;
            }
            const auto *name = reinterpret_cast<const IMAGE_THUNK_DATA64 *>(base + entry->OriginalFirstThunk);
            auto *slot = reinterpret_cast<IMAGE_THUNK_DATA64 *>(base + entry->FirstThunk);
            for (; name->u1.AddressOfData; ++name, ++slot) {
                if (!IMAGE_SNAP_BY_ORDINAL64(name->u1.Ordinal) && !std::strcmp(function, reinterpret_cast<const char *>(
                        reinterpret_cast<const IMAGE_IMPORT_BY_NAME *>(base + name->u1.AddressOfData)->Name))) {
                    return &slot->u1.Function;
                }
            }
        }
        return nullptr;
    }

    template<class Function>
    bool replace_import(ULONGLONG *slot, Function function, Function &original) {
        DWORD protection = 0;
        if (!slot || !VirtualProtect(slot, sizeof(*slot), PAGE_READWRITE, &protection)) {
            return false;
        }
        // The game's other threads may be calling this function right now.
        __atomic_store_n(&original, reinterpret_cast<Function>(*slot), __ATOMIC_RELEASE);
        __atomic_store_n(slot, reinterpret_cast<ULONGLONG>(function), __ATOMIC_RELEASE);
        VirtualProtect(slot, sizeof(*slot), protection, &protection);
        return true;
    }

    // Notice when a game marks its mixer thread as "Pro Audio". Games without such a thread mix on the driver's own.
    inline void watch_mixer(HMODULE game) {
        static std::atomic_flag watching = ATOMIC_FLAG_INIT;
        if (!game || watching.test_and_set()) {
            return;
        }
        auto *sleep = import_slot(game, "kernel32.dll", "Sleep");
        auto *characteristics = import_slot(game, "avrt.dll", "AvSetMmThreadCharacteristicsA");
        // From here on the game calls into this DLL, so keep it loaded.
        HMODULE self;
        if (sleep && characteristics && GetModuleHandleExW(
                GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_PIN,
                reinterpret_cast<LPCWSTR>(&hooked_sleep), &self) && replace_import(sleep, hooked_sleep, sleep_orig)) {
            replace_import(characteristics, hooked_set_characteristics, set_characteristics_orig);
        }
    }
}
