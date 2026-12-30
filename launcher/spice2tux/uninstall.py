"""Remove Spice2Tux and what it added to the desktop, Steam and Wine prefixes, but never a game folder."""
from contextlib import suppress
import fcntl
import os
from pathlib import Path
import re
import shutil
import subprocess as sp
import sys
from typing import Callable, NamedTuple

from . import config, lights, shortcuts

# What install.sh copies. The program shares its folder with settings and downloads, so never remove it whole.
PROGRAM_FILES = (
    "bin/spice2tux", "launcher/spice2tux", "assets/spice2tux.svg", "VERSION",
    "runtime/alsa.conf", "runtime/bin/spice2tux-pipewire", "runtime/bin/spice2tux-encoder",
    "runtime/bin/spice2tux-camera",
    "runtime/lib/libspice2tux-pcsc-filter.so",
    *(f"runtime/plugins/{name}" for name in (
        "SpicePipeWireASIO.dll", "dsdmo.dll", "x32/dsdmo.dll", "d3d10warp.dll", "SpiceWMA.dll", "SpiceXIF.dll",
        "SpiceREC.dll", "SpiceTouch.dll", "SpicePacing.dll", "SpiceCamera.dll",
        "record/nvEncodeAPI64.dll")),
)
PROGRAM_FOLDERS = ("runtime/plugins/record", "runtime/plugins/x32", "runtime/plugins", "runtime/bin", "runtime/lib",
                   "runtime/dxvk", "runtime/directx", "runtime/lavfilters", "runtime/stubs64", "runtime",
                   "assets", "launcher", "bin", "")
BLACKLIST = Path("/etc/modprobe.d/blacklist-pn533.conf")


class Step(NamedTuple):
    label: str
    paths: list[Path]
    run: Callable[[], object]


def program_root() -> tuple[Path | None, str]:
    """The folder install.sh put the program in, or None and how to remove the program instead."""
    root = config.install_root()
    if not ((root / ".git").exists() or (root / "install.sh").exists()):
        if os.access(root, os.W_OK) and not root.is_relative_to("/usr"):
            return root, ""
        return None, _package_command(root)
    if (config.data_root() / "launcher/spice2tux").is_dir():
        return config.data_root(), ""
    return None, f"This copy of Spice2Tux wasn't installed, so it's still in {root}. Delete that folder if you don't need it."


def _package_command(root: Path) -> str:
    if pacman := shutil.which("pacman"):
        with suppress(OSError, sp.SubprocessError):
            owner = sp.run([pacman, "-Qqo", str(root / "bin/spice2tux")], capture_output=True, text=True, timeout=10)
            if owner.returncode == 0 and owner.stdout.strip():
                return f"To remove the program too, run: sudo pacman -R {owner.stdout.split()[0]}"
    return "To remove the program too, use your package manager."


def _present(paths) -> list[Path]:
    return [path for path in paths if os.path.lexists(path)]


def _delete(paths: list[Path]) -> None:
    for path in paths:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)  # Doesn't follow links, such as a Wine prefix's drives.
        else:
            path.unlink(missing_ok=True)


def _delete_program(root: Path, paths: list[Path]) -> None:
    _delete(paths)
    for name in PROGRAM_FOLDERS:
        with suppress(OSError):  # Anything left inside isn't part of the program.
            (root / name).rmdir()


def _commands(root: Path, bin_dir: Path | None) -> list[Path]:
    """The links install.sh made, including one in a custom folder on PATH."""
    folders = [Path.home() / ".local/bin", *map(Path, filter(None, os.environ.get("PATH", "").split(":")))]
    if bin_dir:
        folders.insert(0, bin_dir)
    target = root / "bin/spice2tux"
    links = [folder / "spice2tux" for folder in dict.fromkeys(folders)]
    return [link for link in links if link.is_symlink() and link.resolve() == target.resolve()]


def _menu_entry(applications: Path) -> list[Path]:
    path = applications / "spice2tux.desktop"
    return [path] if path.is_file() else []


def state_dirs() -> list[Path]:
    folder = config.data_root() / "games"
    if not folder.is_dir():
        return []
    return [path for path in sorted(folder.iterdir()) if re.fullmatch(r"[0-9a-f]{16}", path.name)]


def running_games() -> bool:
    for state in state_dirs():
        try:
            with (state / "launch.lock").open() as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            continue
    return False


def own_prefixes() -> list[Path]:
    """Wine prefixes players chose themselves. These are theirs, so they're never deleted."""
    prefixes = {Path(saved).expanduser() for state in state_dirs() if (saved := config.load_game_config(state).wine_prefix)}
    return sorted(p for p in prefixes if p.is_dir() and not p.resolve().is_relative_to(config.data_root().resolve()))


def linked_dlls(prefix: Path, folders: list[Path]) -> list[Path]:
    """DLL links that a launch added to a prefix's system folders."""
    links = []
    for system in ("system32", "syswow64"):
        for path in sorted((prefix / "drive_c/windows" / system).glob("*.dll")):
            if path.is_symlink() and (path.with_name(path.name + ".wine-orig").is_file()
                                      or any(path.resolve().is_relative_to(folder) for folder in folders)):
                links.append(path)
    return links


def _restore_dlls(links: list[Path]) -> None:
    for link in links:
        original = link.with_name(link.name + ".wine-orig")
        if original.is_file():
            original.replace(link)
        else:
            link.unlink()


def _check_purge(paths: list[Path]) -> None:
    for entry in config.load_registry():
        folder = Path(entry.path).resolve()
        for path in paths:
            if folder.is_relative_to(path.resolve()):
                raise RuntimeError(f"{entry.name} is inside {path}, which --purge would delete. "
                                   "Move the game somewhere else first. Nothing was removed.")


