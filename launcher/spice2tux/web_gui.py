"""Loopback-only desktop launcher. All game launches go through the normal CLI."""
from dataclasses import asdict, replace
from functools import lru_cache
import contextlib
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import select
import shlex
import shutil
import subprocess as sp
import sys
import threading
import time
from urllib.parse import parse_qs
import webbrowser
import xml.etree.ElementTree as ET

from . import __main__ as cli
from . import amdgpu, audio, audio_health, config, display, game, hooks, lights, logs, pcsc, privacy, setups, updates
from .versions import is_automatic_name, version_name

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
HINTS = ("configure", "import", "lights")  # The ones a player can close for good.
# Long enough for a page reload to reconnect.
WINDOW_GRACE = 5.0
BROWSERS = (
    "chromium", "chromium-browser", "google-chrome", "google-chrome-stable",
    "brave", "brave-browser", "vivaldi", "microsoft-edge",
)


class RequestError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class DifferentGame(ValueError):
    """A folder doesn't have the saved game that was expected there."""


def capabilities() -> dict:
    return {
        "can_install_spice2x": runtime_setup is not None,
        "can_install_nvidia_stubs": runtime_setup is not None,
        "can_install_dxvk": runtime_setup is not None,
        "can_install_directx": runtime_setup is not None,
        "can_install_lavfilters": runtime_setup is not None,
        "can_fix_card_reader": diagnostics is not None,
        "can_fix_lights": diagnostics is not None,
        "can_diagnostics": diagnostics is not None,
        "can_choose_wine": runtime_setup is not None,
        "can_shortcuts": shortcuts is not None,
    }


def _path(value: object, *, saved: bool = True) -> Path:
    """A folder from the page. `saved` is for a game in the library, and False for a folder someone picked."""
    if not isinstance(value, str) or not value or "\0" in value:
        raise ValueError("Choose a game folder.")
    try:
        resolved = Path(value).expanduser().resolve()
    except (OSError, RuntimeError) as err:
        raise ValueError("Choose a valid game folder.") from err
    # There may be a link in a saved game's old place now. Following it would lose track of the game.
    if saved and str(resolved) != value and any(entry.path == value for entry in config.load_registry()):
        return Path(value)
    return resolved


def _outside_games(*destinations: Path, game_dir: Path | None = None) -> None:
    games = {Path(entry.path).resolve() for entry in config.load_registry()}
    if game_dir:
        games.add(game_dir)
    for dest in destinations:
        resolved = dest.resolve()
        if any(resolved.is_relative_to(folder) for folder in games):
            raise ValueError(f"Keep launcher files outside game folders. Check the location of {dest}.")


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


def _start_dir(start: str = "") -> Path:
    if start and (candidate := hooks.script_path(start)):
        try:
            if candidate.is_dir():
                return candidate
            if candidate.parent.is_dir():
                return candidate.parent
        except OSError:
            pass
    return Path.home()


def _pick_file(start: str = "") -> dict:
    folder = _start_dir(start)
    for program, args in (("kdialog", ["--getopenfilename", str(folder)]),
                          ("zenity", ["--file-selection", f"--filename={folder}/"]),
                          ("qarma", ["--file-selection", f"--filename={folder}/"])):
        if executable := shutil.which(program):
            try:
                result = sp.run([executable, *args], capture_output=True, text=True)
            except OSError:
                continue
            if result.returncode == 0:
                return {"path": result.stdout.rstrip("\n")}
            if result.returncode == 1:  # Cancel
                return {"path": ""}
    return {"unsupported": True, "start": str(folder)}


def _list_files(folder: Path) -> dict:
    if folder.is_file():
        return {"file": str(folder)}
    dirs, files = [], []
    for child in folder.iterdir():
        try:
            if child.is_dir():
                dirs.append({"name": child.name, "path": str(child)})
            elif child.is_file():
                files.append({"name": child.name, "path": str(child), "executable": os.access(child, os.X_OK)})
        except OSError:
            continue  # Inaccessible mount or broken link
    key = lambda item: (item["name"].startswith("."), item["name"].casefold())
    dirs.sort(key=key)
    files.sort(key=key)
    return {"path": str(folder), "parent": str(folder.parent), "dirs": dirs, "files": files}


def _list_folders(folder: Path) -> dict:
    library = {entry.path for entry in config.load_registry()}

    def describe(path: Path) -> dict:
        detected = game.detect_game_data(path)
        return {
            "path": str(path),
            "has_spice": any((path / exe).is_file() for exe in ("spice64.exe", "spice.exe")),
            "has_game_data": detected is not None,
            "detected_title": version_name(detected.title, game.date_code(path)) if detected else "",
            "in_library": str(path.resolve()) in library,
        }

    dirs = []
    for child in folder.iterdir():
        try:
            if child.is_dir():
                dirs.append({"name": child.name, **describe(child)})
        except OSError:
            continue  # Inaccessible mount or broken link
    dirs.sort(key=lambda item: item["name"].casefold())
    return {**describe(folder), "parent": str(folder.parent), "dirs": dirs}


def _wine_paths() -> list[str]:
    if runtime_setup is None:
        return []
    return [str(r.path) for r in runtime_setup.discover_wine_runners(config.runtime_dir()) if r.runs]


def _wine_versions(folder: Path) -> dict:
    """The Wine versions a game can use, including one saved with --wine that a scan doesn't find."""
    if runtime_setup is None:
        raise RequestError(501, "This version of Spice2Tux can’t look for Wine versions.")
    _require_registered_game(folder, status=404)
    runners = [r for r in runtime_setup.discover_wine_runners(config.runtime_dir()) if r.runs]
    versions = [{"path": str(r.path), "name": r.name, "version": r.version_text.removeprefix("wine-"),
                 "source": r.source, "missing": False} for r in runners]
    labels = {v["path"]: v for v in versions}
    saved = config.load_game_config(config.game_state_dir(folder)).wine
    if saved and saved not in labels:
        found = shutil.which(os.path.expanduser(saved))
        version = runtime_setup.wine_version(found) if found else ""
        versions.append({"path": saved, "name": saved, "version": version.removeprefix("wine-"),
                         "source": "", "missing": not found})
    automatic = os.getenv("SPICE2X_WINE") or runtime_setup.pick_wine(runners)[0]
    return {"versions": versions, "automatic": labels.get(automatic, {"name": automatic, "version": ""})}


