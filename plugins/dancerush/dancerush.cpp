// DANCERUSH STARDOM (REC) pauses its videos before it frees their textures. Wine doesn't have
// IWMReader::Pause and Resume, so the next frame was drawn into freed memory and the game crashed.
// This adds both, and lets a touchscreen be more than one foot. spice2x loads it with -k.
#include <windows.h>
#include <wmsdk.h>

#include <atomic>
#include <cstdio>
#include <cstring>
#include <map>
#include <mutex>

static HRESULT(STDMETHODCALLTYPE *real_open)(IWMReaderAdvanced2 *, IStream *, IWMReaderCallback *, void *);
static HRESULT(STDMETHODCALLTYPE *real_start)(IWMReader *, QWORD, QWORD, float, void *);
static HRESULT(STDMETHODCALLTYPE *real_pause)(IWMReader *);
static HRESULT(STDMETHODCALLTYPE *real_resume)(IWMReader *);

class Callback;
static std::mutex readers_mutex;
static std::map<IWMReader *, Callback *> readers;

// Sits between Wine and the game's callback, and drops frames while the video is paused.
class Callback final : public IWMReaderCallback, public IWMReaderCallbackAdvanced {
public:
    Callback(IWMReader *reader, IWMReaderCallback *game) : reader(reader), game(game) {
        InitializeCriticalSection(&lock);
        game->AddRef();
        if (FAILED(game->QueryInterface(__uuidof(IWMReaderCallbackAdvanced), reinterpret_cast<void **>(&advanced))))
            advanced = nullptr;
    }

    // Waits for a frame that is being drawn. The game can call this from its own callback.
    void set_paused(bool value) {
        EnterCriticalSection(&lock);
        paused = value;
        LeaveCriticalSection(&lock);
    }

    bool try_add_ref() {
        for (ULONG count = references; count;)
            if (references.compare_exchange_weak(count, count + 1))
                return true;
        return false;
    }

    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID iid, void **out) override {
        if (IsEqualIID(iid, __uuidof(IWMReaderCallbackAdvanced)) && advanced)
            *out = static_cast<IWMReaderCallbackAdvanced *>(this);
        else if (IsEqualIID(iid, __uuidof(IUnknown)) || IsEqualIID(iid, __uuidof(IWMStatusCallback)) ||
                 IsEqualIID(iid, __uuidof(IWMReaderCallback)))
            *out = static_cast<IWMReaderCallback *>(this);
        else
            return game->QueryInterface(iid, out);
        AddRef();
        return S_OK;
    }

    ULONG STDMETHODCALLTYPE AddRef() override { return ++references; }

    ULONG STDMETHODCALLTYPE Release() override {
        ULONG count = --references;
        if (!count)
            delete this;
        return count;
    }

    HRESULT STDMETHODCALLTYPE OnStatus(WMT_STATUS status, HRESULT hr, WMT_ATTR_DATATYPE type, BYTE *value,
                                       void *context) override {
        return game->OnStatus(status, hr, type, value, context);
    }

    HRESULT STDMETHODCALLTYPE OnSample(DWORD output, QWORD time, QWORD duration, DWORD flags, INSSBuffer *sample,
                                       void *context) override {
        EnterCriticalSection(&lock);
        HRESULT hr = paused ? S_OK : game->OnSample(output, time, duration, flags, sample, context);
        LeaveCriticalSection(&lock);
        return hr;
    }

    HRESULT STDMETHODCALLTYPE OnStreamSample(WORD stream, QWORD time, QWORD duration, DWORD flags, INSSBuffer *sample,
                                             void *context) override {
        EnterCriticalSection(&lock);
        HRESULT hr = paused ? S_OK : advanced->OnStreamSample(stream, time, duration, flags, sample, context);
        LeaveCriticalSection(&lock);
        return hr;
    }

    HRESULT STDMETHODCALLTYPE OnTime(QWORD time, void *context) override { return advanced->OnTime(time, context); }

    HRESULT STDMETHODCALLTYPE OnStreamSelection(WORD count, WORD *streams, WMT_STREAM_SELECTION *selections,
                                                void *context) override {
        return advanced->OnStreamSelection(count, streams, selections, context);
    }

    HRESULT STDMETHODCALLTYPE OnOutputPropsChanged(DWORD output, WM_MEDIA_TYPE *type, void *context) override {
        return advanced->OnOutputPropsChanged(output, type, context);
    }

    HRESULT STDMETHODCALLTYPE AllocateForStream(WORD stream, DWORD size, INSSBuffer **buffer, void *context) override {
        return advanced->AllocateForStream(stream, size, buffer, context);
    }

    HRESULT STDMETHODCALLTYPE AllocateForOutput(DWORD output, DWORD size, INSSBuffer **buffer, void *context) override {
        return advanced->AllocateForOutput(output, size, buffer, context);
    }

