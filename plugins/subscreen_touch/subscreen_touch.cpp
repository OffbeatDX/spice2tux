// In full screen, IIDX (TDJ), pop'n music and SDVX read the subscreen's touches as positions on the main screen, because
// Windows maps the cabinet's touchscreen to it. Wine reports them where they are, and spice2x drops them
// unless its overlay is open. This passes them on, turned around for SDVX. spice2x loads it with -k.
//
// When Wine emulates the screen modes, it also scales fingers from the size of the real desktop to the size of
// the emulated one, without looking at which monitor they are on. The launcher gives the real monitors in
// SPICE_TOUCH_MONITORS ("x,y,width,height;..." from the main monitor's corner) to undo that.
//
// A moving finger also makes more messages than the games read per frame. They pile up, and pop'n music's song
// list ends up seconds behind, so only the newest position is kept. Without monitors from the launcher, such as in a
// window, that is all this does with touches, and only for pop'n music.
//
// spice2x ignores closing the subscreen. A touch gives it the focus, so a shortcut that closes the focused window
// would do nothing. This closes the game instead.
#include <windows.h>

#include <cstdint>
#include <cstdio>
#include <cstring>

#ifndef WM_POINTERUPDATE
#define WM_POINTERUPDATE 0x0245
#define WM_POINTERDOWN 0x0246
#define WM_POINTERUP 0x0247
#endif

// The parts of spice2x's plugin interface (spicesdk.h, version 0) used here.
struct TouchPoint {
    uint32_t id;
    int x, y;
};
struct GameInfo {
    char model[4], dest, spec, rev, ext[11];
};
struct Sdk {
    uint32_t size;
    int(__cdecl *log)(int level, const char *module, const char *message);
    void *get_game_info;
    int(__cdecl *get_avs_info)(GameInfo *info);
    void *buttons_analogs_lights[6];
    int(__cdecl *set_touch)(const TouchPoint *points, uint32_t count);
    int(__cdecl *clear_touch)(const uint32_t *ids, uint32_t count);
    void *insert_card, *set_keypad;
};

static constexpr uint32_t mouse_id = 0x5332;
static Sdk sdk;
static bool iidx, sdvx, popn;
static bool full_screen;
static HWND main_window, sub_window;
static bool mouse_down, button_down;  // On the subscreen, and anywhere.
static uint32_t fingers[10];
static POINT mouse_at;
static RECT monitors[8], desktop;
static int monitor_count;
static DWORD last_pointer;

static void read_monitors() {
    char text[256];
    const DWORD length = GetEnvironmentVariableA("SPICE_TOUCH_MONITORS", text, sizeof(text));
    if (!length || length >= sizeof(text))
        return;
    int x, y, width, height;
    for (const char *next = text; next && monitor_count < 8; next = std::strchr(next, ';')) {
        next += *next == ';';
        if (std::sscanf(next, "%d,%d,%d,%d", &x, &y, &width, &height) != 4)
            break;
        monitors[monitor_count] = {x, y, x + width, y + height};
        UnionRect(&desktop, &desktop, &monitors[monitor_count++]);
    }
}

// Touches the point at (x, y) of an area on the subscreen.
static void touch(uint32_t id, int x, int y, int width, int height) {
    RECT main;
    if (!GetClientRect(main_window, &main) || !width || !height)
        return;
    TouchPoint point{id, MulDiv(x, main.right, width), MulDiv(y, main.bottom, height)};
    if (sdvx) {
        point.x = main.right - MulDiv(y, main.right, height);
        point.y = MulDiv(x, main.bottom, width);
    }
    sdk.set_touch(&point, 1);
}

static void touch_window(uint32_t id, POINT at) {
    RECT sub;
    if (ScreenToClient(sub_window, &at) && GetClientRect(sub_window, &sub))
        touch(id, at.x, at.y, sub.right, sub.bottom);
}

