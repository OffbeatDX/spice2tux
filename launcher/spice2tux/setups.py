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
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from . import audio_health, config, game, hooks, lights

# spice2x's own files next to spicetools.xml. Patches aren't here, because they belong to one version of a game.
_EXTRAS = ("spicetools_presets.xml", "spicetools_screen_resize.json", "spicetools_camera_control.json")
_CARDS = "spicetools_card_manager.json"
_PATCHES = "spicetools_patch_manager.json"
_FILES = (*_EXTRAS, _PATCHES, _CARDS)
# What ties a game to a server or a player, by the names spice2x uses for flags and in spicecfg's file.
# An EA3 config chosen with -e has a server and a PCBID too.
_ACCOUNT = frozenset({"e", "url", "urlslash", "http11", "p", "r", "card0", "card1", "pinmacro0",
                      "pinmacro1", "apipass", "obspass"})
_TAG = r"""(?:[^<>"']|"[^"]*"|'[^']*')*"""
_GAME = re.compile(rf"<game\b{_TAG}(?:(?<=/)>|(?<!/)>(?:[^<]|<(?!/?game\b))*</game>)")
_OPTION = re.compile(rf"\s*<option\b{_TAG}(?:(?<=/)>|(?<!/)>\s*</option>)")
_NAME = re.compile(r"""\sname\s*=\s*(["'])(.*?)\1""", re.S)
_CARD_PATHS = re.compile(r"""\scardpath[12]\s*=\s*(?:"[^"]*"|'[^']*')""")
BACKUPS = "backups"
# Opening spicecfg often must never push out the way back from a copy, so each kind has its own limit.
_KEEP = 5


@dataclass
class Copied:
    controls: bool = False  # Whether there were spicecfg settings to copy.
    skipped: bool = False  # spicecfg's files are in a place the player chose, so they were left alone.
    missing: list[str] = field(default_factory=list)  # Files the settings use that are only in the old folder.
    undo: str = ""  # The backup that undoes this.


def _prefix(state_dir: Path, saved: config.GameConfig) -> Path:
    own = saved.wine_prefix or os.getenv("WINEPREFIX")
    return (Path(own).expanduser() if own else state_dir / "prefix").resolve()


def _spicecfg(folder: Path, prefix: Path, saved: config.GameConfig) -> Path:
    return game.spicecfg_path(folder, prefix, game.parse_spice_args(saved.extra_spice_args).get("cfgpath"))


def _extra(roaming: Path, name: str) -> Path | None:
    """spice2x looks in its own folder first, then where older versions kept these files."""
    return next((path for path in (roaming / "spice2x" / name, roaming / name) if path.is_file()), None)


def _follow_options(data: bytes, old: Path, new: Path, model: str, *, moved: bool = False) -> tuple[bytes, list[str]]:
    """spicecfg's settings with paths into the old folder updated, and the values of this game's options.

    Card files only follow a game that `moved`. A copy can keep using the other installation's.
    Everything else stays exactly as spice2x wrote it, including device names that aren't valid UTF-8.
    """
    title = game.settings_name(model)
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
        if moved:
            text = re.sub(r'(\scardpath[12]\s*=\s*")([^"]*)(")', follow, text)
        name = re.match(r'<game\b[^>]*?\sname="([^"]*)"', match[0])
        # The file has settings for every game, so ignore files that only the others use.
        if title and not (name and html.unescape(name[1]) == title):
            values = others
        return text

    # A game without settings can be a single <game/> tag, so never read on into the next one.
    text = re.sub(r"<game\b[^>]*(?<!/)>(?:[^<]|<(?!/?game\b))*</game>", follow_game,
                  data.decode("utf-8", "surrogateescape"))
    return text.encode("utf-8", "surrogateescape"), values


def _name(tag: str) -> str:
    match = _NAME.search(tag.partition(">")[0])
    return html.unescape(match[2]) if match else ""


def _account_options(node: str) -> list[str]:
    return [option for option in _OPTION.findall(node) if game.canonical_key(_name(option)) in _ACCOUNT]


