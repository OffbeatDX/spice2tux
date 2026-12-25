// Build as bm2dx.dll (an executable with the target module name) so the shim
// patches these imports just as it does when loaded by TDJ. No game required.
#include <windows.h>
#include <mfapi.h>
#include <mfidl.h>
#include <mftransform.h>
#include <cassert>
#include <cstdio>
#include <cstring>
#include "nvEncodeAPI.h"

// Full recording mode also requires this import.
__declspec(dllexport) auto sink = &MFCreateMPEG4MediaSink;

int main(int argc, char **argv) {
    assert(argc == 2);
    const bool audio_only = std::strcmp(argv[1], "aac") == 0;
    assert(SetEnvironmentVariableA("SPICE_IIDX_RECORD", argv[1]));
    assert(SUCCEEDED(CoInitializeEx(nullptr, COINIT_MULTITHREADED)));
    HMODULE shim = LoadLibraryW(L"nvEncodeAPI64.dll");
    assert(shim);
    assert(SUCCEEDED(MFStartup(MF_VERSION)));

    // spice2x can intercept NVENC completely. AAC must work before any NVENC calls.
    MFT_REGISTER_TYPE_INFO in {MFMediaType_Audio, MFAudioFormat_PCM};
    MFT_REGISTER_TYPE_INFO out {MFMediaType_Audio, MFAudioFormat_AAC};
    IMFActivate **list = nullptr;
    UINT32 count = 0;
    assert(SUCCEEDED(MFTEnumEx(MFT_CATEGORY_AUDIO_ENCODER, MFT_ENUM_FLAG_ALL & ~MFT_ENUM_FLAG_HARDWARE,
                               &in, &out, &list, &count)));
    assert(count && list);
    IMFTransform *audio = nullptr;
    assert(SUCCEEDED(list[0]->ActivateObject(IID_PPV_ARGS(&audio))) && audio);
    audio->Release();
    for (UINT32 i = 0; i < count; ++i) {
        list[i]->Release();
    }
    CoTaskMemFree(list);

    auto create = reinterpret_cast<decltype(&NvEncodeAPICreateInstance)>(
        reinterpret_cast<void *>(GetProcAddress(shim, "NvEncodeAPICreateInstance")));
    assert(create);
    NV_ENCODE_API_FUNCTION_LIST api {};
    assert(create(&api) == (audio_only ? NV_ENC_ERR_NO_ENCODE_DEVICE : NV_ENC_SUCCESS));
    assert(bool(api.nvEncOpenEncodeSessionEx) == !audio_only);
    MFShutdown();
    CoUninitialize();
    std::puts(audio_only ? "AAC only OK" : "AAC and NVENC OK");
}
