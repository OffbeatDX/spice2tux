"""Game detection, spicecfg inspection, and non-destructive option handling."""
import io
import mmap
import os
from pathlib import Path, PureWindowsPath
import pwd
import re
import struct
from typing import NamedTuple
import xml.etree.ElementTree as ET

from .versions import version_name


class Title(NamedTuple):
    display_name: str
    dll: str
    default_rate: int = 44100


GAMES = {
    "KFC": Title("SOUND VOLTEX", "soundvoltex.dll", 44100),
    "LDJ": Title("beatmania IIDX", "bm2dx.dll", 44100),
    "M39": Title("pop'n music", "popn.dll", 44100),
}

# What spice2x calls each series in spicecfg's settings, from eamuse_autodetect_game() in its eamuse.cpp.
_SETTINGS_NAMES = {
    "KFC": "Sound Voltex", "LDJ": "Beatmania IIDX", "M39": "Pop'n Music", "L44": "Jubeat", "T44": "Jubeat",
    "KDM": "Dance Evolution", "NBT": "Beatstream", "I36": "Metal Gear", "MBR": "Reflec Beat", "KBI": "Tenkaichi Shogikai",
    "KGG": "Steel Chronicle", "JGT": "Road Fighters 3D", "PIX": "Museca", "R66": "Bishi Bashi Channel", "M32": "GitaDora",
    "MDX": "Dance Dance Revolution", "PAN": "Nostalgia", "JMA": "Quiz Magic Academy", "KMA": "Quiz Magic Academy",
    "LMA": "Quiz Magic Academy", "MMD": "FutureTomTom", "KK9": "Mahjong Fight Club", "JMP": "HELLO! Pop'n Music",
    "KLP": "LovePlus", "NSC": "Scotto", "REC": "DANCERUSH", "KCK": "Winning Eleven", "NCK": "Winning Eleven",
    "NCG": "Otoca D'or", "LA9": "Charge Machine", "JC9": "Ongaku Paradise",
    "TBS": "Busou Shinki: Armored Princess Battle Conductor", "UJK": "Chase Chase Jokers", "UKS": "QuizKnock STADIUM",
    "VFG": "Mahjong Fight Girl", "XIF": "Polaris Chord", "UDN": "DANCE aROUND", "NDD": "Silent Scope: Bone Eater",
    "TCS": "Card Connect",
}

# Older IIDX model codes.
OLD_IIDX = ("JDZ", "KDZ")
_OLDER = {older: newest for newest, codes in {
    "LDJ": ("JDJ", *OLD_IIDX), "M39": ("K39", "L39"), "L44": ("I44", "J44", "K44"), "MDX": ("JDX", "KDX"),
    "MBR": ("KBR", "LBR"), "M32": ("J32", "J33", "K32", "K33", "L32", "L33"),
}.items() for older in codes}


def series(model: str) -> str:
    """One code for every version of a game, because some older versions have their own."""
    return _OLDER.get(model, model)


def settings_name(model: str) -> str:
    """The name of the game's own part of spicecfg's settings, or nothing if spice2x doesn't know it."""
    return _SETTINGS_NAMES.get(series(model), "")