def _with_account(node: str, own: str) -> str:
    """One game's settings, but with the server, PCBID, cards and passwords from `own`."""
    options, paths = "".join(_account_options(own)), "".join(_CARD_PATHS.findall(own))
    node = _OPTION.sub(lambda match: "" if _account_options(match[0]) else match[0], node)
    node = _CARD_PATHS.sub("", node)
    if (options or paths) and not node.endswith("</game>"):
        node = re.sub(r"\s*/>$", "></game>", node)
    if paths and "<keypads" in node:
        node = node.replace("<keypads", f"<keypads{paths}", 1)
    elif paths:
        node = node.removesuffix("</game>") + f"<keypads{paths}/></game>"
    if options and "</options>" in node:
        before, end, after = node.rpartition("</options>")
        node = before + options + end + after
    elif options:
        node = re.sub(r"\s*<options\s*/>", "", node).removesuffix("</game>") + f"<options>{options}</options></game>"
    return node


def _keep_account(data: bytes, own: bytes) -> bytes:
    """spicecfg's settings with the server, PCBID, cards and passwords from `own`, even if it has none."""
    kept = {_name(node): node for node in _GAME.findall(own.decode("utf-8", "surrogateescape"))}

    def swap(match: re.Match) -> str:
        return _with_account(match[0], kept.pop(_name(match[0]), ""))

    text = _GAME.sub(swap, data.decode("utf-8", "surrogateescape"))
    # This game may only have settings in the file that's being replaced.
    rest = "".join(_with_account(f'<game name="{html.escape(name)}"/>', node) for name, node in kept.items()
                   if _account_options(node) or _CARD_PATHS.search(node))
    if rest:
        text = re.sub(r"<games\s*/>", "<games></games>", text)
        before, end, after = text.rpartition("</games>")
        text = before + rest + end + after if end else text
    return text.encode("utf-8", "surrogateescape")


def _split(args: list[str], keys: Iterable[str] = _ACCOUNT) -> tuple[list[str], list[str]]:
    """Flags for spice2x without the given ones, and those. By default, they belong to a server or a player."""
    others, found = [], []
    i = 0
    while i < len(args):
        key = game.canonical_key(args[i]) if args[i].startswith("-") and len(args[i]) > 1 else ""
        has_value = key in game.VALUE_OPTIONS or key in ("urlslash", "http11")
        size = 2 if has_value else 1
        (found if key in keys else others).extend(args[i:i + size])
        i += size
    return others, found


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
    files: dict[str, bytes | None]  # By their place in the game's state folder. None means it wasn't there.
    lights: list[str] | None = None  # Controllers that used their lights. Older backups don't say.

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
    files: dict[Path, bytes | None] = field(default_factory=dict)  # None removes a file that wasn't there yet.
    parts: list[str] = field(default_factory=list)  # What's different from now, for the player.
    cards: str = ""  # "replace" if it has other cards than now, or "remove" if it has none.


def _drive(state_dir: Path, saved: config.GameConfig) -> Path | None:
    """Drive C of the prefix Spice2Tux made for this game. Prefixes that players chose are never changed."""
    prefix = state_dir.resolve() / "prefix"
    drive = prefix / "drive_c"
    own = saved.wine_prefix or os.getenv("WINEPREFIX")
    return None if own or prefix.resolve() != prefix or drive.resolve() != drive else drive


def _setup_files(folder: Path, state_dir: Path, saved: config.GameConfig) -> list[Path]:
    """Every place where spice2x can keep this game's setup, in the prefix Spice2Tux made.

    These are the real places, because Wine adds links to them later, such as for drive C and Proton's user.
    """
    if not (drive := _drive(state_dir, saved)):
        return []
    default = game.spicecfg_path(folder, drive.parent, None)
    found = {}
    for path in (_spicecfg(folder, drive.parent, saved), default,
                 *(place / name for name in _FILES for place in (default.parent / "spice2x", default.parent))):
        with contextlib.suppress(OSError, RuntimeError):
            if (path := path.resolve()).is_relative_to(drive):
                found[path] = None
    return list(found)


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
                         if name.startswith("files/")} | {str(name): None for name in about["absent"]}
            ids = about.get("lights")
            found.append(Backup(path.stem, *(str(about.get(key, "")) for key in ("reason", "source", "folder")), files,
                                [str(i) for i in ids] if isinstance(ids, list) else None))
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, zipfile.BadZipFile, zlib.error):
            continue
    return found


