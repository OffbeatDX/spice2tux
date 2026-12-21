"""Loopback-only desktop launcher. All game launches go through the normal CLI."""
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shlex
import shutil
import subprocess as sp
import sys
import threading
from urllib.parse import parse_qs
import webbrowser

from . import __main__ as cli
from . import config, display, game, pcsc

try:
    from . import runtime_setup
except ImportError:
    runtime_setup = None

try:
    from . import diagnostics
except ImportError:
    diagnostics = None

try:
    from . import shortcuts
except ImportError:
    shortcuts = None


LAUNCHER_BIN = Path(__file__).resolve().parents[2] / "bin/spice2tux"
MAX_BODY = 64 * 1024
BROWSERS = (
    "chromium", "chromium-browser", "google-chrome", "google-chrome-stable",
    "brave", "brave-browser", "vivaldi", "microsoft-edge",
)


class RequestError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def capabilities() -> dict:
    return {
        "can_install_dxvk": runtime_setup is not None,
        "can_install_directx": runtime_setup is not None,
        "can_fix_card_reader": diagnostics is not None,
        "can_diagnostics": diagnostics is not None,
        "can_shortcuts": shortcuts is not None,
    }


def _path(value: object) -> Path:
    if not isinstance(value, str) or not value or "\0" in value:
        raise ValueError("Choose a folder first.")
    return Path(value).expanduser().resolve()


def _outside_games(*destinations: Path, game_dir: Path | None = None) -> None:
    games = {Path(entry.path).resolve() for entry in config.load_registry()}
    if game_dir:
        games.add(game_dir)
    for dest in destinations:
        resolved = dest.resolve()
        if any(resolved.is_relative_to(folder) for folder in games):
            raise ValueError(f"Keep Linux data outside game folders. Check the location of {dest}.")


def _pick_folder() -> dict:
    for program, args in (("kdialog", ["--getexistingdirectory"]),
                          ("zenity", ["--file-selection", "--directory"])):
        if executable := shutil.which(program):
            try:
                result = sp.run([executable, *args], capture_output=True, text=True)
            except OSError:
                continue
            if result.returncode == 0:
                return {"path": result.stdout.rstrip("\n")}
            if result.returncode == 1:  # Cancel
                return {"path": ""}
    return {"unsupported": True}


def _list_folders(folder: Path) -> dict:
    dirs = []
    for child in folder.iterdir():
        try:
            if child.is_dir():
                has_spice = any((child / exe).is_file() for exe in ("spice64.exe", "spice.exe"))
                dirs.append({"name": child.name, "path": str(child), "has_spice": has_spice})
        except OSError:
            continue  # Inaccessible mount or broken link
    dirs.sort(key=lambda item: item["name"].casefold())
    return {"path": str(folder), "parent": str(folder.parent), "dirs": dirs}


def _edit_config(saved: config.GameConfig, changes: dict) -> None:
    for key, value in changes.items():
        # Preserve CLI overrides without exposing a way to choose a host executable over HTTP.
        if key not in vars(saved) or (key in ("wine", "exe") and value != getattr(saved, key)):
            raise ValueError(f"Unsupported setting: {key}")
        if key == "extra_spice_args":
            if isinstance(value, str):
                value = shlex.split(value)
            if not isinstance(value, list) or not all(isinstance(s, str) and "\0" not in s for s in value):
                raise ValueError("Extra Spice2x flags must be text or a list of strings.")
        elif (not isinstance(value, type(getattr(saved, key)))
              or isinstance(value, str) and "\0" in value
              or key in config._CHOICES and value not in config._CHOICES[key]):
            raise ValueError(f"Invalid value for {key}")
        setattr(saved, key, value)


def _game_data(entry: config.GameEntry) -> dict:
    folder = Path(entry.path)
    saved = config.load_game_config(config.game_state_dir(folder))
    title = game.GAMES.get(entry.model)
    return {
        **asdict(entry), "config": asdict(saved),
        "title": title.display_name if title else entry.model,
        "has_spice_exe": (folder / (saved.exe or "spice64.exe")).is_file(),
        "flags": shlex.join(saved.extra_spice_args),
    }