# Match the order of check_dll calls in spice2x launcher.cpp, including
# the markers for games that load system.dll. Profiles are a separate concern.
_GAME_DLLS = {
    "bm2dx.dll": GAMES["LDJ"].display_name,
    "soundvoltex.dll": GAMES["KFC"].display_name,
    "jubeat.dll": "jubeat",
    "jubeat2019.dll": "jubeat",
    "reflecbeat.dll": "REFLEC BEAT",
    "shogi_engine.dll": "Tenkaichi Shogikai",
    "launch.dll": "Charge Machine",
    "arkkdm.dll": "DanceEvolution ARCADE",
    "beatstream.dll": "BeatStream",
    "jgt.dll": "Road Fighters 3D",
    "museca.dll": "MÚSECA",
    "popn22.dll": "pop'n music",
    "popn21.dll": "pop'n music",
    "popn20.dll": "pop'n music",
    "popn19.dll": "pop'n music",
    "arkmdxbio2.dll": "DanceDanceRevolution",
    "arkmdxp3.dll": "DanceDanceRevolution",
    "arkmdxp4.dll": "DanceDanceRevolution",
    "mdxja_945.dll": "DanceDanceRevolution",
    "mdxja_hm65.dll": "DanceDanceRevolution",
    "ddr.dll": "DanceDanceRevolution",
    "gdxg.dll": "GITADORA",
    "nostalgia.dll": "NOSTALGIA",
    "bsch.dll": "Bishi Bashi Channel",
    "popn.dll": GAMES["M39"].display_name,
    "client.dll": "Quiz Magic Academy",
    "arkklp.dll": "LovePlus",
    "arkkgg.dll": "Steel Chronicle",
    "allinone.dll": "Mahjong Fight Club",
    "system.dll": "Mahjong Fight Club",
    "arkmmd.dll": "FutureTomTom",
    "scotto.dll": "Scotto",
    "arko26.dll": "Tsum Tsum",
    "superstep.dll": "DANCERUSH STARDOM",
    "weac12_bootstrap_release.dll": "Winning Eleven 2012",
    "arknck.dll": "Winning Eleven 2014",
    "arkkep.dll": "Otoca D'or",
    "arkndd.dll": "Silent Scope: Bone Eater",
    "arkjc9.dll": "Ongaku Paradise",
    "kamunity.dll": "",  # The companion file or directory determines the title.
}

_KAMUNITY_GAMES = (
    ("chaseproject.exe", Path.is_file, "Chase Chase Jokers"),
    ("uks.exe", Path.is_file, "QuizKnock STADIUM"),
    ("MFGClient_Data", Path.is_dir, "Mahjong Fight Girl"),
    ("svm.exe", Path.is_file, "Polaris Chord"),
    ("dancearound_Data", Path.is_dir, "DANCE aROUND"),
    ("tcs.exe", Path.is_file, "Card Connect"),
    ("bsac_app.exe", Path.is_file, "Busou Shinki: Armored Princess Battle Conductor"),
)


class DetectedGameData(NamedTuple):
    dll_name: str
    dll_path: Path
    modules_dir: Path
    arch: str
    spice_exe: str
    title: str


def pe_machine(data_or_path: bytes | bytearray | str | Path) -> str | None:
    """Read the DOS header, PE signature and COFF machine without loading a DLL."""
    try:
        if isinstance(data_or_path, (bytes, bytearray)):
            stream = io.BytesIO(data_or_path)
        else:
            path = Path(data_or_path)
            if not path.is_file():
                return None
            stream = path.open("rb")
        with stream:
            header = stream.read(64)
            if len(header) < 64 or header[:2] != b"MZ":
                return None
            offset, = struct.unpack_from("<I", header, 0x3C)
            if offset < 64:
                return None
            stream.seek(offset)
            pe = stream.read(6)
            if len(pe) != 6 or pe[:4] != b"PE\0\0":
                return None
            machine, = struct.unpack_from("<H", pe, 4)
            return {0x8664: "x64", 0x014C: "x86"}.get(machine)
    except OSError:
        return None


def build_time(path: Path) -> int:
    """When a Windows program was compiled, in seconds since 1970. 0 if it doesn't say."""
    if not pe_machine(path):
        return 0
    try:
        with path.open("rb") as stream:
            stream.seek(0x3C)
            offset, = struct.unpack("<I", stream.read(4))
            stream.seek(offset + 8)
            return struct.unpack("<I", stream.read(4))[0]
    except (OSError, struct.error):
        return 0


def imported_dlls(path: Path) -> set[str]:
    """Lowercase names of the DLLs an x64 binary needs before Windows will load it."""
    names: set[str] = set()
    if pe_machine(path) != "x64":
        return names
    try:
        with path.open("rb") as file, mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as data:
            pe, = struct.unpack_from("<I", data, 0x3C)
            count, = struct.unpack_from("<H", data, pe + 6)
            optional_size, = struct.unpack_from("<H", data, pe + 20)
            table = pe + 24 + optional_size
            sections = [struct.unpack_from("<IIII", data, table + 40 * i + 8) for i in range(count)]

            def offset(rva: int) -> int:
                for size, start, raw_size, raw in sections:
                    if start <= rva < start + max(size, raw_size):
                        return rva - start + raw
                raise ValueError("RVA outside every section")

            # The import table is the second PE32+ data directory. A zeroed entry ends it.
            rva, = struct.unpack_from("<I", data, pe + 24 + 112 + 8)
            pos = offset(rva) if rva else 0
            while pos and any(data[pos:pos + 20]):
                start = offset(struct.unpack_from("<I", data, pos + 12)[0])
                end = data.find(b"\0", start, start + 260)
                if end < 0:
                    break
                names.add(data[start:end].decode("ascii", "replace").lower())
                pos += 20
    except (OSError, ValueError, struct.error):
        pass
    return names


