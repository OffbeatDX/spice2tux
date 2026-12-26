"""Keep the computer awake and unlocked while a game runs.

Desktops and window managers disagree on who decides that a screen is idle, so every way that works is used.
Each one belongs to a connection, pipe or file of this process, so it ends by itself if the launcher is killed.
Never change saved settings here, such as with `xset s off`: nothing would restore them after a crash.
"""
from contextlib import ExitStack, contextmanager, suppress
from ctypes import CDLL, CFUNCTYPE, POINTER, Structure, byref, c_char_p, c_int, c_uint, c_uint32, c_void_p
import os
from pathlib import Path
import shutil
import subprocess as sp
import sys
import threading

APP_NAME = "Spice2Tux"
APP_ID = "io.github.offbeatdx.spice2tux"
SUSPEND_AND_IDLE = 4 | 8  # The same flags in GNOME's session manager and the desktop portal.

BUS_SESSION = 0
BUS_SYSTEM = 1
DBUS_TIMEOUT_MS = 1000

X11_RESET_SECONDS = 30
XSCREENSAVER_SECONDS = 50

_BASIC_TYPES = {"s": c_char_p, "o": c_char_p, "u": c_uint32, "h": c_int}


class _DBusError(Structure):
    _fields_ = [("name", c_char_p), ("message", c_char_p), ("flags", c_uint), ("padding", c_void_p)]


# Only passed by pointer. This is larger than libdbus's DBusMessageIter, whose fields are private.
_MessageIter = c_void_p * 16


def _load_dbus():
    lib = CDLL("libdbus-1.so.3")
    err, ptr = POINTER(_DBusError), c_void_p
    for name, restype, argtypes in (
        ("dbus_error_init", None, [err]),
        ("dbus_error_free", None, [err]),
        ("dbus_bus_get_private", ptr, [c_int, err]),
        ("dbus_connection_set_exit_on_disconnect", None, [ptr, c_uint32]),
        ("dbus_connection_send_with_reply_and_block", ptr, [ptr, ptr, c_int, err]),
        ("dbus_connection_flush", None, [ptr]),
        ("dbus_connection_close", None, [ptr]),
        ("dbus_connection_unref", None, [ptr]),
        ("dbus_message_new_method_call", ptr, [c_char_p] * 4),
        ("dbus_message_unref", None, [ptr]),
        ("dbus_message_iter_init", c_uint32, [ptr, ptr]),
        ("dbus_message_iter_init_append", None, [ptr, ptr]),
        ("dbus_message_iter_append_basic", c_uint32, [ptr, c_int, ptr]),
        ("dbus_message_iter_open_container", c_uint32, [ptr, c_int, c_char_p, ptr]),
        ("dbus_message_iter_close_container", c_uint32, [ptr, ptr]),
        ("dbus_message_iter_get_arg_type", c_int, [ptr]),
        ("dbus_message_iter_get_basic", None, [ptr, ptr]),
    ):
        func = getattr(lib, name)
        func.restype, func.argtypes = restype, argtypes
    return lib


def _check(ok) -> None:
    if not ok:
        raise MemoryError("libdbus is out of memory")


@contextmanager
def _container(lib, parent, kind: str, signature: bytes | None):
    child = _MessageIter()
    _check(lib.dbus_message_iter_open_container(parent, ord(kind), signature, child))
    yield child
    _check(lib.dbus_message_iter_close_container(parent, child))


def _append(lib, it, kind: str, value) -> None:
    if kind == "a{sv}":  # Only string values are needed.
        with _container(lib, it, "a", b"{sv}") as array:
            for key, text in value.items():
                with _container(lib, array, "e", None) as entry:
                    _append(lib, entry, "s", key)
                    with _container(lib, entry, "v", b"s") as variant:
                        _append(lib, variant, "s", text)
        return
    data = _BASIC_TYPES[kind](value.encode() if isinstance(value, str) else value)
    _check(lib.dbus_message_iter_append_basic(it, ord(kind), byref(data)))


def _read(lib, message, kind: str):
    """Return the first value of a message. A file descriptor is a copy that the caller must close."""
    it = _MessageIter()
    if not lib.dbus_message_iter_init(message, it) or lib.dbus_message_iter_get_arg_type(it) != ord(kind):
        raise RuntimeError("unexpected D-Bus reply")
    data = _BASIC_TYPES[kind]()
    lib.dbus_message_iter_get_basic(it, byref(data))
    return data.value.decode() if isinstance(data.value, bytes) else data.value


