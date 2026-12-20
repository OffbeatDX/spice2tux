#include "asio_driver.h"

#include <olectl.h>
#include <cwchar>
#include <string>

namespace {
    HMODULE self_module = nullptr;

    class Factory final : public IClassFactory {
    public:
        HRESULT STDMETHODCALLTYPE QueryInterface(REFIID iid, void **out) override {
            if (!out) {
                return E_POINTER;
            }
            *out = nullptr;
            if (!IsEqualIID(iid, IID_IUnknown) && !IsEqualIID(iid, IID_IClassFactory)) {
                return E_NOINTERFACE;
            }
            *out = static_cast<IClassFactory *>(this);
            AddRef();
            return S_OK;
        }
        ULONG STDMETHODCALLTYPE AddRef() override { return 2; }
        ULONG STDMETHODCALLTYPE Release() override { return 1; }
        HRESULT STDMETHODCALLTYPE LockServer(BOOL) override { return S_OK; }

        HRESULT STDMETHODCALLTYPE CreateInstance(IUnknown *outer, REFIID iid, void **out) override {
            if (!out) {
                return E_POINTER;
            }
            *out = nullptr;
            if (outer) {
                return CLASS_E_NOAGGREGATION;
            }
            auto *driver = spice_pw_asio::Driver::open();
            if (!driver) {
                return E_FAIL;
            }
            const HRESULT hr = driver->QueryInterface(iid, out);
            driver->Release();
            return hr;
        }
    };

    bool set_reg_sz(HKEY key, LPCWSTR value, LPCWSTR data) {
        return RegSetValueExW(key, value, 0, REG_SZ,
            reinterpret_cast<const BYTE *>(data),
            static_cast<DWORD>((std::wcslen(data) + 1) * sizeof(wchar_t))) == ERROR_SUCCESS;
    }
}

BOOL WINAPI DllMain(HINSTANCE inst, DWORD reason, LPVOID) {
    if (reason == DLL_PROCESS_ATTACH) {
        self_module = inst;
        DisableThreadLibraryCalls(inst);
    }
    return TRUE;
}

extern "C" __declspec(dllexport) HRESULT WINAPI DllGetClassObject(REFCLSID cls, REFIID iid, void **out) {
    if (!IsEqualCLSID(cls, spice_pw_asio::DRIVER_CLSID)) {
        return CLASS_E_CLASSNOTAVAILABLE;
    }
    static Factory factory;
    return factory.QueryInterface(iid, out);
}

extern "C" __declspec(dllexport) HRESULT WINAPI DllCanUnloadNow() {
    // Hosts may keep ASIO buffer pointers alive until process exit.
    return S_FALSE;
}

// Idempotent COM + ASIO registration (supports `regsvr32 SpicePipeWireASIO.dll`).
// Unlike strict REG_CREATED_NEW_KEY checks, updating our unique CLSID keys
// recovers cleanly after crashes or lingering wineserver sessions.
extern "C" __declspec(dllexport) HRESULT WINAPI DllRegisterServer() {
    wchar_t path[MAX_PATH] {};
    const DWORD len = GetModuleFileNameW(self_module, path, MAX_PATH);
    if (!len || len >= MAX_PATH) {
        return E_FAIL;
    }

    const std::wstring clsid_key = std::wstring(L"CLSID\\") + spice_pw_asio::DRIVER_CLSID_W;
    const std::wstring server_key = clsid_key + L"\\InprocServer32";
    const std::wstring asio_key = std::wstring(L"SOFTWARE\\ASIO\\") + spice_pw_asio::DRIVER_NAME_W;

    HKEY key = nullptr;
    if (RegCreateKeyExW(HKEY_CLASSES_ROOT, server_key.c_str(), 0, nullptr, 0,
            KEY_WRITE, nullptr, &key, nullptr) != ERROR_SUCCESS) {
        return SELFREG_E_CLASS;
    }
    const bool server_ok = set_reg_sz(key, nullptr, path) && set_reg_sz(key, L"ThreadingModel", L"Both");
    RegCloseKey(key);
    if (!server_ok) {
        return SELFREG_E_CLASS;
    }

    if (RegCreateKeyExW(HKEY_LOCAL_MACHINE, asio_key.c_str(), 0, nullptr, 0,
            KEY_WRITE, nullptr, &key, nullptr) != ERROR_SUCCESS) {
        return SELFREG_E_CLASS;
    }
    const bool asio_ok = set_reg_sz(key, L"CLSID", spice_pw_asio::DRIVER_CLSID_W) &&
                         set_reg_sz(key, L"Description", spice_pw_asio::DRIVER_NAME_W);
    RegCloseKey(key);
    return asio_ok ? S_OK : SELFREG_E_CLASS;
}

extern "C" __declspec(dllexport) HRESULT WINAPI DllUnregisterServer() {
    const std::wstring clsid_key = std::wstring(L"CLSID\\") + spice_pw_asio::DRIVER_CLSID_W;
    const std::wstring server_key = clsid_key + L"\\InprocServer32";
    const std::wstring asio_key = std::wstring(L"SOFTWARE\\ASIO\\") + spice_pw_asio::DRIVER_NAME_W;
    RegDeleteKeyW(HKEY_LOCAL_MACHINE, asio_key.c_str());
    RegDeleteKeyW(HKEY_CLASSES_ROOT, server_key.c_str());
    RegDeleteKeyW(HKEY_CLASSES_ROOT, clsid_key.c_str());
    return S_OK;
}
