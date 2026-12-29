"""Discover local Wine/DXVK installations and install spice2x and Linux runtime components."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext, suppress
import fcntl
import hashlib
from http.client import HTTPException
import io
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import stat
import subprocess as sp
import tarfile
import tempfile
import time
from typing import BinaryIO, NamedTuple
from urllib.parse import urlsplit
import urllib.request
import zipfile
import zlib

from . import config, directx, game, lavfilters

_MIB = 1024 * 1024
_OPT_ROOT = Path("/opt")
_COMPAT_ROOTS = (Path("/usr/share/steam/compatibilitytools.d"), Path("/usr/local/share/steam/compatibilitytools.d"))
_DXVK_API = "https://api.github.com/repos/doitsujin/dxvk/releases/latest"
_DXVK_DLLS = ("d3d9.dll", "d3d11.dll", "dxgi.dll")
_SPICE2X_API = "https://api.github.com/repos/spice2x/spice2x.github.io/releases?per_page=30"
# The first release that supports Wine. Older ones flood a single card reader with checks and crash.
SPICE2X_MIN = "26-12-21"
NVIDIA_STUB_DLLS = ("nvcuda.dll", "nvcuvid.dll", "nvEncodeAPI64.dll")
_DIRECTX_URL = ("https://download.microsoft.com/download/8/4/A/"
                "84A35BF1-DAFE-4AE8-82AF-AD2AE20B6B14/directx_Jun2010_redist.exe")


def is_pe64_dll(data_or_path: bytes | bytearray | str | Path) -> bool:
    return game.pe_machine(data_or_path) == "x64"


def parse_wine_version(ver_str: str) -> tuple[int, int] | None:
    match = re.match(r"wine-(\d+)\.(\d+)", ver_str.strip(), re.IGNORECASE)
    return (int(match[1]), int(match[2])) if match else None


class WineRunner(NamedTuple):
    path: Path
    version_text: str
    version: tuple[int, int] | None
    source: str

    @property
    def name(self) -> str:
        """What the player calls it, such as GE-Proton10-4."""
        if self.source == "system PATH":
            return "System Wine"
        build = self.path.parent.parent
        return (build.parent if build.name in ("files", "dist") else build).name

    @property
    def runs(self) -> bool:
        return bool(self.version_text)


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
    for path in sorted(_OPT_ROOT.glob("wine-*/bin/wine")):
        winehq = path.parent.parent.name in ("wine-stable", "wine-devel", "wine-staging")
        yield path, "WineHQ" if winehq else str(_OPT_ROOT)
    for files, source in _proton_dirs(home):
        yield files / "bin/wine", source
    extra = [Path(p) for p in os.environ.get("STEAM_EXTRA_COMPAT_TOOLS_PATHS", "").split(":") if p.startswith("/")]
    for root in (*_COMPAT_ROOTS, *extra):
        for path in sorted(root.glob("*/files/bin/wine")):
            yield path, "Steam compatibility tool"
    flatpak = home / ".var/app"
    for source, roots, patterns in (
        ("Lutris", (home / ".local/share/lutris/runners", flatpak / "net.lutris.Lutris/data/lutris/runners"),
         ("wine/*/bin/wine", "proton/*/files/bin/wine")),
        ("Heroic", (home / ".config/heroic/tools", flatpak / "com.heroicgameslauncher.hgl/config/heroic/tools"),
         ("wine/*/bin/wine", "proton/*/files/bin/wine")),
        ("Bottles", (home / ".local/share/bottles/runners",
                     flatpak / "com.usebottles.bottles/data/bottles/runners"),
         ("*/bin/wine", "*/files/bin/wine")),
    ):
        for root in roots:
            for pattern in patterns:
                for path in sorted(root.glob(pattern)):
                    yield path, source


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

    with ThreadPoolExecutor(8) as pool:
        versions = pool.map(wine_version, [str(path) for path, _ in candidates.values()])
        return [WineRunner(path, version, parse_wine_version(version), source)
                for (path, source), version in zip(candidates.values(), versions)]


def resolve_wine_name(choice: str, runtime: Path) -> str:
    """Turn a name from --list-wine into its path. Leave paths and commands on PATH alone."""
    if "/" in choice or choice.startswith("~") or shutil.which(choice):
        return choice
    for runner in discover_wine_runners(runtime):
        if runner.name.casefold() == choice.casefold():
            return str(runner.path)
    return choice


def select_wine(explicit: str | None, runtime: Path, *, home: Path | None = None) -> tuple[str, str]:
    if explicit:
        return os.path.expanduser(explicit), "explicit"
    return pick_wine(discover_wine_runners(runtime, home=home))


def pick_wine(runners: list[WineRunner]) -> tuple[str, str]:
    """The automatic choice: system Wine if it's new enough, else the newest one."""
    modern = [r for r in runners if r.version and r.version >= (10, 1)]
    if modern:
        best = max(modern, key=lambda r: (r.source == "system PATH", r.version))
        return str(best.path), best.source
    if not runners or any(r.source == "system PATH" for r in runners):
        return "wine", "system PATH"
    return str(runners[0].path), runners[0].source