def plan(purge: bool, root: Path | None, bin_dir: Path | None) -> tuple[list[Step], list[str]]:
    """What to remove, with the program last so that a failed uninstall can be run again."""
    data = config.data_root()
    applications = data.parent / "applications"
    steps, notes = [], []

    def add(label: str, paths: list[Path], run: Callable[[], object]) -> None:
        if paths:
            steps.append(Step(label, paths, run))

    libraries, unreadable = shortcuts.find_steam_shortcuts()
    notes.extend(f"Couldn't read {path}. Remove your games from Steam yourself." for path in unreadable)
    names = [name for found in libraries.values() for name in found]
    add("Steam entries: " + ", ".join(dict.fromkeys(names)), list(libraries),
        lambda: shortcuts.remove_from_steam(list(libraries)))

    entries = shortcuts.find_desktop_shortcuts(applications)
    add("Game shortcuts", entries, lambda: _delete(entries))

    folders = [folder.resolve() for folder in (data / "runtime", config.bundled_runtime_dir(), root or data)]
    for prefix in own_prefixes():
        links = linked_dlls(prefix, folders)
        add("DLLs linked into your own Wine prefix (Wine's originals are put back)", links,
            lambda links=links: _restore_dlls(links))

    if purge:
        saved = _present([data / "games.json", config.window_file(), config.release_check_file(), data / "display.lock",
                          data / "display-turned-back",
                          *state_dirs(), data / "runtime"])
        _check_purge(saved)

        def delete_saved() -> None:
            _delete(saved)
            for folder in (data / "games", data):
                with suppress(OSError):
                    folder.rmdir()

        add("Settings, key bindings, logs, downloads and Wine prefixes", saved, delete_saved)

    if root:
        icon = data.parent / "icons/hicolor/scalable/apps/spice2tux.svg"
        program = _present([*_commands(root, bin_dir), *_menu_entry(applications), icon,
                            *(root / name for name in PROGRAM_FILES)])
        add("The program, its menu entry and icon", program, lambda: _delete_program(root, program))
    return steps, notes


def _show(step: Step) -> None:
    print(f"\n{step.label}")
    for path in step.paths[:12]:
        print(f"  {path}")
    if len(step.paths) > 12:
        print(f"  and {len(step.paths) - 12} more")


def uninstall(*, purge: bool = False, yes: bool = False, root: Path | None = None, bin_dir: Path | None = None) -> int:
    advice = ""
    if root is None:
        root, advice = program_root()
    if running_games():
        raise RuntimeError("A game or spicecfg is still running. Close it, then try again.")
    steps, notes = plan(purge, root, bin_dir)
    data = config.data_root()
    if not steps:
        print("\n".join(["There's nothing to remove.", *notes, *filter(None, [advice])]))
        return 0

    print("This removes:")
    for step in steps:
        _show(step)
    print("\nYour game folders aren't touched, and spice2x stays in them.")
    if not purge and _present([data / "games.json", *state_dirs()]):
        print(f"Your settings, downloads and Wine prefixes stay in {data}. Add --purge to delete them too.")
    for prefix in own_prefixes():
        print(f"Your own Wine prefix stays in {prefix}")
    if any(step.label.startswith("Steam") for step in steps) and shortcuts.is_steam_running():
        raise RuntimeError("Steam is running and would undo the change to its library. "
                           "Exit Steam, then try again. Nothing was removed.")
    if not yes:
        if not sys.stdin.isatty():
            raise RuntimeError("Add --yes to uninstall without being asked. Nothing was removed.")
        try:
            answer = input("\nDelete all of this for good? [y/N] " if purge else "\nUninstall? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().casefold() not in ("y", "yes"):
            print("Nothing was removed.")
            return 1

    failed = False
    for step in steps:
        if failed and step is steps[-1] and root:
            print("The program is still installed, so you can fix this and run the uninstall again.", file=sys.stderr)
            break
        try:
            step.run()
        except (OSError, ValueError) as err:
            failed = True
            print(f"Couldn't remove everything under “{step.label}”: {err}", file=sys.stderr)
    if failed:
        return 1

    print("\nDone.")
    if purge and data.exists():
        print(f"{data} still has files that Spice2Tux didn't make, so it's still there.")
    for note in filter(None, [*notes, advice]):
        print(note)
    with suppress(OSError):
        if BLACKLIST.read_text().split("\n")[:3] == ["blacklist pn533", "blacklist pn533_usb", "blacklist nfc"]:
            print(f"The card reader fix is still on, because other apps may use it. To undo it: sudo rm {BLACKLIST}")
    if lights.UDEV_RULE.exists():
        print(f"Your controller’s lights can still be used by other apps. To undo it: sudo rm {lights.UDEV_RULE}")
    return 0


def main(args: list[str], *, root: Path | None = None, bin_dir: Path | None = None) -> int:
    if unknown := [arg for arg in args if arg not in ("--purge", "--yes", "-y")]:
        raise ValueError(f"Unknown option {unknown[0]}. You can use --purge and --yes.")
    return uninstall(purge="--purge" in args, yes=not {"--yes", "-y"}.isdisjoint(args), root=root, bin_dir=bin_dir)


def from_installer(root: str, bin_dir: str, *args: str) -> int:
    """Entry point for install.sh --uninstall, which also works when the installed copy is broken."""
    installed = Path(root).resolve()
    try:
        found = _present([installed / "launcher/spice2tux", installed / "bin/spice2tux"])
        return main(list(args), root=installed if found else None, bin_dir=Path(bin_dir))
    except KeyboardInterrupt:
        print("\nStopped.")
        return 130
    except (OSError, ValueError, RuntimeError) as err:
        print(f"spice2tux: {err}", file=sys.stderr)
        return 1