private:
    ~Callback() {
        {
            std::lock_guard guard(readers_mutex);
            auto entry = readers.find(reader);
            if (entry != readers.end() && entry->second == this)
                readers.erase(entry);
        }
        if (advanced)
            advanced->Release();
        game->Release();
        DeleteCriticalSection(&lock);
    }

    IWMReader *reader;
    IWMReaderCallback *game;
    IWMReaderCallbackAdvanced *advanced = nullptr;
    CRITICAL_SECTION lock;
    bool paused = false;
    std::atomic<ULONG> references = 1;
};

static bool set_paused(IWMReader *reader, bool paused) {
    Callback *callback = nullptr;
    {
        std::lock_guard guard(readers_mutex);
        auto entry = readers.find(reader);
        if (entry != readers.end() && entry->second->try_add_ref())
            callback = entry->second;
    }
    if (!callback)
        return false;
    callback->set_paused(paused);
    callback->Release();
    return true;
}

static HRESULT STDMETHODCALLTYPE open_stream(IWMReaderAdvanced2 *self, IStream *stream, IWMReaderCallback *game,
                                             void *context) {
    IWMReader *reader;
    if (!game || FAILED(self->QueryInterface(__uuidof(IWMReader), reinterpret_cast<void **>(&reader))))
        return real_open(self, stream, game, context);
    auto *callback = new Callback(reader, game);
    {
        std::lock_guard guard(readers_mutex);  // Wine calls back from another thread, even before this returns.
        readers[reader] = callback;
    }
    HRESULT hr = real_open(self, stream, callback, context);
    callback->Release();
    reader->Release();
    return hr;
}

static HRESULT STDMETHODCALLTYPE start(IWMReader *self, QWORD time, QWORD duration, float rate, void *context) {
    set_paused(self, false);
    return real_start(self, time, duration, rate, context);
}

// The game runs the video's clock itself and stops it while paused, so dropping frames is enough.
static HRESULT STDMETHODCALLTYPE pause(IWMReader *self) {
    HRESULT hr = real_pause(self);
    return hr == E_NOTIMPL && set_paused(self, true) ? S_OK : hr;
}

static HRESULT STDMETHODCALLTYPE resume(IWMReader *self) {
    HRESULT hr = real_resume(self);
    return hr == E_NOTIMPL && set_paused(self, false) ? S_OK : hr;
}

template <typename T>
static bool replace(void **entry, T replacement, T &real) {
    DWORD protection;
    if (!VirtualProtect(entry, sizeof(*entry), PAGE_READWRITE, &protection))
        return false;
    real = reinterpret_cast<T>(*entry);
    *entry = reinterpret_cast<void *>(replacement);
    return VirtualProtect(entry, sizeof(*entry), protection, &protection);
}

// All of Wine's readers share these functions. The index counts the interface's methods in order.
static void **method(IUnknown *object, int index) {
    return *reinterpret_cast<void ***>(object) + index;
}

static void fix_videos() {
    HMODULE wmvcore = LoadLibraryW(L"wmvcore.dll");  // Never freed, so the changes stay.
    auto create = wmvcore ? reinterpret_cast<decltype(&WMCreateReader)>(
                                reinterpret_cast<void *>(GetProcAddress(wmvcore, "WMCreateReader")))
                          : nullptr;
    IWMReader *reader = nullptr;
    IWMReaderAdvanced2 *advanced = nullptr;
    if (!create || FAILED(create(nullptr, 0, &reader)) ||
        FAILED(reader->QueryInterface(__uuidof(IWMReaderAdvanced2), reinterpret_cast<void **>(&advanced))) ||
        !replace(method(advanced, 37), open_stream, real_open) || !replace(method(reader, 10), start, real_start) ||
        !replace(method(reader, 12), pause, real_pause) || !replace(method(reader, 13), resume, real_resume))
        std::fputs("SpiceREC: couldn't change Wine's video functions\n", stderr);
    if (advanced)
        advanced->Release();
    if (reader)
        reader->Release();
}

