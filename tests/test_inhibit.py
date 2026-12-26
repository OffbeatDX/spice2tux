"""Tests for keeping the computer awake, with stand-ins for D-Bus, X11 and systemd."""
import ctypes
import io
import os
import signal
import subprocess as sp
import sys
import threading
import unittest
from unittest import mock

from spice2tux import inhibit

SCREENSAVER = "org.freedesktop.ScreenSaver"
GNOME = "org.gnome.SessionManager"
PORTAL = "org.freedesktop.portal.Desktop"
LOGIN1 = "org.freedesktop.login1"
REQUEST = "/org/freedesktop/portal/desktop/request/1"
CONNECTIONS = {inhibit.BUS_SESSION: 0x7F0000000010, inhibit.BUS_SYSTEM: 0x7F0000000020}


class FakeLibrary:
    """Methods become plain functions, because ctypes code sets `argtypes` and `restype` on them."""

    def __getattribute__(self, name):
        if name.startswith("_") or name in ("log", "calls"):
            return object.__getattribute__(self, name)
        functions = self.__dict__.setdefault("_functions", {})
        if name not in functions:
            method = object.__getattribute__(self, name)
            functions[name] = lambda *args: method(*args)
        return functions[name]


class FakeDBus(FakeLibrary):
    """Decodes the messages made through libdbus. `_replies` maps a service to its answer, if it's running."""

    def __init__(self, replies, log):
        self._replies = replies
        self.log = log
        self._messages = {}
        self._iters = {}

    def _new(self, content):
        number = 0x7F1000000000 + len(self._messages)
        self._messages[number] = content
        return number

    def dbus_error_init(self, err):
        pass

    def dbus_error_free(self, err):
        self.log.append("error freed")

    def dbus_bus_get_private(self, kind, err):
        if kind not in self._replies:
            err._obj.message = b"no bus"
            return None
        self.log.append(("connect", kind))
        return CONNECTIONS[kind]

    def dbus_connection_set_exit_on_disconnect(self, conn, on):
        self.log.append(("exit on disconnect", conn, on))

    def dbus_message_new_method_call(self, *target):
        return self._new((tuple(part.decode() for part in target), []))

    def dbus_message_iter_init_append(self, message, it):
        self._iters[id(it)] = self._messages[message][1]

    def dbus_message_iter_append_basic(self, it, kind, value):
        value = value._obj.value
        self._iters[id(it)].append((chr(kind), value.decode() if isinstance(value, bytes) else value))
        return 1

    def dbus_message_iter_open_container(self, it, kind, signature, child):
        self._iters[id(child)] = content = []
        self._iters[id(it)].append((chr(kind), signature, content))
        return 1

    def dbus_message_iter_close_container(self, it, child):
        return 1

    def dbus_connection_send_with_reply_and_block(self, conn, message, timeout, err):
        (service, path, interface, method), args = self._messages[message]
        self.log.append(("call", service, path, interface, method, args, timeout))
        kind = next(kind for kind, value in CONNECTIONS.items() if value == conn)
        answer = self._replies[kind].get((service, method), self._replies[kind].get(service))
        if answer is None:
            err._obj.name = b"org.freedesktop.DBus.Error.ServiceUnknown"
            return None
        return self._new(answer)

    def dbus_message_iter_init(self, message, it):
        self._iters[id(it)] = self._messages[message]
        return 1

    def dbus_message_iter_get_arg_type(self, it):
        return ord(self._iters[id(it)][0])

    def dbus_message_iter_get_basic(self, it, value):
        value._obj.value = self._iters[id(it)][1]

    def dbus_message_unref(self, message):
        del self._messages[message]
        self._messages[object()] = None  # Keep numbers unique.

    def dbus_connection_flush(self, conn):
        self.log.append(("flush", conn))

    def dbus_connection_close(self, conn):
        self.log.append(("close", conn))

    def dbus_connection_unref(self, conn):
        self.log.append(("unref", conn))


class FakeX11(FakeLibrary):
    display = 0x7F2000000000

    def __init__(self, log):
        self.log = log

    def XOpenDisplay(self, name):
        return object.__getattribute__(self, "display")

    def XSetErrorHandler(self, handler):
        self.log.append("ignores protocol errors")

    def XSetIOErrorExitHandler(self, dpy, handler, data):
        self.log.append("keeps running")
        self._server_gone = lambda: handler(dpy, data)

    def XSetIOErrorHandler(self, handler):
        self.log.append("ignores errors")

    def XCloseDisplay(self, dpy):
        self.log.append(("close", dpy))

    def XFlush(self, dpy):
        self.log.append(("flush", dpy))

    def XResetScreenSaver(self, dpy):
        self.log.append(("reset", dpy, threading.current_thread() is threading.main_thread()))


