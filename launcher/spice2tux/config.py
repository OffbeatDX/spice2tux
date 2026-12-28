"""Linux-only per-game state, preferences, and saved game library."""
import contextlib
from dataclasses import asdict, dataclass, field, replace
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import tempfile

from . import game
from .versions import VERSION_NAMES, is_automatic_name

BUFFER_SIZES = ("16", "32", "64", "128", "256", "512", "1024")
SIZES = {
    "pw-quantum": BUFFER_SIZES,
    "asio-buffer": BUFFER_SIZES,
}
ASIO_DEFAULTS = {
    "LDJ": "32",
    "KFC": "64",
    "M39": "64",
}
AUDIO_PRESETS = {
    "ultra-low": ("16", "16"),
    "low": ("32", "32"),
    "balanced": ("64", "64"),
    "safe": ("128", "128"),
}
MAIN_REFRESH = ("auto", "60", "120")
SUB_REFRESH = ("keep", "60", "120")
_CHOICES = {
    "audio": ("auto", "pipewire", "wineasio", "wasapi"),
    "audio_preset": ("", *AUDIO_PRESETS),
    "gpu_profile": ("auto", "standard", "peak"),
    "main_refresh": MAIN_REFRESH,
    "sub_refresh": SUB_REFRESH,
    "controller_mode": ("", "raw", "mapped"),
}


def data_root() -> Path:
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    return base / "spice2tux"


def install_root() -> Path:
    return Path(__file__).resolve().parents[2]


def bundled_runtime_dir() -> Path:
    """Read-only runtime shipped alongside a packaged install (e.g. /usr/lib/spice2tux/runtime)."""
    return install_root() / "runtime"


def runtime_dir() -> Path:
    """Shared Linux-only DLL overlay (DXVK, stubs, optional plugins) kept outside game folders."""
    override = os.environ.get("SPICE2TUX_RUNTIME")
    return Path(override).expanduser().resolve() if override else data_root() / "runtime"


def runtime_file(runtime: Path, *parts: str) -> Path | None:
    """Resolve a shipped runtime file in the user runtime first, then the install's bundled runtime."""
    for base in (runtime, bundled_runtime_dir()):
        cand = base.joinpath(*parts)
        if cand.is_file():
            return cand
    return None


def runtime_plugin_dirs(runtime: Path) -> list[Path]:
    """Return existing plugin directories with user runtime entries taking precedence."""
    dirs: list[Path] = []
    seen: set[Path] = set()
    for base in (runtime, bundled_runtime_dir()):
        plugins = base / "plugins"
        if not plugins.is_dir():
            continue
        resolved = plugins.resolve()
        if resolved not in seen:
            seen.add(resolved)
            dirs.append(plugins)
    return dirs


def game_state_dir(game_dir: Path) -> Path:
    resolved = game_dir.resolve()
    digest = hashlib.sha256(os.fsencode(resolved)).hexdigest()[:16]
    return data_root() / "games" / digest


def _read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _valid_string(value: object) -> bool:
    return isinstance(value, str) and "\x00" not in value


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(text)
            f.flush()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


@dataclass
class GameConfig:
    audio: str = "auto"
    audio_preset: str = ""
    gpu_profile: str = "auto"
    main_refresh: str = "auto"
    sub_refresh: str = "keep"
    keep_refresh: bool = False
    fps: bool = False
    guest: bool = False
    panel: str = ""
    controller_mode: str = ""
    wine: str = ""
    wine_prefix: str = ""
    pre_launch: str = ""
    post_exit: str = ""
    wine_effects: bool = False
    wine_keysounds: bool = False
    exe: str = ""
    extra_spice_args: list[str] = field(default_factory=list)
    name: str = ""


def load_game_config(state_dir: Path) -> GameConfig:
    data = _read_json(state_dir / "config.json")
    if not isinstance(data, dict):
        data = {}
    cfg = GameConfig()
    # A missing or invalid JSON setting still honors the legacy clock policy.
    if data.get("gpu_profile") not in _CHOICES["gpu_profile"]:
        try:
            data["gpu_profile"] = (state_dir / "gpu-profile").read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            pass
    for key, default in vars(cfg).items():
        value = data.get(key)
        if not isinstance(value, type(default)):
            continue
        if key in _CHOICES and value not in _CHOICES[key]:
            continue
        if isinstance(value, str) and not _valid_string(value):
            continue
        if key == "extra_spice_args" and not all(map(_valid_string, value)):
            continue
        setattr(cfg, key, value)
    return cfg