def _register(folder: Path, changes: dict | None = None) -> dict:
    if not folder.is_dir():
        raise ValueError(f"Game directory not found: {folder}")
    state_dir = config.game_state_dir(folder)
    _outside_games(config.data_root(), state_dir, game_dir=folder)
    saved = config.load_game_config(state_dir)
    if changes is not None:
        _edit_config(saved, changes)
    prefix, _ = cli.choose_prefix({}, state_dir)
    info = game.resolve_game(folder, prefix, saved.extra_spice_args)
    name = saved.name
    if changes is not None:
        if "name" in changes and not name:
            title = game.GAMES.get(info.model)
            name = title.display_name if title else folder.name
        config.save_game_config(state_dir, saved)
    entries = config.register_game(folder, name, info.model, info.profile)
    return _game_data(next(entry for entry in entries if entry.path == str(folder)))


def _check(folder: Path) -> dict:
    state_dir = config.game_state_dir(folder)
    saved = config.load_game_config(state_dir)
    opts = cli.merge_config_opts(saved, {})
    prefix, source = cli.choose_prefix(opts, state_dir)
    info = game.resolve_game(folder, prefix, saved.extra_spice_args)
    runtime = config.runtime_dir()
    wine = saved.wine or os.getenv("SPICE2X_WINE")
    if runtime_setup is not None:
        wine, _ = runtime_setup.select_wine(wine, runtime)
    report, ok = cli.check_setup(
        folder, saved.exe or "spice64.exe", runtime, state_dir, info,
        os.path.expanduser(wine or "wine"), prefix, source, display.list_monitors(),
        opts, config.buffer_prefs(state_dir, info.profile, opts),
    )
    support = diagnostics.build_support_report(report, state_dir / "logs/launcher.log") if diagnostics else ""
    lines = report.splitlines()
    summary = next(
        (line[6:] for line in lines if line.startswith("Fix   ")),
        next(
            (f"Basic checks passed. Note: {line[6:]}" for line in lines if line.startswith("Note  ")),
            "Basic checks passed." if ok else "See the full report for details.",
        ),
    )
    return {"ok": ok, "report": report, "support_report": support, "summary": summary}


def _action(action: str, data: dict) -> dict:
    if action in ("install-dxvk", "install-directx"):
        if runtime_setup is None:
            raise RequestError(501, "Runtime installation is unavailable in this build.")
        runtime = config.runtime_dir()
        _outside_games(runtime / "dxvk", runtime / "directx")
        if action == "install-dxvk":
            runtime_setup.install_dxvk(runtime)
            return {"ok": True, "message": "DXVK installed."}
        runtime_setup.install_directx(runtime)
        return {"ok": True, "message": "DirectX installed."}
    if action == "fix-card-reader":
        if diagnostics is None:
            raise RequestError(501, "Card reader repair is unavailable in this build.")
        ok, message = diagnostics.apply_card_reader_fix(pcsc.inspect())
        return {"ok": ok, "message": message}
    if action in ("create-shortcut", "add-to-steam"):
        if shortcuts is None:
            raise RequestError(501, "Shortcuts are unavailable in this build.")
        folder = _path(data.get("path"))
        entry = config.find_registered_game(str(folder))
        if not entry or not folder.is_dir():
            raise ValueError("Select an existing game from your library.")
        if action == "create-shortcut":
            copy = data.get("desktop_copy", False)
            if not isinstance(copy, bool):
                raise ValueError("Invalid desktop copy option.")
            shortcuts.create_desktop_shortcut(folder, entry.name, LAUNCHER_BIN, desktop_copy=copy)
            if copy and (Path.home() / "Desktop").is_dir():
                return {"ok": True, "message": "Shortcut added to your Applications menu and Desktop."}
            return {"ok": True, "message": "Shortcut added to your Applications menu."}
        if shortcuts.is_steam_running():
            return {"ok": False, "message": shortcuts.STEAM_RUNNING_MESSAGE}
        shortcuts.add_to_steam(folder, entry.name, LAUNCHER_BIN, check_running=False)
        return {"ok": True, "message": "Shortcut saved. Start Steam to see it in your library."}
    raise RequestError(404, "Unknown action.")


def _log_tail(folder: Path) -> str:
    path = config.game_state_dir(folder) / "logs/launcher.log"
    if not path.is_file():
        return ""
    # Seek from the end so polling doesn't read a multi-megabyte log on each refresh.
    with path.open("rb") as log:
        pos = log.seek(0, os.SEEK_END)
        chunks = []
        lines = 0
        while pos and lines <= 100:
            size = min(pos, 8192)
            pos -= size
            log.seek(pos)
            chunk = log.read(size)
            lines += chunk.count(b"\n")
            chunks.append(chunk)
    return b"\n".join(b"".join(reversed(chunks)).splitlines()[-100:]).decode("utf-8", "replace")