def _used(state_dir: Path, backup_id: str) -> None:
    """Mark a backup as the last one used, so it's also the last to go."""
    with contextlib.suppress(OSError):
        folder = state_dir / BACKUPS
        # The clock can be set back, such as by another system on this PC.
        last = max((path.stat().st_mtime_ns for path in folder.glob("*.zip") if path.stem != backup_id), default=0)
        os.utime(folder / f"{backup_id}.zip", ns=(max(time.time_ns(), last + 1_000_000),) * 2)


def followed_files(old: Path, new: Path, state_dir: Path, saved: config.GameConfig, model: str) -> dict[Path, bytes]:
    """The spicecfg settings of a game that moved, if they have paths into its old folder to update."""
    changed = {}
    for path in _setup_files(new, state_dir, saved):
        if path.name not in _FILES and path.is_file():
            data = path.read_bytes()
            followed, _ = _follow_options(data, old, new, model, moved=True)
            if followed != data:
                changed[path] = followed
    return changed


def back_up(folder: Path, state_dir: Path, reason: str, *, source: str = "", also: Iterable[Path] = ()) -> str:
    """Keep the setup a game has now, and return the backup's ID. The caller holds the game's lock, and prunes."""
    root, saved = state_dir.resolve(), config.load_game_config(state_dir)

    def read(path: Path) -> bytes | None:
        return path.read_bytes() if path.is_file() else None

    # A restore never changes the name or the prefix, so they don't make a setup different.
    settings = json.dumps(asdict(replace(saved, name="", wine_prefix="")), indent=2).encode()
    files = {path.relative_to(root).as_posix(): read(path)
             for path in dict.fromkeys((*_setup_files(folder, state_dir, saved),
                                        *(root / name for name in config.SIZES), *also))} | {"config.json": settings}
    # Controls only work with a controller's lights the way they were when it was set up.
    drive = _drive(state_dir, saved)
    lit = sorted(lights.control_ids(state_dir, drive.parent)) if drive else None
    kept = backups(state_dir)
    same = next((backup for backup in sorted(kept, key=lambda backup: backup.reason == "spicecfg")
                 if backup.folder == str(folder) and lit in (None, backup.lights) and files.keys() <= backup.files.keys()
                 and all(data == (files[name] if name in files else read(root / name))
                         for name, data in backup.files.items())), None)
    # Opening spicecfg must never turn the way back from a copy or restore into one of its own backups.
    if same and same.reason != "spicecfg":
        _used(state_dir, same.id)
        return same.id
    if same:  # It replaces that one, so it also has to keep files from a prefix that isn't in use now.
        files = same.files | files
        lit = same.lights if lit is None else lit
    newest = int(kept[0].id) if kept else 0
    new_id = f"{max(int(time.time() * 1000), newest + 1):013}"
    about = {"reason": reason, "source": source, "folder": str(folder), "lights": lit,
             "absent": [name for name, content in files.items() if content is None]}
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        archive.writestr("backup.json", json.dumps(about))
        for name, content in files.items():
            if content is not None:
                archive.writestr(f"files/{name}", content)
    _write(state_dir / BACKUPS / f"{new_id}.zip", data.getvalue())
    _used(state_dir, new_id)
    return new_id


def prune(state_dir: Path, *keep: str) -> None:
    """Remove repeated backups and the ones used longest ago, once whatever a new one was made for has worked."""
    def path(backup: Backup) -> Path:
        return state_dir / BACKUPS / f"{backup.id}.zip"

    with contextlib.suppress(OSError):
        found = sorted(backups(state_dir), key=lambda backup: path(backup).stat().st_mtime_ns, reverse=True)
        stay: list[Backup] = []
        # Opening spicecfg comes last: its backups only go as repeated when the same setup really stays.
        for often in (False, True):
            count = 0
            for backup in (backup for backup in found if (backup.reason == "spicecfg") == often):
                repeated = often and any(
                    (other.folder, other.files, other.lights) == (backup.folder, backup.files, backup.lights)
                    for other in stay)
                if backup.id in keep or count < _KEEP and not repeated:
                    stay.append(backup)
                    count += 1
                else:
                    path(backup).unlink()