def _prefix(state_dir: Path, saved: config.GameConfig) -> Path:
    return cli.choose_prefix({"wine-prefix": saved.wine_prefix}, state_dir)[0]


def _edit_config(saved: config.GameConfig, changes: dict) -> None:
    for key, value in changes.items():
        # Preserve CLI overrides without exposing a way to choose a game binary or prefix folder over HTTP.
        # The launcher may only pick a Wine version that it found itself.
        if (key not in vars(saved)
                or key in ("exe", "wine_prefix") and value != getattr(saved, key)
                or key == "wine" and value not in ("", saved.wine) and value not in _wine_paths()):
            raise ValueError(f"You can’t change {key} in the launcher.")
        if key == "extra_spice_args":
            if isinstance(value, str):
                try:
                    value = shlex.split(value)
                except ValueError as err:
                    raise ValueError("Check the quotes and backslashes in Extra spice2x flags.") from err
            if not isinstance(value, list) or not all(isinstance(s, str) and "\0" not in s for s in value):
                raise ValueError("Enter spice2x flags as text, separated by spaces.")
        elif key in ("pre_launch", "post_exit"):
            if not isinstance(value, str) or "\0" in value:
                raise ValueError(f"Check the value for {key.replace('_', ' ')}.")
            value = value.strip()
            # A saved script can be on a drive that isn't connected. That shouldn't block other changes.
            if value and value != getattr(saved, key):
                hooks.parse_command(value, hooks.LABELS[key.replace("_", "-")])
        elif (not isinstance(value, type(getattr(saved, key)))
              or isinstance(value, str) and "\0" in value
              or key in config._CHOICES and value not in config._CHOICES[key]):
            raise ValueError(f"Check the value for {key.replace('_', ' ')}.")
        setattr(saved, key, value)


def _state_file(path: Path, folder: Path, *roots: Path) -> bool:
    # A -cfgpath override or a Wine symlink can lead back into the game directory.
    try:
        resolved = path.resolve()
        return (not resolved.is_relative_to(folder) and any(resolved.is_relative_to(root) for root in roots)
                and resolved.is_file())
    except (OSError, RuntimeError):
        return False


def _has_spicecfg(folder: Path, state_dir: Path, prefix: Path, model: str, args: list[str]) -> bool:
    opts = game.parse_spice_args(args)
    path = game.spicecfg_path(folder, prefix, opts.get("cfgpath"))
    if not _state_file(path, folder, prefix, state_dir.resolve()):
        return False
    try:
        title = game.settings_name(model)
        if not title:
            return path.stat().st_size > 0
        # A shared prefix may contain settings for other titles, or only bindings.
        root = game.read_spicecfg(path)
        return any(node.get("name") == title for node in root.findall("game"))
    except (OSError, ET.ParseError, ValueError, LookupError):
        return False


def _game_data(entry: config.GameEntry, info: game.GameInfo | None = None) -> dict:
    folder = Path(entry.path)
    state_dir = config.game_state_dir(folder)
    saved = config.load_game_config(state_dir)
    prefix = _prefix(state_dir, saved)
    if info is None:
        info = game.resolve_game(folder, prefix, saved.extra_spice_args)
    detected = game.detect_game_data(folder)
    date = game.date_code(folder, prefix, info.options)
    buffers = config.buffer_prefs(state_dir, info.profile, {})
    has_spicecfg = _has_spicecfg(folder, state_dir, prefix, entry.model, saved.extra_spice_args)
    return {
        **asdict(entry), "config": asdict(saved),
        "series": game.series(entry.model),
        "has_setup": (has_spicecfg or replace(saved, name="", wine_prefix="") != config.GameConfig()
                      or any((state_dir / name).is_file() for name in config.SIZES)),
        "folder_missing": config.is_missing(folder),
        "has_spice_exe": (folder / (saved.exe or (detected.spice_exe if detected else "spice64.exe"))).is_file(),
        "has_game_data": detected is not None,
        "detected_title": version_name(detected.title, date) if detected else "",
        "date_code": date,
        "detected_arch": detected.arch if detected else "",
        "detected_spice_exe": detected.spice_exe if detected else "",
        "default_audio_buffer": buffers["asio-buffer"].requested if "asio-buffer" in buffers else "",
        "auto_audio": audio.automatic_backend(info.profile, info.options, config.runtime_dir()),
        "audio_advice": (audio_health.advice_with_frames(state_dir, info.profile, saved)
                         if audio.use_bridge(saved.audio, info.options) else None),
        "auto_refresh": info.refresh_hz,
        "refresh_by_mode": info.in_tdj.refresh_hz != info.refresh_hz,
        "has_subscreen": info.in_tdj.has_subscreen,
        "subscreen_by_mode": info.in_tdj.has_subscreen != info.has_subscreen,
        "has_prefix": _state_file(prefix / "user.reg", folder, prefix),
        "has_spicecfg": has_spicecfg,
        "has_backups": any((state_dir / setups.BACKUPS).glob("*.zip")),
        "hidden_hints": config.hidden_hints(state_dir),
        "flags": shlex.join(saved.extra_spice_args),
    }


def _require_registered_game(folder: Path, *, status: int = 400) -> None:
    if not any(entry.path == str(folder) for entry in config.load_registry()):
        raise RequestError(status, "Select a game from your library.")


def _file_version(path: Path) -> tuple[int, ...] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


@lru_cache(maxsize=32)
def _watch_targets(folder: Path, state_dir: Path, _registry_version,
                   _config_version) -> tuple[config.GameConfig, dict[str, str]]:
    # Resolve membership and overrides only when the launcher's JSON files change.
    # Atomic replacement changes the inode even if two writes have the same timestamp.
    _require_registered_game(folder, status=404)
    saved = config.load_game_config(state_dir)
    return saved, game.parse_spice_args(saved.extra_spice_args)