class _Bus:
    """A private D-Bus connection, so that closing it can't affect another user of libdbus."""

    def __init__(self, kind: int):
        self.lib = _load_dbus()
        with self._error() as err:
            self.conn = self.lib.dbus_bus_get_private(kind, byref(err))
            if not self.conn:
                raise RuntimeError(self._describe(err))
        # Otherwise libdbus ends the launcher when the bus goes away, before the display is restored.
        self.lib.dbus_connection_set_exit_on_disconnect(self.conn, 0)

    @contextmanager
    def _error(self):
        err = _DBusError()
        self.lib.dbus_error_init(byref(err))
        try:
            yield err
        finally:
            self.lib.dbus_error_free(byref(err))

    @staticmethod
    def _describe(err: _DBusError) -> str:
        return (err.message or err.name or b"no D-Bus connection").decode(errors="replace")

    def call(self, service: str, path: str, interface: str, method: str, *args: tuple, reply: str = ""):
        lib = self.lib
        message = lib.dbus_message_new_method_call(*(s.encode() for s in (service, path, interface, method)))
        _check(message)
        try:
            it = _MessageIter()
            lib.dbus_message_iter_init_append(message, it)
            for kind, value in args:
                _append(lib, it, kind, value)
            with self._error() as err:
                answer = lib.dbus_connection_send_with_reply_and_block(self.conn, message, DBUS_TIMEOUT_MS, byref(err))
                if not answer:
                    raise RuntimeError(self._describe(err))
        finally:
            lib.dbus_message_unref(message)
        try:
            return _read(lib, answer, reply) if reply else None
        finally:
            lib.dbus_message_unref(answer)

    def close(self) -> None:
        self.lib.dbus_connection_flush(self.conn)
        self.lib.dbus_connection_close(self.conn)
        self.lib.dbus_connection_unref(self.conn)


class _Session:
    """What has been turned on so far, and how to undo it."""

    def __init__(self, reason: str, log):
        self.reason = reason
        self.log = log
        self.names: list[str] = []

    def say(self, text: str) -> None:
        if self.log is not None:
            with suppress(OSError, ValueError):
                print(f"Idle inhibit: {text}", file=self.log, flush=True)

    def undo_later(self, stack: ExitStack, name: str, func, *args) -> None:
        """Add a cleanup step whose failure can't stop the others or hide the game's own error."""
        def undo():
            try:
                func(*args)
            except Exception as err:
                self.say(f"couldn't release {name}: {err}")
        stack.callback(undo)


def _stop_process(proc: sp.Popen) -> None:
    with suppress(OSError):
        proc.stdin.close()
    for give_up in (proc.terminate, proc.kill):
        try:
            proc.wait(timeout=2)
            return
        except sp.TimeoutExpired:
            give_up()
    proc.wait()


def _login1_fd(reason: str) -> int:
    bus = _Bus(BUS_SYSTEM)
    try:
        return bus.call(
            "org.freedesktop.login1", "/org/freedesktop/login1", "org.freedesktop.login1.Manager", "Inhibit",
            ("s", "idle:sleep"), ("s", APP_NAME), ("s", reason), ("s", "block"), reply="h",
        )
    finally:
        bus.close()


def _hold_logind(stack: ExitStack, session: _Session) -> None:
    """Block sleep through systemd-logind or elogind, until the file it returns is closed."""
    try:
        fd = _login1_fd(session.reason)
        if fd < 0:
            raise RuntimeError("invalid logind file descriptor")
        try:
            # Keep Wine / wineserver from inheriting the lock and holding it after the launcher exits.
            os.set_inheritable(fd, False)
        except OSError:
            os.close(fd)
            raise
    except Exception:
        pass
    else:
        session.undo_later(stack, "logind", os.close, fd)
        session.names.append("logind")
        return
    if not shutil.which("systemd-inhibit"):
        return
    # The holder ends when its input closes, which also happens if this process is killed.
    holder = ["cat"] if shutil.which("cat") else [sys.executable, "-c", "import sys; sys.stdin.read()"]
    proc = sp.Popen(
        ["systemd-inhibit", "--what=idle:sleep", f"--who={APP_NAME}", f"--why={session.reason}", "--mode=block", *holder],
        stdin=sp.PIPE, stdout=sp.DEVNULL, stderr=sp.DEVNULL,
    )
    with ExitStack() as held:
        session.undo_later(held, "systemd-inhibit", _stop_process, proc)
        try:
            proc.wait(timeout=0.2)  # It exits at once if it was refused.
        except sp.TimeoutExpired:
            session.names.append("systemd-inhibit")
            stack.push(held.pop_all())


