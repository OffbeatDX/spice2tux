"""Extract verified June 2010 DirectX libraries into the Linux runtime cache.

Never writes into or modifies the game folder, keeping dual-boot Windows folders clean.
"""
import hashlib
from pathlib import Path
import re
import shutil
import subprocess as sp
import tempfile

LIBS = {
    "d3dx9_43": (
        "Jun2010_d3dx9_43_x64.cab",
        "9b98a1269af7f3a0007bfdc73206a47a6ee158d34ba8a87009396c18186bb06a",
        "84b900dbd7fa978d6e0caee26fc54f2f61d92c9c75d10b35f00e3e82cd1d67b4",
    ),
    "d3dcompiler_43": (
        "Jun2010_D3DCompiler_43_x64.cab",
        "213ad66ab9e469db1e6a49a646d082bfc3700db94172984e7e36801612af50c6",
        "44c3a7e330b54a35a9efa015831392593aa02e7da1460be429d17c3644850e8a",
    ),
}

LIBS_X86 = {
    "d3dx9_43": (
        "Jun2010_d3dx9_43_x86.cab",
        "fcc6cf0966b4853d6fa3d32ab299cde5a9824feaecb0d4f34ea452fb9fd1c867",
        "0b28546be22c71834501f7d7185ede5d79742457331c7ee09efc14490dd64f5f",
    ),
    "d3dcompiler_43": (
        "Jun2010_D3DCompiler_43_x86.cab",
        "417eebd5b19f45c67c94c2d2ba8b774c0fc6d958b896d7b1ac12cf5a0ea06e0e",
        "2f23182ec6f4889397ac4bf03d62536136c5bdba825c7d2c4ef08c827f3a8a1c",
    ),
}


def _libs(cache_dir: Path, arch: str) -> tuple[dict, Path]:
    """The libraries for a game's architecture and where they are cached."""
    return (LIBS_X86, cache_dir / "x86") if arch == "x86" else (LIBS, cache_dir)


def search_folders(game_dir: Path, custom: str | None):
    if custom:
        yield Path(custom).expanduser().resolve()
        return
    redist = Path("_CommonRedist/DirectX/Jun2010")
    yield game_dir / redist
    yield game_dir / "DirectX/Jun2010"
    home = Path.home()
    roots = [
        home / ".local/share/Steam",
        home / ".steam/steam",
        home / ".var/app/com.valvesoftware.Steam/.local/share/Steam",
    ]
    libraries: list[Path] = []
    for steam in roots:
        libraries.append(steam)
        try:
            data = (steam / "steamapps/libraryfolders.vdf").read_text(errors="replace")
        except OSError:
            continue
        libraries.extend(Path(p) for p in re.findall(r'"path"\s+"(/[^"]+)"', data))
    for lib in dict.fromkeys(libraries):
        yield lib / "steamapps/common/Steamworks Shared" / redist


def _matches_sha256(path: Path, digest: str) -> bool:
    try:
        return (path.is_file() and path.stat().st_size <= 4 * 1024 * 1024 and
                hashlib.sha256(path.read_bytes()).hexdigest() == digest)
    except OSError:
        return False


def local_dlls(folder: Path) -> dict[str, Path]:
    if not folder.is_dir():
        return {}
    return {
        p.stem.lower(): p
        for p in folder.iterdir()
        if p.name.lower() in ("d3dx9_43.dll", "d3dcompiler_43.dll") and p.is_file()
    }


def available(game_dir: Path, cache_dir: Path, custom: str | None = None, arch: str = "x64") -> dict[str, Path]:
    libs, cache_dir = _libs(cache_dir, arch)
    found = local_dlls(game_dir)
    for lib, (_, _, dll_hash) in libs.items():
        cached = cache_dir / f"{lib}.dll"
        if lib not in found and _matches_sha256(cached, dll_hash):
            found[lib] = cached
    if len(found) < len(libs):
        for folder in search_folders(game_dir, custom):
            for lib, (cab_name, cab_hash, _) in libs.items():
                if lib not in found and _matches_sha256(folder / cab_name, cab_hash):
                    found[lib] = folder / cab_name
            if len(found) == len(libs):
                break
    return found


def extract_cab(cab: Path, target: Path, dll_hash: str) -> None:
    if shutil.which("cabextract"):
        cmd = ["cabextract", "-q", "-p", "-F", "*.dll", str(cab)]
    elif shutil.which("bsdtar"):
        cmd = ["bsdtar", "-xOf", str(cab), "*.dll"]
    else:
        raise RuntimeError("Install cabextract or bsdtar to extract DirectX June 2010 cabinets.")
    data = sp.check_output(cmd, stderr=sp.DEVNULL, timeout=15)
    if hashlib.sha256(data).hexdigest() != dll_hash:
        raise RuntimeError(f"Checksum mismatch extracting {cab.name}")
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        part = Path(tmp) / target.name
        part.write_bytes(data)
        part.replace(target)


def prepare(game_dir: Path, cache_dir: Path, custom: str | None, log, arch: str = "x64") -> dict[str, Path]:
    selected: dict[str, Path] = {}
    found = available(game_dir, cache_dir, custom, arch)
    libs, cache_dir = _libs(cache_dir, arch)
    for lib, (_, _, dll_hash) in libs.items():
        src = found.get(lib)
        if src is None:
            print(f"DirectX: missing {lib}.dll (needed for SDVX Live2D / IIDX shaders)",
                  file=log, flush=True)
        elif src.suffix == ".cab":
            dest = cache_dir / f"{lib}.dll"
            try:
                extract_cab(src, dest, dll_hash)
                selected[lib] = dest
            except (OSError, RuntimeError, sp.SubprocessError) as err:
                print(f"DirectX: {err}", file=log, flush=True)
        else:
            selected[lib] = src
    return selected
