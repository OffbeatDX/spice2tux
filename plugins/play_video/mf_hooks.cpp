// Build-independent Media Foundation IAT hooks for IIDX Play Video under Wine.
//
// Replaces hardcoded per-build PE timestamp/RTTI/vtable RVAs with standard PE
// Import Address Table hooks on the loaded game module:
//  - MFStartup: registers the local FFmpeg AAC-LC MFT after MF initializes.
//  - MFTEnumEx: if enumerating AAC encoders returns S_OK with 0 transforms,
//    attempts local AAC registration and otherwise returns MF_E_NOT_FOUND so
//    callers can detect the missing transform.
//  - MFCreateMPEG4MediaSink: routes to our FFmpeg MP4 sink when active.
#include <windows.h>
#include <mfapi.h>
#include <mfidl.h>
#include <mferror.h>
#include <atomic>
#include <cstring>
#include <mutex>

extern "C" {
HRESULT WINAPI SpiceRegisterAAC();
HRESULT WINAPI SpiceCreateMP4(IMFByteStream *dest, IMFMediaType *video, IMFMediaType *audio, IMFMediaSink **out);
}

namespace play_video {
    namespace {
        using MFStartup_t = decltype(&MFStartup);
        using MFTEnumEx_t = decltype(&MFTEnumEx);
        using MFCreateMPEG4MediaSink_t = decltype(&MFCreateMPEG4MediaSink);

        std::mutex hook_mutex;
        bool hooks_installed = false;
        std::mutex aac_mutex;
        std::atomic<bool> aac_registered = false;
        MFStartup_t MFStartup_orig = nullptr;
        MFTEnumEx_t MFTEnumEx_orig = nullptr;
        MFCreateMPEG4MediaSink_t MFCreateMPEG4MediaSink_orig = nullptr;

        bool patch_iat(HMODULE module, const char *func_name, void *replacement, void **original) {
            if (!module) {
                return false;
            }
            auto *base = reinterpret_cast<unsigned char *>(module);
            const auto *dos = reinterpret_cast<const IMAGE_DOS_HEADER *>(base);
            if (dos->e_magic != IMAGE_DOS_SIGNATURE) {
                return false;
            }
            const auto *nt = reinterpret_cast<const IMAGE_NT_HEADERS64 *>(base + dos->e_lfanew);
            if (nt->Signature != IMAGE_NT_SIGNATURE ||
                    nt->OptionalHeader.Magic != IMAGE_NT_OPTIONAL_HDR64_MAGIC) {
                return false;
            }
            const auto &dir = nt->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_IMPORT];
            if (!dir.VirtualAddress) {
                return false;
            }
            auto *desc = reinterpret_cast<const IMAGE_IMPORT_DESCRIPTOR *>(base + dir.VirtualAddress);
            for (; desc->Name; ++desc) {
                if (!desc->OriginalFirstThunk || !desc->FirstThunk) {
                    continue;
                }
                auto *orig_thunk = reinterpret_cast<const IMAGE_THUNK_DATA64 *>(base + desc->OriginalFirstThunk);
                auto *iat_thunk = reinterpret_cast<IMAGE_THUNK_DATA64 *>(base + desc->FirstThunk);
                for (; orig_thunk->u1.AddressOfData; ++orig_thunk, ++iat_thunk) {
                    if (IMAGE_SNAP_BY_ORDINAL64(orig_thunk->u1.Ordinal)) {
                        continue;
                    }
                    const auto *by_name = reinterpret_cast<const IMAGE_IMPORT_BY_NAME *>(
                        base + orig_thunk->u1.AddressOfData);
                    if (std::strcmp(reinterpret_cast<const char *>(by_name->Name), func_name) != 0) {
                        continue;
                    }
                    DWORD old_protect = 0;
                    if (!VirtualProtect(&iat_thunk->u1.Function, sizeof(ULONGLONG), PAGE_READWRITE, &old_protect)) {
                        return false;
                    }
                    if (original && !*original) {
                        *original = reinterpret_cast<void *>(iat_thunk->u1.Function);
                    }
                    iat_thunk->u1.Function = reinterpret_cast<ULONGLONG>(replacement);
                    DWORD dummy = 0;
                    VirtualProtect(&iat_thunk->u1.Function, sizeof(ULONGLONG), old_protect, &dummy);
                    return true;
                }
            }
            return false;
        }

        void ensure_aac_registered() {
            std::lock_guard lock(aac_mutex);
            if (!aac_registered && SUCCEEDED(SpiceRegisterAAC())) {
                aac_registered = true;
            }
        }

        HRESULT WINAPI MFStartup_hook(ULONG version, DWORD flags) {
            const HRESULT hr = MFStartup_orig ? MFStartup_orig(version, flags) : E_FAIL;
            if (SUCCEEDED(hr)) {
                ensure_aac_registered();
            }
            return hr;
        }

        HRESULT WINAPI MFTEnumEx_hook(
                GUID category, UINT32 flags,
                const MFT_REGISTER_TYPE_INFO *input_type,
                const MFT_REGISTER_TYPE_INFO *output_type,
                IMFActivate ***activate_out, UINT32 *count_out) {
            if (!MFTEnumEx_orig) {
                return E_FAIL;
            }
            HRESULT hr = MFTEnumEx_orig(category, flags, input_type, output_type, activate_out, count_out);
            const bool is_aac_query =
                category == MFT_CATEGORY_AUDIO_ENCODER &&
                output_type && output_type->guidSubtype == MFAudioFormat_AAC;
            if (is_aac_query && SUCCEEDED(hr) && count_out && *count_out == 0) {
                if (!aac_registered) {
                    ensure_aac_registered();
                    hr = MFTEnumEx_orig(category, flags, input_type, output_type, activate_out, count_out);
                }
                if (SUCCEEDED(hr) && *count_out == 0) {
                    // Prevent callers that assume count > 0 on S_OK from crashing.
                    return MF_E_NOT_FOUND;
                }
            }
            return hr;
        }

        HRESULT WINAPI MFCreateMPEG4MediaSink_hook(
                IMFByteStream *dest, IMFMediaType *video, IMFMediaType *audio, IMFMediaSink **out) {
            return SpiceCreateMP4(dest, video, audio, out);
        }
    }

    // Install generic Media Foundation hooks into the target module (e.g. bm2dx.dll).
    // When register_now is false (e.g. from DllMain under loader lock), only PE
    // IAT entries are patched and AAC MFT registration is deferred to MFStartup/MFTEnumEx.
    bool install_mf_hooks(HMODULE target, bool register_now, bool audio_only) {
        std::lock_guard<std::mutex> lock(hook_mutex);
        if (!hooks_installed) {
            if (!target) {
                target = GetModuleHandleW(L"bm2dx.dll");
            }
            if (!target) {
                return false;
            }
            // MFCreateMPEG4MediaSink is mandatory for Play Video muxing under Wine.
            if (!audio_only && !patch_iat(target, "MFCreateMPEG4MediaSink",
                    reinterpret_cast<void *>(MFCreateMPEG4MediaSink_hook),
                    reinterpret_cast<void **>(&MFCreateMPEG4MediaSink_orig))) {
                return false;
            }
            patch_iat(target, "MFStartup",
                reinterpret_cast<void *>(MFStartup_hook),
                reinterpret_cast<void **>(&MFStartup_orig));
            patch_iat(target, "MFTEnumEx",
                reinterpret_cast<void *>(MFTEnumEx_hook),
                reinterpret_cast<void **>(&MFTEnumEx_orig));
            hooks_installed = true;
        }
        if (register_now) {
            ensure_aac_registered();
        }
        return true;
    }
}
