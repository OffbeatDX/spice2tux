// Media Foundation camera hook for LDJ/TDJ (-iidxcamhook) under Wine.
//
// Wine's MFEnumDeviceSources returns 0 devices for video capture and its
// IMFSourceReaderEx::SetNativeMediaType is unimplemented. Loaded via `-k SpiceCamera.dll`,
// this plugin inline-hooks MFEnumDeviceSources and MFCreateSourceReaderFromMediaSource to
// expose Linux V4L2 cameras captured by spice2tux-camera (shared file + loopback TCP).
//
// Advertising native modes as MFVideoFormat_MJPG and delivering decoded RGB32 (BGRA)
// frames steers spice2x onto its CPU-upload path (UploadDecodedSample) with zero extra
// D3D9 device locking or YUV conversion quirks under DXVK.
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <initguid.h>
#include <mfapi.h>
#include <mfidl.h>
#include <mfreadwrite.h>
#include <mferror.h>
#include <strmif.h>

#include <atomic>
#include <condition_variable>
#include <cstdio>
#include <cstring>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include "../../camera/protocol.h"
#include "inline_hook.h"

namespace {

// Matches Windows SDK E_PROP_ID_UNSUPPORTED (HRESULT_FROM_WIN32(ERROR_UNKNOWN_PROPERTY)).
constexpr HRESULT kPropIdUnsupported = static_cast<HRESULT>(0x80070492L);

// Private marker interface so MFCreateSourceReaderFromMediaSource recognizes our sources
// cleanly via QueryInterface without any global pointer table.
// {7b6b7d42-9c3a-47a2-b68c-25d62d5f4e01}
DEFINE_GUID(IID_SpiceCameraSource,
            0x7b6b7d42, 0x9c3a, 0x47a2, 0xb6, 0x8c, 0x25, 0xd6, 0x2d, 0x5f, 0x4e, 0x01);

using MFCreateAttributes_t = HRESULT(WINAPI *)(IMFAttributes **, UINT32);
using MFCreateMediaType_t = HRESULT(WINAPI *)(IMFMediaType **);
using MFCreateSample_t = HRESULT(WINAPI *)(IMFSample **);
using MFEnumDeviceSources_t = HRESULT(WINAPI *)(IMFAttributes *, IMFActivate ***, UINT32 *);
using MFCreateSourceReaderFromMediaSource_t =
    HRESULT(WINAPI *)(IMFMediaSource *, IMFAttributes *, IMFSourceReader **);

MFCreateAttributes_t fn_create_attributes = nullptr;
MFCreateMediaType_t fn_create_media_type = nullptr;
MFCreateSample_t fn_create_sample = nullptr;
MFEnumDeviceSources_t real_enum_device_sources = nullptr;
MFCreateSourceReaderFromMediaSource_t real_create_source_reader = nullptr;

std::once_flag wsa_once;
bool wsa_ok = false;

bool ensure_wsa() {
    std::call_once(wsa_once, [] {
        WSADATA data{};
        wsa_ok = WSAStartup(MAKEWORD(2, 2), &data) == 0;
    });
    return wsa_ok;
}

std::wstring utf8_to_wide(const char *s) {
    if (!s || !*s) return {};
    int n = MultiByteToWideChar(CP_UTF8, 0, s, -1, nullptr, 0);
    if (n <= 1) return {};
    std::wstring out(static_cast<size_t>(n - 1), L'\0');
    MultiByteToWideChar(CP_UTF8, 0, s, -1, out.data(), n);
    return out;
}

bool send_all(SOCKET s, const void *buf, size_t len) {
    for (auto *p = static_cast<const char *>(buf); len;) {
        int chunk = len > 65536 ? 65536 : static_cast<int>(len);
        int n = send(s, p, chunk, 0);
        if (n <= 0) return false;
        p += n;
        len -= static_cast<size_t>(n);
    }
    return true;
}

bool recv_all(SOCKET s, void *buf, size_t len) {
    for (auto *p = static_cast<char *>(buf); len;) {
        int chunk = len > 65536 ? 65536 : static_cast<int>(len);
        int n = recv(s, p, chunk, 0);
        if (n <= 0) return false;
        p += n;
        len -= static_cast<size_t>(n);
    }
    return true;
}

struct SharedRegion {
    HANDLE mapping = nullptr;
    void *view = nullptr;

    ~SharedRegion() {
        if (view) UnmapViewOfFile(view);
        if (mapping) CloseHandle(mapping);
    }

    bool open_and_map(uint64_t offset, size_t size) {
        wchar_t path[1024]{};
        DWORD len = GetEnvironmentVariableW(L"SPICE_CAMERA_SHM", path, ARRAYSIZE(path));
        if (!len || len >= ARRAYSIZE(path)) return false;
        HANDLE file = CreateFileW(path, GENERIC_READ | GENERIC_WRITE,
                                  FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                                  nullptr, OPEN_EXISTING, 0, nullptr);
        if (file == INVALID_HANDLE_VALUE) return false;
        mapping = CreateFileMappingW(file, nullptr, PAGE_READWRITE, 0, 0, nullptr);
        CloseHandle(file);
        if (!mapping) return false;
        view = MapViewOfFile(mapping, FILE_MAP_READ,
                             static_cast<DWORD>(offset >> 32), static_cast<DWORD>(offset), size);
        return view != nullptr;
    }
};

bool read_daemon_header(cam_file_header &hdr) {
    SharedRegion region;
    if (!region.open_and_map(0, sizeof(cam_file_header))) return false;
    std::memcpy(&hdr, region.view, sizeof(hdr));
    return hdr.magic == CAM_MAGIC && hdr.version == CAM_VERSION && hdr.port != 0 && hdr.port <= 65535;
}

SOCKET connect_daemon(uint32_t cmd, DWORD timeout_ms = 3000) {
    cam_file_header hdr{};
    if (!ensure_wsa() || !read_daemon_header(hdr)) return INVALID_SOCKET;

    SOCKET s = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (s == INVALID_SOCKET) return INVALID_SOCKET;
    BOOL yes = TRUE;
    setsockopt(s, IPPROTO_TCP, TCP_NODELAY, reinterpret_cast<const char *>(&yes), sizeof(yes));
    setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, reinterpret_cast<const char *>(&timeout_ms), sizeof(timeout_ms));
    setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, reinterpret_cast<const char *>(&timeout_ms), sizeof(timeout_ms));

    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_port = htons(static_cast<uint16_t>(hdr.port));
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    if (connect(s, reinterpret_cast<sockaddr *>(&addr), sizeof(addr)) != 0) {
        closesocket(s);
        return INVALID_SOCKET;
    }

    cam_hello hello{};
    hello.magic = CAM_MAGIC;
    hello.version = CAM_VERSION;
    hello.cmd = cmd;
    std::memcpy(hello.token, hdr.token, sizeof(hello.token));
    if (!send_all(s, &hello, sizeof(hello))) {
        closesocket(s);
        return INVALID_SOCKET;
    }
    return s;
}

