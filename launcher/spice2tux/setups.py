"""Copy a game's setup to another installation of the same game, back it up and restore it."""
from __future__ import annotations

import contextlib
import fcntl
import html
import io
import json
import os
import re
import tempfile
import time
import zipfile
import zlib
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import audio_health, config, game, hooks

# spice2x's own files next to spicetools.xml. Patches aren't here, because they belong to one version of a game.
_EXTRAS = ("spicetools_presets.xml", "spicetools_screen_resize.json", "spicetools_camera_control.json")
_CARDS = "spicetools_card_manager.json"
_PATCHES = "spicetools_patch_manager.json"
_FILES = (*_EXTRAS, _PATCHES, _CARDS)
BACKUPS = "backups"
# Opening spicecfg often must never push out the way back from a copy, so each kind has its own limit.
_KEEP = 5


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


@dataclass
class Backup:
    id: str  # When it was made, in milliseconds.
    reason: str  # "spicecfg", "copy" or "restore".
    source: str  # The game a copy came from.
    folder: str  # Where the game was at the time.
    files: dict[str, bytes]  # By their place in the game's state folder.

    @property
    def time(self) -> float:
        return int(self.id) / 1000

    @property
    def label(self) -> str:
        if self.reason == "copy":
            return f"Before copying from {self.source}" if self.source else "Before copying a setup"
        return "Before restoring a setup" if self.reason == "restore" else "Before opening spicecfg"


@dataclass
class Change:
    """What restoring a backup would do."""
    saved: config.GameConfig
    files: dict[Path, bytes | None]  # None removes a file that wasn't there yet.
    parts: list[str]  # What's different from now, for the player.
    cards: bool  # Whether it has other cards than the game has now.
    skipped: bool  # spicecfg's files are in a place the player chose, so they stay as they are.


def _drive(state_dir: Path, saved: config.GameConfig) -> Path | None:
    """Drive C of the prefix Spice2Tux made for this game. Prefixes that players chose are never changed."""
    prefix = state_dir.resolve() / "prefix"
    drive = prefix / "drive_c"
    own = saved.wine_prefix or os.getenv("WINEPREFIX")
    return None if own or prefix.resolve() != prefix or drive.resolve() != drive else drive


def _setup_files(folder: Path, state_dir: Path, saved: config.GameConfig) -> list[Path]:
    """Every place where spice2x can keep this game's setup, in the prefix Spice2Tux made."""
    prefix = state_dir.resolve() / "prefix"
    default = game.spicecfg_path(folder, prefix, None)
    paths = [_spicecfg(folder, prefix, saved), default,
             *(place / name for name in _FILES for place in (default.parent / "spice2x", default.parent))]
    return [path for path in dict.fromkeys(paths) if path.resolve().is_relative_to(prefix / "drive_c")
            and path.is_relative_to(prefix)]


def backups(state_dir: Path) -> list[Backup]:
    """A game's backups, newest first. Damaged ones are left out."""
    found = []
    for path in sorted((state_dir / BACKUPS).glob("*.zip"), reverse=True):
        if not re.fullmatch(r"[0-9]{13}", path.stem):
            continue
        try:
            with zipfile.ZipFile(path) as archive:
                about = json.loads(archive.read("backup.json"))
                files = {name.removeprefix("files/"): archive.read(name) for name in archive.namelist()
                         if name.startswith("files/")}
            found.append(Backup(path.stem, *(str(about.get(key, "")) for key in ("reason", "source", "folder")), files))
        except (OSError, ValueError, KeyError, AttributeError, RuntimeError, zipfile.BadZipFile, zlib.error):
            continue
    return found


def back_up(folder: Path, state_dir: Path, reason: str, *, source: str = "", also: Iterable[Path] = ()) -> str:
    """Keep the setup a game has now, and return the backup's ID. The caller holds the game's lock."""
    root, saved = state_dir.resolve(), config.load_game_config(state_dir)
    files = {path.relative_to(root).as_posix(): path.read_bytes()
             for path in dict.fromkeys((root / "config.json", *_setup_files(folder, state_dir, saved), *also))
             if path.is_file()}
    kept = backups(state_dir)
    same = next((backup for backup in kept if backup.files == files and backup.folder == str(folder)), None)
    if same and reason == "spicecfg" != same.reason:
        return same.id
    newest = int(kept[0].id) if kept else 0
    new = Backup(f"{max(int(time.time() * 1000), newest + 1):013}", reason, source, str(folder), files)
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        archive.writestr("backup.json", json.dumps({"reason": reason, "source": source, "folder": str(folder)}))
        for name, content in files.items():
            archive.writestr(f"files/{name}", content)
    _write(state_dir / BACKUPS / f"{new.id}.zip", data.getvalue())
    alike = [backup for backup in kept if (backup.reason == "spicecfg") == (reason == "spicecfg") and backup is not same]
    for old in (*alike[_KEEP - 1:], *([same] if same else [])):
        with contextlib.suppress(OSError):
            (state_dir / BACKUPS / f"{old.id}.zip").unlink()
    return new.id


