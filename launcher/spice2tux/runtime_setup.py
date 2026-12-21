"""Discover local Wine/DXVK installations and populate the Linux runtime on request."""
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import struct
import subprocess as sp
import tarfile
import tempfile
from typing import BinaryIO, NamedTuple
from urllib.parse import urlsplit
import urllib.request

from . import directx

_MIB = 1024 * 1024
_WINEHQ_ROOT = Path("/opt")
_DXVK_API = "https://api.github.com/repos/doitsujin/dxvk/releases/latest"
_DIRECTX_URL = ("https://download.microsoft.com/download/8/4/A/"
                "84A35BF1-DAFE-4AE8-82AF-AD2AE20B6B14/directx_Jun2010_redist.exe")


def is_pe64_dll(data_or_path: bytes | bytearray | str | Path) -> bool:
    """Check the DOS header, PE signature and AMD64 machine type without loading whole files."""
    try:
        if isinstance(data_or_path, (bytes, bytearray)):
            stream = io.BytesIO(data_or_path)
        else:
            path = Path(data_or_path)
            if not path.is_file():
                return False
            stream = path.open("rb")
        with stream:
            header = stream.read(64)
            if len(header) < 64 or header[:2] != b"MZ":
                return False
            offset, = struct.unpack_from("<I", header, 0x3C)
            if offset < 64:
                return False
            stream.seek(offset)
            return stream.read(6) == b"PE\x00\x00\x64\x86"
    except OSError:
        return False


def parse_wine_version(ver_str: str) -> tuple[int, int] | None:
    match = re.match(r"wine-(\d+)\.(\d+)", ver_str.strip(), re.IGNORECASE)
    return (int(match[1]), int(match[2])) if match else None


class WineRunner(NamedTuple):
    path: Path
    version_text: str
    version: tuple[int, int] | None
    source: str


def wine_version(wine: str) -> str:
    try:
        result = sp.run([wine, "--version"], capture_output=True, text=True, errors="replace", timeout=3)
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip().splitlines()[0]
    except (OSError, sp.SubprocessError):
        pass
    return ""


def _proton_dirs(home: Path):
    roots = [
        home / ".local/share/Steam",
        home / ".steam/steam",
        home / ".var/app/com.valvesoftware.Steam/.local/share/Steam",
    ]
    libraries = list(roots)
    for root in roots:
        try:
            with (root / "steamapps/libraryfolders.vdf").open(errors="replace") as vdf:
                data = vdf.read(_MIB)
        except OSError:
            continue
        libraries.extend(Path(p) for p in re.findall(r'"(?:path|\d+)"\s+"(/[^"\x00]+)"', data))
    for library in dict.fromkeys(libraries):
        for proton in sorted(library.glob("steamapps/common/Proton*")):
            yield proton / "files", "Steam Proton"
            yield proton / "dist", "Steam Proton"
        for files in sorted(library.glob("compatibilitytools.d/*/files")):
            yield files, "Steam compatibility tool"


def _wine_candidates(runtime: Path, home: Path, path_env: str | None):
    local = runtime / "wine"
    yield local / "bin/wine", "spice2tux runtime"
    for path in sorted(local.glob("*/bin/wine")):
        yield path, "spice2tux runtime"
    system = shutil.which("wine", path=path_env)
    if system:
        yield Path(system).absolute(), "system PATH"
    for path in sorted(_WINEHQ_ROOT.glob("wine-*/bin/wine")):
        yield path, "WineHQ"
    for files, source in _proton_dirs(home):
        yield files / "bin/wine", source
    for path in sorted(home.glob(".local/share/lutris/runners/wine/*/bin/wine")):
        yield path, "Lutris"
    for path in sorted(home.glob(".config/heroic/tools/wine/*/bin/wine")):
        yield path, "Heroic"


def discover_wine_runners(runtime: Path, *, home: Path | None = None,
                          path_env: str | None = None) -> list[WineRunner]:
    candidates = {}
    for path, source in _wine_candidates(runtime, home or Path.home(), path_env):
        if not path.is_file() or not os.access(path, os.X_OK):
            continue
        resolved = path.resolve()
        # A runtime symlink to system Wine must retain the PATH preference.
        if resolved not in candidates or source == "system PATH":
            candidates[resolved] = path, source

    runners = []
    for path, source in candidates.values():
        version = wine_version(str(path))
        runners.append(WineRunner(path, version, parse_wine_version(version), source))
    return runners


def select_wine(explicit: str | None, runtime: Path, *, home: Path | None = None) -> tuple[str, str]:
    if explicit:
        return os.path.expanduser(explicit), "explicit"
    runners = discover_wine_runners(runtime, home=home)
    modern = [r for r in runners if r.version and r.version >= (10, 1)]
    if modern:
        best = max(modern, key=lambda r: (r.source == "system PATH", r.version))
        return str(best.path), best.source
    if not runners or any(r.source == "system PATH" for r in runners):
        return "wine", "system PATH"
    return str(runners[0].path), runners[0].source


def _dxvk_candidates(home: Path):
    for files, _ in _proton_dirs(home):
        yield files.parent.name, files / "lib/wine/dxvk/x86_64-windows/d3d9.dll"
        yield files.parent.name, files / "lib64/wine/dxvk/d3d9.dll"
    for dll in home.glob(".local/share/lutris/runtime/dxvk/*/x64/d3d9.dll"):
        yield dll.parents[1].name, dll