def _dxvk_candidates(home: Path, arch: str, name: str):
    windows, lib, folder = (("i386-windows", "lib", "x32") if arch == "x86" else
                            ("x86_64-windows", "lib64", "x64"))
    for files, _ in _proton_dirs(home):
        yield files.parent.name, files / "lib/wine/dxvk" / windows / name
        yield files.parent.name, files / lib / "wine/dxvk" / name
    for dll in home.glob(f".local/share/lutris/runtime/dxvk/*/{folder}/{name}"):
        yield dll.parents[1].name, dll


def dxvk_path(runtime: Path, arch: str, name: str, *, previous: bool = False) -> Path:
    folder = runtime / "dxvk" / "previous" if previous else runtime / "dxvk"
    return (folder / "x32" if arch == "x86" else folder) / name


def dxvk_version(path: Path) -> str:
    """The version inside a DXVK DLL, such as 3.2.1 or 3.2.1-11-g104cf5c in Proton. Empty if it isn't DXVK."""
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    found = re.search(rb"DXVK: \0+v?(\d+\.\d+(?:\.\d+)?(?:-[\w.-]+)?)\0", data)
    return found[1].decode("ascii") if found else ""


def dxvk_numbers(version: str) -> tuple[int, ...]:
    """A version to compare. Builds made after a release count as that release."""
    return tuple(map(int, version.partition("-")[0].split("."))) if version else ()


def previous_dxvk(runtime: Path) -> tuple[bool, str]:
    """Whether there's another DXVK to switch to, and its version."""
    path = dxvk_path(runtime, "x64", "d3d9.dll", previous=True)
    return is_pe64_dll(path), dxvk_version(path)


def newer_dxvk(version: str, previous: str, newest: str) -> bool:
    """Whether to offer `newest`. A version the player went back from isn't offered again."""
    return bool(version) and dxvk_numbers(newest) > max(dxvk_numbers(version), dxvk_numbers(previous))


def find_dxvk(game_dir: Path, runtime: Path, name: str = "d3d9.dll", *, arch: str = "x64",
              home: Path | None = None) -> tuple[Path | None, str]:
    local = game_dir / name
    if local.exists():
        # A game-supplied DLL always precludes a prefix override.
        return (local, "game folder") if game.pe_machine(local) == arch else (None, "")
    return shared_dxvk(runtime, name, arch=arch, home=home)


def shared_dxvk(runtime: Path, name: str, *, arch: str, home: Path | None = None) -> tuple[Path | None, str]:
    """The DLL for games without their own."""
    cached = dxvk_path(runtime, arch, name)
    if game.pe_machine(cached) == arch:
        return cached, "runtime"
    candidates = []
    for source, dll in _dxvk_candidates(home or Path.home(), arch, name):
        try:
            mtime = dll.stat().st_mtime_ns
        except OSError:
            continue
        version = tuple(map(int, re.findall(r"\d+", source)))
        candidates.append((version, mtime, dll))
    for _, _, dll in sorted(candidates, reverse=True):
        if game.pe_machine(dll) == arch:
            return dll, "Proton/Lutris cache"
    return None, ""


