"""Terminal commands such as `spice2tux play iidx`. The older --flags still work without a command."""
import difflib
import glob
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess as sp
import sys
import time
from typing import Callable, NamedTuple

from . import __main__ as cli
from . import audio_health, config, diagnostics, display, game, hooks, lights, logs, pcsc, runtime_setup, shortcuts, uninstall, web_gui

LAUNCHER_BIN = Path(__file__).resolve().parents[2] / "bin/spice2tux"
MARKS = {"ok": "✓", "recommended": "!", "blocking": "✗"}
INSTALLERS = {"spice2x": "install-spice2x", "dxvk": "install-dxvk", "directx": "install-directx",
              "lavfilters": "install-lavfilters", "nvidia-stubs": "install-nvidia-stubs"}


# --- Finding a game -------------------------------------------------------------------------------

def match_games(query: str, entries: list[config.GameEntry]) -> list[config.GameEntry]:
    """The saved games a name could mean, trying exact matches before partial ones."""
    query = query.casefold()
    tests: tuple[Callable[[config.GameEntry], bool], ...] = (
        lambda e: query == Path(e.path).name.casefold(),
        lambda e: query == e.name.casefold(),
        lambda e: query == e.model.casefold(),
        lambda e: query in Path(e.path).name.casefold() or query in e.name.casefold(),
    )
    return next((found for test in tests if (found := [e for e in entries if test(e)])), [])


def reference(folder: Path) -> str:
    """The shortest thing to type for a game in the commands shown to the player."""
    entries = config.load_registry()
    found = match_games(folder.name, entries)
    return shlex.quote(folder.name if [e.path for e in found] == [str(folder)] else str(folder))


def _describe(entries: list[config.GameEntry]) -> str:
    return "\n".join(f"  {e.name}  {e.path}" for e in entries)


def find_game(query: str | None) -> Path:
    """The folder of the game someone means, also after it moved and left a link in its old place."""
    return web_gui.follow_link(_find_game(query))


def _find_game(query: str | None) -> Path:
    entries = config.load_registry()
    if query is None:
        here = Path.cwd().resolve()
        if any(e.path == str(here) for e in entries) or game.detect_game_data(here):
            return here
        if len(entries) == 1:
            return Path(entries[0].path)
        if not entries:
            raise RuntimeError("You haven't added any games yet. Run: spice2tux setup")
        if not sys.stdin.isatty():
            raise ValueError("Say which game to use:\n" + _describe(entries))
        found = entries
    else:
        path = Path(query).expanduser()
        if "/" in query or query in (".", ".."):
            if not path.is_dir():
                entry = config.find_registered_game(str(path.resolve()))
                if not entry or not Path(entry.path).is_dir():
                    raise RuntimeError(f"Can't find the folder {path}")
                return Path(entry.path)  # The game moved, but this still has its old folder.
            return path.resolve()
        found = match_games(query, entries)
        if not found and path.is_dir():
            return path.resolve()
        if not found:
            saved = f" Your games are:\n{_describe(entries)}" if entries else ""
            raise RuntimeError(f"No saved game matches “{query}”.{saved}\nAdd one with: spice2tux setup /path/to/game")
        if len(found) > 1 and not sys.stdin.isatty():
            raise ValueError(f"“{query}” matches more than one game. Use the folder instead:\n" + _describe(found))
    entry = found[0] if len(found) == 1 else choose("Which game?", [(e, f"{e.name}  ({e.path})") for e in found])
    return Path(entry.path)


def _saved_game(query: str | None, *, follow: bool = True) -> config.GameEntry:
    folder = find_game(query) if follow else _find_game(query)
    for entry in config.load_registry():
        if entry.path == str(folder):
            return entry
    raise RuntimeError(f"{folder} isn't in your library. Add it with: spice2tux add {shlex.quote(str(folder))}")


# --- Questions ------------------------------------------------------------------------------------