def _has_session_bus() -> bool:
    """Without a bus, libdbus would start one that keeps running after the game."""
    if os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return True
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    return bool(runtime_dir) and (Path(runtime_dir) / "bus").is_socket()


def _hold_session_bus(stack: ExitStack, session: _Session) -> None:
    """Ask the desktop not to blank or lock the screen. These end when the connection closes."""
    if not _has_session_bus():
        return
    reason = ("s", session.reason)
    screensaver = ("org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver", "org.freedesktop.ScreenSaver")
    gnome = ("org.gnome.SessionManager", "/org/gnome/SessionManager", "org.gnome.SessionManager")
    portal = "org.freedesktop.portal.Desktop"
    names = []
    with ExitStack() as held:
        bus = _Bus(BUS_SESSION)
        session.undo_later(held, "the session bus", bus.close)
        for name, target, args, release in (
            ("ScreenSaver", screensaver, [("s", APP_NAME), reason], "UnInhibit"),
            ("GNOME session", gnome, [("s", APP_ID), ("u", 0), reason, ("u", SUSPEND_AND_IDLE)], "Uninhibit"),
        ):
            with suppress(Exception):
                cookie = bus.call(*target, "Inhibit", *args, reply="u")
                session.undo_later(held, name, bus.call, *target, release, ("u", cookie))
                names.append(name)
        if not names:
            with suppress(Exception):
                request = bus.call(
                    portal, "/org/freedesktop/portal/desktop", "org.freedesktop.portal.Inhibit", "Inhibit",
                    ("s", ""), ("u", SUSPEND_AND_IDLE), ("a{sv}", {"reason": session.reason}), reply="o",
                )
                session.undo_later(held, "portal", bus.call, portal, request, "org.freedesktop.portal.Request", "Close")
                names.append("portal")
        if names:
            session.names += names
            stack.push(held.pop_all())


def _repeat(action, interval: float):
    """Run an action regularly in the background. Returns a function that stops it and waits for it to finish."""
    stopped = threading.Event()

    def loop():
        while not stopped.wait(interval):
            action()

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()

    def stop():
        stopped.set()
        thread.join(timeout=3)
        if thread.is_alive():
            raise TimeoutError("still busy")
    return stop


def _native_x11() -> bool:
    return bool(os.environ.get("DISPLAY")) and not os.environ.get("WAYLAND_DISPLAY")


_ErrorHandler = CFUNCTYPE(c_int, c_void_p, c_void_p)
_IOErrorHandler = CFUNCTYPE(c_int, c_void_p)
_IOErrorExitHandler = CFUNCTYPE(None, c_void_p, c_void_p)
# Applies to all of Xlib, so it has to outlive every display.
_ignore_protocol_error = _ErrorHandler(lambda _display, _event: 0)
_ignore_error = _IOErrorHandler(lambda _display: 0)