def compare(entry: config.GameEntry, backup: Backup, *, cards: bool = False) -> Change:
    """What restoring a backup would change. Cards only change if asked, so one added since then isn't lost."""
    folder, state_dir = Path(entry.path), config.game_state_dir(Path(entry.path))
    root, current = state_dir.resolve(), config.load_game_config(state_dir)
    with tempfile.TemporaryDirectory() as tmp:  # So old settings are checked like any others.
        if "config.json" in backup.files:
            (Path(tmp) / "config.json").write_bytes(backup.files["config.json"])
        saved = replace(config.load_game_config(Path(tmp)), name=current.name)
    before = Path(backup.folder or entry.path)
    if before != folder:
        saved = config.follow_move(saved, before, folder)
    change = Change(saved, {}, [], False, False)
    if saved != current:
        change.parts.append("launch settings")
    drive = _drive(state_dir, saved)
    places = _setup_files(folder, state_dir, saved) if drive else []
    settings = _spicecfg(folder, _prefix(state_dir, saved), saved)
    change.skipped = settings not in places
    for path in places:
        data = backup.files.get(path.relative_to(root).as_posix())
        if data is not None and before != folder and path.name not in _FILES:
            data, _ = _follow_options(data, before, folder, entry.model)
        if data == (path.read_bytes() if path.is_file() else None):
            continue
        if path.name == _CARDS:
            change.cards = change.cards or data is not None
            if not cards:
                continue
        change.files[path] = data
        change.parts.extend({_PATCHES: ["patches"], _CARDS: ["cards"]}.get(
            path.name, ["other spice2x settings"] if path.name in _EXTRAS else ["controls", "options"]))
    change.parts = list(dict.fromkeys(change.parts))
    return change


def restore(entry: config.GameEntry, backup_id: str, *, cards: bool = False) -> tuple[Change, str]:
    """Bring back a backup. Also returns the ID of a new one with the setup this replaces."""
    folder = Path(entry.path)
    state_dir = config.game_state_dir(folder)
    with _locked(state_dir, busy="This game is still running. Close it, then try again."):
        backup = next((backup for backup in backups(state_dir) if backup.id == backup_id), None)
        if not backup:
            raise ValueError("This backup is no longer there. Choose another one.")
        change = compare(entry, backup, cards=cards)
        undo = back_up(folder, state_dir, "restore", also=change.files)
        _apply(state_dir, change.saved, change.files)
        with contextlib.suppress(OSError):
            audio_health.settings_changed(state_dir, entry.profile, change.saved)
        return change, undo


@contextlib.contextmanager
def _locked(*state_dirs: Path, busy: str) -> Iterator[None]:
    """Keep games and spicecfg from starting. spicecfg saves its settings when it closes."""
    with contextlib.ExitStack() as locks:
        for state_dir in state_dirs:
            if state_dir.is_dir():
                lock = locks.enter_context((state_dir / "launch.lock").open("a"))
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise ValueError(busy) from None
        yield


def _apply(state_dir: Path, saved: config.GameConfig, files: Mapping[Path, bytes | None]) -> None:
    """Change a setup completely or not at all."""
    settings = state_dir / "config.json"
    originals = {path: path.read_bytes() if path.is_file() else None for path in (*files, settings)}
    changed = []

    def put(path: Path, data: bytes | None) -> None:
        if data is None:
            path.unlink(missing_ok=True)
        else:
            _write(path, data)

    try:
        for path, data in files.items():
            changed.append(path)
            put(path, data)
        changed.append(settings)
        config.save_game_config(state_dir, saved)
    except BaseException:
        for path in changed:
            with contextlib.suppress(OSError):  # The backup still has it.
                if (path.read_bytes() if path.is_file() else None) != originals[path]:
                    put(path, originals[path])
        raise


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
    """Give a game the settings and controls of another installation. What this replaces is backed up first."""
    source_state, target_state = (config.game_state_dir(Path(entry.path)) for entry in (source, target))
    target_state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _locked(source_state, target_state, busy="One of these games is still running. Close it, then try again."):
        return _copy(source, target, source_state, target_state, cards)


def _copy(source: config.GameEntry, target: config.GameEntry, source_state: Path, target_state: Path,
          cards: bool) -> Copied:
    old, new = Path(source.path), Path(target.path)
    before, current = config.load_game_config(source_state), config.load_game_config(target_state)
    # Another version can need another spice2x program, so keep that too.
    saved = replace(config.follow_move(before, old, new),
                    name=current.name, wine_prefix=current.wine_prefix, exe=current.exe)
    source_prefix, target_prefix = _prefix(source_state, before), _prefix(target_state, saved)
    drive = _drive(target_state, saved)
    result = Copied()
    values = [*saved.extra_spice_args, *(config.follow_path(str(script), old, new)
                                         for command in (before.pre_launch, before.post_exit)
                                         if command and (script := hooks.script_path(command)))]
    files: dict[Path, bytes] = {}

    def add(path: Path, destination: Path, follow: bool = False) -> bool:
        if path.resolve() == destination.resolve():
            return False  # Both games use the same file already.
        if not drive or not destination.resolve().is_relative_to(drive):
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

    back_up(new, target_state, "copy", source=source.name, also=files)
    _apply(target_state, saved, files)
    # The copy itself worked, so don't fail over the rest.
    with contextlib.suppress(OSError):
        audio_health.settings_changed(target_state, target.profile, saved)
    return result
