"""Copy a game's setup to another installation of the same game."""
from __future__ import annotations

import contextlib
import fcntl
import os
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import audio_health, config, game

# spice2x's own files next to spicetools.xml. Patches aren't here, because they belong to one version of a game.
_EXTRAS = ("spicetools_presets.xml", "spicetools_screen_resize.json", "spicetools_camera_control.json")
_CARDS = "spicetools_card_manager.json"
BACKUP = "before-copy"


@dataclass
class Copied:
    controls: bool = False  # Whether there were spicecfg settings to copy.
    own_prefix: bool = False  # The game uses the player's own Wine prefix, so its spicecfg settings were left alone.
    missing: list[str] = field(default_factory=list)  # Files the settings use that are only in the old folder.


def _prefix(state_dir: Path, saved: config.GameConfig) -> Path:
    own = saved.wine_prefix or os.getenv("WINEPREFIX")
    return (Path(own).expanduser() if own else state_dir / "prefix").resolve()


def _spicecfg(folder: Path, prefix: Path, saved: config.GameConfig) -> Path:
    return game.spicecfg_path(folder, prefix, game.parse_spice_args(saved.extra_spice_args).get("cfgpath"))


def _extra(roaming: Path, name: str) -> Path | None:
    """spice2x looks in its own folder first, then where older versions kept these files."""
    return next((path for path in (roaming / "spice2x" / name, roaming / name) if path.is_file()), None)


def has_cards(folder: Path, state_dir: Path, saved: config.GameConfig) -> bool:
    """Whether spice2x's card manager has saved cards for this game."""
    return bool(_extra(game.spicecfg_path(folder, _prefix(state_dir, saved), None).parent, _CARDS))


def _follow_options(data: bytes, old: Path, new: Path) -> tuple[bytes, list[str]]:
    """spicecfg's settings with paths into the old folder updated, and the values of all options."""
    try:
        root = ET.fromstring(data)
    except (ET.ParseError, ValueError, LookupError):
        raise ValueError("Couldn’t read the spicecfg settings of the game you’re copying from.") from None
    options = [option for option in root.iter("option") if option.get("value")]
    changed = False
    for option in options:
        value = option.get("value", "")
        if (followed := config.follow_path(value, old, new)) != value:
            option.set("value", followed)
            changed = True
    values = [option.get("value", "") for option in options]
    return ET.tostring(root, encoding="utf-8", xml_declaration=True) if changed else data, values


def _find(folder: Path, name: str) -> bool:
    """Whether a file is in a game's folder. Wine ignores case."""
    for base in (folder, folder / "modules"):
        place = base
        for part in Path(name).parts:
            exact = place / part
            if not exact.exists():
                try:
                    exact = next(item for item in place.iterdir() if item.name.casefold() == part.casefold())
                except (OSError, StopIteration):
                    break
            place = exact
        else:
            if place.is_file():
                return True
    return False


def _missing(values: list[str], prefix: Path, old: Path, new: Path) -> list[str]:
    """Files these settings use, such as hooks, that are in the old folder but not in the new one."""
    names = {}
    for value in values:
        if not value or "\0" in value or value.startswith("-"):
            continue
        path = game.resolve_wine_path(new, prefix, value)
        try:
            name = path.relative_to(new).as_posix()
            if name != "." and ".." not in path.parts and _find(old, name) and not _find(new, name):
                names[name] = None
        except (OSError, ValueError):
            continue
    return list(names)


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(data)
            out.flush()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def copy(source: Path, target: Path, *, profile: str | None = None, cards: bool = False) -> Copied:
    """Give a game the settings and controls of another installation. What this replaces is kept in a backup folder."""
    source_state, target_state = config.game_state_dir(source), config.game_state_dir(target)
    with contextlib.ExitStack() as locks:
        target_state.mkdir(mode=0o700, parents=True, exist_ok=True)
        # spicecfg uses the same lock, and saves its settings when it closes.
        for state_dir in (source_state, target_state):
            if state_dir.is_dir():
                lock = locks.enter_context((state_dir / "launch.lock").open("a"))
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise ValueError("One of these games is still running. Close it, then try again.") from None
        return _copy(source, target, source_state, target_state, profile, cards)


def _copy(source: Path, target: Path, source_state: Path, target_state: Path, profile: str | None,
          cards: bool) -> Copied:
    before, current = config.load_game_config(source_state), config.load_game_config(target_state)
    followed = config.follow_move(before, source, target)
    saved = replace(followed, name=current.name, wine_prefix=current.wine_prefix,
                    exe=before.exe if (target / before.exe).is_file() else current.exe)
    source_prefix, target_prefix = _prefix(source_state, before), _prefix(target_state, saved)
    result = Copied()
    values = list(saved.extra_spice_args)
    files: dict[Path, bytes] = {}

    settings, destination = _spicecfg(source, source_prefix, before), _spicecfg(target, target_prefix, saved)
    roaming, new_roaming = (game.spicecfg_path(folder, prefix, None).parent
                            for folder, prefix in ((source, source_prefix), (target, target_prefix)))
    own_prefix = target_prefix != (target_state / "prefix").resolve()
    if settings.is_file() and settings.resolve() != destination.resolve():
        # -cfgpath can put it anywhere, such as in the game's folder.
        if own_prefix or not destination.resolve().is_relative_to(target_prefix):
            result.own_prefix = True
        else:
            files[destination], options = _follow_options(settings.read_bytes(), source, target)
            values += options
            result.controls = True
    if not own_prefix and roaming.resolve() != new_roaming.resolve():
        for name in (*_EXTRAS, *([_CARDS] if cards else [])):
            if found := _extra(roaming, name):
                files[new_roaming / "spice2x" / name] = found.read_bytes()
    result.missing = _missing(values, target_prefix, source, target)

    originals = {path: path.read_bytes() if path.is_file() else None
                 for path in (*files, target_state / "config.json")}
    for path, data in originals.items():
        if data is not None:
            _write(target_state / BACKUP / path.name, data)
    try:
        for path, data in files.items():
            _write(path, data)
        config.save_game_config(target_state, saved)
    except BaseException:
        for path, data in originals.items():
            with contextlib.suppress(OSError):
                if data is None:
                    path.unlink(missing_ok=True)
                else:
                    _write(path, data)
        raise
    audio_health.settings_changed(target_state, profile, saved)
    return result
