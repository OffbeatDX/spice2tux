"""Desktop menu entries and Steam non-Steam shortcuts for individual games."""
import hashlib
import os
from pathlib import Path
import re
import shlex
import tempfile
import zlib


STEAM_RUNNING_MESSAGE = (
    "Steam is currently running. Close Steam first, then try again so Steam doesn't overwrite "
    "your new shortcut on exit."
)


def slugify(name: str, game_dir: Path) -> str:
    stem = re.sub(r"[^a-z0-9]+", "-", name.lower())[:80].strip("-") or "game"
    digest = hashlib.sha256(os.fsencode(game_dir.resolve())).hexdigest()[:16]
    return f"{stem}-{digest}"


def _double_quote(value: str) -> str:
    return '"' + re.sub(r'(["$`\\])', r'\\\1', value) + '"'


def _desktop_value(value: str) -> str:
    if "\0" in value:
        raise ValueError("Desktop entry values cannot contain NUL")
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")


def desktop_exec_quote(args: list[str]) -> str:
    """Encode argv for a desktop file, including the key file's own escape layer."""
    words = [arg if re.fullmatch(r"[\w./:@+,=-]+", arg) else _double_quote(arg) for arg in args]
    return _desktop_value(" ".join(words).replace("%", "%%"))


def _check_destination(path: Path, game_dir: Path) -> None:
    if path.parent.resolve().is_relative_to(game_dir):
        raise ValueError(f"Refusing to modify shortcuts inside the game folder: {path}")


def _atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(data)
            out.flush()
            tmp.chmod(mode)
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def _desktop_paths(game_dir: Path, name: str, applications_dir: Path | None) -> tuple[Path, Path]:
    if applications_dir is None:
        data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
        applications_dir = data_home / "applications"
    filename = f"spice2tux-{slugify(name, game_dir)}.desktop"
    return applications_dir / filename, Path.home() / "Desktop" / filename


def create_desktop_shortcut(
    game_dir: Path,
    display_name: str,
    launcher_bin: str | Path,
    *,
    extra_args: list[str] | None = None,
    applications_dir: Path | None = None,
    desktop_copy: bool = False,
    menu: bool = True,
) -> Path:
    """Add a game to the applications menu, the desktop, or both. Returns the menu's file, even without `menu`."""
    game_dir = game_dir.resolve()
    path, copy = _desktop_paths(game_dir, display_name, applications_dir)
    base = [str(launcher_bin), "--game", str(game_dir)]
    entry = f"""[Desktop Entry]
Type=Application
Name={_desktop_value(display_name)} (spice2x)
Exec={desktop_exec_quote(base + (extra_args or []))}
Icon=spice2tux
Categories=Game;
Terminal=false
StartupNotify=true
Actions=Configure;

[Desktop Action Configure]
Name=Configure
Exec={desktop_exec_quote(base + ["--", "-cfg"])}
""".encode("utf-8")
    desktop_copy = desktop_copy and copy.parent.is_dir()
    destinations = {path: 0o644} if menu else {}
    if desktop_copy:
        destinations[copy] = 0o755
    for destination in destinations:
        _check_destination(destination, game_dir)
    for destination, mode in destinations.items():
        _atomic_write(destination, entry, mode)
    # The file is named after the game, so this replaces the one from before the game was renamed.
    digest = path.stem[-16:]
    for old in find_desktop_shortcuts(path.parent):
        if old.stem.endswith(f"-{digest}") and old.name != path.name and any(
                old.parent == destination.parent for destination in destinations):
            old.unlink(missing_ok=True)
    return path


def remove_desktop_shortcut(
    game_dir: Path, display_name: str, *, applications_dir: Path | None = None
) -> bool:
    game_dir = game_dir.resolve()
    removed = False
    for path in _desktop_paths(game_dir, display_name, applications_dir):
        if path.is_file():
            _check_destination(path, game_dir)
            path.unlink()
            removed = True
    return removed


def find_desktop_shortcuts(applications_dir: Path) -> list[Path]:
    """Every shortcut made for a game, including ones for games that were renamed or removed since."""
    found = []
    for folder in (applications_dir, Path.home() / "Desktop"):
        for path in sorted(folder.glob("spice2tux-*.desktop")):
            if re.fullmatch(r"spice2tux-.+-[0-9a-f]{16}\.desktop", path.name):
                found.append(path)
    return found


def _folder_argument(folder: Path, quote) -> str:
    """A pattern for a folder in a command line, with any quotes and with or without a slash at the end."""
    text = "(?:" + "|".join(re.escape(form) for form in {str(folder), quote(str(folder)).removeprefix('"').removesuffix('"')}) + ")/?"
    return rf"""(?:(?P<quote>["'])(?P<option>--game=)?{text}(?P=quote)|{text})(?=\s|$)"""


