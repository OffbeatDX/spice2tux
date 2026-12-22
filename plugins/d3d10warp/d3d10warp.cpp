// Stand-in for d3d10warp.dll, the software renderer Wine doesn't have.
//
// spice2x loads it before Chase Chase Jokers starts, and stops if it's missing. The game never draws with it.
//
// It also gets the game's videos to play. Unity decodes them on a second D3D11 device and shares each frame
// with the first, but Wine's H.264 decoder ignores the request for shareable frames, so the videos are blank.
// Without a second device, Unity copies the frames itself.
#include <windows.h>
#include <d3d11.h>

#include <cstring>

static_assert(sizeof(void *) == 8, "The jump below is x86-64 code");

static PFN_D3D11_CREATE_DEVICE_AND_SWAP_CHAIN create_with_swap_chain;

static HRESULT WINAPI create_device(IDXGIAdapter *adapter, D3D_DRIVER_TYPE type, HMODULE software, UINT flags,
                                    const D3D_FEATURE_LEVEL *levels, UINT level_count, UINT sdk,
                                    ID3D11Device **device, D3D_FEATURE_LEVEL *level, ID3D11DeviceContext **context) {
    if (flags & D3D11_CREATE_DEVICE_VIDEO_SUPPORT)
        return DXGI_ERROR_UNSUPPORTED;
    // Without a swap chain, this does the same as D3D11CreateDevice.
    return create_with_swap_chain(adapter, type, software, flags, levels, level_count, sdk,
                                  nullptr, nullptr, device, level, context);
}

static void refuse_video_devices() {
    HMODULE d3d11 = GetModuleHandleW(L"d3d11.dll");
    if (!d3d11 || create_with_swap_chain)
        return;
    auto *target = reinterpret_cast<unsigned char *>(GetProcAddress(d3d11, "D3D11CreateDevice"));
    auto *other = reinterpret_cast<void *>(GetProcAddress(d3d11, "D3D11CreateDeviceAndSwapChain"));
    if (!target || !other)
        return;
    create_with_swap_chain = reinterpret_cast<PFN_D3D11_CREATE_DEVICE_AND_SWAP_CHAIN>(other);

    unsigned char jump[12] = {0x48, 0xB8, 0, 0, 0, 0, 0, 0, 0, 0, 0xFF, 0xE0};  // mov rax, create_device; jmp rax
    auto *replacement = &create_device;
    std::memcpy(jump + 2, &replacement, sizeof(replacement));

    DWORD protection;
    if (!VirtualProtect(target, sizeof(jump), PAGE_EXECUTE_READWRITE, &protection))
        return;
    std::memcpy(target, jump, sizeof(jump));
    VirtualProtect(target, sizeof(jump), protection, &protection);
    FlushInstructionCache(GetCurrentProcess(), target, sizeof(jump));
}

// From ntdll. MinGW's headers don't have it.
using DllNotificationCallback = void(CALLBACK *)(ULONG reason, const void *dll, void *context);
using RegisterDllNotification = LONG(NTAPI *)(ULONG flags, DllNotificationCallback, void *context, void **cookie);

BOOL WINAPI DllMain(HINSTANCE instance, DWORD reason, LPVOID) {
    if (reason != DLL_PROCESS_ATTACH)
        return TRUE;
    HMODULE pinned;  // The callback has to stay loaded.
    GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_PIN | GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS,
                       reinterpret_cast<LPCWSTR>(instance), &pinned);
    DisableThreadLibraryCalls(instance);

    // The game's own loader has to be the first to load d3d11.dll, and it does so without a notification.
    // DXVK then loads Vulkan before it creates any device, and that one does arrive.
    auto add = reinterpret_cast<RegisterDllNotification>(reinterpret_cast<void *>(
        GetProcAddress(GetModuleHandleW(L"ntdll.dll"), "LdrRegisterDllNotification")));
    void *cookie;
    if (add)
        add(0, [](ULONG, const void *, void *) { refuse_video_devices(); }, nullptr, &cookie);
    return TRUE;
}