def detect_game_data(game_dir: Path, *, modules_override: Path | None = None) -> DetectedGameData | None:
    """Probe spice2x's module path and its modules/ fallback, independent of EA3 configuration."""
    directories: dict[Path, dict[str, Path]] = {}

    def child(folder: Path | None, name: str) -> Path | None:
        # Prefer the exact spelling. Index each directory only on the first miss.
        if folder is None:
            return None
        if folder not in directories:
            path = folder / name
            if path.exists():
                return path
            entries = directories[folder] = {}
            try:
                for entry in folder.iterdir():
                    entries[entry.name] = entry
                    entries.setdefault(entry.name.casefold(), entry)
            except OSError:
                pass
        entries = directories[folder]
        return entries.get(name) or entries.get(name.casefold())

    base = game_dir / modules_override if modules_override is not None else game_dir
    for subdir in ("", "modules"):
        try:
            folder = child(base, subdir) if subdir else base
            if folder is None or not folder.is_dir():
                continue
            for name, title in _GAME_DLLS.items():
                path = child(folder, name)
                if path is None or not (arch := pe_machine(path)):
                    continue
                if name in ("shogi_engine.dll", "allinone.dll"):
                    name = "system.dll"
                    path = child(folder, name)
                    if path is None or not (arch := pe_machine(path)):
                        continue
                elif name == "system.dll":
                    ini = child(child(game_dir, "data"), "mfc.ini")
                    if ini is None or not ini.is_file():
                        continue
                elif name == "launch.dll":
                    ess = child(folder, "ess.dll")
                    if ess and pe_machine(ess):
                        title = "Metal Gear Arcade"
                elif name == "kamunity.dll":
                    assets = child(game_dir, "game")
                    for marker, matches, title in _KAMUNITY_GAMES:
                        companion = child(assets, marker)
                        if companion and matches(companion):
                            break
                    else:
                        continue
                exe = "spice64.exe" if arch == "x64" else "spice.exe"
                return DetectedGameData(name, path, folder, arch, exe, title)
        except OSError:
            continue
    return None


def game_arch(game_dir: Path, exe_name: str) -> str:
    """`x64` or `x86`. The spice2x executable decides which DLLs can load."""
    if exe_name in ("spice.exe", "spice64.exe"):
        return "x86" if exe_name == "spice.exe" else "x64"
    detected = detect_game_data(game_dir)
    return detected.arch if detected else "x64"


def default_exe(game_dir: Path) -> str:
    """The spice2x executable that can load this folder's game."""
    detected = detect_game_data(game_dir)
    return detected.spice_exe if detected else "spice64.exe"


def default_name(game_dir: Path, model: str, date: str) -> str:
    """The game's title and version, or its folder's name if the game isn't recognized."""
    if model in GAMES:
        return version_name(GAMES[model].display_name, date)
    detected = detect_game_data(game_dir)
    return version_name(detected.title, date) if detected and detected.title else game_dir.name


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
    "iidxcamhook": "iidxtdjcamhook",
    "iidxcamhookratio": "iidxtdjcamhookratio",
    "iidxcamhookoffset": "iidxtdjcamhookoffset",
    "iidxcamhooktop": "iidxtdjcamhooktop",
    "iidxcamhookfront": "iidxtdjcamhookfront",
}

