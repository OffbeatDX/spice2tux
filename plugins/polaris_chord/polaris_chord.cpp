// Fixes Polaris Chord's sound and its picture on two monitors under Wine. Loaded with `-k SpiceXIF.dll`.
//
// Sound: the game only opens it in exclusive mode with an event for each period. Wine doesn't support that and
// refuses it, so the game is silent. spice2x's -wasapishared can't help, because the game loads its sound engine
// with its own DLL loader, where spice2x's audio hooks don't reach. This changes the functions of Wine's own
// audio objects to use shared mode instead, so it doesn't matter who creates them.
//
// Picture: with a second monitor, the game fills the first one but lays out its menus for 1920x1080, so on a
// larger monitor they're shifted and cut off.
#define CINTERFACE
#include <initguid.h>
#include <windows.h>
#include <mmdeviceapi.h>
#include <audioclient.h>

#include <algorithm>
#include <cstdio>
#include <map>
#include <mutex>
#include <vector>

struct Stream {
    DWORD rate;
    WORD frame_bytes;
};

static decltype(IAudioClientVtbl::Initialize) real_initialize;
static decltype(IAudioClientVtbl::GetBufferSize) real_get_buffer_size;
static decltype(IAudioClientVtbl::GetService) real_get_service;
static decltype(IAudioRenderClientVtbl::GetBuffer) real_get_buffer;
static decltype(IAudioRenderClientVtbl::ReleaseBuffer) real_release_buffer;

static std::mutex lock;
static std::map<void *, Stream> streams;  // Clients and render clients switched to shared mode.
static thread_local std::vector<BYTE> dropped;

static bool find(void *object, Stream &stream) {
    std::lock_guard guard(lock);
    auto found = streams.find(object);
    if (found == streams.end())
        return false;
    stream = found->second;
    return true;
}

// Wine can reuse the address of a released object, so other streams are removed.
static void remember(void *object, const Stream *stream) {
    std::lock_guard guard(lock);
    if (stream)
        streams[object] = *stream;
    else
        streams.erase(object);
}

template <typename T>
static bool replace(T &entry, T replacement, T &real) {
    DWORD protection;
    if (entry == replacement)
        return true;
    if (!VirtualProtect(&entry, sizeof(entry), PAGE_READWRITE, &protection))
        return false;
    real = entry;
    entry = replacement;
    return VirtualProtect(&entry, sizeof(entry), protection, &protection);
}

static HRESULT STDMETHODCALLTYPE initialize(IAudioClient *self, AUDCLNT_SHAREMODE mode, DWORD flags,
                                            REFERENCE_TIME duration, REFERENCE_TIME period,
                                            const WAVEFORMATEX *format, const GUID *session) {
    if (mode != AUDCLNT_SHAREMODE_EXCLUSIVE || !(flags & AUDCLNT_STREAMFLAGS_EVENTCALLBACK) || !format) {
        remember(self, nullptr);
        return real_initialize(self, mode, flags, duration, period, format, session);
    }

    WAVEFORMATEXTENSIBLE copy;
    if (format->wFormatTag == WAVE_FORMAT_EXTENSIBLE && format->wBitsPerSample == 32) {
        // Wine's PulseAudio driver reads the wrong 24 bits of a 32-bit sample, which sounds like static.
        copy = *reinterpret_cast<const WAVEFORMATEXTENSIBLE *>(format);
        copy.Samples.wValidBitsPerSample = 32;
        format = &copy.Format;
    }
    flags |= AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY;
    HRESULT result = real_initialize(self, AUDCLNT_SHAREMODE_SHARED, flags, duration, 0, format, session);
    const Stream stream{format->nSamplesPerSec, format->nBlockAlign};
    remember(self, SUCCEEDED(result) ? &stream : nullptr);

    // The game retries forever if this fails.
    static std::once_flag printed;
    std::call_once(printed, [&] {
        std::fprintf(stderr, "SpiceXIF: opening exclusive sound in shared mode (0x%08lx)\n", result);
    });
    return result;
}

static HRESULT STDMETHODCALLTYPE get_buffer_size(IAudioClient *self, UINT32 *frames) {
    HRESULT result = real_get_buffer_size(self, frames);
    Stream stream;
    REFERENCE_TIME period;
    // The game fills the whole buffer on each event, so it has to be told that it's one period long.
    if (SUCCEEDED(result) && find(self, stream) &&
        SUCCEEDED(self->lpVtbl->GetDevicePeriod(self, &period, nullptr)))
        *frames = std::min(*frames, static_cast<UINT32>(period * stream.rate / 10000000));
    return result;
}

