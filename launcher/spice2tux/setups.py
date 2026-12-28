"""Copy a game's setup to another installation of the same game."""
from __future__ import annotations

import contextlib
import fcntl
import html
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import audio_health, config, game, hooks

# spice2x's own files next to spicetools.xml. Patches aren't here, because they belong to one version of a game.
_EXTRAS = ("spicetools_presets.xml", "spicetools_screen_resize.json", "spicetools_camera_control.json")
_CARDS = "spicetools_card_manager.json"
BACKUP = "before-copy"


@dataclass
class Copied:
    controls: bool = False  # Whether there were spicecfg settings to copy.
    skipped: bool = False  # spicecfg's files are in a place the player chose, so they were left alone.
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


def _follow_options(data: bytes, old: Path, new: Path, model: str) -> tuple[bytes, list[str]]:
    """spicecfg's settings with paths into the old folder updated, and the values of this game's options.

    Everything else stays exactly as spice2x wrote it, including device names that aren't valid UTF-8.
    """
    title = game.GAMES.get(game.series(model))
    values = []

    def follow(match: re.Match) -> str:
        value = html.unescape(match[2])
        followed = config.follow_path(value, old, new)
        values.append(followed)
        return match[0] if followed == value else match[1] + html.escape(followed) + match[3]

    def follow_game(match: re.Match) -> str:
        nonlocal values
        others = list(values)
        text = re.sub(r'(<option\b[^>]*?\svalue=")([^"]*)(")', follow, match[0])
        name = re.match(r'<game\b[^>]*?\sname="([^"]*)"', match[0])
        # The file has settings for every game, so ignore files that only the others use.
        if title and not (name and html.unescape(name[1]) == title.settings_name):
            values = others
        return text

    # A game without settings can be a single <game/> tag, so never read on into the next one.
    text = re.sub(r"<game\b[^>]*(?<!/)>(?:[^<]|<(?!/?game\b))*</game>", follow_game,
                  data.decode("utf-8", "surrogateescape"))
    return text.encode("utf-8", "surrogateescape"), values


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
            if ".." in path.parts:
                continue
            name = path.resolve().relative_to(new).as_posix()  # Through Wine's link for Z:.
            if name != "." and _find(old, name) and not _find(new, name):
                names[name] = None
        except (OSError, RuntimeError, ValueError):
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


def copy(source: config.GameEntry, target: config.GameEntry, *, cards: bool = False) -> Copied:
    """Give a game the settings and controls of another installation. What this replaces is kept in a backup folder."""
    source_state, target_state = (config.game_state_dir(Path(entry.path)) for entry in (source, target))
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
        return _copy(source, target, source_state, target_state, cards)


def _copy(source: config.GameEntry, target: config.GameEntry, source_state: Path, target_state: Path,
          cards: bool) -> Copied:
    old, new = Path(source.path), Path(target.path)
    before, current = config.load_game_config(source_state), config.load_game_config(target_state)
    # Another version can need another spice2x program, so keep that too.
    saved = replace(config.follow_move(before, old, new),
                    name=current.name, wine_prefix=current.wine_prefix, exe=current.exe)
    source_prefix, target_prefix = _prefix(source_state, before), _prefix(target_state, saved)
    drive = (target_prefix / "drive_c").resolve()
    managed = (not (saved.wine_prefix or os.getenv("WINEPREFIX"))
               and target_prefix == target_state.resolve() / "prefix" and drive == target_prefix / "drive_c")
    result = Copied()
    values = [*saved.extra_spice_args, *(config.follow_path(str(script), old, new)
                                         for command in (before.pre_launch, before.post_exit)
                                         if command and (script := hooks.script_path(command)))]
    files: dict[Path, bytes] = {}

    def add(path: Path, destination: Path, follow: bool = False) -> bool:
        if path.resolve() == destination.resolve():
            return False  # Both games use the same file already.
        if not managed or not destination.resolve().is_relative_to(drive):
            result.skipped = True
            return False
        data = path.read_bytes()
        if follow:
            data, options = _follow_options(data, old, new, source.model)
            values.extend(options)
        files[destination] = data
        return True

    settings = _spicecfg(old, source_prefix, before)
    if settings.is_file() and settings.stat().st_size:
        result.controls = add(settings, _spicecfg(new, target_prefix, saved), follow=True)
    roaming, new_roaming = (game.spicecfg_path(folder, prefix, None).parent
                            for folder, prefix in ((old, source_prefix), (new, target_prefix)))
    if roaming.resolve() != new_roaming.resolve():
        for name in (*_EXTRAS, *([_CARDS] if cards else [])):
            if found := _extra(roaming, name):
                add(found, new_roaming / "spice2x" / name)
    result.missing = _missing(values, target_prefix, old, new)

    originals = {path: path.read_bytes() if path.is_file() else None
                 for path in (*files, target_state / "config.json")}
    changed = []
    backup = Path(tempfile.mkdtemp(prefix=f"{BACKUP}.", dir=target_state))
    try:
        for path, data in originals.items():
            if data is not None:
                _write(backup / path.resolve().relative_to(target_state.resolve()), data)
        for path, data in files.items():
            changed.append(path)
            _write(path, data)
        changed.append(target_state / "config.json")
        config.save_game_config(target_state, saved)
    except BaseException:
        undone = True
        for path in changed:
            try:
                if (data := originals[path]) is None:
                    path.unlink(missing_ok=True)
                elif path.read_bytes() != data:
                    _write(path, data)
            except OSError:
                undone = False
        if undone:  # Otherwise the backup is the only complete copy.
            shutil.rmtree(backup, ignore_errors=True)
        raise
    # The copy itself worked, so don't fail over the rest.
    with contextlib.suppress(OSError):
        kept = target_state / BACKUP
        if kept.is_dir() and not kept.is_symlink():
            shutil.rmtree(kept)
        else:
            kept.unlink(missing_ok=True)
        backup.rename(kept)
    with contextlib.suppress(OSError):
        audio_health.settings_changed(target_state, target.profile, saved)
    return result