def _download(url: str, dest: BinaryIO, limit: int, timeout: int) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "spice2tux"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            remaining = limit
            while chunk := response.read(min(64 * 1024, remaining + 1)):
                remaining -= len(chunk)
                if remaining < 0:
                    raise RuntimeError(f"Download exceeds {limit // _MIB} MiB limit")
                dest.write(chunk)
    except HTTPException as err:
        raise OSError(f"The download was interrupted ({type(err).__name__}). Try again.") from err


def _download_verified(url: str, sha256: str, name: str, timeout: int) -> io.BytesIO:
    archive = io.BytesIO()
    _download(url, archive, 64 * _MIB, timeout)
    if hashlib.sha256(archive.getvalue()).hexdigest() != sha256:
        raise RuntimeError(f"The {name} download doesn't match the expected SHA-256 checksum. "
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


class Spice2xRelease(NamedTuple):
    channel: str
    tag: str
    url: str
    sha256: str

    @property
    def supports_wine(self) -> bool:
        return self.tag >= SPICE2X_MIN


def spice2x_releases(*, api_url: str = _SPICE2X_API, timeout: int = 45) -> list[Spice2xRelease]:
    """The newest stable release and any newer pre-release, with the default choice first.

    Stable is the default unless only the pre-release supports Wine.
    """
    metadata = io.BytesIO()
    _download(api_url, metadata, 4 * _MIB, timeout)
    releases = json.loads(metadata.getvalue())
    if not isinstance(releases, list):
        raise RuntimeError("Invalid spice2x release metadata")
    newest: dict[str, Spice2xRelease] = {}
    problem = "No spice2x release found on GitHub"
    for release in releases:
        if (not isinstance(release, dict) or release.get("draft")
                or not re.fullmatch(r"\d\d-\d\d-\d\d", str(release.get("tag_name")))):
            continue
        channel, tag = "prerelease" if release.get("prerelease") else "stable", release["tag_name"]
        if channel in newest and tag <= newest[channel].tag:
            continue
        try:
            newest[channel] = Spice2xRelease(
                channel, tag, *_release_asset(release, "spice2x", r"spice2x-[^/]+(?<!-full)\.zip"))
        except RuntimeError as err:
            problem = str(err)  # Its download may not be up yet. Another release can still work.
    if not newest:
        raise RuntimeError(problem)
    if len(newest) == 2 and newest["prerelease"].tag <= newest["stable"].tag:
        del newest["prerelease"]
    return sorted(newest.values(), key=lambda release: (not release.supports_wine, release.channel != "stable"))


def _spice2x_release(channel: str | None, api_url: str, timeout: int) -> Spice2xRelease:
    releases = spice2x_releases(api_url=api_url, timeout=timeout)
    if channel is None:
        if not releases[0].supports_wine:
            raise RuntimeError(f"No spice2x release from {SPICE2X_MIN} or later found on GitHub")
        return releases[0]
    for release in releases:
        if release.channel == channel:
            return release
    if channel == "prerelease":
        raise RuntimeError(f"No pre-release is newer than stable spice2x {releases[0].tag}.")
    raise RuntimeError("No stable spice2x release found on GitHub")


def newer_spice2x(exe: Path, releases: list[Spice2xRelease]) -> Spice2xRelease | None:
    """The release to offer in place of `exe`, if any. Pre-releases only go to players who already use them,
    or when no stable release supports Wine.

    Releases are compiled on the date in their tag or the day after, so the same one never looks newer.
    """
    built = game.build_time(exe)
    if not built:
        return None

    def date(seconds: int) -> str:
        return time.strftime("%Y-%m-%d", time.gmtime(seconds))

    found = {release.channel: release for release in releases if release.supports_wine}
    offer = found.get("stable")
    # A stable release compiled the day after its tag isn't a pre-release.
    if offer is None or date(built - 24 * 60 * 60) > "20" + offer.tag:
        offer = found.get("prerelease")
    return offer if offer and "20" + offer.tag > date(built) else None


def supports_wine(exe: Path) -> bool:
    """Whether this spice2x checks for Wine at run time. Unreadable files get the benefit of the doubt."""
    try:
        return b"wine_get_version" in exe.read_bytes()
    except OSError:
        return True


class Spice2xInstallResult(NamedTuple):
    tag: str
    spice_exe_path: Path
    spicecfg_path: Path
    stubs_installed: dict[str, Path]
    detected: game.DetectedGameData


def find_nvidia_stubs(runtime: Path) -> tuple[dict[str, Path], list[str]]:
    found = {}
    missing = []
    roots = (runtime, config.bundled_runtime_dir())
    for name in NVIDIA_STUB_DLLS:
        for root in roots:
            path = root / "stubs64" / name
            if is_pe64_dll(path):
                found[name] = path
                break
        else:
            missing.append(name)
    return found, missing


def _disabled_overrides(prefix: Path) -> set[str]:
    """DLLs turned off in a prefix. Proton-based Wine ships nvcuda.dll this way."""
    names = set()
    section = ""
    with suppress(OSError):
        with (prefix / "user.reg").open(encoding="utf-8", errors="replace") as registry:
            for line in registry:
                if line.startswith("["):
                    section = line[1:].partition("]")[0].casefold()
                elif section == r"software\\wine\\dlloverrides":
                    if match := re.fullmatch(r'"([^"]+)"="(?:disabled)?"', line.strip()):
                        names.add(match[1].casefold().removesuffix(".dll"))
    return names


def system_dir(prefix: Path, arch: str) -> Path:
    """Where Windows keeps this architecture's DLLs. 32-bit prefixes only have system32."""
    windows = prefix / "drive_c/windows"
    return windows / ("syswow64" if arch == "x86" and (windows / "syswow64").is_dir() else "system32")


def native_dll(prefix: Path, name: str, marker: bytes = b"", arch: str = "x64") -> Path | None:
    """A DLL someone added to the prefix, such as with winetricks, not one of Wine's own."""
    path = system_dir(prefix, arch) / name
    if game.pe_machine(path) != arch or name.removesuffix(".dll") in _disabled_overrides(prefix):
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    # Wine marks its own files right after the DOS header.
    return path if marker in data and not data[0x40:].startswith((b"Wine builtin", b"Wine placeholder")) else None


def missing_nvidia_dlls(info: game.GameInfo, game_dir: Path, prefix: Path) -> list[str]:
    """NVIDIA DLLs the game can't start without and that neither it nor Wine provides.

    Wine doesn't include these on any GPU. nvidia-libs can add real ones to a prefix, and
    Wine then loads those before the stubs on WINEPATH.
    """
    title = game.GAMES.get(info.model)
    if not title:
        return []
    needed = game.imported_dlls(info.modules_dir / title.dll)
    names = [name for name in NVIDIA_STUB_DLLS if name.casefold() in needed]
    if not names:
        return []
    provided = set()
    for folder in {game_dir, info.modules_dir}:
        with suppress(OSError):
            provided.update(path.name.casefold() for path in folder.iterdir())
    disabled = _disabled_overrides(prefix)
    with suppress(OSError):
        for path in (prefix / "drive_c/windows/system32").iterdir():
            name = path.name.casefold()
            ours = path.is_symlink() and path.resolve().parent.name in ("stubs64", "record")
            if not ours and name.removesuffix(".dll") not in disabled:
                provided.add(name)
    return [name for name in names if name.casefold() not in provided]


def _read_spice2x(archive: BinaryIO, names: list[str]) -> dict[str, bytes]:
    # Only read the requested stock binaries. extras/ can contain other builds
    # with the same filenames, and no archive path is used as a destination.
    files = {}
    try:
        with zipfile.ZipFile(archive) as release:
            seen = set()
            for entry in release.infolist():
                name = entry.filename
                path = PurePosixPath(name)
                if (name != entry.orig_filename or name in seen or "\\" in name
                        or PureWindowsPath(name).drive or path.is_absolute() or ".." in path.parts
                        or stat.S_ISLNK(entry.external_attr >> 16)
                        or entry.file_size > 32 * _MIB):
                    raise RuntimeError(f"Unsafe spice2x archive member: {name}")
                seen.add(name)
            for name in names:
                member = f"stubs/64/{name}" if name in NVIDIA_STUB_DLLS else name
                if member not in seen:
                    raise RuntimeError(f"spice2x archive is missing {member}")
                data = release.read(member)
                arch = game.pe_machine(data)
                expected = "x86" if name == "spice.exe" else "x64"
                if not arch or (name != "spicecfg.exe" and arch != expected):
                    raise RuntimeError(f"Invalid PE binary or architecture for {member}")
                files[name] = data
    except (zipfile.BadZipFile, EOFError, zlib.error) as err:
        raise RuntimeError(f"Invalid spice2x archive: {err}") from err
    return files


def _install_spice2x_files(targets: dict[str, Path], wanted: Spice2xRelease | str | None, api_url: str,
                           timeout: int) -> str:
    """`wanted` is a release, a channel, or nothing for the default."""
    folders = {target.parent: target.parent.resolve() for target in targets.values()}
    for target in targets.values():
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise ValueError(f"Refusing to replace a symlink or non-file at {target}")

    release = wanted if isinstance(wanted, Spice2xRelease) else _spice2x_release(wanted, api_url, timeout)
    with _download_verified(release.url, release.sha256, f"spice2x {release.tag}", timeout) as archive:
        files = _read_spice2x(archive, list(targets))

    # Stage everything beside its destination before replacing any existing files.
    with ExitStack() as stack:
        staging = {}
        for folder, original in folders.items():
            if folder.resolve() != original:
                raise ValueError(f"Installation directory changed during download: {folder}")
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            staging[folder] = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=folder)))
        for name, target in targets.items():
            (staging[target.parent] / name).write_bytes(files[name])
        for name, target in targets.items():
            (staging[target.parent] / name).replace(target)
    return release.tag