def _fingerprint(folder: Path) -> str:
    """Sample setup metadata without reading game files or running setup probes."""
    state_dir = config.game_state_dir(folder)
    saved, options = _watch_targets(folder, state_dir, _file_version(config.data_root() / "games.json"),
                                    _file_version(state_dir / "config.json"))
    prefix = _prefix(state_dir, saved)
    runtime = config.runtime_dir()
    directories = (folder, folder / "modules", folder / "prop", runtime / "directx", runtime / "lavfilters",
                   runtime / "stubs64")
    files = [
        folder / "spice64.exe", folder / "spice.exe", folder / "d3d9.dll",
        prefix / "user.reg", prefix / "system.reg", game.spicecfg_path(folder, prefix, options.get("cfgpath")),
        state_dir / "config.json", state_dir / lights.REQUEST, *(state_dir / name for name in ("audio.json", *config.SIZES)),
        runtime / "dxvk/d3d9.dll", runtime / "dxvk/d3d11.dll",
    ]
    if saved.exe:
        files.append(folder / saved.exe)
    # Updates can change the model and date code without touching the folder itself.
    files += [folder / "prop" / name for name in (*game.EA3_NAMES, "ea3-ident.xml", "bootstrap.xml")]
    files += [game.resolve_wine_path(folder, prefix, options[key]) for key in ("e", "b") if options.get(key)]

    def stamp(path: Path, *, directory: bool = False) -> int | tuple[int, int] | None:
        try:
            stat = path.stat()
        except OSError:
            return None
        return stat.st_mtime_ns if directory else (stat.st_mtime_ns, stat.st_size)

    markers = ([stamp(path, directory=True) for path in directories],
               [stamp(path) for path in files],
               # Unlike stamp, this also changes after chmod +x.
               [_file_version(path) for script in (saved.pre_launch, saved.post_exit)
                if script and (path := hooks.script_path(script))],
               pcsc.default_socket().is_socket(), _hidraw_devices())
    return hashlib.blake2s(repr(markers).encode()).hexdigest()


def _hidraw_devices() -> list[tuple[str, int]]:
    """Change when a controller is plugged in, or when its permissions do."""
    try:
        return sorted((node.name, node.stat().st_ctime_ns) for node in lights.DEV.glob("hidraw*"))
    except OSError:
        return []


def turn_on_lights(folder: Path, approved: list[str] | None = None, *,
                   lock: contextlib.AbstractContextManager | None = None) -> tuple[bool, str, dict | None]:
    """Get access to the controller, then use its lights in this game even if its controls need a new setup.

    `lock` is the launcher's, for a game that has to be in the library still once access is granted.
    """
    controllers = lights.find()
    ok, message = diagnostics.apply_lights_fix(controllers, approved)
    if not ok:
        return False, message, None
    with lock or contextlib.nullcontext():
        if lock:
            _require_registered_game(folder, status=404)
        state_dir = config.game_state_dir(folder)
        saved = config.load_game_config(state_dir)
        prefix = _prefix(state_dir, saved)
        settings = game.spicecfg_path(folder, prefix, game.parse_spice_args(saved.extra_spice_args).get("cfgpath"))
        off = lights.turned_off(state_dir)
        ready = lights.requested(state_dir) - lights.new_setups(state_dir)  # Controls that came with their lights.
        if reset := {c.id for c in controllers
                     if c.id not in ready and lights.loses_controls(c, prefix, settings, off)}:
            lights.request(state_dir, lights.requested(state_dir) | reset, off - reset,
                           lights.new_setups(state_dir) | reset)
            message = "Your lights are ready. Now set up your controls again in spicecfg, and choose what lights up under Lights."
        return True, message, _register(folder)


def _register(folder: Path, changes: dict | None = None, *, refresh: bool = False) -> dict:
    if refresh:
        _require_registered_game(folder, status=404)
    if config.is_missing(folder):
        raise ValueError(f"Can’t find the game folder at {folder}.")
    state_dir = config.game_state_dir(folder)
    _outside_games(config.data_root(), state_dir, game_dir=folder)
    saved = config.load_game_config(state_dir)
    if changes is not None:
        _edit_config(saved, changes)
    prefix = _prefix(state_dir, saved)
    info = game.resolve_game(folder, prefix, saved.extra_spice_args)
    # On refresh, register_game preserves the library label and skips unchanged entries.
    name = "" if refresh else saved.name
    if changes is not None:
        config.save_game_config(state_dir, saved)
        audio_health.settings_changed(state_dir, info.profile, saved)
        if "name" in changes and not name:
            name = config.automatic_name(folder, info.model)
    config.register_game(folder, name, info.model, info.profile)
    return _game_data(next(entry for entry in config.name_games(only=folder) if entry.path == str(folder)), info)


def _check(folder: Path, *, share: bool = False) -> dict:
    """Whether a game is ready to play. `share` adds the setup and logs to send when asking for help."""
    state_dir = config.game_state_dir(folder)
    saved = config.load_game_config(state_dir)
    opts = cli.merge_config_opts(saved, {})
    prefix, source = cli.choose_prefix(opts, state_dir)
    info = game.resolve_game(folder, prefix, saved.extra_spice_args)
    runtime = config.runtime_dir()
    wine = saved.wine or os.getenv("SPICE2X_WINE")
    if runtime_setup is not None:
        wine, _ = runtime_setup.select_wine(wine, runtime)
    report, ok, checks = cli.inspect_setup(
        folder, saved.exe or game.default_exe(folder), runtime, state_dir, info,
        os.path.expanduser(wine or "wine"), prefix, source, display.list_monitors(),
        opts, config.buffer_prefs(state_dir, info.profile, opts),
    )
    result = {"ok": ok, "report": report, "summary": checks.summary, "status": checks.status, "items": checks.items}
    if share:
        result["support_report"], result["support_logs"] = diagnostics.support_sections(
            report, logs.log_path(state_dir), failed_log=logs.last_failed(state_dir),
            private=privacy.configured(info))
    return result


def save_diagnostics(folder: Path, text: str) -> Path:
    """Save a report in a folder of its own, away from the logs, which still have private details."""
    path = config.game_state_dir(folder) / "diagnostics" / "spice2tux-diagnostics.txt"
    _outside_games(path, game_dir=folder)
    config._atomic_write(path, text.rstrip() + "\n")
    return path