def find_dxvk_d3d9(game_dir: Path, runtime: Path, *, home: Path | None = None) -> tuple[Path | None, str]:
    local = game_dir / "d3d9.dll"
    if local.exists():
        # A game-supplied DLL always precludes a prefix override.
        return (local, "game folder") if is_pe64_dll(local) else (None, "")
    cached = runtime / "dxvk/d3d9.dll"
    if is_pe64_dll(cached):
        return cached, "runtime"
    candidates = []
    for name, dll in _dxvk_candidates(home or Path.home()):
        try:
            mtime = dll.stat().st_mtime_ns
        except OSError:
            continue
        version = tuple(map(int, re.findall(r"\d+", name)))
        candidates.append((version, mtime, dll))
    for _, _, dll in sorted(candidates, reverse=True):
        if is_pe64_dll(dll):
            return dll, "Proton/Lutris cache"
    return None, ""


def _download(url: str, dest: BinaryIO, limit: int, timeout: int) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "spice2tux"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        remaining = limit
        while chunk := response.read(min(64 * 1024, remaining + 1)):
            remaining -= len(chunk)
            if remaining < 0:
                raise RuntimeError(f"Download exceeds {limit // _MIB} MiB limit")
            dest.write(chunk)


def _download_verified(url: str, sha256: str, name: str, timeout: int) -> io.BytesIO:
    archive = io.BytesIO()
    _download(url, archive, 64 * _MIB, timeout)
    if hashlib.sha256(archive.getvalue()).hexdigest() != sha256:
        raise RuntimeError(f"The {name} download doesn't match GitHub's SHA-256 checksum. "
                           "Nothing was installed. Try again.")
    archive.seek(0)
    return archive


def _release_asset(release: object, project: str, pattern: str) -> tuple[str, str]:
    """URL and SHA-256 of the matching release archive."""
    if (not isinstance(release, dict) or not isinstance(release.get("tag_name"), str)
            or not isinstance(release.get("assets"), list)):
        raise RuntimeError(f"Invalid {project} release metadata")
    for asset in release["assets"]:
        if not isinstance(asset, dict):
            continue
        name, url = asset.get("name"), asset.get("browser_download_url")
        if not isinstance(name, str) or not isinstance(url, str):
            continue
        if not re.fullmatch(pattern, name):
            continue
        parts = urlsplit(url)
        if parts.scheme == "https" and parts.netloc.lower() in ("github.com", "objects.githubusercontent.com"):
            digest = re.fullmatch(r"sha256:([0-9a-f]{64})", str(asset.get("digest")).lower())
            if not digest:
                raise RuntimeError(f"GitHub has no SHA-256 checksum for {project} {release['tag_name']}")
            return url, digest[1]
    raise RuntimeError(f"No matching HTTPS {project} release archive found on GitHub")


def _read_dxvk(archive: BinaryIO) -> bytes:
    try:
        with tarfile.open(fileobj=archive, mode="r:gz") as tar:
            for entry in tar:
                if not entry.name.endswith("/x64/d3d9.dll"):
                    continue
                path = PurePosixPath(entry.name)
                if (path.is_absolute() or ".." in path.parts or "\\" in entry.name
                        or entry.type not in (tarfile.REGTYPE, tarfile.AREGTYPE)
                        or entry.issparse() or not 0 < entry.size <= 32 * _MIB):
                    raise RuntimeError("Unsafe DXVK archive member")
                # Never extract archive paths to disk, even inside the temporary directory.
                with tar.extractfile(entry) as dll:
                    data = dll.read()
                if not is_pe64_dll(data):
                    raise RuntimeError("DXVK d3d9.dll is not a valid PE64 binary")
                return data
    except (tarfile.TarError, EOFError) as err:
        raise RuntimeError(f"Invalid DXVK archive: {err}") from err
    raise RuntimeError("DXVK archive is missing x64/d3d9.dll")


def install_dxvk(runtime: Path, *, api_url: str = _DXVK_API, timeout: int = 30) -> tuple[Path, str]:
    metadata = io.BytesIO()
    _download(api_url, metadata, _MIB, timeout)
    release = json.loads(metadata.getvalue())
    url, sha256 = _release_asset(release, "DXVK", r"dxvk-(?!native-)[^/]+\.tar\.gz")
    tag = release["tag_name"]
    with _download_verified(url, sha256, f"DXVK {tag}", timeout) as archive:
        data = _read_dxvk(archive)
    target = runtime / "dxvk/d3d9.dll"
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        part = Path(tmp) / target.name
        part.write_bytes(data)
        part.replace(target)
    return target, tag


def install_directx(runtime: Path, *, url: str = _DIRECTX_URL, timeout: int = 60) -> dict[str, Path]:
    cabextract = shutil.which("cabextract")
    if not cabextract and not shutil.which("bsdtar"):
        raise RuntimeError("Install cabextract or bsdtar to extract DirectX June 2010 cabinets.")
    with tempfile.TemporaryDirectory() as tmp:
        redist = Path(tmp) / "directx_Jun2010_redist.exe"
        with redist.open("wb") as dest:
            _download(url, dest, 128 * _MIB, timeout)
        extract_dir = Path(tmp) / "cabs"
        extract_dir.mkdir()
        for name, _, _ in directx.LIBS.values():
            cmd = (["cabextract", "-q", "-p", "-F", name, str(redist)] if cabextract else
                   ["bsdtar", "-xOf", str(redist), name])
            with (extract_dir / name).open("wb") as cab:
                sp.run(cmd, stdout=cab, check=True, timeout=timeout)

        # Only the verified runtime cache and the downloaded cabinets may satisfy this install.
        empty = Path(tmp) / "empty"
        empty.mkdir()
        log = io.StringIO()
        installed = directx.prepare(empty, runtime / "directx", str(extract_dir), log)
        missing = directx.LIBS.keys() - installed.keys()
        if missing:
            raise RuntimeError(f"Failed to install {', '.join(sorted(missing))}: {log.getvalue().strip()}")
        return installed