class FakeXss(FakeLibrary):
    def __init__(self, log, present=1, version=(1, 1)):
        self.log = log
        self._present = present
        self._version = version

    def XScreenSaverQueryExtension(self, dpy, event, error):
        return self._present

    def XScreenSaverQueryVersion(self, dpy, major, minor):
        if not self._version:
            return 0
        major._obj.value, minor._obj.value = self._version
        return 1

    def XScreenSaverSuspend(self, dpy, on):
        self.log.append(("suspend", dpy, on))


class InhibitTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.libs = {}
        self.tools = set()
        self.log = io.StringIO()

        def load(name):
            if name not in self.libs:
                raise OSError(f"{name}: cannot open shared object file")
            return self.libs[name]

        for patch in (
            mock.patch.dict(os.environ, {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent"}, clear=True),
            mock.patch.object(inhibit, "CDLL", load),
            mock.patch.object(inhibit.shutil, "which", lambda name: f"/usr/bin/{name}" if name in self.tools else None),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def dbus(self, session=None, system=None):
        replies = {inhibit.BUS_SESSION: session, inhibit.BUS_SYSTEM: system}
        self.libs["libdbus-1.so.3"] = FakeDBus({k: v for k, v in replies.items() if v is not None}, self.events)

    def calls(self):
        return [event[1:] for event in self.events if event[0] == "call"]

    def methods(self):
        return [(service, method) for service, _, _, method, _, _ in self.calls()]

    def closed(self, kind=inhibit.BUS_SESSION):
        return self.events.count(("close", CONNECTIONS[kind]))

    def play(self):
        return inhibit.inhibit_idle("Playing test", log=self.log)

    def test_does_nothing_without_any_tools(self):
        with self.play():
            pass
        with inhibit.inhibit_idle("Playing test"):
            pass
        self.assertEqual(self.log.getvalue(), "")

    def test_screensaver_and_gnome_are_held_until_exit(self):
        self.dbus(session={SCREENSAVER: ("u", 41), GNOME: ("u", 42)})
        conn = CONNECTIONS[inhibit.BUS_SESSION]
        with self.play():
            self.assertEqual(self.calls(), [
                (SCREENSAVER, "/org/freedesktop/ScreenSaver", SCREENSAVER, "Inhibit",
                 [("s", "Spice2Tux"), ("s", "Playing test")], 1000),
                (GNOME, "/org/gnome/SessionManager", GNOME, "Inhibit",
                 [("s", "io.github.offbeatdx.spice2tux"), ("u", 0), ("s", "Playing test"), ("u", 12)], 1000),
            ])
            connected = self.events.index(("connect", inhibit.BUS_SESSION))
            self.assertIn(("exit on disconnect", conn, 0), self.events[connected:connected + 3])
            self.assertEqual(self.closed(), 0)
            self.events.clear()
        self.assertEqual([call[1:5] for call in self.calls()], [
            ("/org/gnome/SessionManager", GNOME, "Uninhibit", [("u", 42)]),
            ("/org/freedesktop/ScreenSaver", SCREENSAVER, "UnInhibit", [("u", 41)]),
        ])
        self.assertEqual(self.events[-3:], [("flush", conn), ("close", conn), ("unref", conn)])
        self.assertEqual(self.log.getvalue(), "Idle inhibit: ScreenSaver, GNOME session\n")

    def test_session_bus_is_released_when_the_game_fails(self):
        self.dbus(session={SCREENSAVER: ("u", 0)})
        for error in (RuntimeError, SystemExit, KeyboardInterrupt):
            self.events.clear()
            with self.assertRaises(error), self.play():
                raise error
            self.assertEqual(self.methods()[-1], (SCREENSAVER, "UnInhibit"))
            self.assertEqual(self.closed(), 1)

    def test_portal_is_only_used_without_a_desktop_service(self):
        self.dbus(session={GNOME: ("u", 1), PORTAL: ("o", REQUEST.encode())})
        with self.play():
            self.assertNotIn(PORTAL, [service for service, _ in self.methods()])

        self.dbus(session={PORTAL: ("o", REQUEST.encode())})
        self.events.clear()
        with self.play():
            service, path, interface, method, args, _ = self.calls()[-1]
            self.assertEqual((service, path, interface, method),
                             (PORTAL, "/org/freedesktop/portal/desktop", "org.freedesktop.portal.Inhibit", "Inhibit"))
            options = ("a", b"{sv}", [("e", None, [("s", "reason"), ("v", b"s", [("s", "Playing test")])])])
            self.assertEqual(args, [("s", ""), ("u", 12), options])
            self.assertEqual(self.closed(), 0)
        self.assertEqual(self.calls()[-1][:5], (PORTAL, REQUEST, "org.freedesktop.portal.Request", "Close", []))
        self.assertEqual(self.closed(), 1)

    def test_unused_session_connection_is_closed_at_once(self):
        self.dbus(session={SCREENSAVER: ("s", b"not a cookie")})
        with self.play():
            self.assertEqual(self.closed(), 1)
        self.assertEqual(self.closed(), 1)
        self.assertEqual(self.log.getvalue(), "")

    def test_session_bus_is_never_started(self):
        self.dbus(session={SCREENSAVER: ("u", 1)})
        del os.environ["DBUS_SESSION_BUS_ADDRESS"]
        with self.play():
            self.assertNotIn(("connect", inhibit.BUS_SESSION), self.events)

    def test_failed_release_still_closes_everything_else(self):
        read, write = os.pipe()
        self.addCleanup(os.close, read)
        # UnInhibit has no answer, as if the desktop had gone away.
        self.dbus(session={(SCREENSAVER, "Inhibit"): ("u", 1), GNOME: ("u", 2)}, system={LOGIN1: ("h", write)})
        with self.play():
            pass
        self.assertIn((SCREENSAVER, "UnInhibit"), self.methods())
        self.assertIn((GNOME, "Uninhibit"), self.methods())
        self.assertEqual(self.closed(), 1)
        self.assertEqual(os.read(read, 1), b"")
        self.assertIn("couldn't release ScreenSaver", self.log.getvalue())

    def test_logind_file_is_open_only_during_the_game(self):
        for error in (None, SystemExit):
            read, write = os.pipe()
            self.addCleanup(os.close, read)
            self.dbus(system={LOGIN1: ("h", write)})
            self.tools = {"systemd-inhibit", "cat"}
            self.events.clear()
            with mock.patch.object(inhibit.sp, "Popen") as popen:
                try:
                    with self.play():
                        os.fstat(write)
                        self.assertFalse(os.get_inheritable(write))
                        self.assertEqual(self.calls(), [(
                            LOGIN1, "/org/freedesktop/login1", "org.freedesktop.login1.Manager", "Inhibit",
                            [("s", "idle:sleep"), ("s", "Spice2Tux"), ("s", "Playing test"), ("s", "block")], 1000,
                        )])
                        self.assertEqual(self.closed(inhibit.BUS_SYSTEM), 1)
                        if error:
                            raise error
                except SystemExit:
                    pass
            popen.assert_not_called()
            self.assertEqual(os.read(read, 1), b"")  # The write end is closed.
        self.assertIn("Idle inhibit: logind\n", self.log.getvalue())

    def test_systemd_inhibit_is_used_without_libdbus(self):
        real_popen = sp.Popen
        for tools, holder in (({"cat"}, ["cat"]), (set(), [sys.executable, "-c", "import sys; sys.stdin.read()"])):
            for error in (None, RuntimeError):
                self.tools = {"systemd-inhibit"} | tools
                started = []

                def popen(cmd, **kwargs):
                    started.append((cmd, kwargs, real_popen(cmd[5:], **kwargs)))
                    return started[-1][2]

                with mock.patch.object(inhibit.sp, "Popen", popen):
                    try:
                        with self.play():
                            (cmd, kwargs, proc), = started
                            self.assertIsNone(proc.poll())
                            if error:
                                raise error
                    except RuntimeError:
                        pass
                self.assertEqual(cmd, ["systemd-inhibit", "--what=idle:sleep", "--who=Spice2Tux",
                                       "--why=Playing test", "--mode=block", *holder])
                self.assertEqual(kwargs, {"stdin": sp.PIPE, "stdout": sp.DEVNULL, "stderr": sp.DEVNULL})
                self.assertTrue(proc.stdin.closed)
                self.assertEqual(proc.returncode, 0)  # It ended by itself, without a signal.
        self.assertIn("Idle inhibit: systemd-inhibit\n", self.log.getvalue())

    def test_refused_systemd_inhibit_is_not_reported(self):
        self.tools = {"systemd-inhibit", "cat"}
        proc = mock.Mock()
        proc.wait.return_value = 1
        with mock.patch.object(inhibit.sp, "Popen", return_value=proc), self.play():
            proc.stdin.close.assert_called_once_with()
        self.assertEqual(self.log.getvalue(), "")

    def test_stuck_process_is_killed(self):
        proc = mock.Mock()
        proc.wait.side_effect = [sp.TimeoutExpired("x", 2), sp.TimeoutExpired("x", 2), -9]
        inhibit._stop_process(proc)
        self.assertEqual([call[0] for call in proc.method_calls],
                         ["stdin.close", "wait", "terminate", "wait", "kill", "wait"])

    def x11(self, xss=True, present=1, version=(1, 1)):
        os.environ["DISPLAY"] = ":0"
        self.libs["libX11.so.6"] = FakeX11(self.events)
        if xss:
            self.libs["libXss.so.1"] = FakeXss(self.events, present, version)
        return FakeX11.display

    def test_x11_screensaver_is_suspended(self):
        dpy = self.x11()
        for error in (None, SystemExit):
            self.events.clear()
            try:
                with self.play():
                    self.assertEqual(self.events, [
                        "ignores protocol errors", "keeps running", "ignores errors", ("suspend", dpy, 1), ("flush", dpy),
                    ])
                    self.events.clear()
                    if error:
                        raise error
            except SystemExit:
                pass
            self.assertEqual(self.events, [("suspend", dpy, 0), ("flush", dpy), ("close", dpy)])
        self.assertIn("Idle inhibit: X11\n", self.log.getvalue())

    def test_failed_x11_suspend_closes_display_without_resuming(self):
        dpy = self.x11()
        xss = self.libs["libXss.so.1"]
        xss.XScreenSaverSuspend
        xss._functions["XScreenSaverSuspend"] = mock.Mock(side_effect=RuntimeError("boom"))
        with self.play():
            self.assertEqual(self.events[-1], ("close", dpy))
            self.events.clear()
        self.assertEqual(self.events, [])
        self.assertEqual(self.log.getvalue(), "")

    def test_x11_is_skipped_on_wayland_and_without_a_display(self):
        self.x11()
        self.tools = {"xscreensaver-command"}
        with mock.patch.object(inhibit.sp, "run") as run:
            for name in (None, ":0"):
                os.environ.pop("DISPLAY", None)
                if name:
                    os.environ.update(DISPLAY=name, WAYLAND_DISPLAY="wayland-0")
                with self.play():
                    pass
        run.assert_not_called()
        self.assertEqual(self.events, [])

    def test_x11_timer_is_reset_without_the_extension(self):
        for options in ({"xss": False}, {"present": 0}, {"version": (1, 0)}):
            self.libs.clear()
            self.events.clear()
            dpy = self.x11(**options)
            ticked = threading.Event()
            library = self.libs["libX11.so.6"]
            reset = library.XResetScreenSaver

            def tick(display):
                reset(display)
                if threading.current_thread() is not threading.main_thread():
                    ticked.set()

            library._functions["XResetScreenSaver"] = tick
            with mock.patch.object(inhibit, "X11_RESET_SECONDS", 0.01), self.play():
                self.assertIn(("reset", dpy, True), self.events)
                self.assertTrue(ticked.wait(3))
                self.assertNotIn(("close", dpy), self.events)
            self.assertEqual(self.events[-1], ("close", dpy))
            self.assertEqual(self.events.count(("close", dpy)), 1)

    def test_x11_display_is_left_alone_after_the_server_is_gone(self):
        for xss in (True, False):
            self.libs.clear()
            self.x11(xss=xss)
            with self.play():
                self.libs["libX11.so.6"]._server_gone()
                self.events.clear()
            self.assertEqual(self.events, [])

    def test_x11_display_stays_open_while_the_timer_is_busy(self):
        dpy = self.x11(xss=False)
        with mock.patch.object(inhibit, "_repeat", return_value=mock.Mock(side_effect=TimeoutError("still busy"))):
            with self.play():
                pass
        self.assertNotIn(("close", dpy), self.events)
        self.assertIn("couldn't release X11 screensaver: still busy", self.log.getvalue())

    def test_xscreensaver_is_only_pinged_while_it_runs(self):
        os.environ["DISPLAY"] = ":0"
        self.tools = {"xscreensaver-command"}
        with mock.patch.object(inhibit, "XSCREENSAVER_SECONDS", 0.01):
            for result in (mock.Mock(returncode=1), OSError("gone"), sp.TimeoutExpired("x", 2)):
                with (mock.patch.object(inhibit.sp, "run", side_effect=[result]) as run,
                      mock.patch.object(inhibit, "_repeat") as repeat, self.play()):
                    pass
                run.assert_called_once()
                repeat.assert_not_called()
            self.assertEqual(self.log.getvalue(), "")

            pinged = threading.Event()

            def ping(cmd, **kwargs):
                self.assertEqual(cmd, ["xscreensaver-command", "-deactivate"])
                self.assertEqual(kwargs, {"timeout": 2, "stdin": sp.DEVNULL, "stdout": sp.DEVNULL, "stderr": sp.DEVNULL})
                if threading.current_thread() is not threading.main_thread():
                    pinged.set()
                return mock.Mock(returncode=0)

            with mock.patch.object(inhibit.sp, "run", side_effect=ping) as run:
                with self.play():
                    self.assertTrue(pinged.wait(3))
                count = run.call_count
                pinged.clear()
                self.assertFalse(pinged.wait(0.05))
                self.assertEqual(run.call_count, count)
        self.assertIn("Idle inhibit: xscreensaver\n", self.log.getvalue())

    def test_one_broken_method_does_not_stop_the_others(self):
        dpy = self.x11()
        with mock.patch.object(inhibit, "_hold_logind", side_effect=ValueError), self.play():
            self.assertIn(("suspend", dpy, 1), self.events)
        self.assertEqual(self.events[-1], ("close", dpy))

    def test_unwritable_log_does_not_stop_the_game(self):
        self.x11()
        self.log.close()
        with self.play():
            pass
        self.assertEqual(self.events[-1], ("close", FakeX11.display))

    def test_reason_is_safe_for_libdbus(self):
        self.dbus(session={SCREENSAVER: ("u", 1)})
        with inhibit.inhibit_idle("Café\0\udcff"):
            self.assertEqual(self.calls()[0][4][1], ("s", "Café?"))


class RealLibraryTests(unittest.TestCase):
    def test_messages_survive_the_real_libdbus(self):
        """Builds messages in memory, without connecting to a bus."""
        try:
            lib = inhibit._load_dbus()
        except OSError:
            self.skipTest("libdbus isn't installed")
        self.assertGreaterEqual(ctypes.sizeof(inhibit._MessageIter), 72 if sys.maxsize > 2**32 else 56)
        for kind, value in (("s", "Playing Café"), ("u", 2**32 - 1), ("o", REQUEST)):
            message = lib.dbus_message_new_method_call(b"a.b", b"/a", b"a.b", b"C")
            self.assertTrue(message)
            try:
                it = inhibit._MessageIter()
                lib.dbus_message_iter_init_append(message, it)
                inhibit._append(lib, it, kind, value)
                inhibit._append(lib, it, "a{sv}", {"reason": "Playing test"})
                self.assertEqual(inhibit._read(lib, message, kind), value)
                with self.assertRaises(RuntimeError):
                    inhibit._read(lib, message, "h")
                lib.dbus_message_get_signature.argtypes = [ctypes.c_void_p]
                lib.dbus_message_get_signature.restype = ctypes.c_char_p
                self.assertEqual(lib.dbus_message_get_signature(message), f"{kind}a{{sv}}".encode())
            finally:
                lib.dbus_message_unref(message)

    def test_holder_ends_when_the_launcher_is_killed(self):
        """The pipe is what releases systemd-inhibit after SIGKILL."""
        code = ("import subprocess as sp, sys, time; p = sp.Popen([sys.executable, '-c', "
                "'import sys; sys.stdin.read()'], stdin=sp.PIPE); print(p.pid, flush=True); time.sleep(60)")
        with sp.Popen([sys.executable, "-c", code], stdout=sp.PIPE, text=True) as launcher:
            self.assertTrue(launcher.stdout.readline().strip().isdigit())
            launcher.send_signal(signal.SIGKILL)
            launcher.wait()
            # The holder shares stdout, so this only finishes once it has ended too.
            self.assertEqual(launcher.communicate(timeout=10)[0], "")


if __name__ == "__main__":
    unittest.main()