struct DeviceRecord {
    cam_device_info info{};
    std::vector<cam_mode_info> modes;
};

bool daemon_list_devices(std::vector<DeviceRecord> &out) {
    out.clear();
    SOCKET s = connect_daemon(CAM_CMD_LIST);
    if (s == INVALID_SOCKET) return false;
    cam_list_reply reply{};
    bool ok = recv_all(s, &reply, sizeof(reply)) && reply.ok && reply.count <= CAM_MAX_DEVICES;
    if (ok) {
        out.reserve(reply.count);
        for (uint32_t i = 0; i < reply.count; i++) {
            DeviceRecord rec{};
            if (!recv_all(s, &rec.info, sizeof(rec.info)) || rec.info.mode_count > CAM_MAX_MODES) {
                ok = false;
                break;
            }
            rec.info.dev_path[sizeof(rec.info.dev_path) - 1] = '\0';
            rec.info.friendly_name[sizeof(rec.info.friendly_name) - 1] = '\0';
            rec.info.symlink[sizeof(rec.info.symlink) - 1] = '\0';
            rec.modes.resize(rec.info.mode_count);
            if (rec.info.mode_count > 0 &&
                !recv_all(s, rec.modes.data(), rec.info.mode_count * sizeof(cam_mode_info))) {
                ok = false;
                break;
            }
            out.push_back(std::move(rec));
        }
    }
    closesocket(s);
    if (!ok) out.clear();
    return ok;
}

bool daemon_ctrl(uint32_t cmd, const char *dev_path, uint32_t prop, int32_t value, uint32_t flags,
                 cam_ctrl_reply &reply) {
    SOCKET s = connect_daemon(cmd);
    if (s == INVALID_SOCKET) return false;
    cam_ctrl_req req{};
    std::snprintf(req.dev_path, sizeof(req.dev_path), "%s", dev_path);
    req.prop = prop;
    req.value = value;
    req.flags = flags;
    bool ok = send_all(s, &req, sizeof(req)) && recv_all(s, &reply, sizeof(reply)) && reply.ok;
    closesocket(s);
    return ok;
}

// ============================================================================
// CameraMediaSource (IMFMediaSource + IAMCameraControl)
// ============================================================================

class CameraMediaSource final : public IMFMediaSource, public IAMCameraControl {
public:
    explicit CameraMediaSource(DeviceRecord rec) : device_(std::move(rec)) {}

    const DeviceRecord &device() const { return device_; }