def _input(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except EOFError:
        print()
        raise RuntimeError("Stopped, because there's no more input to read.") from None


def ask(question: str, default: str = "") -> str:
    return _input(f"{question} [{default}]: " if default else f"{question}: ") or default


def confirm(question: str, default: bool = True) -> bool:
    while True:
        answer = _input(f"{question} [{'Y/n' if default else 'y/N'}] ").casefold()
        if not answer:
            return default
        if answer in ("y", "yes", "n", "no"):
            return answer[0] == "y"
        print("Type y or n.")


def choose(question: str, options: list[tuple], default: int = 0):
    """Pick from (value, label) pairs."""
    print(question)
    for i, (_, label) in enumerate(options, 1):
        print(f"  {i}. {label}")
    while True:
        answer = ask("Number", str(default + 1))
        if answer.isdecimal() and 1 <= int(answer) <= len(options):
            return options[int(answer) - 1][0]
        print(f"Type a number from 1 to {len(options)}.")


def _complete_folder(text: str, state: int) -> str | None:
    pattern = glob.escape(os.path.expanduser(text)) + "*/"
    return next(iter(sorted(glob.glob(pattern))[state:state + 1]), None)


def ask_folder(question: str) -> str:
    try:
        import readline
    except ImportError:
        return ask(question)
    completer, delimiters = readline.get_completer(), readline.get_completer_delims()
    readline.set_completer(_complete_folder)
    readline.set_completer_delims("")  # Folder names can have spaces.
    readline.parse_and_bind("tab: complete")
    try:
        return ask(question)
    finally:
        readline.set_completer(completer)
        readline.set_completer_delims(delimiters)


# --- Settings -------------------------------------------------------------------------------------

class Setting(NamedTuple):
    help: str
    choices: tuple[str, ...] = ()


SETTINGS = {
    "name": Setting("The name in your library"),
    "controller-mode": Setting("Use mapped for Xbox and PlayStation controllers", ("raw", "mapped")),
    "audio": Setting("How the game plays sound", config._CHOICES["audio"]),
    "audio-preset": Setting("Lower for less delay, higher if you hear crackling", tuple(config.AUDIO_PRESETS)),
    "pw-quantum": Setting("PipeWire buffer in frames", config.BUFFER_SIZES),
    "asio-buffer": Setting("ASIO buffer in frames", config.BUFFER_SIZES),
    "panel": Setting("Monitor for the touch panel, such as DP-2"),
    "main-refresh": Setting("Use 60 with a 60 Hz patch", config.MAIN_REFRESH),
    "sub-refresh": Setting("Second monitor's rate while you play", config.SUB_REFRESH),
    "keep-refresh": Setting("Leave monitors at their desktop refresh rate", ("on", "off")),
    "gpu-profile": Setting("Fixed AMD GPU clocks, if the game stutters", config._CHOICES["gpu_profile"]),
    "wine": Setting("A name from `spice2tux wine`, a path, or auto"),
    "wine-prefix": Setting("Your own Wine prefix, or auto"),
    "pre-launch": Setting("Script to run before the game starts"),
    "post-exit": Setting("Script to run after the game exits"),
    "exe": Setting("spice2x program in the game folder"),
    "guest": Setting("Play as a guest without a server", ("on", "off")),
    "fps": Setting("Show DXVK's FPS counter", ("on", "off")),
    "wine-effects": Setting("Wine's own DirectSound effects, if sounds are wrong", ("on", "off")),
    "wine-keysounds": Setting("Wine's own WMA decoder, if IIDX notes are silent", ("on", "off")),
    "no-frame-pacing": Setting("Turn off the lower picture delay, if the game stutters", ("on", "off")),
    "flags": Setting("spice2x flags to always use, in quotes"),
}
_SWITCH = {"on": True, "yes": True, "true": True, "1": True, "off": False, "no": False, "false": False, "0": False}


def _field(key: str) -> str:
    return "extra_spice_args" if key == "flags" else key.replace("-", "_")


def _parse_setting(key: str, value: str, saved: config.GameConfig, folder: Path) -> object:
    default = getattr(config.GameConfig(), _field(key))
    if value in ("", "default"):
        return default
    if isinstance(default, bool):
        if value.casefold() not in _SWITCH:
            raise ValueError(f"{key} can be on or off.")
        return _SWITCH[value.casefold()]
    choices = SETTINGS[key].choices
    if choices and value not in choices:
        raise ValueError(f"{key} can be {', '.join(choices)} or default.")
    if key == "flags":
        try:
            return shlex.split(value)
        except ValueError as err:
            raise ValueError("Check the quotes and backslashes in flags.") from err
    if key == "wine":
        if value == "auto":
            return ""
        wine = runtime_setup.resolve_wine_name(value, config.runtime_dir())
        if not shutil.which(os.path.expanduser(wine)):
            raise ValueError(f"Can't find {wine}. Run `spice2tux wine` to see what's installed.")
        return wine
    if key == "wine-prefix":
        if value == "auto":
            return ""
        prefix = Path(value).expanduser().resolve()
        cli.check_own_prefix(prefix, folder)
        return str(prefix)
    if key in hooks.LABELS:
        return "" if value == "none" else hooks.format_command(*hooks.validate_command(value, hooks.LABELS[key]))
    if key == "exe" and not (folder / value).is_file():
        raise ValueError(f"Can't find {value} in {folder}")
    if key == "panel" and (monitors := display.list_monitors()) and value not in monitors:
        raise ValueError(f"Can't find the monitor {value}. Connected: {', '.join(monitors)}")
    return value


def save_settings(folder: Path, changes: dict[str, str]) -> None:
    """Check every value first, so one mistake doesn't leave half the changes saved."""
    state_dir = config.game_state_dir(folder)
    saved = config.load_game_config(state_dir)
    entry = web_gui._register(folder)
    parsed = {}
    for key, value in changes.items():
        if key not in SETTINGS:
            near = difflib.get_close_matches(key, SETTINGS, 1)
            raise ValueError(f"There's no setting called {key}." + (f" Did you mean {near[0]}?" if near else
                             " Run `spice2tux settings` to see them all."))
        if key in config.SIZES:
            if value not in ("", "default", *config.SIZES[key]):
                raise ValueError(f"{key} can be {', '.join(config.SIZES[key])} or default.")
        else:
            parsed[_field(key)] = _parse_setting(key, value, saved, folder)
    for key, value in parsed.items():
        setattr(saved, key, value)
    buffers = config.buffer_prefs(state_dir, entry["profile"], {}, saved)
    sizes = {key: changes[key] for key in config.SIZES if key in changes}
    if missing := [key for key in sizes if key not in buffers]:
        raise ValueError(f"{missing[0]} has no effect on this game.")
    config.save_game_config(state_dir, saved)
    for key, value in sizes.items():
        buffers[key].save(buffers[key].default if value in ("", "default") else value)
    audio_health.settings_changed(state_dir, entry["profile"], saved)
    if "name" in parsed:
        name = saved.name or config.automatic_name(folder, entry["model"])
        config.register_game(folder, name, entry["model"], entry["profile"])


def show_settings(entry: config.GameEntry) -> None:
    state_dir = config.game_state_dir(Path(entry.path))
    saved, defaults = config.load_game_config(state_dir), config.GameConfig()
    buffers = config.buffer_prefs(state_dir, entry.profile, {}, saved)
    print(f"{entry.name}  {entry.path}\n")
    for key, setting in SETTINGS.items():
        if key in config.SIZES:
            if key not in buffers:
                continue
            text, changed = buffers[key].saved, buffers[key].saved != buffers[key].default
        else:
            value = getattr(saved, _field(key))
            changed = value != getattr(defaults, _field(key))
            text = (entry.name if key == "name" else shlex.join(value) if key == "flags" else
                    ("on" if value else "off") if isinstance(value, bool) else value or
                    ("auto" if key in ("wine", "wine-prefix") else "none" if key in hooks.LABELS else "default"))
        choices = f" ({', '.join(setting.choices)})" if setting.choices else ""
        print(f"{'*' if changed else ' '} {key:<18}{text or 'none':<16} {setting.help}{choices}")
    print(f"\n* is a setting you've changed. To change one: spice2tux settings {reference(Path(entry.path))} fps=on")
    print("Use NAME=default to undo a change. Controls, card readers and patches are in spicecfg: "
          f"spice2tux configure {reference(Path(entry.path))}")


# --- Setup checks ---------------------------------------------------------------------------------

def _advice(item: dict, ref: str) -> str:
    """Setup details are written for the launcher window, so point to commands instead of its buttons."""
    detail = item["detail"]
    for old, new in (
        ("Choose another in Advanced.",
         f"Run `spice2tux wine` to see what's installed, then `spice2tux settings {ref} wine=NAME`."),
        ("set the screen refresh rate to 60 Hz", f"run `spice2tux settings {ref} main-refresh=60`"),
        (", then click Check Again", ""),
        ("Choose a portrait display orientation in the game’s settings.",
         "Turn on a portrait orientation in spicecfg, or add -autoorientation 0 or 1 to this game's flags."),
    ):
        detail = detail.replace(old, new)
    return detail


def _fix_command(item: dict, ref: str) -> str:
    action = item.get("action")
    if action == "install-spice2x":
        return f"spice2tux install spice2x {ref}" + (f" --{item['update']}" if item.get("update") else "")
    if action == "switch-dxvk":
        return "spice2tux install dxvk --previous"
    if action == "fix-card-reader":
        return "spice2tux fix-card-reader"
    if action == "fix-lights":
        return f"spice2tux fix-lights {ref}"
    return "spice2tux install " + action.removeprefix("install-") if action else item.get("command", "")


def show_checks(result: dict, folder: Path) -> None:
    ref = reference(folder)
    for item in result["items"]:
        print(f"{MARKS[item['status']]} {item['label']}: {_advice(item, ref)}")
        if (item["status"] != "ok" or item.get("action") == "switch-dxvk") and (fix := _fix_command(item, ref)):
            print(f"    {fix}")


# --- Installing -----------------------------------------------------------------------------------

def install_spice2x(folder: Path, channel: str | None) -> None:
    runtime = config.runtime_dir()
    state_dir = config.game_state_dir(folder)
    web_gui._outside_games(config.data_root(), state_dir, runtime / "stubs64", game_dir=folder)
    saved = config.load_game_config(state_dir)
    prefix = web_gui._prefix(state_dir, saved)
    info = game.resolve_game(folder, prefix, saved.extra_spice_args)
    stubs, _ = runtime_setup.find_nvidia_stubs(runtime)
    missing = [name for name in runtime_setup.missing_nvidia_dlls(info, folder, prefix) if name not in stubs]
    print("Downloading spice2x…", flush=True)
    result = runtime_setup.install_spice2x(folder, runtime, include_nvidia_stubs=bool(missing), channel=channel)
    print(f"Installed spice2x {result.tag}" + (" and NVIDIA stubs." if result.stubs_installed else "."))
    if result.tag < runtime_setup.SPICE2X_MIN:
        print(f"This version can crash on Linux when a card reader is on. Fixed in {runtime_setup.SPICE2X_MIN}.")


def choose_channel(yes: bool) -> str | None:
    if yes:
        return None
    releases = runtime_setup.spice2x_releases()
    if len(releases) == 1:
        return releases[0].channel
    options = []
    for release in releases:
        note = ("the regular release" if release.channel == "stable" else "newer, but less tested")
        if not release.supports_wine:
            note = f"can crash on Linux when a card reader is on, fixed in {runtime_setup.SPICE2X_MIN}"
        options.append((release.channel, f"{'Stable' if release.channel == 'stable' else 'Pre-release'} "
                                         f"{release.tag}: {note}"))
    return choose("Which version of spice2x?", options)


def show_admin(request: dict) -> None:
    """Say exactly what will run as root, before anything asks for a password."""
    print(f"\n{request['summary']}\nThese commands need administrator permission. Nothing else runs with it:\n")
    for number, step in enumerate(request["steps"], 1):
        print(f"  {number}. {step['text']}:\n     {step['command']}")
    print("\nTo undo it later:")
    print("\n".join(f"  {line}" for line in request["undo"].splitlines()))
    print("\nYour system asks for the password. Spice2Tux never sees it.\n")


def _approve(request: dict | None) -> list[str] | None:
    """Return the approved commands, or None if they were declined."""
    if not request:
        return []
    show_admin(request)
    # Never bring up a password prompt if nobody may have read this.
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("Nothing was changed. Run this in a terminal to continue.")
        return None
    return request["commands"] if confirm("Continue?") else None


def run_fix(action: str, folder: Path, yes: bool, approved: list[str] | None = None,
            update: bool = False) -> bool:
    if action == "install-spice2x":
        install_spice2x(folder, "update" if update else choose_channel(yes))
        return True
    if action == "fix-card-reader":
        ok, message = diagnostics.apply_card_reader_fix(pcsc.inspect(), approved or [])
        print("Card reader setup complete. Reconnect your reader if needed." if ok else message)
        return ok
    if action == "fix-lights":
        ok, message, _ = web_gui.turn_on_lights(folder, approved or [])
        print(message)
        return ok
    print("Downloading…", flush=True)
    print(web_gui._action(action, {})["message"])
    return True


# --- Guided setup ---------------------------------------------------------------------------------

def _find_folder(text: str) -> Path:
    """Accept a dragged or quoted path."""
    path = Path(text).expanduser()
    if not path.is_dir():
        with_quotes_removed = "".join(shlex.split(text)) if text[:1] in "'\"" or "\\" in text else text
        path = Path(with_quotes_removed).expanduser()
    if not path.is_dir():
        raise ValueError(f"Can't find the folder {text}")
    return path.resolve()


def _games_inside(path: Path) -> list[Path]:
    """The games one level down, each once even if there are links to it."""
    try:
        return list(dict.fromkeys(child.resolve() for child in sorted(path.iterdir()) if game.detect_game_data(child)))
    except OSError as err:
        raise ValueError(f"Can't open {path}: {err.strerror}") from None


def locate_game(text: str) -> Path:
    """Accept the game's folder, or the one just above or below it."""
    path = _find_folder(text)
    if path.name.casefold() == "modules" and game.detect_game_data(path.parent):
        return path.parent
    if game.detect_game_data(path):
        return path
    inside = _games_inside(path)
    if len(inside) == 1:
        return inside[0]
    if inside:
        raise ValueError("There's more than one game in there. Choose one of these folders:\n"
                         + "\n".join(f"  {child}" for child in inside)
                         + f"\nTo add them all: spice2tux add {shlex.quote(str(path))} --all")
    raise ValueError(f"There's no game spice2x supports in {path}. Choose the folder with the game's DLL files "
                     "or a modules folder.")


def _pick_setup_game() -> Path:
    if entries := config.load_registry():
        entry = choose("Which game do you want to set up?",
                       [(None, "Add a new game"), *((e, f"{e.name}  ({e.path})") for e in entries)])
        if entry:
            return Path(entry.path)
    while True:
        text = ask_folder("Game folder (Tab completes)")
        if text:
            try:
                return locate_game(text)
            except ValueError as err:
                print(err)


def fix_problems(folder: Path, yes: bool, skipped: set[tuple[str, str]]) -> dict:
    """Offer each available fix once, then recheck until nothing is left to try.

    `skipped` has IDs with their status, because something optional can become required later.
    """
    while True:
        result = web_gui._check(folder)
        problems = [i for i in result["items"] if i["status"] != "ok" and (i["id"], i["status"]) not in skipped]
        if not problems:
            return result
        fixed = False
        for item in problems:
            key = item["id"], item["status"]
            if not item.get("action") or key in skipped:
                continue
            skipped.add(key)  # Don't ask again if it's declined or doesn't help.
            print()
            for same in problems:  # One fix covers every controller with lights, but each can have its own warning.
                if (same["id"], same["status"]) == key:
                    print(f"{MARKS[same['status']]} {same['label']}: {_advice(same, reference(folder))}")
            # These change system files, and lights can reset the controls, so they always need an answer.
            # An update could replace a spice2x the player built.
            automatic = yes and item["action"] not in ("fix-card-reader", "fix-lights") and not item.get("update")
            if item.get("admin") and not yes:
                show_admin(item["admin"])
            if not automatic and (yes or not confirm(item["action_label"] + "?")):
                continue
            try:
                extra = {"approved": item["admin"]["commands"]} if item.get("admin") else {}
                if item.get("update"):
                    extra["update"] = True
                fixed |= run_fix(item["action"], folder, yes, **extra)
            except (OSError, ValueError, RuntimeError, sp.SubprocessError) as err:
                print(f"That didn't work: {err}")
        if fixed:
            continue
        manual = [i for i in problems if not i.get("action")]
        skipped.update((i["id"], i["status"]) for i in manual)
        if not manual:
            return result
        print("\nSpice2Tux can't fix these for you:")
        show_checks({"items": manual}, folder)
        if yes or not confirm("Check again? Do this after you've fixed them.", False):
            return result
        skipped.difference_update((i["id"], i["status"]) for i in manual)


def _ask_settings(folder: Path) -> None:
    monitors = display.list_monitors()
    saved = config.load_game_config(config.game_state_dir(folder))

    def pick(question: str, options: list[tuple[str, str]], current: str) -> str:
        values = [value for value, _ in options]
        return choose("\n" + question, options, values.index(current) if current in values else 0)

    changes = {
        "controller-mode": pick("What do you play with?", [
            ("default", "Arcade controller, or keyboard"), ("mapped", "Xbox or PlayStation controller")],
            "mapped" if saved.controller_mode == "mapped" else "default"),
        "audio-preset": pick("Audio buffer? Lower has less delay. Raise it if you hear crackling.", [
            ("default", "Default for this game"), ("ultra-low", "Ultra low, 16 frames"),
            ("low", "Low, 32 frames"), ("balanced", "Balanced, 64 frames"),
            ("safe", "Safe, 128 frames")], saved.audio_preset or "default"),
        "main-refresh": pick("Refresh rate the game expects?", [
            ("auto", "Automatic"), ("60", "60 Hz, if you use a 60 Hz patch"), ("120", "120 Hz")], saved.main_refresh),
    }
    if len(monitors) > 1:
        changes["panel"] = pick("Which monitor shows the touch panel?", [
            ("default", "Automatic"), *((m, m) for m in list(monitors)[1:])], saved.panel or "default")
    if changes["controller-mode"] == "default" and saved.controller_mode:
        changes["controller-mode"] = "raw"  # The default leaves a Wine prefix that's already on mapped as it is.
    save_settings(folder, changes)
    print("Saved.")


def setup(args: list[str], yes: bool = False) -> int:
    if not yes and not sys.stdin.isatty():
        raise RuntimeError("Setup asks questions, so run it in a terminal, or add --yes to accept the defaults.")
    query = _one_game(args)
    if yes and query is None:
        raise ValueError("Say which folder to set up: spice2tux setup --yes /path/to/game")
    if not yes:
        print("Spice2Tux setup. Press Enter to accept the answer in brackets, or Ctrl+C to stop.\n")
    if query is None:
        folder = _pick_setup_game()
    else:
        entries = config.load_registry()
        saved = [] if "/" in query else match_games(query, entries)
        folder = find_game(query) if saved else locate_game(query)
    web_gui._outside_games(config.data_root(), config.game_state_dir(folder), game_dir=folder)

    known = any(e.path == str(folder) for e in config.load_registry())
    entry = web_gui._register(folder)
    print(f"\nFound {entry['detected_title'] or entry['name']} in {folder}")
    if not known and not yes:
        name = ask("Name in your library", entry["name"])
        if name != entry["name"]:
            save_settings(folder, {"name": name})
    ref = reference(folder)

    print("\nChecking what this game needs…", flush=True)
    skipped: set[tuple[str, str]] = set()
    result = fix_problems(folder, yes, skipped)
    print()
    show_checks(result, folder)
    if not result["ok"]:
        print(f"\nThe game can't start yet. Fix the items marked {MARKS['blocking']}, "
              f"then run: spice2tux setup {ref}")
        return 1
    if yes:
        print(f"\nReady. Set up your controls with: spice2tux configure {ref}\nThen play with: spice2tux play {ref}")
        return 0

    if confirm("\nChange controller, audio or display settings?", False):
        _ask_settings(folder)

    screen = bool(os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY"))
    configured = web_gui._register(folder)["has_spicecfg"]
    if screen and confirm("\nOpen spicecfg to set up controls, card readers and patches?", not configured):
        print("Close spicecfg when you're done. The first start takes longer while Wine is set up.", flush=True)
        if cli.run({"game": str(folder)}, ["-cfg"]):
            print(f"spicecfg didn't close normally. Open it again with: spice2tux configure {ref}")
        # Turning on a card reader there can mean there's more to set up.
        fix_problems(folder, yes, skipped)

    if confirm("\nAdd the game to your applications menu?", False):
        _shortcut(folder, menu=True, steam=False)
    if shortcuts.find_steam_userdata_dirs() and confirm("Add the game to Steam?", False):
        try:
            _shortcut(folder, menu=False, steam=True)
        except (OSError, ValueError, RuntimeError) as err:
            print(f"{err}\nYou can do this later with: spice2tux shortcut {ref} --steam")

    print(f"\nAll set. Play any time with: spice2tux play {ref}")
    if screen and confirm("Play now?", False):
        return cli.run({"game": str(folder)}, [])
    return 0


# --- Commands -------------------------------------------------------------------------------------

def _one_game(args: list[str]) -> str | None:
    if len(args) > 1:
        raise ValueError(f"Expected one game, but got: {shlex.join(args)}. Put quotes around names with spaces.")
    return args[0] if args else None


def _switches(args: list[str], *allowed: str) -> tuple[set[str], list[str]]:
    """Split --switches from other arguments, and catch misspelled ones."""
    found, rest = set(), []
    for arg in args:
        if not arg.startswith("-"):
            rest.append(arg)
        elif arg in allowed:
            found.add(arg)
        else:
            raise ValueError(_unknown_option(arg, allowed))
    return found, rest


def _unknown_option(arg: str, allowed) -> str:
    near = difflib.get_close_matches(arg, allowed, 1)
    return f"Unknown option {arg}." + (f" Did you mean {near[0]}?" if near else "")


LAUNCH_FLAGS = {flag for flag in (*cli.VALUE_FLAGS, *cli.BOOL_FLAGS) if f"  {flag} " in cli.LAUNCH_OPTIONS}


def launch_args(args: list[str]) -> tuple[str | None, dict, list[str]]:
    """Split `GAME [Linux options] [spice2x flags]`. Everything after -- goes to spice2x."""
    split = args.index("--") if "--" in args else len(args)
    ours, theirs = args[:split], args[split + 1:]
    query = ours.pop(0) if ours and not ours[0].startswith("-") else None
    opts, forwarded = cli.parse_cli(ours)
    for flag in ["--" + key for key in opts] + [arg.partition("=")[0] for arg in forwarded if arg.startswith("--")]:
        if flag not in LAUNCH_FLAGS:
            raise ValueError(_unknown_option(flag, LAUNCH_FLAGS))
    if query is None and forwarded and not forwarded[0].startswith("-"):
        query = forwarded.pop(0)  # Our options came first, as in `play --fps iidx`.
    return query, opts, forwarded + theirs


def _launch(args: list[str], *extra: str, show_log: bool = False) -> int:
    query, opts, spice_args = launch_args(args)
    folder = find_game(query)
    exe = opts.get("exe") or config.load_game_config(config.game_state_dir(folder)).exe or game.default_exe(folder)
    if not (folder / exe).is_file():
        raise RuntimeError(f"{exe} isn't in {folder}. Run: spice2tux setup {reference(folder)}")
    return cli.run(opts | {"game": str(folder)}, [*extra, *spice_args], show_log=show_log)


def play(args: list[str]) -> int:
    return _launch(args, show_log=True)


def configure(args: list[str]) -> int:
    return _launch(args, "-cfg")


def list_games(args: list[str]) -> int:
    _switches(args)
    if args:
        raise ValueError("list doesn't take a game.")
    entries = config.name_games()
    if not entries:
        print("You haven't added any games yet. Run: spice2tux setup")
        return 0
    width = max(len(e.name) for e in entries)
    lost = False
    for e in entries:
        missing = "" if not config.is_missing(Path(e.path)) else "  (folder not found)"
        lost |= bool(missing)
        print(f"{e.name:<{width}}  {e.model or '-':<4} {e.path}{missing}")
    if lost:
        print("\nIf you moved a game, run: spice2tux locate GAME FOLDER")
    return 0


def _add_all(path: Path) -> int:
    inside = [] if game.detect_game_data(path) else _games_inside(path)
    folders = inside or [locate_game(str(path))]
    library = {entry.path for entry in config.load_registry()}
    status = 0
    for folder in folders:
        if str(folder) in library:
            print(f"Already in your library: {folder}")
            continue
        try:
            print(f"Added {web_gui._register(folder)['name']} from {folder}")
        except (OSError, ValueError) as err:
            print(f"Couldn't add {folder}: {err}", file=sys.stderr)
            status = 1
    print("Finish each new game with: spice2tux setup GAME")
    return status


def add(args: list[str]) -> int:
    which, args = _switches(args, "--all")
    if not 1 <= len(args) <= 2 or (which and len(args) == 2):
        raise ValueError("Usage: spice2tux add FOLDER [NAME], or spice2tux add FOLDER --all")
    if which:
        return _add_all(_find_folder(args[0]))
    folder = locate_game(args[0])
    entry = web_gui._register(folder)
    if len(args) == 2:
        save_settings(folder, {"name": args[1]})
        entry["name"] = args[1]
    print(f"Added {entry['name']} from {folder}\nFinish with: spice2tux setup {reference(folder)}")
    return 0


def _entry_at(query: str) -> config.GameEntry | None:
    """The saved game with this folder, even if the folder is gone or there's a link in its place."""
    if "/" not in query:
        return None
    path = Path(query).expanduser()
    entries = {entry.path: entry for entry in config.load_registry()}
    return entries.get(os.path.abspath(path)) or entries.get(str(path.resolve()))


def _known_game(query: str) -> config.GameEntry:
    """A saved game, also if its folder is gone or it left a link in its old place."""
    if entry := _entry_at(query):
        folder = str(web_gui.follow_link(Path(entry.path)))
        return next((moved for moved in config.load_registry() if moved.path == folder), entry)
    return _saved_game(query)


def remove(args: list[str]) -> int:
    _switches(args)
    if not args:
        raise ValueError("Usage: spice2tux remove GAME")
    query = _one_game(args)
    entry = _entry_at(query) or _saved_game(query, follow=False)
    config.remove_game(Path(entry.path))
    print(f"Removed {entry.name} from your library. The game folder, settings and Wine prefix are still there.")
    return 0


def locate(args: list[str]) -> int:
    _switches(args)
    if len(args) != 2:
        raise ValueError("Usage: spice2tux locate GAME FOLDER")
    entry = _entry_at(args[0]) or _saved_game(args[0], follow=False)
    updated, steam = web_gui._locate(Path(entry.path), locate_game(args[1]))
    print(f"{updated['name']} is now in {updated['path']}. Its settings and Wine prefix came with it.")
    if steam:
        print(steam)
    return 0


def copy_setup(args: list[str]) -> int:
    which, args = _switches(args, "--cards")
    if len(args) != 2:
        raise ValueError("Usage: spice2tux copy-setup FROM TO [--cards]")
    source, target = (_known_game(query) for query in args)
    updated, notes, copied = web_gui.copy_setup(Path(source.path), Path(target.path), cards="--cards" in which)
    what = "settings and controls" if copied.controls else "launch settings"
    print(f"{updated['name']} now has the {what} from {source.name}. Patches aren't copied.")
    if notes:
        print(notes)
    return 0


def restore(args: list[str]) -> int:
    which, args = _switches(args, "--cards")
    if len(args) not in (1, 2):
        raise ValueError("Usage: spice2tux restore GAME [NUMBER] [--cards]")
    entry = _known_game(args[0])
    found = web_gui.list_backups(Path(entry.path))
    if len(args) == 1:
        if not found:
            print(f"No backups of {entry.name} yet. They're made before you open spicecfg or copy a setup.")
        for number, backup in enumerate(found, 1):
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(backup["time"]))
            parts = [*backup["changes"], *(["cards (only with --cards)"] if backup["cards"] else [])]
            changes = f"Changes {', '.join(parts)}" if parts else "Same as now"
            print(f"{number:>2}  {when}  {backup['label']}. {changes}")
        return 0
    if not args[1].isascii() or not args[1].isdigit() or not 1 <= int(args[1]) <= len(found):
        raise ValueError(f"Choose a number from the list: spice2tux restore {shlex.quote(args[0])}")
    updated, note, undo = web_gui.restore_setup(Path(entry.path), found[int(args[1]) - 1]["id"],
                                                cards="--cards" in which)
    number = [backup["id"] for backup in web_gui.list_backups(Path(entry.path))].index(undo) + 1
    print(f"Restored {updated['name']}. To undo this: spice2tux restore {shlex.quote(args[0])} {number}"
          + (" --cards" if "--cards" in which else ""))
    if note:
        print(note)
    return 0


def settings(args: list[str]) -> int:
    _switches(args)
    query = args[0] if args and not re.match(r"[\w-]+=", args[0]) else None
    pairs = args[1:] if query else args
    if bad := [pair for pair in pairs if "=" not in pair]:
        raise ValueError(f"Write settings as NAME=VALUE, not {bad[0]}. For example: fps=on")
    entry = _saved_game(query)
    if pairs:
        save_settings(Path(entry.path), dict(pair.split("=", 1) for pair in pairs))
        print(f"Saved. {entry.name} uses this from the next launch.")
    else:
        show_settings(entry)
    return 0


def check(args: list[str]) -> int:
    _switches(args)
    folder = find_game(_one_game(args))
    result = web_gui._check(folder)
    show_checks(result, folder)
    print(f"\n{result['summary']}")
    return 0 if result["ok"] else 1


def install(args: list[str]) -> int:
    channels, names = _switches(args, "--stable", "--prerelease", "--previous")
    wanted = []
    while names and names[0].casefold() in INSTALLERS:
        wanted.append(names.pop(0).casefold())
    if not wanted:
        raise ValueError(f"Say what to install: {', '.join(INSTALLERS)}")
    if "--previous" in channels:
        if len(args) != 2 or wanted != ["dxvk"]:
            raise ValueError("To go back to the DXVK you had before: spice2tux install dxvk --previous")
        print(web_gui._action("switch-dxvk", {})["message"])
        return 0
    if "spice2x" not in wanted and (names or channels):
        extra = [*names, *channels][0]
        raise ValueError(f"{extra} only goes with spice2x. You can install: {', '.join(INSTALLERS)}")
    if len(channels) > 1:
        raise ValueError("Choose --stable or --prerelease, not both.")
    if "spice2x" in wanted:
        folder = find_game(_one_game(names))
        install_spice2x(folder, channels.pop()[2:] if channels else None)
    for name in wanted:
        if name != "spice2x":
            run_fix(INSTALLERS[name], Path(), True)
    return 0


def wine(args: list[str]) -> int:
    if args:
        raise ValueError("To choose a version for a game: spice2tux settings GAME wine=NAME")
    runners = [r for r in runtime_setup.discover_wine_runners(config.runtime_dir()) if r.runs]
    if not runners:
        print("No Wine or Proton found. Install 64-bit Wine 10.1 or later.")
        return 1
    automatic, _ = runtime_setup.pick_wine(runners)
    width = max(len(r.name) for r in runners)
    for r in runners:
        print(f"{'*' if str(r.path) == automatic else ' '} {r.name:<{width}}  {r.version_text}  {r.path}")
    print("\n* is the automatic choice. To use another: spice2tux settings GAME wine=NAME")
    return 0


def _shortcut(folder: Path, *, menu: bool, steam: bool, desktop: bool = False) -> None:
    entry = next(e for e in config.load_registry() if e.path == str(folder))
    # The shortcut has no flags of its own, so later changes to the game's settings still apply.
    if menu:
        shortcuts.create_desktop_shortcut(folder, entry.name, LAUNCHER_BIN, desktop_copy=desktop)
        copied = desktop and (Path.home() / "Desktop").is_dir()
        print("Added to your applications menu" + (" and desktop." if copied else "."))
    if steam:
        # Keep the name and options of an entry from before the game moved.
        if not sum([shortcuts.move_steam_shortcuts(Path(old), folder, LAUNCHER_BIN) for old in entry.moved_from]):
            shortcuts.add_to_steam(folder, entry.name, LAUNCHER_BIN)
        print("Added to Steam. Open Steam to see it in your library.")


def shortcut(args: list[str]) -> int:
    where, names = _switches(args, "--steam", "--desktop")
    entry = _saved_game(_one_game(names))
    _shortcut(Path(entry.path), menu=where != {"--steam"}, steam="--steam" in where, desktop="--desktop" in where)
    return 0


def log(args: list[str]) -> int:
    which, names = _switches(args, "--failed", "--configure", "--list")
    state_dir = config.game_state_dir(find_game(_one_game(names)))
    kind = "cfg" if "--configure" in which else "play"
    if "--list" in which:
        saved = [item for item in logs.saved_logs(state_dir)
                 if (item.failed or "--failed" not in which) and (item.kind == "cfg" or "--configure" not in which)]
        for item in saved:
            ended = time.strftime("%Y-%m-%d %H:%M", time.localtime(item.ended))
            print(f"{ended}  {'Configure' if item.kind == 'cfg' else 'Play':<9}  "
                  f"{'failed' if item.failed else '':<6}  {item.path}")
        if not saved:
            print("No saved logs.", file=sys.stderr)
        return 0 if saved else 1
    if "--failed" in which:
        path = logs.last_failed(state_dir, "cfg" if kind == "cfg" else None)
        missing = "No failed launch has been saved."
    else:
        path = logs.log_path(state_dir, kind)
        missing = ("No log yet. Open spicecfg once first." if kind == "cfg"
                   else "No log yet. Play the game once first.")
    if path is None or not path.is_file():
        print(missing, file=sys.stderr)
        return 1
    with path.open(encoding="utf-8", errors="replace") as text:
        shutil.copyfileobj(text, sys.stdout)
    return 0


def report(args: list[str]) -> int:
    which, names = _switches(args, "--no-log")
    folder = find_game(_one_game(names))
    checked = web_gui._check(folder, share=True)
    print(checked["support_report"])
    if checked["support_logs"] and "--no-log" not in which:
        path = web_gui.save_diagnostics(folder, checked["support_report"] + "\n\n" + checked["support_logs"])
        print(f"\nTo share this with the game's logs, attach this file:\n{path}")
    return 0


def fix_card_reader(args: list[str]) -> int:
    if args:
        raise ValueError("fix-card-reader applies to every game, so it doesn't take any options.")
    reader = pcsc.inspect()
    if (approved := _approve(diagnostics.card_reader_admin(reader))) is None:
        return 1
    ok, message = diagnostics.apply_card_reader_fix(reader, approved)
    print(message.replace("run --check", "run: spice2tux check"))
    return 0 if ok else 1


def fix_lights(args: list[str]) -> int:
    _switches(args)
    folder = find_game(_one_game(args))
    if (approved := _approve(diagnostics.lights_admin(lights.find()))) is None:
        return 1
    ok, message, _ = web_gui.turn_on_lights(folder, approved)
    print(message)
    return 0 if ok else 1


def open_gui(args: list[str]) -> int:
    _switches(args)
    return web_gui.serve_gui(initial_game=find_game(_one_game(args)) if args else None)


def guided_setup(args: list[str]) -> int:
    switches, names = _switches(args, "--yes", "-y")
    return setup(names, bool(switches))


class Command(NamedTuple):
    run: Callable[[list[str]], int]
    usage: str
    summary: str
    details: str = ""


_GAME_HELP = """
GAME is a saved game's folder name, library name or code such as LDJ, or part of its name.
A path works too. You can leave it out inside a game folder, or if you only have one game.
"""

COMMANDS = {
    "setup": Command(guided_setup, "setup [GAME|FOLDER] [--yes]", "Add a game and set it up step by step", """
Finds the game, installs what it needs, then helps with settings, controls and shortcuts.
You can stop at any point and run it again later.

  --yes   Accept the defaults, without any questions, windows or shortcuts
"""),
    "play": Command(play, "play [GAME] [options] [spice2x flags]", "Start a game", _GAME_HELP + """
Options apply to this launch only. To keep one, use `spice2tux settings`.
spice2x flags such as -scard or -url also go here.
The game's log is printed while it runs. `spice2tux log` shows it again later.
""" + cli.LAUNCH_OPTIONS),
    "configure": Command(configure, "configure [GAME] [options]", "Open spicecfg for controls, patches and options",
                         _GAME_HELP + cli.LAUNCH_OPTIONS),
    "list": Command(list_games, "list", "Show your games"),
    "add": Command(add, "add FOLDER [NAME] | --all", "Add a game without the guided setup", """
  --all   Add every game in FOLDER, one level down. Games already in your library are skipped.
"""),
    "remove": Command(remove, "remove GAME", "Take a game out of your library, and keep its files"),
    "locate": Command(locate, "locate GAME FOLDER", "Find a game again after moving its folder", """
Keeps the game's settings, controls and Wine prefix, and updates its shortcuts.
"""),
    "copy-setup": Command(copy_setup, "copy-setup FROM TO [--cards]",
                          "Copy settings and controls to another version of the same game", """
  --cards   Also copy the cards saved in spice2x's card manager

Patches aren't copied, because they only fit one version.
"""),
    "restore": Command(restore, "restore GAME [NUMBER] [--cards]", "Go back to an earlier setup", """
Without a number, this lists the backups. They're made before you open spicecfg, copy a setup or restore one.

  --cards   Also bring back the cards from then, instead of keeping the ones you have now
"""),
    "settings": Command(settings, "settings [GAME] [NAME=VALUE...]", "Show or change a game's settings",
                        _GAME_HELP + "\nSettings:\n" + "".join(
                            f"  {key:<18}{s.help}{' (' + ', '.join(s.choices) + ')' if s.choices else ''}\n"
                            for key, s in SETTINGS.items()) + """
Examples:
  spice2tux settings iidx                        Show the current settings
  spice2tux settings iidx fps=on audio-preset=low
  spice2tux settings iidx flags="-scard -ea"     Always use these spice2x flags
  spice2tux settings iidx wine=default           Undo a change

pre-launch and post-exit scripts run in the game folder with SPICE2TUX_GAME_DIR,
SPICE2TUX_GAME_NAME, SPICE2TUX_GAME_MODEL, SPICE2TUX_HOOK and (for post-exit) SPICE2TUX_EXIT_CODE.
"""),
    "check": Command(check, "check [GAME]", "Check that a game has everything it needs", _GAME_HELP),
    "install": Command(install, "install COMPONENT... [GAME]", "Download spice2x, DXVK, DirectX, LAV Filters or NVIDIA stubs", """
Components:
  spice2x        Goes in the game folder, and needs a GAME. Add --stable or --prerelease to choose a version.
  dxvk           Shared by all games. Add --previous to switch between the newest and the one you had before.
  directx        DirectX June 2010, shared by all games
  lavfilters     LAV Filters, for videos in 32-bit IIDX
  nvidia-stubs   Shared by all games
"""),
    "wine": Command(wine, "wine", "Show the Wine and Proton versions you can use"),
    "shortcut": Command(shortcut, "shortcut [GAME] [--desktop] [--steam]", "Add a game to your applications menu or Steam", """
  --desktop   Also put a shortcut on the desktop
  --steam     Add it to Steam instead. Exit Steam first.
"""),
    "log": Command(log, "log [GAME] [--failed] [--configure] [--list]", "Print the log from the last launch",
                   _GAME_HELP + """
  --failed      Print the last launch that failed instead
  --configure   Print the log from spicecfg instead
  --list        List the saved logs. The last 5 of each kind are kept, plus the last failure.
"""),
    "report": Command(report, "report [GAME] [--no-log]", "Make a report to share when asking for help",
                      _GAME_HELP + """
  --no-log   Only print the setup, without saving a file that has the game's logs too

Server addresses, card numbers, passwords and your username are hidden. Check the file before you post it.
"""),
    "fix-card-reader": Command(fix_card_reader, "fix-card-reader", "Fix card reader drivers (asks for your password)"),
    "fix-lights": Command(fix_lights, "fix-lights [GAME]", "Fix your controller's lights (can ask for your password)", _GAME_HELP),
    "gui": Command(open_gui, "gui [GAME]", "Open the launcher window"),
    "uninstall": Command(uninstall.main, "uninstall [--purge] [--yes]", "Remove Spice2Tux, its shortcuts and Steam entries", """
Shows what it will remove and asks first. Settings and Wine prefixes stay, so you can reinstall later.
Game folders are never touched. Exit Steam first if you've added games to it.

  --purge   Also delete settings, key bindings, downloads and Wine prefixes, except prefixes you chose yourself
  --yes     Don't ask

If you installed from a package, such as the AUR one, run this first and then remove the package.
"""),
}


def help_text(name: str | None = None) -> str:
    if name == "flags":
        return cli.FLAGS_HELP
    if name in COMMANDS:
        command = COMMANDS[name]
        return f"Usage: spice2tux {command.usage}\n\n{command.summary}.\n{command.details}"
    if name:
        raise ValueError(_unknown_command(name))
    lines = "".join(f"  {name:<17}{command.summary}\n" for name, command in COMMANDS.items())
    return f"""Run spice2x games on Linux.

Usage: spice2tux COMMAND [options]

New here? Run `spice2tux setup` and it walks you through adding a game.

Commands:
{lines}
`spice2tux help COMMAND` explains a command. On a desktop, `spice2tux` alone opens the launcher window.
Flags like `--game DIR` from earlier versions still work: see `spice2tux help flags`.
"""


def _unknown_command(name: str) -> str:
    if match_games(name, config.load_registry()):
        return f"To start that game: spice2tux play {shlex.quote(name)}"
    near = difflib.get_close_matches(name, COMMANDS, 1)
    return f"There's no command called {name}." + (f" Did you mean {near[0]}?" if near else " See: spice2tux help")


def main(argv: list[str]) -> int:
    try:
        status = _dispatch(argv)
        if sys.stdout:
            sys.stdout.flush()
        return status
    except BrokenPipeError:  # Piped into something like head, which has seen enough.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0


def _dispatch(argv: list[str]) -> int:
    name, *args = argv
    ours = args[:args.index("--")] if "--" in args else args
    if name == "help":
        print(help_text(_one_game(args)), end="")
        return 0
    if name not in COMMANDS:
        raise ValueError(_unknown_command(name))
    if "--help" in ours or "-h" in ours:
        print(help_text(name), end="")
        return 0
    return COMMANDS[name].run(args)