def save_game_config(state_dir: Path, cfg: GameConfig) -> Path:
    path = state_dir / "config.json"
    _atomic_write(path, json.dumps(asdict(cfg), indent=2) + "\n")
    return path


@dataclass
class GameEntry:
    path: str
    name: str
    model: str = ""
    profile: str = ""
    moved_from: list[str] = field(default_factory=list)  # Shortcuts can still use these folders.


def load_registry(path: Path | None = None) -> list[GameEntry]:
    data = _read_json(path or data_root() / "games.json")
    if not isinstance(data, list):
        return []
    entries = []
    for item in data:
        if not isinstance(item, dict):
            continue
        if not all(_valid_string(item.get(k)) and item[k] for k in ("path", "name")):
            continue
        entry = GameEntry(item["path"], item["name"])
        for key in ("model", "profile"):
            if _valid_string(item.get(key)):
                setattr(entry, key, item[key])
        if isinstance(moved_from := item.get("moved_from"), list):
            entry.moved_from = [old for old in moved_from if _valid_string(old) and old]
        entries.append(entry)
    return entries


def _save_registry(entries: list[GameEntry], path: Path | None) -> None:
    data = [asdict(entry) for entry in entries]
    _atomic_write(path or data_root() / "games.json", json.dumps(data, indent=2) + "\n")


def automatic_name(folder: Path, model: str) -> str:
    """The game's title and version, following any config files its spice2x options point to."""
    state_dir = game_state_dir(folder)
    saved = load_game_config(state_dir)
    prefix = Path(saved.wine_prefix or os.getenv("WINEPREFIX") or state_dir / "prefix").expanduser()
    cli = game.parse_spice_args(saved.extra_spice_args)
    options = game.saved_options(game.spicecfg_path(folder, prefix, cli.get("cfgpath")), model) | cli
    return game.default_name(folder, model, game.date_code(folder, prefix, options))


def register_game(game_dir: Path, name: str, model: str = "", profile: str | None = None,
                  *, path: Path | None = None) -> list[GameEntry]:
    """Upsert by resolved path. An empty name keeps the user's existing label."""
    resolved = game_dir.expanduser().resolve()
    entries = load_registry(path)
    for i, entry in enumerate(entries):
        if entry.path == str(resolved):
            updated = replace(entry, name=name or entry.name, model=model, profile=profile or "")
            if updated == entry:
                return entries
            entries[i] = updated
            break
    else:
        entries.append(GameEntry(str(resolved), name or automatic_name(resolved, model), model, profile or ""))
    _save_registry(entries, path)
    return entries


def name_games(*, only: Path | None = None, path: Path | None = None) -> list[GameEntry]:
    """The library, with games renamed to their title and version, including after an update.

    A name the player chose is saved in the game's settings, and stays. `only` limits the check to one game.
    """
    entries = load_registry(path)
    changed = False
    for entry in entries:
        folder = Path(entry.path)
        automatic = is_automatic_name(entry.name)
        if (only and folder != only) or not (automatic or entry.name == folder.name):
            continue
        if load_game_config(game_state_dir(folder)).name:
            continue
        name = automatic_name(folder, entry.model)
        # Keep the last known version while the game's drive isn't connected.
        if name != entry.name and (not automatic or name in VERSION_NAMES):
            entry.name = name
            changed = True
    if changed:
        _save_registry(entries, path)
    return entries


def remove_game(game_dir: Path, *, path: Path | None = None) -> bool:
    resolved = str(game_dir.expanduser().resolve())
    entries = load_registry(path)
    remaining = [entry for entry in entries if entry.path != resolved]
    if len(remaining) == len(entries):
        return False
    _save_registry(remaining, path)
    return True


def follow_move(cfg: GameConfig, old: Path, new: Path) -> GameConfig:
    """The same settings, with any that point inside the game's folder updated."""
    # Flags can also use Wine's name for a Linux path, such as Z:\\games\\LDJ.
    pairs = [(str(old), str(new))]
    pairs += [(before.replace("/", "\\"), after.replace("/", "\\")) for before, after in pairs]

    def follow(arg: str) -> str:
        for before, after in pairs:
            arg = re.sub(r"(?<![^\s=:;,])" + re.escape(before) + r"(?=[\\/]|$)", lambda _: after, arg)
        return arg

    cfg = replace(cfg, extra_spice_args=[follow(arg) for arg in cfg.extra_spice_args])
    for key in ("pre_launch", "post_exit"):
        with contextlib.suppress(ValueError):  # Leave a command with unfinished quotes alone.
            args = shlex.split(getattr(cfg, key))
            if (followed := [follow(arg) for arg in args]) != args:
                setattr(cfg, key, shlex.join(followed))
    return cfg