class LauncherState:
    def __init__(self, initial_game: Path | None = None):
        self.token = secrets.token_urlsafe(24)
        self.lock = threading.Lock()
        self.processes: dict[Path, sp.Popen] = {}
        self.initial_game = initial_game.resolve() if initial_game else None
        if self.initial_game:
            _register(self.initial_game)

    def state(self) -> dict:
        entries = config.load_registry()
        if self.initial_game:
            entries.sort(key=lambda entry: entry.path != str(self.initial_game))
        monitors = [
            {"name": name, "width": m.width, "height": m.height, "refresh_hz": m.refresh_hz}
            for name, m in display.list_monitors().items()
        ]
        with self.lock:
            running = [str(path) for path, proc in self.processes.items() if proc.poll() is None]
        return {
            "version": cli.app_version(), "capabilities": capabilities(),
            "games": [_game_data(entry) for entry in entries], "monitors": monitors, "running": running,
        }

    def log(self, folder: Path) -> dict:
        with self.lock:
            proc = self.processes.get(folder)
            code = proc.poll() if proc else None
        return {"log": _log_tail(folder), "running": proc is not None and code is None, "exit_code": code}

    def _launch(self, folder: Path, mode: str) -> dict:
        if mode not in ("play", "cfg"):
            raise ValueError("Choose play or cfg.")
        if not folder.is_dir():
            raise ValueError(f"Game directory not found: {folder}")
        state = config.game_state_dir(folder)
        prefix, _ = cli.choose_prefix({}, state)
        _outside_games(config.data_root(), state, state / "logs/launcher.log", state / "launch.lock",
                       prefix, prefix / "drive_c/windows/system32", config.runtime_dir() / "directx",
                       game_dir=folder)
        cmd = [sys.executable, str(LAUNCHER_BIN), "--game", str(folder)]
        if mode == "cfg":
            cmd.extend(["--", "-cfg"])
        proc = sp.Popen(cmd, stdin=sp.DEVNULL, start_new_session=True)
        self.processes[folder] = proc
        threading.Thread(target=proc.wait, daemon=True).start()
        return {"running": True}

    def post(self, route: str, data: dict) -> dict:
        if route.startswith("/api/actions/"):
            return _action(route.removeprefix("/api/actions/"), data)
        if route == "/api/games/pick-folder":
            return _pick_folder()
        if route not in ("/api/games/add", "/api/games/config", "/api/games/remove",
                         "/api/games/check", "/api/games/launch", "/api/games/stop"):
            raise RequestError(404, "Unknown endpoint.")
        folder = _path(data.get("path"))
        if route == "/api/games/check":
            return _check(folder)
        # Serialize registry read/modify/write operations and the running check + spawn.
        with self.lock:
            if route == "/api/games/add":
                return _register(folder)
            if route == "/api/games/config":
                if not isinstance(data.get("config"), dict):
                    raise ValueError("Expected a settings object.")
                return _register(folder, data["config"])
            proc = self.processes.get(folder)
            running = proc is not None and proc.poll() is None
            if route == "/api/games/stop":
                if running:
                    # The CLI handles SIGTERM, stops Wine and restores the display.
                    proc.terminate()
                return {"ok": True}
            if running:
                raise RequestError(409, "This game is already running.")
            if route == "/api/games/remove":
                _outside_games(config.data_root(), game_dir=folder)
                self.processes.pop(folder, None)
                return {"removed": config.remove_game(folder)}
            return self._launch(folder, data.get("mode", "play"))


class LauncherServer(ThreadingHTTPServer):
    def __init__(self, initial_game: Path | None = None):
        self.state = LauncherState(initial_game)
        super().__init__(("127.0.0.1", 0), LauncherHandler)
        self.host = f"127.0.0.1:{self.server_port}"