def _stub_targets(runtime: Path, game_dir: Path | None = None) -> dict[str, Path]:
    folder = runtime / "stubs64"
    resolved = folder.resolve()
    if game_dir is not None and resolved.is_relative_to(game_dir.resolve()):
        raise ValueError("Choose a runtime outside the game folder.")
    if folder.is_symlink():
        raise ValueError(f"Refusing to install NVIDIA stubs through a symlink at {folder}")
    # Standalone installs may have no --game, or point into a different game's tree.
    if any(game.detect_game_data(parent) for parent in (resolved, *resolved.parents) if parent.is_dir()):
        raise ValueError("Choose a runtime outside the game folder.")
    return {name: folder / name for name in NVIDIA_STUB_DLLS}


def install_nvidia_stubs(runtime: Path, *, api_url: str = _SPICE2X_API,
                         timeout: int = 45) -> tuple[dict[str, Path], str]:
    targets = _stub_targets(runtime)
    tag = _install_spice2x_files(targets, None, api_url, timeout)
    return targets, tag


def install_spice2x(game_dir: Path, runtime: Path, *, include_nvidia_stubs: bool = False,
                    channel: str | None = None, api_url: str = _SPICE2X_API, timeout: int = 45) -> Spice2xInstallResult:
    detected = game.detect_game_data(game_dir)
    if detected is None:
        raise ValueError("This folder does not appear to contain valid spice2x game data "
                         "(no supported game DLL found in the folder or its modules/ directory).")

    stubs = _stub_targets(runtime, game_dir) if include_nvidia_stubs else {}
    exe = game_dir / detected.spice_exe
    cfg = game_dir / "spicecfg.exe"
    wanted: Spice2xRelease | str | None = channel
    if channel == "update":  # The offer can be old by now, so choose again.
        wanted = newer_spice2x(exe, spice2x_releases(api_url=api_url, timeout=timeout))
        if wanted is None:
            raise RuntimeError("You already have the newest spice2x.")
    tag = _install_spice2x_files({exe.name: exe, cfg.name: cfg, **stubs}, wanted, api_url, timeout)
    return Spice2xInstallResult(tag, exe, cfg, stubs, detected)