// The game reads WM_TOUCH as steps on the floor, but Wine only sends WM_POINTER messages. Without this,
// a touchscreen is just a mouse, which can only be one foot. A touch fits in the message's own handle.
struct PackedTouch {
    INT16 x, y;
    UINT16 id, flags;
};
static_assert(sizeof(PackedTouch) == sizeof(LPARAM));

static LRESULT CALLBACK read_message(int code, WPARAM action, LPARAM data) {
    MSG &message = *reinterpret_cast<MSG *>(data);
    if (code == HC_ACTION && (message.message == WM_POINTERDOWN || message.message == WM_POINTERUPDATE ||
                              message.message == WM_POINTERUP)) {
        PackedTouch touch{static_cast<INT16>(LOWORD(message.lParam)), static_cast<INT16>(HIWORD(message.lParam)),
                          LOWORD(message.wParam), TOUCHEVENTF_MOVE};
        if (message.message == WM_POINTERDOWN)
            touch.flags = TOUCHEVENTF_DOWN;
        else if (message.message == WM_POINTERUP)
            touch.flags = TOUCHEVENTF_UP;
        message.message = WM_TOUCH;
        message.wParam = 1;
        std::memcpy(&message.lParam, &touch, sizeof(touch));
    }
    return CallNextHookEx(nullptr, code, action, data);
}

static BOOL WINAPI get_touch(HTOUCHINPUT handle, UINT count, TOUCHINPUT *inputs, int size) {
    if (!count || !inputs || size != sizeof(*inputs))
        return FALSE;
    PackedTouch touch;
    std::memcpy(&touch, &handle, sizeof(touch));
    *inputs = {};
    inputs->x = touch.x * 100;
    inputs->y = touch.y * 100;
    inputs->dwID = touch.id;
    inputs->dwFlags = touch.flags;
    inputs->dwMask = TOUCHINPUTMASKF_CONTACTAREA;
    inputs->cxContact = inputs->cyContact = 100 * 100;  // The size of a foot when the game reads the mouse.
    return TRUE;
}

// Replaces GetTouchInputInfo in the game's import table.
static bool replace_get_touch() {
    auto *base = reinterpret_cast<BYTE *>(GetModuleHandleW(L"superstep.dll"));
    if (!base)
        return false;
    auto *nt = reinterpret_cast<IMAGE_NT_HEADERS *>(base + reinterpret_cast<IMAGE_DOS_HEADER *>(base)->e_lfanew);
    const auto &imports = nt->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_IMPORT];
    auto *dll = reinterpret_cast<IMAGE_IMPORT_DESCRIPTOR *>(base + imports.VirtualAddress);
    for (; imports.VirtualAddress && dll->Name; ++dll)
        for (auto *entry = reinterpret_cast<void **>(base + dll->FirstThunk); *entry; ++entry)
            if (*entry == reinterpret_cast<void *>(GetTouchInputInfo)) {
                decltype(&GetTouchInputInfo) real;
                return replace(entry, get_touch, real);
            }
    return false;
}

static void add_touch() {
    for (int tries = 0; tries < 600; ++tries, Sleep(100)) {
        HWND window = FindWindowA("REC", nullptr);
        DWORD process = 0;
        DWORD thread = window ? GetWindowThreadProcessId(window, &process) : 0;
        if (process != GetCurrentProcessId())
            continue;
        // Wine says this worked, but doesn't do it. Leave touch to Wine once it does.
        RegisterTouchWindow(window, 0);  // Can fail from this thread, but then the game's own one counts.
        if (IsTouchWindow(window, nullptr))
            return;
        if (!replace_get_touch() || !SetWindowsHookExW(WH_GETMESSAGE, read_message, nullptr, thread))
            std::fputs("SpiceREC: couldn't turn on touch\n", stderr);
        return;
    }
}

static DWORD WINAPI apply_fixes(void *) {
    fix_videos();
    add_touch();
    return 0;
}

BOOL WINAPI DllMain(HINSTANCE instance, DWORD reason, LPVOID) {
    if (reason != DLL_PROCESS_ATTACH)
        return TRUE;
    DisableThreadLibraryCalls(instance);
    if (!GetProcAddress(GetModuleHandleW(L"ntdll.dll"), "wine_get_version"))
        return TRUE;
    // Libraries can't be loaded safely here. The game opens its first video long after this thread is done.
    if (HANDLE thread = CreateThread(nullptr, 0, apply_fixes, nullptr, 0, nullptr))
        CloseHandle(thread);
    return TRUE;
}