def _locate(old: Path, new: Path) -> tuple[dict, str]:
    """Point a missing game at its folder's new place. Returns the game, and what's left to do for Steam."""
    entry = next((entry for entry in config.load_registry() if entry.path == str(old)), None)
    if entry is None:
        raise RequestError(404, "Select a game from your library.")
    if not config.is_missing(old):
        raise ValueError(f"{entry.name} is still in {old}. To add another copy, use Add Game.")
    if new.name.casefold() == "modules" and game.detect_game_data(new.parent):
        new = new.parent
    if any(other.path == str(new) for other in config.load_registry()):
        raise ValueError("That folder is already in your library. Remove it from the library first, then try again.")
    if not new.is_dir() or not (detected := game.detect_game_data(new)):
        raise DifferentGame(f"There’s no game in {new}. Choose the folder that contains modules or the game’s DLL files.")
    state_dir = config.game_state_dir(old)
    saved = config.load_game_config(state_dir)
    prefix = _prefix(state_dir, saved)
    # A config file outside the folder says nothing about what's in it, unless the folder has none of its own.
    info = game.resolve_game(new, prefix, config.follow_move(saved, old, new).extra_spice_args)
    own = game.read_identity(new, prefix, None)[0]
    ea3 = info.options.get("e")
    inside = not ea3 or game.resolve_wine_path(new, prefix, ea3).resolve().is_relative_to(new)
    model = info.model or own if inside else own or info.model
    # Some folders have no config at all, so compare what the game's DLL says too.
    known = game.GAMES.get(game.series(entry.model))
    titles = {title.display_name for title in game.GAMES.values()}
    if known:
        same = detected.title == known.display_name
    elif is_automatic_name(entry.name):
        same = entry.name.startswith(detected.title)
    else:
        same = not entry.model or own == entry.model or detected.title not in titles
    if not same:
        raise DifferentGame(f"That folder has {detected.title}, not {entry.name}.")
    if entry.model and model and model != entry.model:
        raise DifferentGame(
            f"That folder has a different version of {detected.title}. Use Add Game for it." if known
            else f"That folder has {detected.title}, but not the same one as {entry.name}. Use Add Game for it.")
    _outside_games(config.data_root(), config.game_state_dir(new), *([prefix] if saved.wine_prefix else []), game_dir=new)
    moved = config.move_game(old, new)
    problems = []
    # Older shortcuts may still open a folder from before the last move.
    for folder in map(Path, reversed(moved.moved_from)) if shortcuts is not None else ():
        try:
            shortcuts.move_desktop_shortcuts(folder, new)
        except (OSError, ValueError) as err:
            problems.append(f"Couldn’t update this game’s menu shortcut: {err}")
        try:
            shortcuts.move_steam_shortcuts(folder, new, LAUNCHER_BIN)
        except RuntimeError:  # Steam is open.
            problems.append("This game is also in Steam. Exit Steam, then add the game to Steam again to update it.")
        except (OSError, ValueError) as err:
            problems.append(f"Couldn’t update this game in Steam: {err}")
    steam = "\n".join(dict.fromkeys(problems))
    return _register(new, refresh=True), steam


def follow_link(folder: Path) -> Path:
    """Where a saved game is now, if it left a link in its old place. Its settings come along, like with Locate."""
    if not (entry := config.linked_game(folder)):
        return folder
    try:
        updated, _ = _locate(Path(entry.path), folder.resolve())
    except (RequestError, ValueError) as err:
        if config.linked_game(folder) is None:  # Another launch just moved it.
            return folder.resolve()
        if isinstance(err, DifferentGame):  # It gets its own settings.
            return folder
        raise
    print(f"{entry.name} is now in {updated['path']}. Its settings came with it.", file=sys.stderr)
    return Path(updated["path"])


def copy_setup(source: Path, target: Path, *, cards: bool = False,
               account: bool = True) -> tuple[dict, str, setups.Copied]:
    """Copy a setup between two installations. Also returns anything the player should know."""
    entries = {entry.path: entry for entry in config.load_registry()}
    old, new = entries.get(str(source)), entries.get(str(target))
    if not old or not new:
        raise RequestError(404, "Select a game from your library.")
    if old is new:
        raise ValueError("Choose two different games.")
    if config.is_missing(target):
        raise ValueError(f"Can’t find the game folder at {target}.")
    if not old.model or game.series(old.model) != game.series(new.model):
        raise ValueError(f"{old.name} and {new.name} are different games, so their controls and options don’t match.")
    state_dir = config.game_state_dir(target)
    _outside_games(config.data_root(), state_dir, state_dir / "prefix", game_dir=target)
    copied = setups.copy(old, new, cards=cards, account=account)
    notes = []
    if copied.skipped:
        notes.append(f"Settings from spicecfg weren’t copied, because {new.name} keeps them in a place you "
                     "chose yourself.")
    if copied.missing:
        notes.append(f"These files are only in the other game’s folder: {', '.join(copied.missing)}. Copy them to "
                     f"{target}, or remove them from your settings.")
    return _register(target, refresh=True), "\n\n".join(notes), copied


def _backed_up_game(folder: Path) -> config.GameEntry:
    entry = next((entry for entry in config.load_registry() if entry.path == str(folder)), None)
    if not entry:
        raise RequestError(404, "Select a game from your library.")
    return entry


def list_backups(folder: Path) -> list[dict]:
    """A game's backups, newest first, with what restoring each one would change."""
    entry = _backed_up_game(folder)
    found = []
    for backup in setups.backups(config.game_state_dir(folder)):
        change = setups.compare(entry, backup)
        found.append({"id": backup.id, "time": backup.time, "label": backup.label,
                      "reason": backup.reason, "source": backup.source, "changes": change.parts, "cards": change.cards})
    return found


def restore_setup(folder: Path, backup: str, *, cards: bool = False) -> tuple[dict, str, str]:
    """Returns the game, anything the player should know, and the backup that undoes this."""
    entry = _backed_up_game(folder)
    if config.is_missing(folder):
        raise ValueError(f"Can’t find the game folder at {folder}.")
    state_dir = config.game_state_dir(folder)
    _outside_games(config.data_root(), state_dir, state_dir / "prefix", game_dir=folder)
    change, undo = setups.restore(entry, backup, cards=cards)
    note = setups.left_alone(entry, change.saved)
    return _register(folder, refresh=True), note, undo