def compare(entry: config.GameEntry, backup: Backup, *, cards: bool = False) -> Change:
    """What restoring a backup would change. Cards only change if asked, so one added since then isn't lost."""
    folder, state_dir = Path(entry.path), config.game_state_dir(Path(entry.path))
    root, current = state_dir.resolve(), config.load_game_config(state_dir)
    with tempfile.TemporaryDirectory() as tmp:  # So old settings are checked like any others.
        if data := backup.files.get("config.json"):
            (Path(tmp) / "config.json").write_bytes(data)
        saved = replace(config.load_game_config(Path(tmp)), name=current.name, wine_prefix=current.wine_prefix)
    before = Path(backup.folder or entry.path)
    if before != folder:
        saved = config.follow_move(saved, before, folder)
    change = Change(saved)
    if saved != current:
        change.parts.append("launch settings")
    drive = _drive(state_dir, saved)
    had_cards = any(data is not None and name.endswith(f"/{_CARDS}") for name, data in backup.files.items())
    for name, data in backup.files.items():
        if name in config.SIZES:  # Buffers set in a terminal. They work with any prefix.
            if data != ((root / name).read_bytes() if (root / name).is_file() else None):
                change.files[root / name] = data
                change.parts.append("launch settings")
            continue
        try:
            path = (root / name).resolve()
        except (OSError, RuntimeError):
            continue
        if not drive or not path.is_relative_to(drive):
            continue
        if data is not None and before != folder and path.name not in _FILES:
            data, _ = _follow_options(data, before, folder, entry.model, moved=True)
        if data == (path.read_bytes() if path.is_file() else None):
            continue
        if path.name == _CARDS:
            change.cards = "replace" if had_cards else "remove"
            if not cards:
                continue
        change.files[path] = data
        change.parts.extend({_PATCHES: ["patches"], _CARDS: ["cards"]}.get(
            path.name, ["other spice2x settings"] if path.name in _EXTRAS else ["controls", "options"]))
    if drive and backup.lights is not None and "controls" not in change.parts:
        # The same controls stop working once a controller's lights are turned on.
        settings = _spicecfg(folder, drive.parent, saved)
        different = lights.planned_ids(state_dir, drive.parent) ^ set(backup.lights)
        if settings.resolve().is_relative_to(drive) and any(lights.is_bound(i, settings) for i in different):
            change.parts.append("controls")
    change.parts = list(dict.fromkeys(change.parts))
    return change


def left_alone(entry: config.GameEntry, saved: config.GameConfig) -> str:
    """What a restore can't bring back, because it's in a place the player chose."""
    folder, state_dir = Path(entry.path), config.game_state_dir(Path(entry.path))
    if not (drive := _drive(state_dir, saved)):
        return "Only the launch settings came back, because this game uses a Wine prefix you chose yourself."
    if not _spicecfg(folder, drive.parent, saved).resolve().is_relative_to(drive):
        return "Controls and options stay as they are, because you chose where spicecfg keeps them."
    return ""


def restore(entry: config.GameEntry, backup_id: str, *, cards: bool = False) -> tuple[Change, str]:
    """Bring back a backup. Also returns the ID of the one that undoes this."""
    folder = Path(entry.path)
    state_dir = config.game_state_dir(folder)
    with _locked(state_dir, busy="This game is still running. Close it, then try again."):
        backup = next((backup for backup in backups(state_dir) if backup.id == backup_id), None)
        if not backup:
            raise ValueError("This backup is no longer there. Choose another one.")
        change = compare(entry, backup, cards=cards)
        undo = back_up(folder, state_dir, "restore", also=change.files)
        _apply(state_dir, change.saved, change.files)
        _used(state_dir, backup_id)
        prune(state_dir, undo)
        with contextlib.suppress(OSError):
            audio_health.settings_changed(state_dir, entry.profile, change.saved)
            if "controls" in change.parts:
                if backup.lights is None:
                    lights.request(state_dir, set())  # It was for the controls that this replaced.
                else:
                    lights.follow_controls(state_dir, state_dir / "prefix", set(backup.lights))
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


