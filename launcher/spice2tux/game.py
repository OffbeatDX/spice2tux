"""Game detection, spicecfg inspection, and non-destructive option handling."""
import os
from pathlib import Path, PureWindowsPath
import pwd
from typing import NamedTuple
import xml.etree.ElementTree as ET


class Title(NamedTuple):
    settings_name: str
    display_name: str
    dll: str
    default_rate: int = 44100


GAMES = {
    "KFC": Title("Sound Voltex", "SOUND VOLTEX", "soundvoltex.dll", 44100),
    "LDJ": Title("Beatmania IIDX", "beatmania IIDX", "bm2dx.dll", 44100),
    "M39": Title("Pop'n Music", "pop'n music", "popn.dll", 44100),
}

# Canonicalize known spice2x option aliases so host checks never miss user config.
ALIASES = {
    "sp2x-iidxtdjw": "iidxtdjw",
    "sp2x-windowsize": "windowsize",
    "sp2x-windowpos": "windowpos",
    "sp2x-windowborder": "windowborder",
    "sp2x-autoorientation": "autoorientation",
    "sp2x-lowlatencysharedaudio": "lowlatencysharedaudio",
    "sp2x-asiobuffersize": "asiobuffersize",
    "dxmainadapter": "monitor",
}

# Options that take a following value argument (so negative values like
# `-windowpos -1920,0` are not misread as separate flags).
VALUE_OPTIONS = {
    "e", "exec", "modules", "cfgpath", "url", "p", "monitor",
    "windowsize", "windowpos", "windowborder", "autoorientation",
    "iidxwsubsize", "iidxwsubpos", "sdvxwsubsize", "sdvxwsubpos",
    "popnwsubsize", "popnwsubpos", "audiobackend", "asiodriverid",
    "asioconvert", "asiobuffersize", "asiodownmix", "exclusivebuffer",
    "downmix", "resample", "iidxasio", "sdvxasio", "iidxsounddevice",
    "winedmo", "runas",
}


def canonical_key(flag: str) -> str:
    raw = flag.lstrip("-").casefold()
    stripped = raw.removeprefix("sp2x-")
    return ALIASES.get(raw, ALIASES.get(stripped, stripped))


def parse_spice_args(args: list[str]) -> dict[str, str]:
    """Extract canonical option names and values without losing negative values."""
    result: dict[str, str] = {}
    i = 0
    while i < len(args):
        arg = args[i]
        if arg.startswith("-") and len(arg) > 1:
            k = canonical_key(arg)
            if k in VALUE_OPTIONS and i + 1 < len(args):
                result.setdefault(k, args[i + 1])
                i += 2
                continue
            result.setdefault(k, "")
        i += 1
    return result


def resolve_wine_path(game_dir: Path, prefix: Path, value: str) -> Path:
    path = PureWindowsPath(value)
    if path.drive and path.is_absolute():
        drive = prefix / "dosdevices" / path.drive.lower()
        if path.drive.lower() == "z:" and not drive.exists():
            drive = Path("/")
        return drive.joinpath(*path.parts[1:])
    return game_dir / value.replace("\\", "/")


def spicecfg_path(game_dir: Path, prefix: Path, override: str | None) -> Path:
    if override:
        return resolve_wine_path(game_dir, prefix, override)
    user = pwd.getpwuid(os.getuid()).pw_name
    return prefix / "drive_c/users" / user / "AppData/Roaming/spicetools.xml"


def saved_options(xml_path: Path, model: str) -> dict[str, str]:
    if model not in GAMES:
        return {}
    try:
        root = ET.parse(xml_path).getroot()
    except (OSError, ET.ParseError, ValueError, LookupError):
        return {}
    target_name = GAMES[model].settings_name
    for node in root.findall("game"):
        if node.get("name") == target_name:
            saved: dict[str, str] = {}
            for opt in node.findall("options/option"):
                name = opt.get("name", "")
                val = opt.get("value", "")
                if name and val:
                    saved.setdefault(canonical_key(name), val)
            return saved
    return {}


def ea3_files(game_dir: Path, prefix: Path, override: str | None) -> list[Path]:
    prop = game_dir / "prop"
    if override:
        candidates = [resolve_wine_path(game_dir, prefix, override)]
    else:
        names = ("ea3-config.xml", "ea3-cfg.xml", "eamuse-config.xml")
        candidates = [prop / name for name in names if (prop / name).is_file()]
    ident = prop / "ea3-ident.xml"
    if ident.is_file():
        candidates.append(ident)
    return candidates


def read_identity(game_dir: Path, prefix: Path, override: str | None) -> tuple[str, str, str]:
    """Return (model, spec, configured_service_url)."""
    model = ""
    spec = ""
    service_url = ""
    for path in ea3_files(game_dir, prefix, override):
        try:
            root = ET.fromstring(path.read_text(encoding="utf-8-sig", errors="replace"))
        except (OSError, ET.ParseError):
            continue
        if not model:
            m = root.findtext("soft/model", "").strip()
            if m:
                model = m
                spec = root.findtext("soft/spec", "").strip()
        if not service_url:
            url = root.findtext("network/services", "").strip()
            if url:
                service_url = url
    return model, spec, service_url


def detect_profile(game_dir: Path, modules_dir: Path, model: str, spec: str, options: dict[str, str]) -> str | None:
    if model == "LDJ":
        if any((base / "libaio.dll").is_file() for base in (modules_dir, game_dir)):
            return "LDJ"
    if model == "M39" and spec == "D" and (modules_dir / "libaio-iob2_video.dll").is_file():
        return "M39"
    if model == "KFC" and spec in ("G", "H"):
        return "KFC"
    return None


class GameInfo(NamedTuple):
    model: str
    spec: str
    profile: str | None
    modules_dir: Path
    options: dict[str, str]
    ea3_service_url: str

    @property
    def is_tdj(self) -> bool:
        return self.model == "LDJ" and not self.options.keys().isdisjoint({"iidxtdj", "iidxtdjw"})

    @property
    def refresh_hz(self) -> int:
        """IIDX runs at 60 Hz unless it's in TDJ (Lightning) mode."""
        return 60 if self.model == "LDJ" and not self.is_tdj else 120

    @property
    def display_name(self) -> str:
        if self.profile and self.profile in GAMES:
            return GAMES[self.profile].display_name
        if self.model in GAMES:
            return f"{GAMES[self.model].display_name} (generic)"
        return self.model or "generic"


def resolve_game(game_dir: Path, prefix: Path, spice_args: list[str], *, use_profiles: bool = True) -> GameInfo:
    cli = parse_spice_args(spice_args)
    model, spec, service_url = read_identity(game_dir, prefix, cli.get("e"))
    options = saved_options(spicecfg_path(game_dir, prefix, cli.get("cfgpath")), model) | cli
    base = resolve_wine_path(game_dir, prefix, options["modules"]) if "modules" in options else game_dir
    title = GAMES.get(model)
    modules_dir = base if "modules" in options else base / "modules"
    profile = None
    if title:
        for folder in (base, base / "modules"):
            if (folder / title.dll).is_file():
                modules_dir = folder
                if use_profiles and "exec" not in options:
                    profile = detect_profile(game_dir, modules_dir, model, spec, options)
                break
    return GameInfo(model, spec, profile, modules_dir, options, service_url)