def _follow_move(text: str, old: Path, new: Path, quote) -> str:
    """A command line with the old folder, and paths inside it, updated. The rest of a path keeps its own quoting."""
    def double(folder: Path) -> str:
        return quote(str(folder)).removeprefix('"').removesuffix('"')

    def single(folder: Path) -> str:
        return str(folder).replace("'", "'\"'\"'")

    def follow(match: re.Match) -> str:
        if rest := match["double"]:
            return f'"{match["double_option"] or ""}{double(new)}/{rest}"'
        if rest := match["single"]:
            return f"'{match['single_option'] or ''}{single(new)}/{rest}'"
        if rest := match["bare"]:
            return f'"{double(new)}/{rest}"' if quote(str(new)).startswith('"') else f"{new}/{rest}"
        return (match["option"] or "") + quote(str(new))

    forms = "(?:" + "|".join(map(re.escape, dict.fromkeys((str(old), double(old))))) + ")"
    inside = (rf"""|"(?P<double_option>--?[\w-]+=)?{forms}/(?P<double>(?:\\+.|[^"\\])+)"(?=\s|$)"""
              rf"""|'(?P<single_option>--?[\w-]+=)?{re.escape(single(old))}/(?P<single>(?:[^']|'"'"')+)'(?=\s|$)"""
              rf"""|{forms}/(?P<bare>[^\s"'\\]+)(?=\s|$)""")
    # In one go, because the new place can contain the old one's path.
    return re.sub(rf"(?<![^\s=])(?:{_folder_argument(old, quote)}{inside})", follow, text)


def move_desktop_shortcuts(old: Path, new: Path, applications_dir: Path | None = None) -> int:
    """Make a moved game's menu and desktop shortcuts open its new folder."""
    if applications_dir is None:
        applications_dir = _desktop_paths(new, "", None)[0].parent
    # There may be a link in the old place now, so don't follow it.
    before = hashlib.sha256(os.fsencode(old)).hexdigest()[:16]
    after = slugify("", new)[-16:]
    moved = 0
    if before == after:
        return moved
    for path in find_desktop_shortcuts(applications_dir):
        if not path.stem.endswith(f"-{before}"):
            continue
        destination = path.with_name(path.name.replace(f"-{before}.desktop", f"-{after}.desktop"))
        _check_destination(destination, new)
        lines = [_follow_move(line, old, new, lambda value: desktop_exec_quote([value]))
                 if line.startswith("Exec=") else line for line in path.read_text(encoding="utf-8").split("\n")]
        _atomic_write(destination, "\n".join(lines).encode("utf-8"), path.stat().st_mode & 0o777)
        path.unlink()
        moved += 1
    return moved


def parse_binary_vdf(data: bytes) -> dict:
    """Read the binary KeyValues types used by Steam shortcuts, rejecting lossy edits."""
    pos = 0

    def read_string() -> str:
        nonlocal pos
        end = data.find(b"\0", pos)
        if end == -1:
            raise ValueError("Unterminated VDF string")
        value = data[pos:end].decode("utf-8")
        pos = end + 1
        return value

    def read_map() -> dict:
        nonlocal pos
        result = {}
        while pos < len(data):
            kind = data[pos]
            pos += 1
            if kind == 0x08:
                return result
            key = read_string()
            if key in result:
                raise ValueError(f"Duplicate VDF key: {key!r}")
            if kind == 0x00:
                result[key] = read_map()
            elif kind == 0x01:
                result[key] = read_string()
            elif kind == 0x02:
                if pos + 4 > len(data):
                    raise ValueError("Truncated VDF integer")
                result[key] = int.from_bytes(data[pos:pos + 4], "little")
                pos += 4
            else:
                raise ValueError(f"Unsupported VDF type: {kind:#x}")
        raise ValueError("Unterminated VDF map")

    root = read_map()
    if pos != len(data):
        raise ValueError("Trailing bytes after VDF root")
    return root


def dump_binary_vdf(obj: dict) -> bytes:
    data = bytearray()

    def write_string(value: str) -> None:
        if not isinstance(value, str) or "\0" in value:
            raise ValueError("VDF strings must be text without NUL")
        data.extend(value.encode("utf-8"))
        data.append(0)

    def write_map(values: dict) -> None:
        for key, value in values.items():
            if isinstance(value, dict):
                data.append(0x00)
                write_string(key)
                write_map(value)
            elif isinstance(value, str):
                data.append(0x01)
                write_string(key)
                write_string(value)
            elif isinstance(value, int) and 0 <= value <= 0xFFFFFFFF:
                data.append(0x02)
                write_string(key)
                data.extend(value.to_bytes(4, "little"))
            else:
                raise ValueError(f"Unsupported VDF value for {key!r}")
        data.append(0x08)

    write_map(obj)
    return bytes(data)