class _X11Display:
    """An X11 connection that is left alone once its server has gone away.

    Xlib would end the launcher then, before the display settings are restored. Preventing that takes both of its
    error handlers and libX11 1.7. After an error, closing the display from another thread can wait forever.
    """

    def __init__(self):
        self.lib = lib = CDLL("libX11.so.6")
        lib.XOpenDisplay.argtypes, lib.XOpenDisplay.restype = [c_char_p], c_void_p
        for func in (lib.XCloseDisplay, lib.XFlush, lib.XResetScreenSaver):
            func.argtypes, func.restype = [c_void_p], c_int
        self.gone = False
        self.dpy = lib.XOpenDisplay(None)
        if not self.dpy:
            raise RuntimeError("cannot open the X11 display")
        self._on_exit = _IOErrorExitHandler(self._server_gone)  # Xlib doesn't keep it alive.
        with suppress(AttributeError):
            lib.XSetErrorHandler.argtypes, lib.XSetErrorHandler.restype = [_ErrorHandler], c_void_p
            lib.XSetErrorHandler(_ignore_protocol_error)
        with suppress(AttributeError):
            lib.XSetIOErrorExitHandler.argtypes = [c_void_p, _IOErrorExitHandler, c_void_p]
            lib.XSetIOErrorExitHandler.restype = None
            lib.XSetIOErrorHandler.argtypes, lib.XSetIOErrorHandler.restype = [_IOErrorHandler], c_void_p
            lib.XSetIOErrorExitHandler(self.dpy, self._on_exit, None)
            lib.XSetIOErrorHandler(_ignore_error)

    def _server_gone(self, _display, _data) -> None:
        self.gone = True

    def send(self, func, *args) -> None:
        if self.dpy and not self.gone:
            func(self.dpy, *args)
            if self.dpy and not self.gone:
                self.lib.XFlush(self.dpy)

    def close(self) -> None:
        if self.dpy and not self.gone:
            dpy, self.dpy = self.dpy, None
            self.lib.XCloseDisplay(dpy)


def _load_xss(dpy):
    """Load the screensaver extension, or return None if this X server doesn't have it."""
    try:
        lib = CDLL("libXss.so.1")
        for func in (lib.XScreenSaverQueryExtension, lib.XScreenSaverQueryVersion):
            func.argtypes = [c_void_p, POINTER(c_int), POINTER(c_int)]
            func.restype = c_int
        lib.XScreenSaverSuspend.argtypes, lib.XScreenSaverSuspend.restype = [c_void_p, c_int], None
    except (OSError, AttributeError):
        return None
    event, error, major, minor = c_int(), c_int(), c_int(), c_int()
    if not lib.XScreenSaverQueryExtension(dpy, byref(event), byref(error)):
        return None
    if not lib.XScreenSaverQueryVersion(dpy, byref(major), byref(minor)) or (major.value, minor.value) < (1, 1):
        return None
    return lib


def _hold_x11(stack: ExitStack, session: _Session) -> None:
    """Stop the X server's own blanking and screen power saving, for window managers without a desktop."""
    if not _native_x11():
        return
    with ExitStack() as held:
        x11 = _X11Display()
        session.undo_later(held, "the X11 display", x11.close)
        if xss := _load_xss(x11.dpy):
            x11.send(xss.XScreenSaverSuspend, 1)
            session.undo_later(held, "X11 screensaver", x11.send, xss.XScreenSaverSuspend, 0)
        else:
            def reset() -> None:
                x11.send(x11.lib.XResetScreenSaver)

            reset()
            stop = _repeat(reset, X11_RESET_SECONDS)
            held.pop_all()

            def finish() -> None:
                stop()  # Raises if the thread may still be using the display, so it isn't closed under it.
                x11.close()

            session.undo_later(held, "X11 screensaver", finish)
        stack.push(held.pop_all())
    session.names.append("X11")


def _deactivate_xscreensaver() -> bool:
    try:
        return sp.run(["xscreensaver-command", "-deactivate"], timeout=2,
                      stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL).returncode == 0
    except (OSError, sp.SubprocessError):
        return False


def _hold_xscreensaver(stack: ExitStack, session: _Session) -> None:
    """xscreensaver keeps its own timer and has no inhibitor, so tell it regularly that someone is there."""
    if _native_x11() and shutil.which("xscreensaver-command") and _deactivate_xscreensaver():
        session.undo_later(stack, "xscreensaver", _repeat(_deactivate_xscreensaver, XSCREENSAVER_SECONDS))
        session.names.append("xscreensaver")


@contextmanager
def inhibit_idle(reason: str, log=None):
    """Prevent sleep, screen blanking and locking as far as this computer allows. Never stops a game from starting."""
    # libdbus ends the process if it's given invalid UTF-8 or a null byte.
    session = _Session(reason.encode(errors="replace").decode().replace("\0", ""), log)
    with ExitStack() as stack:
        for hold in (_hold_logind, _hold_session_bus, _hold_x11, _hold_xscreensaver):
            with suppress(Exception):
                hold(stack, session)
        if session.names:
            session.say(", ".join(session.names))
        yield