def _xdg_open(target: str) -> bool:
    """Open a folder or page in the desktop's own app for it."""
    if not (opener := shutil.which("xdg-open")):
        return False
    try:
        proc = sp.Popen([opener, target], stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL,
                        start_new_session=True)
    except OSError:
        return False
    try:
        return not proc.wait(timeout=3)
    except sp.TimeoutExpired:  # Some apps keep it running until their window closes.
        threading.Thread(target=proc.wait, daemon=True).start()
        return True


def _open_folder(folder: Path, contents: str = "The logs are") -> dict:
    """Show a folder in the desktop's file manager, or say where it is if that doesn't work."""
    if not folder.is_dir():
        return {"ok": False, "message": "No logs yet. Launch this game first."}
    if _xdg_open(str(folder)):
        return {"ok": True, "message": ""}
    return {"ok": False, "message": f"Couldn’t open a file manager. {contents} in {folder}"}


def _action(action: str, data: dict, lock: contextlib.AbstractContextManager | None = None) -> dict:
    if action in ("install-dxvk", "switch-dxvk", "install-directx", "install-lavfilters", "install-nvidia-stubs"):
        if runtime_setup is None:
            raise RequestError(501, "This version of Spice2Tux can’t install runtime components.")
        runtime = config.runtime_dir()
        if action == "install-nvidia-stubs":
            _outside_games(runtime / "stubs64")
            _, tag = runtime_setup.install_nvidia_stubs(runtime)
            return {"ok": True, "message": f"NVIDIA stubs installed (spice2x {tag})."}
        _outside_games(runtime / "dxvk", runtime / "directx", runtime / "lavfilters")
        if action == "install-dxvk":
            _, tag = runtime_setup.install_dxvk(runtime)
            return {"ok": True, "message": f"DXVK {tag.removeprefix('v')} installed."}
        if action == "switch-dxvk":
            version = runtime_setup.switch_dxvk(runtime)
            return {"ok": True, "message": f"Your games now use DXVK {version or 'from before the update'}."}
        if action == "install-lavfilters":
            runtime_setup.install_lavfilters(runtime)
            return {"ok": True, "message": "LAV Filters installed."}
        runtime_setup.install_directx(runtime)
        return {"ok": True, "message": "DirectX installed."}
    if action == "fix-card-reader":
        if diagnostics is None:
            raise RequestError(501, "This version of Spice2Tux can’t set up card readers.")
        ok, message = diagnostics.apply_card_reader_fix(pcsc.inspect(), data.get("approved") or [])
        if ok:
            message = "Card reader setup complete. Reconnect your reader if needed."
        return {"ok": ok, "message": message}
    if action == "fix-lights":
        if diagnostics is None:
            raise RequestError(501, "This version of Spice2Tux can’t set up controller lights.")
        folder = _path(data.get("path"))
        _require_registered_game(folder)
        ok, message, entry = turn_on_lights(folder, data.get("approved") or [], lock=lock)
        return {"ok": ok, "message": message} | ({"game": entry} if entry else {})
    if action in ("try-audio-advice", "dismiss-audio-advice"):
        folder = _path(data.get("path"))
        _require_registered_game(folder)
        if config.is_missing(folder):
            raise ValueError(f"Can’t find the folder {folder}")
        state_dir = config.game_state_dir(folder)
        _outside_games(state_dir, game_dir=folder)
        saved = config.load_game_config(state_dir)
        info = game.resolve_game(folder, _prefix(state_dir, saved), saved.extra_spice_args)
        change = audio_health.try_next if action == "try-audio-advice" else audio_health.dismiss
        if audio.use_bridge(saved.audio, info.options):
            change(state_dir, info.profile, saved)
        return {"ok": True}
    if action == "open-logs":
        folder = _path(data.get("path"))
        _require_registered_game(folder)
        return _open_folder(config.game_state_dir(folder) / "logs")
    if action == "open-game-folder":
        folder = _path(data.get("path"))
        _require_registered_game(folder)
        if config.is_missing(folder):
            raise ValueError(f"Can’t find the game folder at {folder}.")
        return _open_folder(folder, "The game is")
    if action in ("create-shortcut", "add-to-steam"):
        if shortcuts is None:
            raise RequestError(501, "This version of Spice2Tux can’t create shortcuts.")
        folder = _path(data.get("path"))
        entry = config.find_registered_game(str(folder))
        if not entry or not folder.is_dir():
            raise ValueError("Select a game from your library.")
        if action == "create-shortcut":
            place = data.get("place")
            if place not in ("menu", "desktop"):
                raise ValueError("Choose the applications menu or the desktop.")
            if place == "desktop" and not (Path.home() / "Desktop").is_dir():
                return {"ok": False, "message": f"There’s no desktop folder at {Path.home() / 'Desktop'}."}
            shortcuts.create_desktop_shortcut(folder, entry.name, LAUNCHER_BIN, menu=place == "menu",
                                              desktop_copy=place == "desktop")
            return {"ok": True, "message": "Added to your " +
                    ("applications menu." if place == "menu" else "desktop.")}
        if shortcuts.is_steam_running():
            return {"ok": False, "message": shortcuts.STEAM_RUNNING_MESSAGE}
        # Keep the name and options of an entry from before the game moved.
        if not sum([shortcuts.move_steam_shortcuts(Path(old), folder, LAUNCHER_BIN, check_running=False)
                    for old in entry.moved_from]):
            shortcuts.add_to_steam(folder, entry.name, LAUNCHER_BIN, check_running=False)
        return {"ok": True, "message": "Open Steam to see the game in your library."}
    raise RequestError(404, "Unknown action.")


def _log_tail(path: Path | None, *, hide: bool = False, private: set[str] = frozenset()) -> str:
    """The end of a log, with private details hidden if it's going to be shared."""
    try:
        log = path.open("rb") if path else None
    except FileNotFoundError:  # A new launch just moved it.
        log = None
    if log is None:
        return ""
    # Seek from the end so polling doesn't read a multi-megabyte log on each refresh.
    with log:
        if hide:
            private = private | privacy.find_private(log.read(1024 * 1024).decode("utf-8", "replace"))
        pos = log.seek(0, os.SEEK_END)
        chunks = []
        lines = 0
        while pos and lines <= 120:
            size = min(pos, 8192)
            pos -= size
            log.seek(pos)
            chunk = log.read(size)
            lines += chunk.count(b"\n")
            chunks.append(chunk)
    text = b"\n".join(b"".join(reversed(chunks)).splitlines()).decode("utf-8", "replace")
    text = "\n".join(logs.without_dxvk_advice(text).split("\n")[-100:])
    return privacy.hide(text, private) if hide else text