class LauncherHandler(BaseHTTPRequestHandler):
    server: LauncherServer
    timeout = 15

    def log_message(self, fmt, *args):
        pass  # Keep local paths and query strings out of the terminal.

    def end_headers(self):
        self.send_header("X-Frame-Options", "DENY")
        script = f"'nonce-{self.nonce}'" if hasattr(self, "nonce") else "'none'"
        self.send_header("Content-Security-Policy", "default-src 'self' 'unsafe-inline'; connect-src 'self'; "
                         f"script-src {script}; "
                         "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'none'")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def _send(self, status: int, content_type: str, body: bytes):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, data: dict, status: int = 200):
        self._send(status, "application/json", json.dumps(data).encode())

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        host = self.server.host
        if (self.headers.get_all("Host") != [host] or
                self.headers.get_all("Origin", []) not in ([], [f"http://{host}"])):
            self._json({"error": "Invalid host or origin."}, 403)
            return False
        self.route, _, self.query = self.path.partition("?")
        if self.route.startswith("/api/"):
            tokens = self.headers.get_all("X-Spice2Tux-Token", [])
            if len(tokens) != 1 or not secrets.compare_digest(tokens[0].encode(), self.server.state.token.encode()):
                self._json({"error": "Invalid session token."}, 403)
                return False
        lengths = self.headers.get_all("Content-Length", ["0"])
        if ("Transfer-Encoding" in self.headers or len(lengths) != 1 or not lengths[0].isascii()
                or not lengths[0].isdigit()):
            self._json({"error": "Invalid body length."}, 400)
            return False
        if len(lengths[0]) > 10 or int(lengths[0]) > MAX_BODY:
            self._json({"error": "Request too large."}, 413)
            return False
        self.length = int(lengths[0])
        return True

    def _get(self) -> dict:
        if self.route == "/api/state":
            return self.server.state.state()
        query = parse_qs(self.query)
        path = query.get("path", [None])[0]
        if self.route == "/api/fs/list":
            return _list_folders(_path(path) if path else Path.home())
        if self.route == "/api/games/log":
            return self.server.state.log(_path(path))
        raise RequestError(404, "Unknown endpoint.")

    def _post(self) -> dict:
        data = json.loads(self.rfile.read(self.length).decode("utf-8")) if self.length else {}
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object.")
        if self.route == "/api/shutdown":
            return {"ok": True}
        return self.server.state.post(self.route, data)

    def _handle(self):
        try:
            if self.command == "GET" and self.route == "/favicon.svg":
                icon = Path(__file__).resolve().parents[2] / "assets/spice2tux.svg"
                if icon.is_file():
                    self._send(200, "image/svg+xml", icon.read_bytes())
                    return
                raise RequestError(404, "Icon not found.")
            if self.command == "GET" and self.route == "/":
                page = Path(__file__).with_name("gui_app.html").read_text(encoding="utf-8")
                self.nonce = secrets.token_urlsafe(18)
                page = page.replace("__SPICE2TUX_NONCE__", self.nonce)
                page = page.replace("__SPICE2TUX_TOKEN__", json.dumps(self.server.state.token))
                self._send(200, "text/html; charset=utf-8", page.encode())
                return
            self._json(self._get() if self.command == "GET" else self._post())
            if self.route == "/api/shutdown":
                self.server.shutdown()  # Send the response before the main thread exits.
        except RequestError as err:
            self._json({"error": str(err)}, err.status)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (ValueError, RecursionError, FileNotFoundError, NotADirectoryError) as err:
            self._json({"error": str(err)}, 400)
        except (OSError, RuntimeError, sp.SubprocessError) as err:
            self._json({"error": str(err)}, 500)

    do_GET = do_POST = _handle


def open_ui_window(url: str) -> bool:
    for program in (*BROWSERS, "xdg-open"):
        browser = shutil.which(program)
        if not browser:
            continue
        args = [url] if program == "xdg-open" else [f"--app={url}", "--new-window"]
        try:
            proc = sp.Popen([browser, *args], stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL,
                            start_new_session=True)
        except OSError:
            continue
        threading.Thread(target=proc.wait, daemon=True).start()
        return True
    try:
        return webbrowser.open(url)
    except (OSError, webbrowser.Error):
        return False


def serve_gui(*, open_browser: bool = True, initial_game: Path | None = None) -> int:
    with LauncherServer(initial_game) as server:
        url = f"http://{server.host}/"
        print(f"Spice2Tux: {url}", flush=True)
        if open_browser:
            threading.Thread(target=open_ui_window, args=(url,), daemon=True).start()
        try:
            server.serve_forever(poll_interval=0.1)
        except KeyboardInterrupt:
            pass
    return 0