def move_game(old: Path, new: Path, *, path: Path | None = None) -> GameEntry:
    """Point a saved game at the folder it's in now. Its settings, Wine prefix and logs come along.

    If the new folder already has some from an earlier time, they swap places, so nothing is lost.
    """
    entries = load_registry(path)
    index = next(i for i, entry in enumerate(entries) if entry.path == str(old))
    source, target = game_state_dir(old), game_state_dir(new)
    spare = source.with_name(source.name + ".moving")

    def swap() -> None:
        for before, after in ((target, spare), (source, target), (spare, source)):
            if before.is_dir():
                before.rename(after)

    with contextlib.ExitStack() as stack:
        for folder in (source, target):
            if folder.is_dir():
                lock = stack.enter_context((folder / "launch.lock").open("a"))
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise ValueError("This game is still running. Close it, then try again.") from None
        swap()
        try:
            if (target / "config.json").is_file():
                cfg = load_game_config(target)
                if (followed := follow_move(cfg, old, new)) != cfg:
                    save_game_config(target, followed)
            entry = entries[index]
            moved_from = [folder for folder in [*entry.moved_from, str(old)] if folder != str(new)]
            entries[index] = entry = replace(entry, path=str(new), moved_from=list(dict.fromkeys(moved_from)))
            _save_registry(entries, path)
        except BaseException:
            swap()
            raise
    return entry


def reorder_games(order: list[str], *, path: Path | None = None) -> None:
    """Sort the library like the given paths. Games that aren't listed go last."""
    position = {game_path: i for i, game_path in enumerate(order)}
    entries = load_registry(path)
    ordered = sorted(entries, key=lambda entry: position.get(entry.path, len(position)))
    if ordered != entries:
        _save_registry(ordered, path)


def window_file() -> Path:
    return data_root() / "window.json"


def sidebar_width() -> int:
    """The width the player gave the sidebar in pixels, or 0 for the default."""
    data = _read_json(window_file())
    width = data.get("sidebar_width") if isinstance(data, dict) else 0
    return width if type(width) is int and 0 < width < 10000 else 0


def save_sidebar_width(width: int) -> None:
    _atomic_write(window_file(), json.dumps({"sidebar_width": width}) + "\n")


def find_registered_game(query: str, *, path: Path | None = None) -> GameEntry | None:
    query = query.casefold()
    entries = load_registry(path)
    for entry in entries:
        if entry.path.casefold() == query:
            return entry
    for entry in entries:
        if query in (Path(entry.path).name.casefold(), entry.name.casefold()):
            return entry
    for entry in entries:
        if query in map(str.casefold, entry.moved_from):
            return entry
    return None


@dataclass(frozen=True)
class BufferPref:
    path: Path
    label: str
    default: str
    override: str | None

    @property
    def sizes(self) -> tuple[str, ...]:
        return SIZES[self.path.name]

    @property
    def saved(self) -> str:
        try:
            value = self.path.read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            return self.default
        return value if value in self.sizes else self.default

    @property
    def requested(self) -> str:
        return self.override or self.saved

    def save(self, value: str) -> None:
        if value not in self.sizes:
            raise ValueError(f"Invalid {self.label} buffer size: {value}")
        if value == self.default:
            self.path.unlink(missing_ok=True)
            return
        _atomic_write(self.path, value + "\n")


def buffer_prefs(state: Path, profile: str | None, opts: dict,
                 saved_cfg: GameConfig | None = None) -> dict[str, BufferPref]:
    preset = opts.get("audio-preset") or (saved_cfg.audio_preset if saved_cfg else "")
    quantum, block = AUDIO_PRESETS.get(preset, ("32", ASIO_DEFAULTS.get(profile or "", "64")))
    prefs = {
        "pw-quantum": BufferPref(state / "pw-quantum", "PipeWire", quantum, opts.get("pw-quantum")),
    }
    if profile in ASIO_DEFAULTS or opts.get("asio-buffer") or preset in AUDIO_PRESETS:
        prefs["asio-buffer"] = BufferPref(state / "asio-buffer", "ASIO", block, opts.get("asio-buffer"))
    return prefs