def _spice2x_versions() -> dict:
    if runtime_setup is None:
        raise RequestError(501, "This version of Spice2Tux can’t install spice2x.")
    return {"versions": [
        {"channel": release.channel, "tag": release.tag, "supports_wine": release.supports_wine}
        for release in runtime_setup.spice2x_releases()
    ], "minimum": runtime_setup.SPICE2X_MIN}


def _last_played(entries: list[config.GameEntry]) -> str:
    """The game with the newest Play log. A game on a drive that isn't connected can't be played now."""
    played = {entry.path: log.ended for entry in entries if not config.is_missing(Path(entry.path))
              if (log := next((log for log in logs.saved_logs(config.game_state_dir(Path(entry.path)))
                               if log.kind == "play"), None))}
    return max(played, key=played.__getitem__, default="")


class LauncherState:
    def __init__(self, initial_game: Path | None = None):
        self.token = secrets.token_urlsafe(24)
        self.lock = threading.Lock()
        self.processes: dict[Path, sp.Popen] = {}
        self.launched: dict[Path, tuple[float, str]] = {}  # When, and "play" or "cfg".
        self.diagnostics: dict[Path, tuple[str, str, str]] = {}  # An ID, the setup and the logs last shown.
        self.installing: set[Path] = set()  # Folders getting spice2x. Guarded by lock.
        self.presence = threading.Lock()
        self.windows = self.requests = 0
        self.idle_since: float | None = None  # Stays None until a window connects.
        self.newer_release = ""  # The one a window last heard about.
        self.initial_game = initial_game.resolve() if initial_game else None
        if self.initial_game:
            _register(self.initial_game)

    def abandoned(self) -> bool:
        """Whether every window has closed with no request, game or spicecfg still active."""
        with self.presence:
            if self.windows or self.requests or self.idle_since is None:
                return False
            if any(proc.poll() is None for proc in list(self.processes.values())):
                return False
            return time.monotonic() - self.idle_since >= WINDOW_GRACE

    def release(self) -> dict:
        """The newest release, or nothing if this is it."""
        _outside_games(config.release_check_file())
        self.newer_release = updates.newer_release(cli.app_version())
        return {"version": self.newer_release}

    def component_releases(self) -> dict:
        """Look for new spice2x and DXVK releases. The setup checks only use what this saves."""
        _outside_games(config.release_check_file())
        return {"changed": updates.check_components()}

    def open_release_notes(self) -> dict:
        if not self.newer_release:
            raise ValueError("You already have the newest version.")
        url = updates.release_url(self.newer_release)
        if _xdg_open(url):
            return {"ok": True, "message": ""}
        return {"ok": False, "message": f"They’re at {url}"}

    def state(self) -> dict:
        with self.lock:
            entries = config.name_games()
        monitors = [
            {"name": name, "width": m.width, "height": m.height, "refresh_hz": m.refresh_hz}
            for name, m in display.list_monitors().items()
        ]
        with self.lock:
            running = {str(path): self.launched.get(path, (0, "play"))[1] for path, proc in self.processes.items() if proc.poll() is None}
        return {
            "version": cli.app_version(), "capabilities": capabilities(),
            "has_amdgpu": amdgpu.has_amdgpu(),
            "games": [_game_data(entry) for entry in entries], "monitors": monitors, "running": running,  # With "play" or "cfg".
            "selected": str(self.initial_game or _last_played(entries)),
        }

    def log(self, folder: Path, name: str | None = None) -> dict:
        """The game's status, with the end of its newest log or of the saved one called `name`.

        Logs don't have their exit code, so only the last session started from this launcher has one.
        """
        with self.lock:
            proc = self.processes.get(folder)
            code = proc.poll() if proc else None
            launched, mode = self.launched.get(folder, (None, ""))
        saved = logs.saved_logs(config.game_state_dir(folder))
        newest = saved[0].path if saved else None
        shown = next((log.path for log in saved if log.path.name == name), None) if name else newest
        result = {
            "log": _log_tail(shown), "running": proc is not None and code is None, "exit_code": code,
            "logs": [{"name": log.path.name, "mode": log.kind, "failed": log.failed, "ended": log.ended}
                     for log in saved],
        }
        # A later launch from somewhere else has a newer log, so this one is the oldest since then.
        own = next((log for log, path in zip(reversed(result["logs"]), reversed(saved))
                    if launched is not None and path.kind == mode and path.ended >= launched), None)
        if own and result["running"]:
            own |= {"live": True, "ended": launched, "failed": False}
        elif own and own["failed"]:
            own["exit_code"] = code
        # Until the new launch opens its log, the newest one is still from the launch before.
        if launched is not None and saved and saved[0].ended >= launched:
            result["mode_problem"] = diagnostics.iidx_mode_problem(newest) if diagnostics else ""
        if result["running"]:
            state_dir = config.game_state_dir(folder)
            prefix = _prefix(state_dir, config.load_game_config(state_dir))
            result["has_prefix"] = _state_file(prefix / "user.reg", folder, prefix)
        return result

    def log_to_copy(self, folder: Path, name: str | None = None) -> dict:
        """The same lines as `log`, with private details hidden because people paste them in public."""
        state_dir = config.game_state_dir(folder)
        shown = next((log.path for log in logs.saved_logs(state_dir) if not name or log.path.name == name), None)
        saved = config.load_game_config(state_dir)
        info = game.resolve_game(folder, _prefix(state_dir, saved), saved.extra_spice_args)
        return {"log": _log_tail(shown, hide=True, private=privacy.configured(info))}

    def _share(self, route: str, data: dict) -> dict:
        if diagnostics is None:
            raise RequestError(501, "This version of Spice2Tux can’t collect diagnostics.")
        folder = _path(data.get("path"))
        _require_registered_game(folder)
        if route == "/api/games/diagnostics":
            checked = _check(folder, share=True)
            shown = secrets.token_hex(8), checked["support_report"], checked["support_logs"]
            with self.lock:
                _require_registered_game(folder)  # It could have been removed or moved during the check.
                self.diagnostics[folder] = shown
            return dict(zip(("id", "setup", "logs"), shown))
        with self.lock:
            # Save what the player looked over, not a newer report from another window.
            shown = self.diagnostics.get(folder)
            if not shown or shown[0] != data.get("id"):
                raise ValueError("These diagnostics are out of date. Close this and open Share Diagnostics again.")
            parts = shown[1:] if data.get("logs") is True else shown[1:2]
            path = save_diagnostics(folder, "\n\n".join(filter(None, parts)))
        return _open_folder(path.parent, f"{path.name} is")

    def info(self, folder: Path) -> dict:
        with self.lock:
            return _register(folder, refresh=True)

    def _launch(self, folder: Path, mode: str) -> dict:
        if mode not in ("play", "cfg"):
            raise ValueError("Choose Play or Configure.")
        if not folder.is_dir():
            raise ValueError(f"Can’t find the game folder at {folder}.")
        state = config.game_state_dir(folder)
        prefix = _prefix(state, config.load_game_config(state))
        _outside_games(config.data_root(), state, logs.log_path(state, mode), state / "launch.lock",
                       prefix, prefix / "drive_c/windows/system32", config.runtime_dir() / "directx",
                       game_dir=folder)
        cmd = [sys.executable, str(LAUNCHER_BIN), "--game", str(folder)]
        if mode == "cfg":
            cmd.extend(["--", "-cfg"])
        self.launched[folder] = time.time(), mode
        proc = sp.Popen(cmd, stdin=sp.DEVNULL, start_new_session=True)
        self.processes[folder] = proc
        threading.Thread(target=proc.wait, daemon=True).start()
        return {"running": True}

    def _require_not_installing(self, folder: Path) -> None:
        if folder in self.installing:
            raise RequestError(409, "spice2x is still being installed for this game.")

    def _install_spice2x(self, data: dict) -> dict:
        if runtime_setup is None:
            raise RequestError(501, "This version of Spice2Tux can’t install spice2x.")
        folder = _path(data.get("path"))
        channel = data.get("channel")
        if channel not in (None, "stable", "prerelease", "update"):
            raise ValueError("Choose the stable or pre-release version.")
        runtime = config.runtime_dir()
        state_dir = config.game_state_dir(folder)
        with self.lock:
            _require_registered_game(folder)
            self._require_not_installing(folder)
            proc = self.processes.get(folder)
            if proc is not None and proc.poll() is None:
                raise RequestError(409, "Stop this game before installing spice2x.")
            saved = config.load_game_config(state_dir)
            prefix = _prefix(state_dir, saved)
            info = game.resolve_game(folder, prefix, saved.extra_spice_args)
            stubs, _ = runtime_setup.find_nvidia_stubs(runtime)
            include_stubs = any(name not in stubs
                                for name in runtime_setup.missing_nvidia_dlls(info, folder, prefix))
            _outside_games(config.data_root(), state_dir, game_dir=folder)
            if include_stubs:
                _outside_games(runtime / "stubs64", game_dir=folder)
            self.installing.add(folder)

        # Other games stay usable during the download. This one can't start or be removed.
        try:
            result = runtime_setup.install_spice2x(folder, runtime, include_nvidia_stubs=include_stubs,
                                                   channel=channel)
            with self.lock:
                updated = _register(folder, refresh=True)
        finally:
            with self.lock:
                self.installing.discard(folder)
        extra = " and NVIDIA stubs" if result.stubs_installed else ""
        return {"ok": True, "message": f"Installed spice2x {result.tag}{extra}.",
                "game": updated, "stubs_installed": bool(result.stubs_installed)}

    def post(self, route: str, data: dict) -> dict:
        if route == "/api/actions/install-spice2x":
            return self._install_spice2x(data)
        if route in ("/api/actions/try-audio-advice", "/api/actions/dismiss-audio-advice"):
            with self.lock:  # The game's folder could be moving.
                return _action(route.removeprefix("/api/actions/"), data)
        if route.startswith("/api/actions/"):
            return _action(route.removeprefix("/api/actions/"), data, self.lock)
        if route in ("/api/games/diagnostics", "/api/games/save-diagnostics"):
            return self._share(route, data)
        if route == "/api/games/pick-folder":
            return _pick_folder()
        if route == "/api/games/pick-script":
            start = data.get("start")
            return _pick_file(start if isinstance(start, str) else "")
        if route == "/api/release/notes":
            return self.open_release_notes()
        if route == "/api/sidebar":
            width = data.get("width")
            if type(width) is not int or not 0 <= width < 10000:
                raise ValueError("Invalid sidebar width.")
            with self.lock:
                _outside_games(config.window_file())
                config.save_sidebar_width(width)
            return {"ok": True}
        if route == "/api/games/reorder":
            paths = data.get("paths")
            if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
                raise ValueError("Expected a list of games.")
            with self.lock:
                _outside_games(config.data_root())
                config.reorder_games(paths)
            return {"ok": True}
        if route not in ("/api/games/add", "/api/games/config", "/api/games/remove",
                         "/api/games/check", "/api/games/launch", "/api/games/stop", "/api/games/locate",
                         "/api/games/copy-setup", "/api/games/backups", "/api/games/restore-setup",
                         "/api/games/hide-hint"):
            raise RequestError(404, "Unknown endpoint.")
        folder = _path(data.get("path"))
        if route == "/api/games/check":
            return _check(folder)
        if route == "/api/games/backups":
            return {"backups": list_backups(folder)}
        # Serialize registry read/modify/write operations and the running check + spawn.
        with self.lock:
            if route == "/api/games/add":
                return _register(folder)
            if route == "/api/games/config":
                if not isinstance(data.get("config"), dict):
                    raise ValueError("Expected a settings object.")
                _require_registered_game(folder, status=404)  # Another window can have removed it.
                return _register(folder, data["config"])
            if route == "/api/games/hide-hint":
                if data.get("hint") not in HINTS:
                    raise ValueError("Unknown hint.")
                _require_registered_game(folder)
                state_dir = config.game_state_dir(folder)
                _outside_games(state_dir, game_dir=folder)
                config.hide_hint(state_dir, data["hint"])
                return {"hidden_hints": config.hidden_hints(state_dir)}
            proc = self.processes.get(folder)
            running = proc is not None and proc.poll() is None
            if route == "/api/games/stop":
                if running:
                    # The CLI handles SIGTERM, stops Wine and restores the display.
                    proc.terminate()
                return {"ok": True}
            if running:
                raise RequestError(409, "This game is already running.")
            self._require_not_installing(folder)
            if route == "/api/games/copy-setup":
                source = _path(data.get("from"))
                proc = self.processes.get(source)
                if proc is not None and proc.poll() is None:
                    raise RequestError(409, "The game you’re copying from is still running.")
                self._require_not_installing(source)
                # The page has one choice for everything that belongs to a player or a server.
                account = data.get("account") is True
                updated, message, copied = copy_setup(source, folder, cards=account, account=account)
                return {"game": updated, "message": message, "undo": copied.undo}
            if route == "/api/games/restore-setup":
                updated, message, undo = restore_setup(folder, str(data.get("backup")), cards=data.get("cards") is True)
                return {"game": updated, "message": message, "undo": undo}
            if route == "/api/games/locate":
                updated, message = _locate(folder, _path(data.get("folder"), saved=False))
                self.processes.pop(folder, None)
                self.launched.pop(folder, None)
                self.diagnostics.pop(folder, None)
                return {"game": updated, "message": message}
            if route == "/api/games/remove":
                _outside_games(config.data_root(), game_dir=folder)
                self.processes.pop(folder, None)
                self.launched.pop(folder, None)
                self.diagnostics.pop(folder, None)
                return {"removed": config.remove_game(folder)}
            return self._launch(folder, data.get("mode", "play"))


