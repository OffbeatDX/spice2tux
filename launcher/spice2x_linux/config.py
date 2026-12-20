"""Per-game state paths and persistent audio buffer preferences."""
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import tempfile

ASIO_SIZES = ("32", "64", "128", "256", "512", "1024")
PW_SIZES = ("16", *ASIO_SIZES)
SIZES = {
    "pw-quantum": PW_SIZES,
    "asio-buffer": ASIO_SIZES,
}
ASIO_DEFAULTS = {
    "LDJ": "32",
    "KFC": "64",
    "M39": "64",
}


def data_root() -> Path:
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    return base / "spice2x-linux"


def runtime_dir() -> Path:
    """Shared Linux-only DLL overlay (DXVK, stubs, optional plugins) kept outside game folders."""
    override = os.environ.get("SPICE2X_LINUX_RUNTIME")
    return Path(override).expanduser().resolve() if override else data_root() / "runtime"


def game_state_dir(game_dir: Path) -> Path:
    resolved = game_dir.resolve()
    digest = hashlib.sha256(os.fsencode(resolved)).hexdigest()[:16]
    return data_root() / "games" / digest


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
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as tmp_file:
            tmp = Path(tmp_file.name)
            try:
                tmp_file.write((value + "\n").encode("ascii"))
                tmp_file.flush()
                tmp.replace(self.path)
            finally:
                tmp.unlink(missing_ok=True)


def buffer_prefs(state: Path, profile: str | None, opts: dict) -> dict[str, BufferPref]:
    prefs = {
        "pw-quantum": BufferPref(state / "pw-quantum", "PipeWire", "32", opts.get("pw-quantum")),
    }
    if profile in ASIO_DEFAULTS or opts.get("asio-buffer"):
        default = ASIO_DEFAULTS.get(profile or "", "64")
        prefs["asio-buffer"] = BufferPref(state / "asio-buffer", "ASIO", default, opts.get("asio-buffer"))
    return prefs