static void hold_finger(uint32_t id) {
    for (const uint32_t finger : fingers)
        if (finger == id)
            return;
    for (uint32_t &finger : fingers)
        if (!finger) {
            finger = id;
            return;
        }
}

static void touch_finger(uint32_t id, POINT at) {
    const int width = desktop.right - desktop.left, height = desktop.bottom - desktop.top;
    const int emulated_width = GetSystemMetrics(SM_CXVIRTUALSCREEN);
    const int emulated_height = GetSystemMetrics(SM_CYVIRTUALSCREEN);
    if (emulated_width && emulated_height) {
        // Positions left of or above the main monitor wrap around to the other side of the desktop.
        const POINT real{MulDiv(at.x, width, emulated_width), MulDiv(at.y, height, emulated_height)};
        // The first monitor is the main one.
        for (int i = 1; i < monitor_count; i++) {
            const RECT &on = monitors[i];
            const int x = real.x - (real.x >= on.right ? width : 0), y = real.y - (real.y >= on.bottom ? height : 0);
            if (PtInRect(&on, {x, y})) {
                hold_finger(id);
                return touch(id, x - on.left, y - on.top, on.right - on.left, on.bottom - on.top);
            }
        }
    }
}

static void release(uint32_t id) {
    sdk.clear_touch(&id, 1);
}

static void release_finger(uint32_t id) {
    for (uint32_t &finger : fingers)
        if (finger == id) {
            release(id);
            finger = 0;
        }
}

// Whether a finger was used just now, so that mouse messages come from it.
static bool finger_active() {
    return last_pointer && GetTickCount() - last_pointer < 500;
}

// Takes the next pointer or mouse message if it is a movement.
static bool take_move(MSG &message, bool pointer) {
    // Wine only finds pointer messages when the range also has a mouse message in it.
    const UINT first = pointer ? WM_MOUSELAST : WM_MOUSEFIRST, last = pointer ? WM_POINTERUP : WM_MOUSELAST;
    const UINT move = pointer ? WM_POINTERUPDATE : WM_MOUSEMOVE;
    MSG next;
    if (!PeekMessageW(&next, nullptr, first, last, PM_NOREMOVE) || next.message != move)
        return false;
    // Another finger or window has its own movements.
    if (message.message == move && (next.hwnd != message.hwnd
                                    || (pointer && LOWORD(next.wParam) != LOWORD(message.wParam))))
        return false;
    return PeekMessageW(&message, nullptr, first, last, PM_REMOVE);
}

// Replaces a movement with the newest one waiting, up to the next press or release.
static void skip_old_moves(MSG &message) {
    if (message.message >= WM_POINTERUPDATE && message.message <= WM_POINTERUP)
        last_pointer = GetTickCount();
    if (message.message != WM_POINTERUPDATE && message.message != WM_MOUSEMOVE)
        return;
    // Wine also moves the mouse with the finger. The games read about one message per frame, so having both
    // would halve the positions they see. In a window, pop'n music's list follows the mouse.
    const bool finger = finger_active();
    if (finger && (message.message == WM_POINTERUPDATE) != full_screen)
        take_move(message, full_screen);
    const bool pointer = message.message == WM_POINTERUPDATE;
    while (take_move(message, pointer)) {}
    if (finger && pointer == full_screen)
        for (MSG other{}; take_move(other, !full_screen);) {}
}

