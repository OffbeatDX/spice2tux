"""LAV Filters, the video decoders that 32-bit IIDX needs to show its movies inside the game.

The game draws movies through its own DirectShow renderer, which only accepts a newer kind of format description
(VIDEOINFOHEADER2). Wine's decoders only offer the older one, so its fallback opens the movie in a separate
"ActiveMovie Window" instead. LAV Filters offers both, like the decoders on Windows.
"""
from pathlib import Path
import re
import subprocess as sp

from . import game

# Don't update past 0.79.2. Newer builds crash Wine at the start of a movie: their Microsoft runtime trusts
# NUMA_NODE_RELATIONSHIP.GroupCount from GetLogicalProcessorInformationEx, which Wine (as of 11.23) leaves unset.
VERSION = "0.79.2"
URL = f"https://github.com/Nevcairiel/LAVFilters/releases/download/{VERSION}/LAVFilters-{VERSION}-x86.zip"
SHA256 = "489fa876fd160f7ebaf7f0f3d776bac37e510ca8db1a051ce604eea08b2cebae"

# What Wine loads through the registry, by class ID. The splitter reads WMV and MPEG-2 files, the decoder both formats.
FILTERS = {
    "LAVSplitter.ax": "{171252A0-8820-4AFE-9DF8-5C92B2D66B04}",
    "LAVVideo.ax": "{EE30215D-164F-4A92-A4EB-9D4C13390F9F}",
}
DLLS = (
    "avcodec-lav-61.dll", "avfilter-lav-10.dll", "avformat-lav-61.dll", "avutil-lav-59.dll", "libbluray.dll",
    "swresample-lav-5.dll", "swscale-lav-8.dll",
)
OTHER_FILES = ("LAVFilters.Dependencies.manifest", "COPYING")


def needed(info: game.GameInfo, arch: str) -> bool:
    """64-bit versions play their movies through Media Foundation instead."""
    return arch == "x86" and info.model in ("LDJ", *game.OLD_IIDX)


def find(runtime: Path) -> Path | None:
    """The folder with a complete copy, if it's installed."""
    folder = runtime / "lavfilters"
    complete = (all(game.pe_machine(folder / name) == "x86" for name in (*FILTERS, *DLLS))
                and all((folder / name).is_file() for name in OTHER_FILES))
    return folder if complete else None


def _registered(prefix: Path) -> dict[str, Path]:
    """The filters a prefix already has, as Linux paths. They can also come from winetricks."""
    classes = {clsid.casefold(): name for name, clsid in FILTERS.items()}
    found = {}
    name = None
    try:
        with (prefix / "system.reg").open(encoding="utf-8", errors="replace") as registry:
            for line in registry:
                if line.startswith("["):
                    # Prefixes without 64-bit support have no Wow6432Node.
                    match = re.match(r"\[Software\\\\Classes\\\\(Wow6432Node\\\\)?CLSID\\\\({[^}]+})\\\\InprocServer32\]",
                                     line, re.IGNORECASE)
                    name = classes.get(match[2].casefold()) if match else None
                    if match and not match[1] and (prefix / "drive_c/windows/syswow64").is_dir():
                        name = None  # That's the 64-bit copy.
                elif name and (match := re.match(r'@="([A-Za-z]:.*)"', line)):
                    # Wine writes other characters as \x and up to four hex digits.
                    path = re.sub(r"\\(?:x([0-9a-fA-F]{1,4})|(.))",
                                  lambda m: chr(int(m[1], 16)) if m[1] else m[2], match[1])
                    drive = prefix / "dosdevices" / path[:2].lower()
                    found[name] = drive / path[2:].replace("\\", "/").lstrip("/")
    except OSError:
        pass
    return found


def ready(prefix: Path) -> bool:
    """Whether every filter is set up in this prefix and still where it was."""
    found = _registered(prefix)
    return all(name in found and found[name].is_file() for name in FILTERS)


def register(wine: str, env: dict[str, str], prefix: Path, folder: Path, log) -> None:
    """Set the filters up in the Wine prefix. The files stay in the runtime folder."""
    if ready(prefix):
        return
    print(f"LAV Filters: setting up {folder}", file=log, flush=True)
    paths = ["Z:" + str((folder / name).resolve()).replace("/", "\\") for name in FILTERS]
    try:
        status = sp.run([wine, "regsvr32", "/s", *paths], env=env, stdout=log, stderr=sp.STDOUT, timeout=30).returncode
    except (OSError, sp.SubprocessError) as err:
        status = err
    if status != 0:
        print(f"LAV Filters: couldn't set them up ({status})", file=log, flush=True)