    // IUnknown
    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
        if (!ppv) return E_POINTER;
        if (IsEqualIID(riid, IID_IUnknown) || IsEqualIID(riid, IID_IMFMediaEventGenerator) ||
            IsEqualIID(riid, IID_IMFMediaSource) || IsEqualIID(riid, IID_SpiceCameraSource)) {
            *ppv = static_cast<IMFMediaSource *>(this);
            AddRef();
            return S_OK;
        }
        if (IsEqualIID(riid, IID_IAMCameraControl)) {
            *ppv = static_cast<IAMCameraControl *>(this);
            AddRef();
            return S_OK;
        }
        *ppv = nullptr;
        return E_NOINTERFACE;
    }

    ULONG STDMETHODCALLTYPE AddRef() override { return ++refs_; }
    ULONG STDMETHODCALLTYPE Release() override {
        ULONG r = --refs_;
        if (r == 0) delete this;
        return r;
    }

    // IMFMediaEventGenerator (unused when driven by our CameraSourceReader)
    HRESULT STDMETHODCALLTYPE GetEvent(DWORD, IMFMediaEvent **) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE BeginGetEvent(IMFAsyncCallback *, IUnknown *) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE EndGetEvent(IMFAsyncResult *, IMFMediaEvent **) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE QueueEvent(MediaEventType, REFGUID, HRESULT, const PROPVARIANT *) override {
        return E_NOTIMPL;
    }

    // IMFMediaSource
    HRESULT STDMETHODCALLTYPE GetCharacteristics(DWORD *pdwCharacteristics) override {
        if (!pdwCharacteristics) return E_POINTER;
        *pdwCharacteristics = MFMEDIASOURCE_IS_LIVE;
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE CreatePresentationDescriptor(IMFPresentationDescriptor **) override {
        return E_NOTIMPL;
    }
    HRESULT STDMETHODCALLTYPE Start(IMFPresentationDescriptor *, const GUID *, const PROPVARIANT *) override {
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE Stop() override { return S_OK; }
    HRESULT STDMETHODCALLTYPE Pause() override { return S_OK; }
    HRESULT STDMETHODCALLTYPE Shutdown() override { return S_OK; }

    // IAMCameraControl
    HRESULT STDMETHODCALLTYPE GetRange(long prop, long *pMin, long *pMax, long *pStep,
                                       long *pDefault, long *pCapsFlags) override {
        if (pMin) *pMin = 0;
        if (pMax) *pMax = 0;
        if (pStep) *pStep = 0;
        if (pDefault) *pDefault = 0;
        if (pCapsFlags) *pCapsFlags = 0;
        if (prop < 0 || prop >= static_cast<long>(CAM_CTRL_COUNT)) return kPropIdUnsupported;
        const auto &c = device_.info.controls[prop];
        if (c.caps_flags == 0) return kPropIdUnsupported;
        if (pMin) *pMin = c.min_val;
        if (pMax) *pMax = c.max_val;
        if (pStep) *pStep = c.step;
        if (pDefault) *pDefault = c.default_val;
        if (pCapsFlags) *pCapsFlags = static_cast<long>(c.caps_flags);
        return S_OK;
    }

    HRESULT STDMETHODCALLTYPE Set(long prop, long lValue, long lFlags) override {
        if (prop < 0 || prop >= static_cast<long>(CAM_CTRL_COUNT)) return kPropIdUnsupported;
        if (device_.info.controls[prop].caps_flags == 0) return kPropIdUnsupported;
        cam_ctrl_reply reply{};
        if (!daemon_ctrl(CAM_CMD_SET_CTRL, device_.info.dev_path, static_cast<uint32_t>(prop),
                         static_cast<int32_t>(lValue), static_cast<uint32_t>(lFlags), reply)) {
            return E_FAIL;
        }
        device_.info.controls[prop].value = reply.value;
        device_.info.controls[prop].value_flags = reply.flags;
        return S_OK;
    }

    HRESULT STDMETHODCALLTYPE Get(long prop, long *lValue, long *lFlags) override {
        if (lValue) *lValue = 0;
        if (lFlags) *lFlags = 0;
        if (prop < 0 || prop >= static_cast<long>(CAM_CTRL_COUNT)) return kPropIdUnsupported;
        if (device_.info.controls[prop].caps_flags == 0) return kPropIdUnsupported;
        cam_ctrl_reply reply{};
        if (daemon_ctrl(CAM_CMD_GET_CTRL, device_.info.dev_path, static_cast<uint32_t>(prop), 0, 0, reply)) {
            device_.info.controls[prop].value = reply.value;
            device_.info.controls[prop].value_flags = reply.flags;
        }
        if (lValue) *lValue = device_.info.controls[prop].value;
        if (lFlags) *lFlags = static_cast<long>(device_.info.controls[prop].value_flags);
        return S_OK;
    }

private:
    ~CameraMediaSource() = default;
    std::atomic<ULONG> refs_{1};
    DeviceRecord device_;
};

// ============================================================================
// CameraActivate (IMFActivate delegating IMFAttributes to real MFCreateAttributes)
// ============================================================================

class CameraActivate final : public IMFActivate {
public:
    CameraActivate(DeviceRecord rec, IMFAttributes *attrs)
        : device_(std::move(rec)), attrs_(attrs) {
        attrs_->AddRef();
    }

    // IUnknown
    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
        if (!ppv) return E_POINTER;
        if (IsEqualIID(riid, IID_IUnknown) || IsEqualIID(riid, IID_IMFAttributes) ||
            IsEqualIID(riid, IID_IMFActivate)) {
            *ppv = static_cast<IMFActivate *>(this);
            AddRef();
            return S_OK;
        }
        *ppv = nullptr;
        return E_NOINTERFACE;
    }

    ULONG STDMETHODCALLTYPE AddRef() override { return ++refs_; }
    ULONG STDMETHODCALLTYPE Release() override {
        ULONG r = --refs_;
        if (r == 0) delete this;
        return r;
    }

    // IMFAttributes delegation
    HRESULT STDMETHODCALLTYPE GetItem(REFGUID k, PROPVARIANT *v) override { return attrs_->GetItem(k, v); }
    HRESULT STDMETHODCALLTYPE GetItemType(REFGUID k, MF_ATTRIBUTE_TYPE *t) override { return attrs_->GetItemType(k, t); }
    HRESULT STDMETHODCALLTYPE CompareItem(REFGUID k, REFPROPVARIANT v, WINBOOL *r) override { return attrs_->CompareItem(k, v, r); }
    HRESULT STDMETHODCALLTYPE Compare(IMFAttributes *o, MF_ATTRIBUTES_MATCH_TYPE t, WINBOOL *r) override { return attrs_->Compare(o, t, r); }
    HRESULT STDMETHODCALLTYPE GetUINT32(REFGUID k, UINT32 *v) override { return attrs_->GetUINT32(k, v); }
    HRESULT STDMETHODCALLTYPE GetUINT64(REFGUID k, UINT64 *v) override { return attrs_->GetUINT64(k, v); }
    HRESULT STDMETHODCALLTYPE GetDouble(REFGUID k, double *v) override { return attrs_->GetDouble(k, v); }
    HRESULT STDMETHODCALLTYPE GetGUID(REFGUID k, GUID *v) override { return attrs_->GetGUID(k, v); }
    HRESULT STDMETHODCALLTYPE GetStringLength(REFGUID k, UINT32 *n) override { return attrs_->GetStringLength(k, n); }
    HRESULT STDMETHODCALLTYPE GetString(REFGUID k, LPWSTR s, UINT32 c, UINT32 *n) override { return attrs_->GetString(k, s, c, n); }
    HRESULT STDMETHODCALLTYPE GetAllocatedString(REFGUID k, LPWSTR *s, UINT32 *n) override { return attrs_->GetAllocatedString(k, s, n); }
    HRESULT STDMETHODCALLTYPE GetBlobSize(REFGUID k, UINT32 *n) override { return attrs_->GetBlobSize(k, n); }
    HRESULT STDMETHODCALLTYPE GetBlob(REFGUID k, UINT8 *b, UINT32 c, UINT32 *n) override { return attrs_->GetBlob(k, b, c, n); }
    HRESULT STDMETHODCALLTYPE GetAllocatedBlob(REFGUID k, UINT8 **b, UINT32 *n) override { return attrs_->GetAllocatedBlob(k, b, n); }
    HRESULT STDMETHODCALLTYPE GetUnknown(REFGUID k, REFIID r, LPVOID *o) override { return attrs_->GetUnknown(k, r, o); }
    HRESULT STDMETHODCALLTYPE SetItem(REFGUID k, REFPROPVARIANT v) override { return attrs_->SetItem(k, v); }
    HRESULT STDMETHODCALLTYPE DeleteItem(REFGUID k) override { return attrs_->DeleteItem(k); }
    HRESULT STDMETHODCALLTYPE DeleteAllItems() override { return attrs_->DeleteAllItems(); }
    HRESULT STDMETHODCALLTYPE SetUINT32(REFGUID k, UINT32 v) override { return attrs_->SetUINT32(k, v); }
    HRESULT STDMETHODCALLTYPE SetUINT64(REFGUID k, UINT64 v) override { return attrs_->SetUINT64(k, v); }
    HRESULT STDMETHODCALLTYPE SetDouble(REFGUID k, double v) override { return attrs_->SetDouble(k, v); }
    HRESULT STDMETHODCALLTYPE SetGUID(REFGUID k, REFGUID v) override { return attrs_->SetGUID(k, v); }
    HRESULT STDMETHODCALLTYPE SetString(REFGUID k, LPCWSTR v) override { return attrs_->SetString(k, v); }
    HRESULT STDMETHODCALLTYPE SetBlob(REFGUID k, const UINT8 *b, UINT32 n) override { return attrs_->SetBlob(k, b, n); }
    HRESULT STDMETHODCALLTYPE SetUnknown(REFGUID k, IUnknown *u) override { return attrs_->SetUnknown(k, u); }
    HRESULT STDMETHODCALLTYPE LockStore() override { return attrs_->LockStore(); }
    HRESULT STDMETHODCALLTYPE UnlockStore() override { return attrs_->UnlockStore(); }
    HRESULT STDMETHODCALLTYPE GetCount(UINT32 *c) override { return attrs_->GetCount(c); }
    HRESULT STDMETHODCALLTYPE GetItemByIndex(UINT32 i, GUID *k, PROPVARIANT *v) override { return attrs_->GetItemByIndex(i, k, v); }
    HRESULT STDMETHODCALLTYPE CopyAllItems(IMFAttributes *d) override { return attrs_->CopyAllItems(d); }

    // IMFActivate
    HRESULT STDMETHODCALLTYPE ActivateObject(REFIID riid, void **ppv) override {
        if (!ppv) return E_POINTER;
        std::lock_guard guard(lock_);
        if (!source_) {
            source_ = new CameraMediaSource(device_);
        }
        return source_->QueryInterface(riid, ppv);
    }

    HRESULT STDMETHODCALLTYPE ShutdownObject() override {
        std::lock_guard guard(lock_);
        if (source_) {
            source_->Shutdown();
            source_->Release();
            source_ = nullptr;
        }
        return S_OK;
    }

    HRESULT STDMETHODCALLTYPE DetachObject() override {
        std::lock_guard guard(lock_);
        if (source_) {
            source_->Release();
            source_ = nullptr;
        }
        return S_OK;
    }

private:
    ~CameraActivate() {
        if (source_) source_->Release();
        if (attrs_) attrs_->Release();
    }

    std::atomic<ULONG> refs_{1};
    DeviceRecord device_;
    IMFAttributes *attrs_ = nullptr;
    std::mutex lock_;
    CameraMediaSource *source_ = nullptr;
};