# Options that take a following value argument (so negative values like
# `-windowpos -1920,0` are not misread as separate flags).
VALUE_OPTIONS = {
    "e", "b", "exec", "modules", "cfgpath", "url", "p", "monitor", "forceres", "forceressub",
    "windowsize", "windowpos", "windowborder", "autoorientation",
    "iidxwsubsize", "iidxwsubpos", "sdvxwsubsize", "sdvxwsubpos",
    "popnwsubsize", "popnwsubpos", "audiobackend", "asiodriverid",
    "asioconvert", "asiobuffersize", "asiodownmix", "buffersizeunits", "exclusivebuffer",
    "downmix", "resample", "iidxasio", "sdvxasio", "iidxsounddevice", "iidxrealtekvefx",
    "iidxtdjcamhookratio", "iidxtdjcamhookoffset", "iidxtdjcamhooktop", "iidxtdjcamhookfront",
    "winedmo", "runas", "graphics-force-refresh", "graphics-force-refresh-sub",
    "r", "card0", "card1", "pinmacro0", "pinmacro1", "network", "netadapterip", "apipass", "obspass",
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
        elif path.drive.lower() == "c:" and not drive.exists():
            drive = prefix / "drive_c"
        return drive.joinpath(*path.parts[1:])
    return game_dir / value.replace("\\", "/")


def spicecfg_path(game_dir: Path, prefix: Path, override: str | None) -> Path:
    if override:
        return resolve_wine_path(game_dir, prefix, override)
    users = prefix / "drive_c/users"
    user = pwd.getpwuid(os.getuid()).pw_name
    # Someone's own Proton prefix only has this folder until the first launch links the two.
    if not (users / user).exists() and (users / "steamuser").is_dir():
        user = "steamuser"
    return users / user / "AppData/Roaming/spicetools.xml"


def read_spicecfg(xml_path: Path) -> ET.Element:
    """spicecfg's settings. spice2x can save device names that aren't valid UTF-8."""
    return ET.fromstring(xml_path.read_bytes().decode("utf-8-sig", "replace"))


def saved_options(xml_path: Path, model: str) -> dict[str, str]:
    title = settings_name(model)
    if not title:
        return {}
    try:
        root = read_spicecfg(xml_path)
    except (OSError, ET.ParseError, ValueError, LookupError):
        return {}
    for node in root.findall("game"):
        if node.get("name") == title:
            saved: dict[str, str] = {}
            for opt in node.findall("options/option"):
                name = opt.get("name", "")
                val = opt.get("value", "")
                if name and val:
                    saved.setdefault(canonical_key(name), val)
            return saved
    return {}


EA3_NAMES = ("ea3-config.xml", "ea3-cfg.xml", "eamuse-config.xml")


def ea3_files(game_dir: Path, prefix: Path, override: str | None) -> list[Path]:
    """The one EA3 config that spice2x uses, then the identity file it falls back to."""
    prop = game_dir / "prop"
    if override:
        candidates = [resolve_wine_path(game_dir, prefix, override)]
    else:
        candidates = [prop / name for name in EA3_NAMES if (prop / name).is_file()][:1]
    ident = prop / "ea3-ident.xml"
    if ident.is_file():
        candidates.append(ident)
    return candidates


def unused_ea3_default(game_dir: Path, options: dict[str, str]) -> str | None:
    """The EA3 config that is only in prop/defaults, when the game has none to use."""
    prop = game_dir / "prop"
    if options.get("e") or any((prop / name).is_file() for name in EA3_NAMES):
        return None
    return next((name for name in EA3_NAMES if (prop / "defaults" / name).is_file()), None)


def _read_prop(path: Path) -> ET.Element | None:
    try:
        data = path.read_bytes()
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("cp932", errors="replace")
        # The text is already decoded. A comment before the header or with stray dashes would stop the parser.
        return ET.fromstring(re.sub(r"<\?xml.*?\?>|<!--.*?-->", "", text, flags=re.DOTALL).strip())
    except (OSError, ET.ParseError):
        return None


def cabinet_paths(game_dir: Path) -> list[str]:
    """Folders on a cabinet's own drives that prop/avs-config.xml still points to."""
    root = _read_prop(game_dir / "prop/avs-config.xml")
    if root is None:
        return []
    values = [node.text or "" for node in root.iterfind("fs//device")]
    values += [node.get("src", "") for node in root.iterfind("fs//vfs")]
    # Skip a bare drive such as E:\. Newer games can mount one next to their own ./dev folders.
    return list(dict.fromkeys(value for value in map(str.strip, values)
                              if re.match(r"[A-Za-z]:[/\\]+[^/\\]", value)))


def read_identity(game_dir: Path, prefix: Path, override: str | None) -> tuple[str, str, str]:
    """Return (model, spec, configured_service_url)."""
    model = ""
    spec = ""
    service_url = ""
    for path in ea3_files(game_dir, prefix, override):
        root = _read_prop(path)
        if root is None:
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


def date_code(game_dir: Path, prefix: Path = Path(), options: dict[str, str] | None = None) -> str:
    """The game's date code, chosen like spice2x does, or "" if there isn't a usable one.

    It starts with the EA3 config, or ea3-ident.xml if that has no soft section. A newer
    date in bootstrap.xml replaces it, because updates often only raise that one.
    """
    options = options or {}

    def valid(code: str) -> str:
        return code.strip() if re.fullmatch(r"20[0-9]{8}", code.strip()) else ""

    code = ""
    for path in ea3_files(game_dir, prefix, options.get("e")):
        root = _read_prop(path)
        soft = root.find("soft") if root is not None else None
        if soft is not None:
            code = valid(soft.findtext("ext", ""))
            break
    root = _read_prop(resolve_wine_path(game_dir, prefix, options.get("b") or "prop/bootstrap.xml"))
    return max(code, valid(root.findtext("release_code", "")) if root is not None else "")


def has_libaio(game_dir: Path, modules_dir: Path) -> bool:
    """Whether this LDJ is new enough for TDJ mode. Older ones don't ship libaio.dll and always run at 60 Hz."""
    return any((base / "libaio.dll").is_file() for base in (modules_dir, game_dir))


def detect_profile(game_dir: Path, modules_dir: Path, model: str, spec: str, options: dict[str, str]) -> str | None:
    if model == "LDJ" and has_libaio(game_dir, modules_dir):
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
    old_ldj: bool = False  # LDJ without libaio.dll, unlike a newer one with its profile turned off.

    @property
    def is_tdj(self) -> bool:
        return self.model == "LDJ" and not self.options.keys().isdisjoint({"iidxtdj", "iidxtdjw"})

    @property
    def in_tdj(self) -> "GameInfo":
        """The same game with TDJ mode on, which a launch argument can still do if it isn't saved."""
        if self.profile != "LDJ" or self.is_tdj:
            return self
        return self._replace(options=self.options | {"iidxtdj": ""})

    @property
    def refresh_hz(self) -> int | None:
        """The main screen's expected rate, or None for games it isn't known for.

        Patches can change it, so players can override this.
        """
        always_60 = self.old_ldj or self.model in ("MDX", "PAN", "REC", *OLD_IIDX)
        if not self.profile and not always_60:
            return None
        forced = self.options.get("graphics-force-refresh", "")
        if forced.isdecimal() and int(forced):
            return int(forced)
        # DDR, NOSTALGIA, DANCERUSH and older IIDX run at 60 Hz. Newer IIDX does too, except in TDJ (Lightning) mode.
        return 60 if always_60 or self.model == "LDJ" and not self.is_tdj else 120

    @property
    def dxvk_dlls(self) -> tuple[str, ...]:
        """The parts of DXVK the game draws with. The Unity games use Direct3D 11."""
        return ("d3d11.dll", "dxgi.dll") if self.model in ("UJK", "XIF") else ("d3d9.dll",)

    @property
    def has_subscreen(self) -> bool:
        """Whether the game has a subscreen to play on. IIDX only has one in TDJ mode."""
        disabled = {"LDJ": "iidxnosub", "KFC": "sdvxnosub", "M39": "popnnosub"}.get(self.profile)
        return (disabled is not None and disabled not in self.options
                and (self.profile != "LDJ" or self.is_tdj))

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
    if options.get("e") != cli.get("e"):
        # spicecfg points to another EA3 config.
        model, spec, service_url = read_identity(game_dir, prefix, options.get("e"))
    base = resolve_wine_path(game_dir, prefix, options["modules"]) if "modules" in options else game_dir
    title = GAMES.get(model)
    modules_dir = base if "modules" in options else base / "modules"
    profile = None
    old_ldj = False
    if title:
        for folder in (base, base / "modules"):
            if (folder / title.dll).is_file():
                modules_dir = folder
                old_ldj = model == "LDJ" and not has_libaio(game_dir, modules_dir)
                if use_profiles and "exec" not in options:
                    profile = detect_profile(game_dir, modules_dir, model, spec, options)
                break
    return GameInfo(model, spec, profile, modules_dir, options, service_url, old_ldj)