def _read_dxvk(archive: BinaryIO) -> dict[tuple[str, str], bytes]:
    """The DLLs games use, for each architecture. Only the 64-bit d3d9.dll has to be there."""
    dlls = {}
    try:
        with tarfile.open(fileobj=archive, mode="r:gz") as tar:
            for entry in tar:
                path = PurePosixPath(entry.name)
                arch = {"x64": "x64", "x32": "x86"}.get(path.parent.name)
                if not arch or path.name not in _DXVK_DLLS:
                    continue
                if (path.is_absolute() or ".." in path.parts or "\\" in entry.name
                        or entry.type not in (tarfile.REGTYPE, tarfile.AREGTYPE)
                        or entry.issparse() or not 0 < entry.size <= 32 * _MIB):
                    raise RuntimeError("Unsafe DXVK archive member")
                # Never extract archive paths to disk, even inside the temporary directory.
                with tar.extractfile(entry) as dll:
                    data = dll.read()
                if game.pe_machine(data) != arch:
                    raise RuntimeError(f"DXVK {path.name} is not a valid {arch} binary")
                dlls[arch, path.name] = data
    except (tarfile.TarError, EOFError) as err:
        raise RuntimeError(f"Invalid DXVK archive: {err}") from err
    if ("x64", "d3d9.dll") not in dlls:
        raise RuntimeError("DXVK archive is missing x64/d3d9.dll")
    return dlls


