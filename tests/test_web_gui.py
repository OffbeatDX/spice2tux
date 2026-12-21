"""Desktop launcher integration tests. Use a real loopback socket and isolated XDG data."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stdout
from http.client import HTTPConnection
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess as sp
import sys
import tempfile
import threading
import unittest
from unittest import mock
from urllib.parse import urlencode

from spice2tux import __main__ as cli
from spice2tux import config, display, shortcuts, web_gui


class IsolatedLibrary(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.game = self.root / "Games" / "Game #1 & friends"
        self.game.mkdir(parents=True)
        self.path = str(self.game)
        self.stack.enter_context(mock.patch.dict(os.environ, {
            "HOME": str(self.root), "XDG_DATA_HOME": str(self.root / "data"),
        }, clear=True))
        self.state = config.game_state_dir(self.game)


class ServerTests(IsolatedLibrary):
    def setUp(self):
        super().setUp()
        for module in ("runtime_setup", "diagnostics", "shortcuts"):
            self.stack.enter_context(mock.patch.object(web_gui, module, None))
        self.stack.enter_context(mock.patch.object(display, "list_monitors", return_value={
            "DP-1": display.Monitor(1920, 1080, 0, 0, 119.98),
            "HDMI-1": display.Monitor(1280, 720, 1920, 0, 60),
        }))
        self.server = web_gui.LauncherServer()
        self.open_ui = self.stack.enter_context(mock.patch.object(web_gui, "open_ui_window"))
        self.stack.enter_context(mock.patch.object(web_gui, "LauncherServer", return_value=self.server))
        self.output = self.stack.enter_context(redirect_stdout(io.StringIO()))
        self.thread = threading.Thread(target=web_gui.serve_gui, kwargs={"open_browser": False}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown()
        self.thread.join(timeout=3)
        self.assertFalse(self.thread.is_alive())

    def request(self, route, data=None, *, status=200, auth=True, **headers):
        if auth:
            headers.setdefault("X-Spice2Tux-Token", self.server.state.token)
        if isinstance(data, (dict, list)):
            data = json.dumps(data)
            headers["Content-Type"] = "application/json"
        connection = HTTPConnection(*self.server.server_address, timeout=4)
        try:
            connection.request("GET" if data is None else "POST", route, data, headers)
            response = connection.getresponse()
            body = response.read().decode()
            self.assertEqual(response.status, status, body[:300])
            if response.getheader("Content-Type").startswith("text/html"):
                return response.headers, body
            return json.loads(body)
        finally:
            connection.close()

    def post_game(self, endpoint, status=200, **options):
        return self.request("/api/games/" + endpoint, {"path": self.path, **options}, status=status)

    def log(self):
        return self.request("/api/games/log?" + urlencode({"path": self.path}))

    def test_loopback_page_headers_and_session(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        headers, page = self.request("/", auth=False)
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertIn("default-src 'self' 'unsafe-inline'; connect-src 'self'", headers["Content-Security-Policy"])
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        nonce = re.search(r'<script nonce="([\w-]+)">', page).group(1)
        self.assertIn(f"script-src 'nonce-{nonce}'", headers["Content-Security-Policy"])
        self.assertNotIn(nonce, self.request("/")[1])
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertIn(json.dumps(self.server.state.token), page)
        self.assertNotIn("__SPICE2TUX_TOKEN__", page)
        self.assertNotIn("innerHTML", page)
        ids = re.findall(r'\bid="([^"]+)"', page)
        self.assertEqual(len(ids), len(set(ids)), "An icon or control shadows another element's ID")
        for target in re.findall(r'(?:onClick|\$)\("([\w-]+)"', page):
            self.assertIn(target, ids)
        self.assertNotEqual(web_gui.LauncherState().token, self.server.state.token)
        self.assertIn("http://" + self.server.host + "/", self.output.getvalue())
        self.assertNotIn(self.server.state.token, self.output.getvalue())
        self.open_ui.assert_not_called()

    def test_reject_bad_host_origin_or_token(self):
        for host in ("localhost", "127.0.0.1", "127.0.0.1:0", self.server.host + ".example"):
            for route in ("/", "/api/state"):
                self.request(route, status=403, Host=host)
        self.request("/api/state", status=403, Origin="https://example.org")
        for route, data in (("/api/state", None), ("/api/fs/list", None),
                            ("/api/games/add", {"path": self.path}), ("/api/shutdown", {})):
            self.request(route, data, status=403, auth=False)
            self.request(route, data, status=403, **{"X-Spice2Tux-Token": "wrong"})
        self.request("/api/state?token=" + self.server.state.token, status=403, auth=False)
        state = self.request("/api/state", Origin="http://" + self.server.host)
        self.assertEqual(state["games"], [])
        self.assertEqual(state["running"], [])
        self.assertEqual(state["version"], cli.app_version())
        self.assertEqual(state["monitors"][1], {"name": "HDMI-1", "width": 1280, "height": 720, "refresh_hz": 60})

    def test_missing_and_duplicate_headers_are_rejected(self):
        host, token = self.server.host, self.server.state.token
        for hosts, tokens in (([], [token]), ([host, host], [token]), ([host], [token, token])):
            connection = HTTPConnection(*self.server.server_address, timeout=4)
            try:
                connection.putrequest("GET", "/api/state", skip_host=True)
                for value in hosts:
                    connection.putheader("Host", value)
                for value in tokens:
                    connection.putheader("X-Spice2Tux-Token", value)
                connection.endheaders()
                with connection.getresponse() as response:
                    self.assertEqual(response.status, 403)
            finally:
                connection.close()

    def test_bad_requests_and_size_limit(self):
        for body in (b"{", b"\xff", [], "null", 1000 * "[" + 1000 * "]"):
            self.request("/api/games/add", body, status=400)
        self.request("/api/games/add", {}, status=413, **{"Content-Length": "65537"})
        self.request("/api/games/add", {}, status=400, **{"Content-Length": "-1"})
        self.request("/api/games/add", {}, status=400, **{"Transfer-Encoding": "chunked"})
        self.request("/api/unknown", status=404)
        self.request("/api/games/unknown", {}, status=404)
        self.request("/api/shutdown", status=404)
        self.post_game("add", path=str(self.game / "missing"), status=400)
        self.post_game("add", path="", status=400)
        self.post_game("add", path=42, status=400)
        self.assertEqual(config.load_registry(), [])

    def test_library_and_settings_survive_removal_without_game_writes(self):
        (self.game / "prop").mkdir()
        (self.game / "prop/ea3-config.xml").write_text("<ea3><soft><model>KFC</model><spec>H</spec></soft></ea3>")
        (self.game / "soundvoltex.dll").touch()
        (self.game / "spice64.exe").write_bytes(b"MZ")

        def snapshot():
            return {p: p.read_bytes() if p.is_file() else None for p in self.game.rglob("*")}

        original = snapshot()
        config.save_game_config(self.state, config.GameConfig(wine="/opt/Wine runner"))
        entry = self.post_game("add")
        self.assertEqual(entry["path"], self.path)
        self.assertEqual(entry["name"], "SOUND VOLTEX")
        self.assertEqual((entry["model"], entry["profile"]), ("KFC", "KFC"))
        self.assertTrue(entry["has_spice_exe"])
        self.assertEqual(self.request("/api/state")["games"], [entry])
        settings = {
            "name": 'Cabinet <one> "A"', "audio": "wineasio", "audio_preset": "balanced",
            "controller_mode": "raw", "panel": "HDMI-1", "gpu_profile": "standard",
            "keep_refresh": True, "fps": True, "guest": True, "wine_effects": True,
            "wine_keysounds": True, "software_recorder": True,
            "extra_spice_args": """-scard   -k 'Driver file.dll' -windowpos -1920,0""",
        }
        updated = self.post_game("config", config=settings)
        self.assertEqual(updated["title"], "SOUND VOLTEX")
        settings["extra_spice_args"] = ["-scard", "-k", "Driver file.dll", "-windowpos", "-1920,0"]
        self.assertEqual(shlex.split(updated["flags"]), settings["extra_spice_args"])
        self.assertEqual(updated["config"], settings | {"wine": "/opt/Wine runner", "exe": ""})
        self.assertEqual(json.loads((self.state / "config.json").read_text()), updated["config"])
        self.assertEqual(config.load_registry()[0].name, settings["name"])
        self.assertEqual(self.request("/api/state")["games"], [updated])
        self.assertTrue(self.post_game("remove")["removed"])
        self.assertEqual(config.load_registry(), [])
        self.assertTrue((self.state / "config.json").exists())
        self.assertEqual(self.post_game("add"), updated)
        self.assertEqual(snapshot(), original)

    def test_invalid_settings_do_not_overwrite_saved_data(self):
        original = self.post_game("config", config={"fps": True, "extra_spice_args": ["-scard"]})
        for invalid in (
            None, [], {"unexpected": True}, {"audio": "invalid"}, {"audio_preset": "fast"},
            {"controller_mode": 1}, {"gpu_profile": []}, {"guest": 1}, {"panel": "DP-\0"},
            {"extra_spice_args": ["-k", 7]}, {"extra_spice_args": "'unclosed"},
            {"extra_spice_args": ["\0"]}, {"wine": "/bin/false"}, {"exe": "../file.exe"},
        ):
            with self.subTest(invalid=invalid):
                self.post_game("config", status=400, config=invalid)
        self.assertEqual(self.request("/api/state")["games"], [original])

    def test_reject_data_runtime_and_prefix_inside_game(self):
        (self.root / "data").symlink_to(self.game)
        self.post_game("add", status=400)
        (self.root / "data").unlink()
        self.post_game("add")
        self.state.parent.mkdir(parents=True)
        self.state.symlink_to(self.game)
        self.post_game("config", config={"name": "New"}, status=400)
        self.state.unlink()
        with mock.patch.dict(os.environ, {"WINEPREFIX": self.path}), mock.patch.object(sp, "Popen") as popen:
            self.post_game("launch", status=400)
            popen.assert_not_called()
        with (mock.patch.dict(os.environ, {"SPICE2TUX_RUNTIME": self.path}),
              mock.patch.object(web_gui, "runtime_setup", mock.Mock()) as runtime):
            self.request("/api/actions/install-dxvk", {}, status=400)
            runtime.install_dxvk.assert_not_called()
        self.assertEqual(list(self.game.iterdir()), [])

    def test_folder_browser_default_path_special_characters_and_spice_detection(self):
        self.assertEqual(self.request("/api/fs/list")["path"], str(self.root))
        (self.game / "spice64.exe").touch()
        (self.game.parent / "notes.txt").touch()
        (self.game.parent / "empty").mkdir()
        listing = self.request("/api/fs/list?" + urlencode({"path": self.game.parent}))
        self.assertEqual(listing["parent"], str(self.root))
        self.assertEqual(listing["dirs"], [
            {"name": "empty", "path": str(self.game.parent / "empty"), "has_spice": False},
            {"name": self.game.name, "path": self.path, "has_spice": True},
        ])
        self.assertEqual(self.request("/api/fs/list?" + urlencode({"path": self.path}))["dirs"], [])
        self.request("/api/fs/list?" + urlencode({"path": self.game / "spice64.exe"}), status=400)
        self.assertFalse(config.data_root().exists())

    def test_native_picker_cancel_and_fallback(self):
        with mock.patch.object(web_gui.shutil, "which", return_value=None):
            self.assertEqual(self.post_game("pick-folder"), {"unsupported": True})
        with (mock.patch.object(web_gui.shutil, "which", side_effect=lambda name: "/usr/bin/" + name),
              mock.patch.object(sp, "run") as run):
            run.return_value = sp.CompletedProcess([], 0, self.path + "\n")
            self.assertEqual(self.post_game("pick-folder"), {"path": self.path})
            self.assertEqual(run.call_args.args[0], ["/usr/bin/kdialog", "--getexistingdirectory"])
            run.return_value = sp.CompletedProcess([], 1)
            self.assertEqual(self.post_game("pick-folder"), {"path": ""})

    def test_check_uses_cli_saved_flags_and_optional_report(self):
        self.post_game("config", config={"audio_preset": "safe", "guest": True, "extra_spice_args": "-scard"})
        with mock.patch.object(cli, "check_setup", return_value=("Fix   Install Wine.", False)) as check:
            result = self.post_game("check")
            self.assertEqual(result, {"report": "Fix   Install Wine.", "summary": "Install Wine.",
                                      "support_report": "", "ok": False})
            args = check.call_args.args
            self.assertEqual(args[:4], (self.game, "spice64.exe", config.runtime_dir(), self.state))
            self.assertIn("scard", args[4].options)
            self.assertTrue(args[-2]["guest"])
            self.assertEqual(args[-1]["pw-quantum"].requested, "128")
            with mock.patch.object(web_gui, "diagnostics", mock.Mock()) as module:
                check.return_value = ("Passed", True)
                module.build_support_report.return_value = "Support details"
                result = self.post_game("check")
                self.assertTrue(result["ok"])
                self.assertEqual(result["support_report"], "Support details")
                module.build_support_report.assert_called_once_with("Passed", self.state / "logs/launcher.log")
        self.assertEqual(list(self.game.iterdir()), [])

    def test_log_returns_last_hundred_lines(self):
        self.assertEqual(self.log(), {"log": "", "running": False, "exit_code": None})
        log = self.state / "logs/launcher.log"
        log.parent.mkdir(parents=True)
        lines = [str(i) + " <script> " + "x" * 150 for i in range(250)]
        log.write_text("\n".join(lines) + "\n")
        self.assertEqual(self.log()["log"].splitlines(), lines[-100:])

    def test_process_lifecycle_prevents_duplicate_play_or_cfg(self):
        (self.game / "spice64.exe").touch()
        self.post_game("add")
        with mock.patch.object(sp, "Popen") as popen:
            proc = popen.return_value
            proc.poll.return_value = None
            self.post_game("launch", mode="unknown", status=400)
            self.post_game("launch", mode="play")
            command = [sys.executable, str(web_gui.LAUNCHER_BIN), "--game", self.path]
            self.assertEqual(popen.call_args.args[0], command)
            self.assertTrue(popen.call_args.kwargs["start_new_session"])
            self.assertFalse(popen.call_args.kwargs.get("shell"))
            self.assertEqual(self.request("/api/state")["running"], [self.path])
            self.assertTrue(self.log()["running"])
            self.post_game("launch", mode="cfg", status=409)
            self.post_game("remove", status=409)
            popen.assert_called_once()
            self.post_game("stop")
            proc.terminate.assert_called_once()
            proc.poll.return_value = 143
            self.assertEqual(self.log(), {"running": False, "exit_code": 143, "log": ""})
            self.assertEqual(self.request("/api/state")["running"], [])
            self.post_game("stop")
            proc.terminate.assert_called_once()
            self.post_game("launch", mode="cfg")
            self.assertEqual(popen.call_args.args[0], command + ["--", "-cfg"])

    def test_concurrent_launches_share_one_process(self):
        (self.game / "spice64.exe").touch()
        self.post_game("add")
        alias = self.root / "alias"
        alias.symlink_to(self.game)
        barrier = threading.Barrier(2)

        def launch(path):
            barrier.wait(timeout=3)
            connection = HTTPConnection(*self.server.server_address, timeout=4)
            try:
                connection.request("POST", "/api/games/launch", json.dumps({"path": str(path), "mode": "play"}),
                                   {"X-Spice2Tux-Token": self.server.state.token})
                with connection.getresponse() as response:
                    return response.status
            finally:
                connection.close()

        with mock.patch.object(sp, "Popen") as popen, ThreadPoolExecutor(max_workers=2) as pool:
            popen.return_value.poll.return_value = None
            self.assertEqual(sorted(pool.map(launch, [self.game, alias])), [200, 409])
            popen.assert_called_once()

    def test_capabilities_and_all_actions_when_absent_and_present(self):
        actions = ["install-dxvk", "install-directx", "fix-card-reader", "create-shortcut", "add-to-steam"]
        caps = ["can_install_dxvk", "can_install_directx", "can_fix_card_reader", "can_diagnostics", "can_shortcuts"]
        self.assertEqual(self.request("/api/state")["capabilities"], dict.fromkeys(caps, False))
        for action in actions:
            self.request("/api/actions/" + action, {}, status=501)
        self.post_game("config", config={"name": "My Cabinet"})
        with (mock.patch.object(web_gui, "runtime_setup", mock.Mock()) as runtime,
              mock.patch.object(web_gui, "diagnostics", mock.Mock()) as diagnostics,
              mock.patch.object(web_gui, "shortcuts", mock.Mock()) as shortcuts,
              mock.patch.object(web_gui.pcsc, "inspect") as inspect):
            diagnostics.apply_card_reader_fix.return_value = (True, "Fixed.")
            shortcuts.is_steam_running.return_value = False
            self.assertEqual(self.request("/api/state")["capabilities"], dict.fromkeys(caps, True))
            for action in actions:
                data = {"path": self.path, "desktop_copy": True}
                self.assertTrue(self.request("/api/actions/" + action, data)["ok"])
            runtime.install_dxvk.assert_called_once_with(config.runtime_dir())
            runtime.install_directx.assert_called_once_with(config.runtime_dir())
            diagnostics.apply_card_reader_fix.assert_called_once_with(inspect.return_value)
            shortcuts.create_desktop_shortcut.assert_called_once_with(
                self.game, "My Cabinet", web_gui.LAUNCHER_BIN, desktop_copy=True)
            shortcuts.is_steam_running.assert_called_once_with()
            shortcuts.add_to_steam.assert_called_once_with(
                self.game, "My Cabinet", web_gui.LAUNCHER_BIN, check_running=False)
            runtime.install_dxvk.side_effect = RuntimeError("Download failed")
            self.assertIn("Download failed", self.request("/api/actions/install-dxvk", {}, status=500)["error"])

    def test_shortcut_destinations_and_messages(self):
        self.post_game("add")
        route = "/api/actions/create-shortcut"
        desktop = self.root / "Desktop"
        menu_only = {"ok": True, "message": "Shortcut added to your Applications menu."}
        with mock.patch.object(web_gui, "shortcuts", shortcuts):
            self.request(route, {"path": self.path, "desktop_copy": "false"}, status=400)
            self.assertEqual(self.request(route, {"path": self.path, "desktop_copy": True}), menu_only)
            self.assertFalse(desktop.exists())
            entry, = (self.root / "data/applications").glob("*.desktop")
            desktop.mkdir()
            self.assertEqual(self.request(route, {"path": self.path, "desktop_copy": False}), menu_only)
            self.assertEqual(self.request(route, {"path": self.path}), menu_only)
            self.assertEqual(list(desktop.iterdir()), [])
            result = self.request(route, {"path": self.path, "desktop_copy": True})
            self.assertEqual(result, {"ok": True, "message": "Shortcut added to your Applications menu and Desktop."})
            self.assertEqual((desktop / entry.name).read_bytes(), entry.read_bytes())
        self.assertEqual(list(self.game.iterdir()), [])

    def test_running_steam_returns_notice_without_writing(self):
        self.post_game("add")
        with (mock.patch.object(web_gui, "shortcuts", shortcuts),
              mock.patch.object(shortcuts, "is_steam_running", return_value=True),
              mock.patch.object(shortcuts, "add_to_steam") as add):
            result = self.request("/api/actions/add-to-steam", {"path": self.path})
            self.assertEqual(result, {"ok": False, "message": shortcuts.STEAM_RUNNING_MESSAGE})
            add.assert_not_called()
        self.assertEqual(list(self.game.iterdir()), [])

    def test_shutdown(self):
        self.assertTrue(self.request("/api/shutdown", {})["ok"])
        self.thread.join(timeout=3)
        self.assertFalse(self.thread.is_alive())
        self.assertEqual(self.server.fileno(), -1)


class EntryPointTests(IsolatedLibrary):
    def setUp(self):
        super().setUp()
        self.serve = self.stack.enter_context(mock.patch.object(web_gui, "serve_gui", return_value=0))
        self.stack.enter_context(mock.patch.object(cli.signal, "signal"))
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.root)

    def test_explicit_gui_by_saved_name_and_passthrough(self):
        self.assertEqual(cli.parse_cli(["--gui", "--", "--gui"]), ({"gui": True}, ["--gui"]))
        self.assertIn("--gui", cli.HELP)
        self.assertEqual(cli.main(["--gui"]), 0)
        self.serve.assert_called_once_with(initial_game=None)
        config.register_game(self.game, "My Game")
        self.assertEqual(cli.main(["--game", "my game", "--gui"]), 0)
        self.serve.assert_called_with(initial_game=self.game)

    def test_empty_argv(self):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main([]), 0)
        self.assertEqual(output.getvalue(), cli.HELP)
        self.serve.assert_not_called()
        for name in ("DISPLAY", "WAYLAND_DISPLAY"):
            with mock.patch.dict(os.environ, {name: ":1"}):
                self.assertEqual(cli.main([]), 0)
                self.serve.assert_called_once_with()
                self.serve.reset_mock()
        with mock.patch.object(cli, "run", return_value=0) as run:
            cli.main(["--"])
            run.assert_called_once_with({}, [])

    def test_setup_fallback_and_existing_menu(self):
        self.assertEqual(cli.main(["--setup"]), 0)
        self.serve.assert_called_once_with()
        with (mock.patch.object(cli, "check_setup", return_value=("Report", True)),
              mock.patch.object(display, "list_monitors", return_value={}),
              mock.patch.object(cli.gui, "show_menu", return_value=None) as menu):
            cli.main(["--setup", "--game", self.path])
            os.chdir(self.game)
            (self.game / "spice64.exe").touch()
            cli.main(["--setup"])
            self.assertEqual(menu.call_count, 2)
            self.serve.assert_called_once_with()

    def test_initial_game_registered_and_selected_first(self):
        config.register_game(self.root / "other", "Other")
        with mock.patch.object(display, "list_monitors", return_value={}):
            games = web_gui.LauncherState(self.game).state()["games"]
        self.assertEqual(games[0]["path"], self.path)
        self.assertFalse(games[0]["has_spice_exe"])
        self.assertEqual(config.load_registry()[0].name, "Other")

    def test_app_window_and_fallbacks(self):
        url = "http://127.0.0.1:1234/"
        with (mock.patch.object(web_gui.shutil, "which") as which, mock.patch.object(sp, "Popen") as popen,
              mock.patch.object(web_gui.webbrowser, "open", return_value=True) as fallback):
            which.side_effect = lambda name: "/bin/" + name if name in ("brave", "xdg-open") else None
            self.assertTrue(web_gui.open_ui_window(url))
            popen.assert_called_once_with(["/bin/brave", "--app=" + url, "--new-window"],
                                          stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL, start_new_session=True)
            popen.side_effect = [OSError(), mock.Mock()]
            self.assertTrue(web_gui.open_ui_window(url))
            self.assertEqual(popen.call_args.args[0], ["/bin/xdg-open", url])
            fallback.assert_not_called()
            which.side_effect = None
            which.return_value = None
            self.assertTrue(web_gui.open_ui_window(url))
            fallback.assert_called_once_with(url)