def copy(source: config.GameEntry, target: config.GameEntry, *, cards: bool = False, account: bool = True) -> Copied:
    """Give a game the settings and controls of another installation. What this replaces is backed up first.

    `cards` includes the card manager's cards. Without `account`, the game keeps its own server, PCBID, card
    numbers, PINs and passwords.
    """
    source_state, target_state = (config.game_state_dir(Path(entry.path)) for entry in (source, target))
    target_state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _locked(source_state, target_state, busy="One of these games is still running. Close it, then try again."):
        return _copy(source, target, source_state, target_state, cards, account)


def _copy(source: config.GameEntry, target: config.GameEntry, source_state: Path, target_state: Path,
          cards: bool, account: bool) -> Copied:
    old, new = Path(source.path), Path(target.path)
    before, current = config.load_game_config(source_state), config.load_game_config(target_state)
    # Another version can need another spice2x program, so keep that too.
    saved = replace(config.follow_move(before, old, new),
                    name=current.name, wine_prefix=current.wine_prefix, exe=current.exe)
    if not account:
        saved.extra_spice_args = [*_split(saved.extra_spice_args)[0], *_split(current.extra_spice_args)[1]]
    source_prefix, target_prefix = _prefix(source_state, before), _prefix(target_state, saved)
    drive = _drive(target_state, saved)
    settings = _spicecfg(old, source_prefix, before)
    if not account:
        place = _spicecfg(new, target_prefix, saved).resolve()
        # The account can't be left out of a file that both games would use, or that is never changed here.
        if place == settings.resolve() or not drive or not place.is_relative_to(drive):
            saved.extra_spice_args = [*_split(saved.extra_spice_args, {"cfgpath"})[0],
                                      *_split(current.extra_spice_args, {"cfgpath"})[1]]
    result = Copied()
    values = [*saved.extra_spice_args, *(config.follow_path(str(script), old, new)
                                         for command in (before.pre_launch, before.post_exit)
                                         if command and (script := hooks.script_path(command)))]
    files: dict[Path, bytes | None] = {}
    for name in config.SIZES:  # Buffers set in a terminal aren't in the other settings.
        own = source_state / name
        files[target_state.resolve() / name] = own.read_bytes() if own.is_file() else None

    def add(path: Path, destination: Path, follow: bool = False) -> bool:
        if path.resolve() == destination.resolve():
            return False  # Both games use the same file already.
        if not drive or not destination.resolve().is_relative_to(drive):
            result.skipped = True
            return False
        data = path.read_bytes()
        if follow:
            if not account:  # So files that only the account uses aren't reported as missing.
                data = _keep_account(data, b"")
            data, options = _follow_options(data, old, new, source.model)
            values.extend(options)
            if not account:
                own = _spicecfg(new, target_prefix, current)
                data = _keep_account(data, own.read_bytes() if own.is_file() else b"")
        files[destination.resolve()] = data
        return True

    if settings.is_file() and settings.stat().st_size:
        result.controls = add(settings, _spicecfg(new, target_prefix, saved), follow=True)
    roaming, new_roaming = (game.spicecfg_path(folder, prefix, None).parent
                            for folder, prefix in ((old, source_prefix), (new, target_prefix)))
    if roaming.resolve() != new_roaming.resolve():
        for name in (*_EXTRAS, *([_CARDS] if cards else [])):
            if found := _extra(roaming, name):
                add(found, new_roaming / "spice2x" / name)
    result.missing = _missing(values, target_prefix, old, new)

    result.undo = back_up(new, target_state, "copy", source=source.name, also=files)
    _apply(target_state, saved, files)
    prune(target_state, result.undo)
    # The copy itself worked, so don't fail over the rest.
    with contextlib.suppress(OSError):
        audio_health.settings_changed(target_state, target.profile, saved)
        if result.controls:
            # A controller with lights has other names and buttons in spicecfg, so both have to move together.
            lights.follow_controls(target_state, target_prefix, lights.control_ids(source_state, source_prefix))
    return result