@contextmanager
def _dxvk_lock(runtime: Path):
    """Two windows, or a window and a terminal, can change DXVK at once."""
    folder = runtime / "dxvk"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield folder
    finally:
        os.close(lock)


def _saved_dxvk(runtime: Path, *, previous: bool) -> dict[tuple[str, str], bytes]:
    return {(arch, name): path.read_bytes() for arch in ("x64", "x86") for name in _DXVK_DLLS
            if game.pe_machine(path := dxvk_path(runtime, arch, name, previous=previous)) == arch}


def _write_dxvk(runtime: Path, folder: Path, versions: dict[bool, dict[tuple[str, str], bytes]]) -> None:
    """Replace the previous DXVK (True), the current one (False) or both, completely or not at all."""
    places = {(previous, arch, name): dxvk_path(runtime, arch, name, previous=previous)
              for previous in versions for arch in ("x64", "x86") for name in _DXVK_DLLS}
    # Write and copy everything before replacing anything, in case the disk is full.
    with tempfile.TemporaryDirectory(dir=folder) as tmp, ExitStack() as undo:
        new, old = Path(tmp) / "new", Path(tmp) / "old"
        new.mkdir()
        old.mkdir()
        for key, target in places.items():
            file = "-".join(map(str, key))
            if target.is_file():
                shutil.copy2(target, old / file)
            if data := versions[key[0]].get(key[1:]):
                (new / file).write_bytes(data)
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        for key, target in places.items():
            file = "-".join(map(str, key))
            undo.callback(_move_or_remove, old / file, target, undoing=True)
            _move_or_remove(new / file, target)  # DLLs only work with others from the same version.
        undo.pop_all()  # Everything worked, so keep it.


def _move_or_remove(source: Path, target: Path, *, undoing: bool = False) -> None:
    """Put a file in its place, or leave nothing there if there's no such file."""
    with suppress(OSError) if undoing else nullcontext():  # Then put back as much as possible.
        if source.is_file():
            source.replace(target)
        else:
            target.unlink(missing_ok=True)


def latest_dxvk(*, api_url: str = _DXVK_API, timeout: int = 30) -> tuple[str, str, str]:
    """The newest release's tag, download and SHA-256."""
    metadata = io.BytesIO()
    _download(api_url, metadata, _MIB, timeout)
    release = json.loads(metadata.getvalue())
    url, sha256 = _release_asset(release, "DXVK", r"dxvk-(?!native-)[^/]+\.tar\.gz")
    return release["tag_name"], url, sha256