static LRESULT CALLBACK read_message(int code, WPARAM removed, LPARAM data) {
    static bool skipping;
    if (code != HC_ACTION || removed != PM_REMOVE || skipping)
        return CallNextHookEx(nullptr, code, removed, data);
    MSG &message = *reinterpret_cast<MSG *>(data);
    if (message.hwnd == sub_window && message.message == WM_SYSCOMMAND && (message.wParam & 0xfff0) == SC_CLOSE)
        message.hwnd = main_window;
    if (!full_screen && !popn)
        return CallNextHookEx(nullptr, code, removed, data);
    skipping = true;
    skip_old_moves(message);
    skipping = false;
    if (!full_screen)
        return CallNextHookEx(nullptr, code, removed, data);
    // Wine also turns a finger into a mouse, in the wrong place when it emulates the screen mode. pop'n music
    // reads both and would see a second touch there.
    if (!button_down && message.message >= WM_MOUSEFIRST && message.message <= WM_LBUTTONDBLCLK && finger_active())
        message.message = WM_NULL;
    const POINT at{static_cast<SHORT>(LOWORD(message.lParam)), static_cast<SHORT>(HIWORD(message.lParam))};
    const bool on_sub = message.hwnd == sub_window;
    switch (message.message) {
    case WM_POINTERDOWN:
    case WM_POINTERUPDATE:
        // Flag 4: the finger is on the screen. Wine sends fingers to the main window once spice2x has moved
        // the cursor there.
        if (HIWORD(message.wParam) & 4)
            touch_finger(LOWORD(message.wParam), at);
        break;
    case WM_POINTERUP:
        release_finger(LOWORD(message.wParam));
        break;
    case WM_LBUTTONDOWN:
    case WM_LBUTTONDBLCLK:
        button_down = true;
        if (!on_sub)
            break;
        mouse_down = true;
        mouse_at = message.pt;
        touch_window(mouse_id, message.pt);
        break;
    case WM_MOUSEMOVE:
        if (on_sub && mouse_down)
            touch_window(mouse_id, message.pt);
        break;
    case WM_LBUTTONUP:
        if (mouse_down) {
            release(mouse_id);
            // spice2x moves the cursor to where the game sees the touch.
            SetCursorPos(mouse_at.x, mouse_at.y);
        }
        mouse_down = button_down = false;
        break;
    }
    return CallNextHookEx(nullptr, code, removed, data);
}

static BOOL CALLBACK find_window(HWND window, LPARAM) {
    DWORD process;
    char title[128];
    GetWindowThreadProcessId(window, &process);
    if (process != GetCurrentProcessId())
        return TRUE;
    const int length = GetWindowTextA(window, title, sizeof(title));
    const auto ends_with = [&](const char *end) {
        const int size = static_cast<int>(std::strlen(end));
        return length >= size && !std::strcmp(title + length - size, end);
    };
    if (ends_with(iidx ? " main" : "Main Screen"))
        main_window = window;
    else if (ends_with(iidx ? " sub" : "Sub Screen"))
        sub_window = window;
    return TRUE;
}

static DWORD WINAPI watch(void *) {
    for (int i = 0; i < 1200 && !(main_window && sub_window); i++) {
        Sleep(100);
        EnumWindows(find_window, 0);
    }
    if (!main_window || !sub_window)
        return 0;
    const DWORD thread = GetWindowThreadProcessId(sub_window, nullptr);
    const bool ready = SetWindowsHookExW(WH_GETMESSAGE, read_message, nullptr, thread) != nullptr;
    sdk.log(ready ? 1 : 2, "SpiceTouch", ready ? "watching the subscreen" : "couldn't watch the subscreen");
    return 0;
}

static void __cdecl stop() {}

extern "C" __declspec(dllexport) int __cdecl spice_sdk_entry_point(
    int(__cdecl *init)(uint32_t version, void(__cdecl *destroy)(), void *sdk)) {
    GameInfo info{};
    sdk.size = sizeof(sdk);
    if (init(0, stop, &sdk) || sdk.get_avs_info(&info))
        return 0;
    read_monitors();
    full_screen = monitor_count > 0;
    iidx = !std::strcmp(info.model, "LDJ");
    sdvx = !std::strcmp(info.model, "KFC");
    popn = !std::strcmp(info.model, "M39");
    if (!iidx && !sdvx && !popn)
        return 0;
    if (HANDLE thread = CreateThread(nullptr, 0, watch, nullptr, 0, nullptr))
        CloseHandle(thread);
    return 1;
}