// ============================================================================
// CameraBuffer (IMFMediaBuffer + IMF2DBuffer pointing into shared memory)
// ============================================================================

class CameraBuffer final : public IMFMediaBuffer, public IMF2DBuffer {
public:
    CameraBuffer(std::shared_ptr<SharedRegion> region, BYTE *data, LONG pitch, DWORD height)
        : region_(std::move(region)), data_(data), pitch_(pitch), height_(height),
          max_len_(static_cast<DWORD>(pitch) * height), cur_len_(max_len_) {}

    // IUnknown — intentionally does NOT expose IMFGetService so spice2x takes UploadDecodedSample.
    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
        if (!ppv) return E_POINTER;
        if (IsEqualIID(riid, IID_IUnknown) || IsEqualIID(riid, IID_IMFMediaBuffer)) {
            *ppv = static_cast<IMFMediaBuffer *>(this);
            AddRef();
            return S_OK;
        }
        if (IsEqualIID(riid, IID_IMF2DBuffer)) {
            *ppv = static_cast<IMF2DBuffer *>(this);
            AddRef();
            return S_OK;
        }
        *ppv = nullptr;
        return E_NOINTERFACE;
    }

    ULONG STDMETHODCALLTYPE AddRef() override { return ++refs_; }
    ULONG STDMETHODCALLTYPE Release() override {
        ULONG r = --refs_;
        if (r == 0) delete this;
        return r;
    }

    // IMFMediaBuffer
    HRESULT STDMETHODCALLTYPE Lock(BYTE **ppbBuffer, DWORD *pcbMaxLength, DWORD *pcbCurrentLength) override {
        if (!ppbBuffer) return E_POINTER;
        *ppbBuffer = data_;
        if (pcbMaxLength) *pcbMaxLength = max_len_;
        if (pcbCurrentLength) *pcbCurrentLength = cur_len_;
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE Unlock() override { return S_OK; }
    HRESULT STDMETHODCALLTYPE GetCurrentLength(DWORD *pcbCurrentLength) override {
        if (!pcbCurrentLength) return E_POINTER;
        *pcbCurrentLength = cur_len_;
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE SetCurrentLength(DWORD cbCurrentLength) override {
        if (cbCurrentLength > max_len_) return E_INVALIDARG;
        cur_len_ = cbCurrentLength;
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE GetMaxLength(DWORD *pcbMaxLength) override {
        if (!pcbMaxLength) return E_POINTER;
        *pcbMaxLength = max_len_;
        return S_OK;
    }

    // IMF2DBuffer
    HRESULT STDMETHODCALLTYPE Lock2D(BYTE **pbScanline0, LONG *plPitch) override {
        if (!pbScanline0 || !plPitch) return E_POINTER;
        *pbScanline0 = data_;
        *plPitch = pitch_;
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE Unlock2D() override { return S_OK; }
    HRESULT STDMETHODCALLTYPE GetScanline0AndPitch(BYTE **pbScanline0, LONG *plPitch) override {
        return Lock2D(pbScanline0, plPitch);
    }
    HRESULT STDMETHODCALLTYPE IsContiguousFormat(WINBOOL *pfIsContiguous) override {
        if (!pfIsContiguous) return E_POINTER;
        *pfIsContiguous = TRUE;
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE GetContiguousLength(DWORD *pcbLength) override {
        if (!pcbLength) return E_POINTER;
        *pcbLength = max_len_;
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE ContiguousCopyTo(BYTE *pbDestBuffer, DWORD cbDestBuffer) override {
        if (!pbDestBuffer) return E_POINTER;
        if (cbDestBuffer < max_len_) return MF_E_BUFFERTOOSMALL;
        std::memcpy(pbDestBuffer, data_, max_len_);
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE ContiguousCopyFrom(const BYTE *, DWORD) override {
        return E_NOTIMPL;  // The frames are mapped read-only.
    }

private:
    ~CameraBuffer() = default;
    std::atomic<ULONG> refs_{1};
    std::shared_ptr<SharedRegion> region_;
    BYTE *data_ = nullptr;
    LONG pitch_ = 0;
    DWORD height_ = 0;
    DWORD max_len_ = 0;
    DWORD cur_len_ = 0;
};

// ============================================================================
// CameraSourceReader (IMFSourceReader + IMFSourceReaderEx)
// ============================================================================

class CameraSourceReader final : public IMFSourceReaderEx {
public:
    static HRESULT create(CameraMediaSource *source, IMFAttributes *attrs, IMFSourceReader **out) {
        if (!source || !out) return E_POINTER;
        *out = nullptr;

        IMFSourceReaderCallback *cb = nullptr;
        if (attrs) {
            attrs->GetUnknown(MF_SOURCE_READER_ASYNC_CALLBACK, IID_PPV_ARGS(&cb));
        }

        if (!cb) {
            std::fputs("SpiceCamera: the camera needs spice2x 26-07-31 or newer\n", stderr);
            return E_NOTIMPL;
        }

        SOCKET sock = connect_daemon(CAM_CMD_OPEN, 5000);
        if (sock == INVALID_SOCKET) {
            if (cb) cb->Release();
            return E_FAIL;
        }

        cam_open_req req{};
        std::snprintf(req.dev_path, sizeof(req.dev_path), "%s", source->device().info.dev_path);
        cam_open_reply reply{};
        std::vector<cam_mode_info> modes;
        bool ok = send_all(sock, &req, sizeof(req)) && recv_all(sock, &reply, sizeof(reply)) &&
                  reply.ok && reply.session < CAM_SESSIONS && reply.mode_count > 0 &&
                  reply.mode_count <= CAM_MAX_MODES;
        if (ok) {
            modes.resize(reply.mode_count);
            ok = recv_all(sock, modes.data(), reply.mode_count * sizeof(cam_mode_info));
        }
        if (!ok) {
            closesocket(sock);
            if (cb) cb->Release();
            return E_FAIL;
        }

        auto region = std::make_shared<SharedRegion>();
        const uint64_t offset = CAM_HEADER_BYTES + static_cast<uint64_t>(reply.session) * CAM_REGION_BYTES;
        if (!region->open_and_map(offset, static_cast<size_t>(CAM_REGION_BYTES))) {
            closesocket(sock);
            if (cb) cb->Release();
            return E_FAIL;
        }

        auto *reader = new CameraSourceReader(source, cb, sock, std::move(region), std::move(modes));
        if (cb) cb->Release();
        *out = static_cast<IMFSourceReader *>(reader);
        return S_OK;
    }

    // IUnknown
    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
        if (!ppv) return E_POINTER;
        if (IsEqualIID(riid, IID_IUnknown) || IsEqualIID(riid, IID_IMFSourceReader) ||
            IsEqualIID(riid, IID_IMFSourceReaderEx)) {
            *ppv = static_cast<IMFSourceReaderEx *>(this);
            AddRef();
            return S_OK;
        }
        *ppv = nullptr;
        return E_NOINTERFACE;
    }

    ULONG STDMETHODCALLTYPE AddRef() override { return ++refs_; }
    ULONG STDMETHODCALLTYPE Release() override {
        ULONG r = --refs_;
        if (r == 0) delete this;
        return r;
    }

    // IMFSourceReader
    HRESULT STDMETHODCALLTYPE GetStreamSelection(DWORD stream, WINBOOL *selected) override {
        if (!selected) return E_POINTER;
        if (!is_video_stream(stream)) return MF_E_INVALIDSTREAMNUMBER;
        *selected = TRUE;
        return S_OK;
    }

    HRESULT STDMETHODCALLTYPE SetStreamSelection(DWORD stream, WINBOOL) override {
        if (!is_video_stream(stream) && stream != static_cast<DWORD>(MF_SOURCE_READER_ALL_STREAMS)) {
            return MF_E_INVALIDSTREAMNUMBER;
        }
        return S_OK;
    }

    HRESULT STDMETHODCALLTYPE GetNativeMediaType(DWORD stream, DWORD index, IMFMediaType **ppMediaType) override {
        if (!ppMediaType) return E_POINTER;
        *ppMediaType = nullptr;
        if (!is_video_stream(stream)) return MF_E_INVALIDSTREAMNUMBER;
        if (index >= modes_.size()) return MF_E_NO_MORE_TYPES;
        return build_media_type(modes_[index], MFVideoFormat_MJPG, ppMediaType);
    }

    HRESULT STDMETHODCALLTYPE GetCurrentMediaType(DWORD stream, IMFMediaType **ppMediaType) override {
        if (!ppMediaType) return E_POINTER;
        *ppMediaType = nullptr;
        if (!is_video_stream(stream)) return MF_E_INVALIDSTREAMNUMBER;
        std::lock_guard guard(sock_lock_);
        const auto &mode = has_active_mode_ ? active_mode_ : modes_.front();
        return build_media_type(mode, MFVideoFormat_RGB32, ppMediaType);
    }

    HRESULT STDMETHODCALLTYPE SetCurrentMediaType(DWORD stream, DWORD *, IMFMediaType *pMediaType) override {
        if (!pMediaType) return E_POINTER;
        if (!is_video_stream(stream)) return MF_E_INVALIDSTREAMNUMBER;
        GUID subtype = GUID_NULL;
        if (FAILED(pMediaType->GetGUID(MF_MT_SUBTYPE, &subtype))) return MF_E_INVALIDMEDIATYPE;
        if (subtype == MFVideoFormat_RGB32) {
            if (!has_active_mode_) {
                DWORD flags = 0;
                return SetNativeMediaType(stream, pMediaType, &flags);
            }
            return S_OK;
        }
        if (subtype == MFVideoFormat_MJPG) {
            DWORD flags = 0;
            return SetNativeMediaType(stream, pMediaType, &flags);
        }
        return MF_E_INVALIDMEDIATYPE;
    }

    HRESULT STDMETHODCALLTYPE SetCurrentPosition(REFGUID, REFPROPVARIANT) override { return E_NOTIMPL; }

    HRESULT STDMETHODCALLTYPE ReadSample(DWORD stream, DWORD, DWORD *actual_stream, DWORD *flags,
                                         LONGLONG *ts, IMFSample **sample) override {
        if (!is_video_stream(stream)) return MF_E_INVALIDSTREAMNUMBER;
        if (callback_) {
            if (actual_stream || flags || ts || sample) return E_INVALIDARG;
            {
                std::lock_guard guard(state_lock_);
                if (stopping_) return MF_E_SHUTDOWN;
                read_requested_ = true;
            }
            cv_.notify_one();
            return S_OK;
        }
        return E_NOTIMPL;
    }

    HRESULT STDMETHODCALLTYPE Flush(DWORD stream) override {
        if (!is_video_stream(stream) && stream != static_cast<DWORD>(MF_SOURCE_READER_ALL_STREAMS)) {
            return MF_E_INVALIDSTREAMNUMBER;
        }
        if (callback_) {
            {
                std::lock_guard guard(state_lock_);
                flush_requested_ = true;
                read_requested_ = false;
            }
            cv_.notify_one();
        }
        return S_OK;
    }

    HRESULT STDMETHODCALLTYPE GetServiceForStream(DWORD, REFGUID, REFIID, LPVOID *ppv) override {
        if (ppv) *ppv = nullptr;
        return E_NOINTERFACE;
    }

    HRESULT STDMETHODCALLTYPE GetPresentationAttribute(DWORD, REFGUID, PROPVARIANT *) override {
        return MF_E_ATTRIBUTENOTFOUND;
    }

    // IMFSourceReaderEx
    HRESULT STDMETHODCALLTYPE SetNativeMediaType(DWORD stream, IMFMediaType *pMediaType,
                                                 DWORD *pdwStreamFlags) override {
        if (!pMediaType) return E_POINTER;
        if (!is_video_stream(stream)) return MF_E_INVALIDSTREAMNUMBER;
        if (pdwStreamFlags) *pdwStreamFlags = 0;

        UINT32 w = 0, h = 0, fps_num = 0, fps_den = 1;
        if (FAILED(MFGetAttributeSize(pMediaType, MF_MT_FRAME_SIZE, &w, &h))) {
            return MF_E_INVALIDMEDIATYPE;
        }
        MFGetAttributeRatio(pMediaType, MF_MT_FRAME_RATE, &fps_num, &fps_den);
        if (fps_den == 0) fps_den = 1;
        uint32_t want_fps = fps_num / fps_den;

        const cam_mode_info *chosen = &modes_.front();
        bool exact = false;
        for (const auto &m : modes_) {
            if (m.width == w && m.height == h) {
                uint32_t m_fps = m.fps_den ? (m.fps_num / m.fps_den) : 0;
                if (want_fps == 0 || m_fps == want_fps) {
                    chosen = &m;
                    exact = true;
                    break;
                }
                if (!exact) chosen = &m;
            }
        }

        std::lock_guard guard(sock_lock_);
        cam_session_cmd cmd{};
        cmd.cmd = CAM_CMD_SET_FORMAT;
        cmd.width = chosen->width;
        cmd.height = chosen->height;
        cmd.fps_num = chosen->fps_num;
        cmd.fps_den = chosen->fps_den;
        cmd.format = chosen->format;
        cam_format_reply reply{};
        if (!send_all(sock_, &cmd, sizeof(cmd)) || !recv_all(sock_, &reply, sizeof(reply)) || !reply.ok) {
            return E_FAIL;
        }
        active_mode_ = *chosen;
        active_mode_.width = reply.width;
        active_mode_.height = reply.height;
        has_active_mode_ = true;
        return S_OK;
    }

    HRESULT STDMETHODCALLTYPE AddTransformForStream(DWORD, IUnknown *) override { return E_NOTIMPL; }
    HRESULT STDMETHODCALLTYPE RemoveAllTransformsForStream(DWORD) override { return S_OK; }
    HRESULT STDMETHODCALLTYPE GetTransformForStream(DWORD, DWORD, GUID *, IMFTransform **) override {
        return E_NOTIMPL;
    }

private:
    CameraSourceReader(CameraMediaSource *source, IMFSourceReaderCallback *cb,
                       SOCKET sock, std::shared_ptr<SharedRegion> region,
                       std::vector<cam_mode_info> modes)
        : source_(source), callback_(cb), sock_(sock),
          region_(std::move(region)), modes_(std::move(modes)) {
        source_->AddRef();
        if (callback_) {
            callback_->AddRef();
            worker_ = std::thread(&CameraSourceReader::worker_loop, this);
        }
    }

    ~CameraSourceReader() {
        {
            std::lock_guard guard(state_lock_);
            stopping_ = true;
            read_requested_ = false;
            flush_requested_ = false;
        }
        cv_.notify_all();
        if (sock_ != INVALID_SOCKET) {
            shutdown(sock_, SD_BOTH);
        }
        if (worker_.get_id() == std::this_thread::get_id()) {
            *gone_ = true;  // A callback dropped the last reference. worker_loop() returns right after it.
            worker_.detach();
        } else if (worker_.joinable()) {
            worker_.join();
        }
        if (sock_ != INVALID_SOCKET) {
            closesocket(sock_);
            sock_ = INVALID_SOCKET;
        }
        if (callback_) callback_->Release();
        if (source_) source_->Release();
    }

    static bool is_video_stream(DWORD stream) {
        return stream == 0 || stream == static_cast<DWORD>(MF_SOURCE_READER_FIRST_VIDEO_STREAM);
    }

    static HRESULT build_media_type(const cam_mode_info &mode, REFGUID subtype, IMFMediaType **out) {
        if (!fn_create_media_type) return E_UNEXPECTED;
        IMFMediaType *mt = nullptr;
        HRESULT hr = fn_create_media_type(&mt);
        if (FAILED(hr)) return hr;
        hr = mt->SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Video);
        if (SUCCEEDED(hr)) hr = mt->SetGUID(MF_MT_SUBTYPE, subtype);
        if (SUCCEEDED(hr)) hr = MFSetAttributeSize(mt, MF_MT_FRAME_SIZE, mode.width, mode.height);
        if (SUCCEEDED(hr)) hr = MFSetAttributeRatio(mt, MF_MT_FRAME_RATE, mode.fps_num, mode.fps_den);
        if (SUCCEEDED(hr)) hr = MFSetAttributeRatio(mt, MF_MT_PIXEL_ASPECT_RATIO, 1, 1);
        if (SUCCEEDED(hr)) hr = mt->SetUINT32(MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive);
        if (SUCCEEDED(hr)) {
            *out = mt;
        } else {
            mt->Release();
        }
        return hr;
    }

    void worker_loop() {
        bool gone = false;  // Outlives this object if a callback destroys it.
        gone_ = &gone;
        for (;;) {
            bool do_flush = false;
            bool do_read = false;
            {
                std::unique_lock guard(state_lock_);
                cv_.wait(guard, [this] { return stopping_ || flush_requested_ || read_requested_; });
                if (stopping_) return;
                if (flush_requested_) {
                    flush_requested_ = false;
                    read_requested_ = false;
                    do_flush = true;
                } else if (read_requested_) {
                    read_requested_ = false;
                    do_read = true;
                }
            }

            if (do_flush) {
                callback_->OnFlush(0);
                if (gone) return;
                continue;
            }
            if (!do_read) continue;

            for (;;) {
                {
                    std::lock_guard guard(state_lock_);
                    if (stopping_ || flush_requested_) break;
                }

                cam_frame_reply reply{};
                bool io_ok = false;
                {
                    std::lock_guard guard(sock_lock_);
                    cam_session_cmd cmd{};
                    cmd.cmd = CAM_CMD_NEXT_FRAME;
                    cmd.timeout_ms = 50;
                    io_ok = send_all(sock_, &cmd, sizeof(cmd)) && recv_all(sock_, &reply, sizeof(reply));
                }

                {
                    std::lock_guard guard(state_lock_);
                    if (stopping_ || flush_requested_) break;
                }

                if (!io_ok || reply.status == CAM_FRAME_ERROR) {
                    callback_->OnReadSample(E_FAIL, 0, MF_SOURCE_READERF_ERROR, 0, nullptr);
                    break;
                }
                if (reply.status == CAM_FRAME_TIMEOUT) {
                    continue;
                }
                if (reply.slot >= CAM_SLOTS || reply.width == 0 || reply.height == 0 ||
                    reply.stride < reply.width * 4 ||
                    static_cast<uint64_t>(reply.stride) * reply.height > CAM_SLOT_BYTES) {
                    callback_->OnReadSample(E_FAIL, 0, MF_SOURCE_READERF_ERROR, 0, nullptr);
                    break;
                }

                IMFSample *sample = nullptr;
                if (fn_create_sample && SUCCEEDED(fn_create_sample(&sample)) && sample) {
                    auto *ptr = static_cast<BYTE *>(region_->view) +
                                static_cast<size_t>(reply.slot) * CAM_SLOT_BYTES;
                    auto *buf = new CameraBuffer(region_, ptr, static_cast<LONG>(reply.stride), reply.height);
                    sample->AddBuffer(buf);
                    buf->Release();
                    sample->SetSampleTime(reply.timestamp_100ns);
                    callback_->OnReadSample(S_OK, 0, 0, reply.timestamp_100ns, sample);
                    sample->Release();
                } else {
                    callback_->OnReadSample(E_OUTOFMEMORY, 0, MF_SOURCE_READERF_ERROR, 0, nullptr);
                }
                break;
            }
            if (gone) return;  // Every callback above ends that loop.
        }
    }

    std::atomic<ULONG> refs_{1};
    CameraMediaSource *source_ = nullptr;
    IMFSourceReaderCallback *callback_ = nullptr;
    SOCKET sock_ = INVALID_SOCKET;
    std::shared_ptr<SharedRegion> region_;
    std::vector<cam_mode_info> modes_;

    std::mutex sock_lock_;
    cam_mode_info active_mode_{};
    bool has_active_mode_ = false;

    std::mutex state_lock_;
    std::condition_variable cv_;
    bool stopping_ = false;
    bool read_requested_ = false;
    bool flush_requested_ = false;
    bool *gone_ = nullptr;  // Only for the worker thread.
    std::thread worker_;
};

// ============================================================================
// Media Foundation Hook Entry Points
// ============================================================================

HRESULT WINAPI hook_enum_device_sources(IMFAttributes *pAttributes,
                                        IMFActivate ***pppSourceActivate,
                                        UINT32 *pcSourceActivate) {
    GUID source_type = GUID_NULL;
    if (!pAttributes ||
        FAILED(pAttributes->GetGUID(MF_DEVSOURCE_ATTRIBUTE_SOURCE_TYPE, &source_type)) ||
        !IsEqualGUID(source_type, MF_DEVSOURCE_ATTRIBUTE_SOURCE_TYPE_VIDCAP_GUID)) {
        return real_enum_device_sources
                   ? real_enum_device_sources(pAttributes, pppSourceActivate, pcSourceActivate)
                   : E_FAIL;
    }

    if (!pppSourceActivate || !pcSourceActivate) return E_POINTER;
    *pppSourceActivate = nullptr;
    *pcSourceActivate = 0;

    std::vector<DeviceRecord> devices;
    if (!daemon_list_devices(devices) || devices.empty()) {
        return S_OK;
    }

    auto **arr = static_cast<IMFActivate **>(CoTaskMemAlloc(devices.size() * sizeof(IMFActivate *)));
    if (!arr) return E_OUTOFMEMORY;

    UINT32 built = 0;
    for (auto &rec : devices) {
        IMFAttributes *attrs = nullptr;
        if (!fn_create_attributes || FAILED(fn_create_attributes(&attrs, 4)) || !attrs) continue;
        attrs->SetGUID(MF_DEVSOURCE_ATTRIBUTE_SOURCE_TYPE, MF_DEVSOURCE_ATTRIBUTE_SOURCE_TYPE_VIDCAP_GUID);
        std::wstring friendly = utf8_to_wide(rec.info.friendly_name);
        std::wstring symlink = utf8_to_wide(rec.info.symlink);
        attrs->SetString(MF_DEVSOURCE_ATTRIBUTE_FRIENDLY_NAME, friendly.c_str());
        attrs->SetString(MF_DEVSOURCE_ATTRIBUTE_SOURCE_TYPE_VIDCAP_SYMBOLIC_LINK, symlink.c_str());
        arr[built++] = new CameraActivate(std::move(rec), attrs);
        attrs->Release();
    }

    if (built == 0) {
        CoTaskMemFree(arr);
        return S_OK;
    }
    *pppSourceActivate = arr;
    *pcSourceActivate = built;
    return S_OK;
}

HRESULT WINAPI hook_create_source_reader(IMFMediaSource *pMediaSource,
                                         IMFAttributes *pAttributes,
                                         IMFSourceReader **ppSourceReader) {
    if (pMediaSource) {
        void *marker = nullptr;
        if (SUCCEEDED(pMediaSource->QueryInterface(IID_SpiceCameraSource, &marker)) && marker) {
            auto *cam = static_cast<CameraMediaSource *>(static_cast<IMFMediaSource *>(marker));
            HRESULT hr = CameraSourceReader::create(cam, pAttributes, ppSourceReader);
            cam->Release();
            return hr;
        }
    }
    return real_create_source_reader
               ? real_create_source_reader(pMediaSource, pAttributes, ppSourceReader)
               : E_FAIL;
}

bool install_hooks_now(bool allow_load) {
    auto get_mod = [allow_load](const wchar_t *name) -> HMODULE {
        HMODULE mod = GetModuleHandleW(name);
        if (!mod && allow_load) mod = LoadLibraryW(name);
        return mod;
    };

    HMODULE mfplat = get_mod(L"mfplat.dll");
    HMODULE mf = get_mod(L"mf.dll");
    HMODULE mfreadwrite = get_mod(L"mfreadwrite.dll");
    if (!mfplat || !mf || !mfreadwrite) return false;

    fn_create_attributes = reinterpret_cast<MFCreateAttributes_t>(
        reinterpret_cast<void *>(GetProcAddress(mfplat, "MFCreateAttributes")));
    fn_create_media_type = reinterpret_cast<MFCreateMediaType_t>(
        reinterpret_cast<void *>(GetProcAddress(mfplat, "MFCreateMediaType")));
    fn_create_sample = reinterpret_cast<MFCreateSample_t>(
        reinterpret_cast<void *>(GetProcAddress(mfplat, "MFCreateSample")));

    void *target_enum = reinterpret_cast<void *>(GetProcAddress(mf, "MFEnumDeviceSources"));
    void *target_reader = reinterpret_cast<void *>(
        GetProcAddress(mfreadwrite, "MFCreateSourceReaderFromMediaSource"));
    if (!fn_create_attributes || !fn_create_media_type || !fn_create_sample ||
        !target_enum || !target_reader) {
        std::fputs("SpiceCamera: missing Media Foundation exports\n", stderr);
        return false;
    }

    // This can run again after one hook failed. Hooking the other twice would make it call itself.
    if ((!real_enum_device_sources &&
         !cam_hook::install(target_enum, hook_enum_device_sources, &real_enum_device_sources)) ||
        (!real_create_source_reader &&
         !cam_hook::install(target_reader, hook_create_source_reader, &real_create_source_reader))) {
        std::fputs("SpiceCamera: failed to install Media Foundation hooks\n", stderr);
        return false;
    }
    return true;
}

DWORD WINAPI deferred_install(void *) {
    install_hooks_now(true);
    return 0;
}

}  // namespace

BOOL WINAPI DllMain(HINSTANCE instance, DWORD reason, LPVOID) {
    if (reason != DLL_PROCESS_ATTACH) return TRUE;
    DisableThreadLibraryCalls(instance);
    if (!GetProcAddress(GetModuleHandleW(L"ntdll.dll"), "wine_get_version")) return TRUE;
    wchar_t path[16]{};
    if (!GetEnvironmentVariableW(L"SPICE_CAMERA_SHM", path, ARRAYSIZE(path))) return TRUE;

    // Under spice2x -iidxcamhook, mf.dll and mfreadwrite.dll are already loaded before -k
    // plugins attach, so patching synchronously guarantees hooks are active before camera init.
    if (!install_hooks_now(false)) {
        if (HANDLE t = CreateThread(nullptr, 0, deferred_install, nullptr, 0, nullptr)) {
            CloseHandle(t);
        }
    }
    return TRUE;
}