class LauncherServer(ThreadingHTTPServer):
    def __init__(self, initial_game: Path | None = None):
        self.state = LauncherState(initial_game)
        # An update can replace the file while this is open, and the two versions wouldn't match.
        self.page = Path(__file__).with_name("gui_app.html").read_text(encoding="utf-8")
        super().__init__(("127.0.0.1", 0), LauncherHandler)
        self.host = f"127.0.0.1:{self.server_port}"

    def exit_when_abandoned(self, stop: threading.Event):
        while not stop.wait(0.5):
            if self.state.abandoned():
                self.shutdown()
                return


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
            try:
                return _list_folders(_path(path, saved=False) if path else Path.home())
            except (FileNotFoundError, NotADirectoryError) as err:
                raise ValueError("Can’t find that folder. Check the path and try again.") from err
            except PermissionError as err:
                raise ValueError("You don’t have permission to open this folder.") from err
        if self.route == "/api/fs/files":
            try:
                return _list_files(_path(path) if path else Path.home())
            except (FileNotFoundError, NotADirectoryError) as err:
                raise ValueError("Can’t find that path. Check it and try again.") from err
            except PermissionError as err:
                raise ValueError("You don’t have permission to open this folder.") from err
        if self.route == "/api/games/log":
            return self.server.state.log(_path(path), query.get("log", [None])[0])
        if self.route == "/api/games/log-to-copy":
            return self.server.state.log_to_copy(_path(path), query.get("log", [None])[0])
        if self.route == "/api/games/info":
            return self.server.state.info(_path(path))
        if self.route == "/api/games/fingerprint":
            return {"fingerprint": _fingerprint(_path(path)), "folder_missing": config.is_missing(_path(path))}
        if self.route == "/api/wine/versions":
            return _wine_versions(_path(path))
        if self.route == "/api/release":
            return self.server.state.release()
        if self.route == "/api/components/release":
            return self.server.state.component_releases()
        if self.route == "/api/spice2x/versions":
            return _spice2x_versions()
        raise RequestError(404, "Unknown endpoint.")

    def _hold_window(self):
        """Keep one response open per window. Closing the window closes the socket."""
        state = self.server.state
        with state.presence:
            state.windows += 1
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            # The page sends nothing more on this connection, so readable means closed.
            while not select.select([self.connection], [], [], 15)[0]:
                self.wfile.write(b"\n")
        except OSError:
            pass
        finally:
            with state.presence:
                state.windows -= 1
                state.idle_since = time.monotonic()

    def _post(self) -> dict:
        state = self.server.state
        # An install or a final save must finish even if its window has closed.
        with state.presence:
            state.requests += 1
        try:
            data = json.loads(self.rfile.read(self.length).decode("utf-8")) if self.length else {}
            if not isinstance(data, dict):
                raise ValueError("Expected a JSON object.")
            if self.route == "/api/shutdown":
                return {"ok": True}
            return state.post(self.route, data)
        finally:
            with state.presence:
                state.requests -= 1

    def _handle(self):
        try:
            if self.command == "GET" and self.route == "/favicon.svg":
                icon = Path(__file__).resolve().parents[2] / "assets/spice2tux.svg"
                if icon.is_file():
                    self._send(200, "image/svg+xml", icon.read_bytes())
                    return
                raise RequestError(404, "Icon not found.")
            if self.command == "GET" and self.route == "/":
                self.nonce = secrets.token_urlsafe(18)
                page = self.server.page.replace("__SPICE2TUX_NONCE__", self.nonce)
                page = page.replace("__SPICE2TUX_TOKEN__", json.dumps(self.server.state.token))
                width = config.sidebar_width()
                # Set before the page is drawn, so the sidebar doesn't jump.
                page = page.replace("__SPICE2TUX_STYLE__", f"--sidebar-width: {width}px" if width else "")
                self._send(200, "text/html; charset=utf-8", page.encode())
                return
            if self.command == "GET" and self.route == "/api/window":
                self._hold_window()
                return
            self._json(self._get() if self.command == "GET" else self._post())
            if self.route == "/api/shutdown":
                # The response is out. An install or a save must still finish before the main thread exits.
                while self.server.state.requests:
                    time.sleep(0.05)
                self.server.shutdown()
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
        stop = threading.Event()
        threading.Thread(target=server.exit_when_abandoned, args=(stop,), daemon=True).start()
        try:
            server.serve_forever(poll_interval=0.1)
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
    return 0