static HRESULT STDMETHODCALLTYPE get_buffer(IAudioRenderClient *self, UINT32 frames, BYTE **data) {
    HRESULT result = real_get_buffer(self, frames, data);
    Stream stream;
    // After a hiccup, the buffer can still be too full. Skip this period instead of letting the delay grow.
    if (result == AUDCLNT_E_BUFFER_TOO_LARGE && find(self, stream)) {
        dropped.resize(static_cast<size_t>(frames) * stream.frame_bytes);
        *data = dropped.data();
        return S_OK;
    }
    return result;
}

static HRESULT STDMETHODCALLTYPE release_buffer(IAudioRenderClient *self, UINT32 frames, DWORD flags) {
    if (!dropped.empty()) {
        dropped.clear();
        return S_OK;
    }
    return real_release_buffer(self, frames, flags);
}

static HRESULT STDMETHODCALLTYPE get_service(IAudioClient *self, REFIID iid, void **service) {
    HRESULT result = real_get_service(self, iid, service);
    if (FAILED(result) || !IsEqualIID(iid, IID_IAudioRenderClient))
        return result;
    Stream stream;
    const bool shared = find(self, stream);
    remember(*service, shared ? &stream : nullptr);
    if (shared) {
        auto *table = static_cast<IAudioRenderClient *>(*service)->lpVtbl;
        std::lock_guard guard(lock);
        replace(table->ReleaseBuffer, release_buffer, real_release_buffer);
        replace(table->GetBuffer, get_buffer, real_get_buffer);
    }
    return result;
}

static IAudioClient *open_client(HMODULE mmdevapi) {
    // Asking Wine's DLL directly avoids getting one of spice2x's wrappers.
    auto get_class = reinterpret_cast<decltype(&DllGetClassObject)>(
        reinterpret_cast<void *>(GetProcAddress(mmdevapi, "DllGetClassObject")));
    IClassFactory *factory = nullptr;
    IMMDeviceEnumerator *devices = nullptr;
    IMMDevice *device = nullptr;
    void *client = nullptr;
    if (get_class && SUCCEEDED(get_class(CLSID_MMDeviceEnumerator, IID_IClassFactory,
                                         reinterpret_cast<void **>(&factory)))) {
        factory->lpVtbl->CreateInstance(factory, nullptr, IID_IMMDeviceEnumerator, reinterpret_cast<void **>(&devices));
        factory->lpVtbl->Release(factory);
    }
    if (devices) {
        devices->lpVtbl->GetDefaultAudioEndpoint(devices, eRender, eConsole, &device);
        devices->lpVtbl->Release(devices);
    }
    if (device) {
        device->lpVtbl->Activate(device, IID_IAudioClient, CLSCTX_INPROC_SERVER, nullptr, &client);
        device->lpVtbl->Release(device);
    }
    return static_cast<IAudioClient *>(client);
}

static void fix_sound() {
    HMODULE mmdevapi = LoadLibraryW(L"mmdevapi.dll");  // Never freed, so the changes stay.
    if (!mmdevapi)
        return;
    CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    // All of Wine's audio clients share these functions.
    if (IAudioClient *client = open_client(mmdevapi)) {
        auto *table = client->lpVtbl;
        if (!replace(table->GetService, get_service, real_get_service) ||
            !replace(table->GetBufferSize, get_buffer_size, real_get_buffer_size) ||
            !replace(table->Initialize, initialize, real_initialize))
            std::fputs("SpiceXIF: couldn't change Wine's audio functions\n", stderr);
        client->lpVtbl->Release(client);
    } else {
        std::fputs("SpiceXIF: no sound device found\n", stderr);
    }
    CoUninitialize();
}

// Spice2Tux has Wine emulate display modes, so this scales the picture up and leaves the monitor alone.
static void use_cabinet_resolution() {
    if (GetSystemMetrics(SM_CMONITORS) < 2)
        return;
    DEVMODEW mode{};
    mode.dmSize = sizeof(mode);
    mode.dmPelsWidth = 1920;
    mode.dmPelsHeight = 1080;
    mode.dmFields = DM_PELSWIDTH | DM_PELSHEIGHT;
    if (ChangeDisplaySettingsExW(nullptr, &mode, nullptr, CDS_FULLSCREEN, nullptr) != DISP_CHANGE_SUCCESSFUL)
        std::fputs("SpiceXIF: couldn't switch to 1920x1080\n", stderr);
}

static DWORD WINAPI apply_fixes(void *) {
    use_cabinet_resolution();
    fix_sound();
    return 0;
}

BOOL WINAPI DllMain(HINSTANCE instance, DWORD reason, LPVOID) {
    if (reason != DLL_PROCESS_ATTACH)
        return TRUE;
    DisableThreadLibraryCalls(instance);
    if (!GetProcAddress(GetModuleHandleW(L"ntdll.dll"), "wine_get_version"))
        return TRUE;
    // Changing the display mode here can deadlock. The game opens its window and sound after this thread is done.
    if (HANDLE thread = CreateThread(nullptr, 0, apply_fixes, nullptr, 0, nullptr))
        CloseHandle(thread);
    return TRUE;
}