def steam_shortcut_appid(exe: str, app_name: str) -> int:
    return (zlib.crc32((exe + app_name).encode("utf-8")) | 0x80000000) & 0xFFFFFFFF


def _read_process_file(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        return b""


def _is_steam_process(process: Path, uid: int) -> bool:
    try:
        if process.stat().st_uid != uid:
            return False
        if _read_process_file(process / "comm").rstrip(b"\n") != b"steam":
            # Only argv[0] identifies the executable. Other arguments may mention Steam.
            argv0 = _read_process_file(process / "cmdline").partition(b"\0")[0]
            if os.path.basename(argv0) != b"steam" and (process / "exe").readlink().name != "steam":
                return False
        return b"State:\tZ" not in _read_process_file(process / "status")
    except OSError:
        return False  # The process may have exited or be inaccessible.


def is_steam_running(home: Path | None = None, proc_root: Path = Path("/proc")) -> bool:
    """Check the current user's Steam PID, then look for clients without a valid PID file."""
    uid = os.getuid()
    pid = _read_process_file((home or Path.home()) / ".steam/steam.pid").strip()
    if pid.isdigit() and _is_steam_process(proc_root / pid.decode("ascii"), uid):
        return True
    try:
        return any(_is_steam_process(process, uid) for process in proc_root.iterdir()
                   if process.name.isdecimal())
    except OSError:
        return False


def find_steam_userdata_dirs(home: Path | None = None) -> list[Path]:
    home = home or Path.home()
    roots = (
        home / ".local/share/Steam",
        home / ".steam/steam",
        home / ".var/app/com.valvesoftware.Steam/.local/share/Steam",
    )
    users = []
    for root in roots:
        for user in sorted((root / "userdata").glob("*")):
            if re.fullmatch(r"[0-9]+", user.name) and user.name != "0" and user.is_dir():
                resolved = user.resolve()
                if resolved not in users:
                    users.append(resolved)
    return users


def _matches_game(entry: dict, game_dir: Path, exe: str) -> bool:
    fields = {key.lower(): value for key, value in entry.items()}
    tags = fields.get("tags", {})
    launcher = fields.get("exe", "")
    tagged = isinstance(tags, dict) and "spice2tux" in tags.values()
    if not tagged and launcher != exe and Path(str(launcher).strip('"')).name != "spice2tux":
        return False

    options = fields.get("launchoptions", "")
    if not isinstance(options, str):
        return False
    # Anything before %command% belongs to a wrapper such as gamescope, and anything after -- to spice2x.
    options = options.rpartition("%command%")[2]
    ours = re.split(r"(?:^|\s)--(?=\s|$)", options, maxsplit=1)[0]
    folder = _folder_argument(game_dir, _double_quote)
    if found := re.search(r"""(?:^|\s)(?:--game(?:=|\s+)|(?=["']--game=))""", ours):
        return re.match(folder, ours[found.end():]) is not None
    # Without --game the launcher uses Steam's working directory.
    return re.fullmatch(folder, str(fields.get("startdir", ""))) is not None


def _next_key(values: dict) -> str:
    return str(max((int(k) for k in values if k.isdecimal()), default=-1) + 1)


def _update_steam_entry(entries: dict, game_dir: Path, fields: dict) -> None:
    for entry in entries.values():
        if isinstance(entry, dict) and _matches_game(entry, game_dir, fields["Exe"]):
            break
    else:
        entry = entries[_next_key(entries)] = {}

    # Steam may change key capitalization. Keep user tags, play history and settings.
    keys = {key.lower(): key for key in entry}
    for key, value in fields.items():
        entry[keys.get(key.lower(), key)] = value
    defaults = {
        "IsHidden": 0, "AllowDesktopConfig": 1, "AllowOverlay": 1,
        "OpenVR": 0, "Devkit": 0, "LastPlayTime": 0,
    }
    for key, value in defaults.items():
        if key.lower() not in keys:
            entry[key] = value
    tags = entry.setdefault(keys.get("tags", "tags"), {})
    if not isinstance(tags, dict):
        raise ValueError("Invalid tags map in Steam shortcut")
    if "spice2tux" not in tags.values():
        tags[_next_key(tags)] = "spice2tux"


def _starts_spice2tux(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    fields = {key.lower(): value for key, value in entry.items()}
    if Path(str(fields.get("exe", "")).strip('"')).name == "spice2tux":
        return True
    # Someone may have put a wrapper such as gamescope in front.
    tags = fields.get("tags", {})
    return (isinstance(tags, dict) and "spice2tux" in tags.values()
            and "spice2tux" in str(fields.get("launchoptions", "")))


def _app_name(entry: dict) -> str:
    return next((str(value) for key, value in entry.items() if key.lower() == "appname"), "") or "Unnamed"


def find_steam_shortcuts(userdata_dirs: list[Path] | None = None) -> tuple[dict[Path, list[str]], list[Path]]:
    """Names of the games added to each Steam account, and any library files that can't be read."""
    found, unreadable = {}, []
    for user in find_steam_userdata_dirs() if userdata_dirs is None else userdata_dirs:
        path = user / "config/shortcuts.vdf"
        try:
            entries = parse_binary_vdf(path.read_bytes()).get("shortcuts")
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            unreadable.append(path)
            continue
        if isinstance(entries, dict) and (names := [_app_name(e) for e in entries.values() if _starts_spice2tux(e)]):
            found[path] = names
    return found, unreadable


def remove_from_steam(paths: list[Path]) -> None:
    """Take every Spice2Tux entry out of these library files. Steam must be closed."""
    for path in paths:
        original = path.read_bytes()
        root = parse_binary_vdf(original)
        kept = [entry for entry in root["shortcuts"].values() if not _starts_spice2tux(entry)]
        root["shortcuts"] = {str(i): entry for i, entry in enumerate(kept)}
        backup = path.with_suffix(".vdf.bak")
        if not backup.exists():
            _atomic_write(backup, original)
        _atomic_write(path, dump_binary_vdf(root))


def move_steam_shortcuts(old: Path, new: Path, launcher_bin: str | Path, *,
                         userdata_dirs: list[Path] | None = None, check_running: bool = True) -> int:
    """Make a moved game's Steam entries open its new folder, keeping their name, artwork and play time.

    Steam must be closed, but only if there's something to change.
    """
    changes, unreadable = [], []
    exe = _double_quote(str(launcher_bin))
    for user in find_steam_userdata_dirs() if userdata_dirs is None else userdata_dirs:
        path = user / "config/shortcuts.vdf"
        try:
            original = path.read_bytes()
            root = parse_binary_vdf(original)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            unreadable.append(path)
            continue
        entries = root.get("shortcuts")
        found = [entry for entry in entries.values() if isinstance(entry, dict) and _matches_game(entry, old, exe)
                 ] if isinstance(entries, dict) else []
        for entry in found:
            for key, value in entry.items():
                if key.lower() in ("startdir", "launchoptions") and isinstance(value, str):
                    entry[key] = _follow_move(value, old, new, _double_quote)
        if found:
            changes.append((path, original, dump_binary_vdf(root), len(found)))
    if changes and check_running and is_steam_running():
        raise RuntimeError(STEAM_RUNNING_MESSAGE)
    for path, original, updated, _ in changes:
        _check_destination(path, new)
        backup = path.with_suffix(".vdf.bak")
        if not backup.exists():
            _atomic_write(backup, original)
        _atomic_write(path, updated)
    if unreadable:
        raise ValueError(f"Cannot read {unreadable[0]}")
    return sum(count for *_, count in changes)


def add_to_steam(
    game_dir: Path,
    display_name: str,
    launcher_bin: str | Path,
    *,
    extra_args: list[str] | None = None,
    userdata_dirs: list[Path] | None = None,
    check_running: bool = True,
) -> list[Path]:
    """Update each account's shortcuts while Steam is closed."""
    if check_running and is_steam_running():
        raise RuntimeError(STEAM_RUNNING_MESSAGE)
    if userdata_dirs is None:
        userdata_dirs = find_steam_userdata_dirs()
    if not userdata_dirs:
        raise RuntimeError("No Steam userdata directories found. Sign into Steam and exit it first.")

    game_dir = game_dir.resolve()
    exe = _double_quote(str(launcher_bin))
    start_dir = _double_quote(str(game_dir))
    options = f"--game {start_dir}"
    if extra_args:
        options += " " + shlex.join(extra_args)
    fields = {
        "appid": steam_shortcut_appid(exe, display_name),
        "AppName": display_name,
        "Exe": exe,
        "StartDir": start_dir,
        "LaunchOptions": options,
    }
    paths = []
    for user in userdata_dirs:
        path = user / "config/shortcuts.vdf"
        _check_destination(path, game_dir)
        try:
            original = path.read_bytes()
        except FileNotFoundError:
            original = None
            root = {"shortcuts": {}}
        else:
            try:
                root = parse_binary_vdf(original)
            except ValueError as err:
                raise ValueError(f"Cannot read {path}: {err}") from err
        entries = root.get("shortcuts")
        if not isinstance(entries, dict):
            raise ValueError(f"Missing shortcuts map in {path}")

        _update_steam_entry(entries, game_dir, fields)
        updated = dump_binary_vdf(root)
        if updated != original:
            backup = path.with_suffix(".vdf.bak")
            if original is not None and not backup.exists():
                _atomic_write(backup, original)
            _atomic_write(path, updated)
        paths.append(path)
    return paths