def install_dxvk(runtime: Path, *, api_url: str = _DXVK_API, timeout: int = 30,
                 home: Path | None = None) -> tuple[Path, str]:
    """Install the newest DXVK, and keep the one games used until now for switch_dxvk."""
    tag, url, sha256 = latest_dxvk(api_url=api_url, timeout=timeout)
    with _download_verified(url, sha256, f"DXVK {tag}", timeout) as archive:
        dlls = _read_dxvk(archive)
    with _dxvk_lock(runtime) as folder:
        versions = {}
        current, _ = shared_dxvk(runtime, "d3d9.dll", arch="x64", home=home)
        # Installing the same version again is a repair, so it doesn't replace the previous one.
        if current and (version := dxvk_version(current)) != tag.removeprefix("v"):
            # Proton can update or remove its copy, so keep our own. Leave out DLLs from its other versions.
            versions[True] = {
                (arch, name): path.read_bytes() for arch in ("x64", "x86") for name in _DXVK_DLLS
                if (path := shared_dxvk(runtime, name, arch=arch, home=home)[0]) and dxvk_version(path) == version}
        _write_dxvk(runtime, folder, versions | {False: dlls})
    return dxvk_path(runtime, "x64", "d3d9.dll"), tag


def switch_dxvk(runtime: Path) -> str:
    """Swap the current and previous DXVK. Returns the version now in use, if it's known."""
    with _dxvk_lock(runtime) as folder:
        previous = _saved_dxvk(runtime, previous=True)
        if ("x64", "d3d9.dll") not in previous:
            raise RuntimeError("There’s no other DXVK version to switch to. One is kept each time you update.")
        _write_dxvk(runtime, folder, {True: _saved_dxvk(runtime, previous=False), False: previous})
        return dxvk_version(dxvk_path(runtime, "x64", "d3d9.dll")).partition("-")[0]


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
        for name, _, _ in (*directx.LIBS.values(), *directx.LIBS_X86.values(), *directx.XACT.values()):
            cmd = (["cabextract", "-q", "-p", "-F", name, str(redist)] if cabextract else
                   ["bsdtar", "-xOf", str(redist), name])
            with (extract_dir / name).open("wb") as cab:
                sp.run(cmd, stdout=cab, check=True, timeout=timeout)

        # Only the verified runtime cache and the downloaded cabinets may satisfy this install.
        empty = Path(tmp) / "empty"
        empty.mkdir()
        log = io.StringIO()
        installed: dict[str, Path] = {}
        for arch, xact in (("x86", False), ("x64", False), ("x64", True)):
            libs = directx.prepare(empty, runtime / "directx", str(extract_dir), log, arch, xact=xact)
            installed.update(libs)
            missing = (directx.XACT if xact else directx.LIBS).keys() - libs.keys()
            if missing:
                raise RuntimeError(f"Failed to install {', '.join(sorted(missing))}: {log.getvalue().strip()}")
        return installed


def install_lavfilters(runtime: Path, *, url: str = lavfilters.URL, sha256: str = lavfilters.SHA256,
                       timeout: int = 60) -> Path:
    folder = runtime / "lavfilters"
    if folder.is_symlink():
        raise ValueError(f"Refusing to install LAV Filters through a symlink at {folder}")
    files = {}
    with _download_verified(url, sha256, "LAV Filters", timeout) as archive:
        try:
            with zipfile.ZipFile(archive) as release:
                for name in (*lavfilters.FILTERS, *lavfilters.DLLS, *lavfilters.OTHER_FILES):
                    if release.getinfo(name).file_size > 64 * _MIB:
                        raise RuntimeError(f"LAV Filters {name} is too large")
                    files[name] = release.read(name)
                    if name not in lavfilters.OTHER_FILES and game.pe_machine(files[name]) != "x86":
                        raise RuntimeError(f"LAV Filters {name} is not a valid x86 binary")
        except (KeyError, zipfile.BadZipFile, EOFError, zlib.error) as err:
            raise RuntimeError(f"Invalid LAV Filters archive: {err}") from err
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        for name, data in files.items():
            (Path(tmp) / name).write_bytes(data)
        for name in files:
            (Path(tmp) / name).replace(folder / name)
    return folder
