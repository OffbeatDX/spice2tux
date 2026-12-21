"""Distro-agnostic PC/SC smart card diagnostics (works with any reader via system pcscd)."""
import ctypes as c
import os
from pathlib import Path
from typing import NamedTuple


class PcscStatus(NamedTuple):
    socket_path: Path
    socket_present: bool
    readers: list[str]
    pn533_conflict: bool
    acr122u_missing_acsccid: bool = False
    ignored_readers: tuple[str, ...] = ()


_DEFAULT_DRIVER_DIRS = (
    Path("/usr/lib/pcsc/drivers"),
    Path("/usr/lib64/pcsc/drivers"),
    Path("/usr/local/lib/pcsc/drivers"),
)


def default_socket() -> Path:
    return Path(os.environ.get("PCSCLITE_CSOCK_NAME") or "/run/pcscd/pcscd.comm")


def filter_enabled() -> bool:
    return os.environ.get("SPICE2TUX_ALLOW_YUBIKEY") in (None, "", "0")


def is_ignored_reader(name: str) -> bool:
    name = name.lower()
    return "yubikey" in name or "yubico" in name


def _acr122u_devices(sys_usb: Path = Path("/sys/bus/usb/devices")) -> list[Path]:
    if not sys_usb.is_dir():
        return []
    found = []
    for dev in sys_usb.iterdir():
        try:
            vid = (dev / "idVendor").read_text().strip()
            pid = (dev / "idProduct").read_text().strip()
        except OSError:
            continue
        if (vid, pid) == ("072f", "2200"):
            found.append(dev)
    return found


def has_acr122u(sys_usb: Path = Path("/sys/bus/usb/devices")) -> bool:
    """Return True if an ACR122U (072f:2200) is connected via USB."""
    return bool(_acr122u_devices(sys_usb))


def has_acsccid_driver(driver_dirs: tuple[Path, ...] = _DEFAULT_DRIVER_DIRS) -> bool:
    """Return True if the PC/SC acsccid driver bundle (ifd-acsccid.bundle) is installed."""
    return any((d / "ifd-acsccid.bundle").is_dir() for d in driver_dirs)


def has_pn533_usb_conflict(sys_usb: Path = Path("/sys/bus/usb/devices")) -> bool:
    """Return True if a connected ACR122U (072f:2200) is bound to the conflicting pn533_usb driver."""
    for dev in _acr122u_devices(sys_usb):
        driver_link = dev / f"{dev.name}:1.0" / "driver"
        if driver_link.is_symlink() and driver_link.resolve().name == "pn533_usb":
            return True
    return False


def list_readers() -> list[str]:
    """Query active PC/SC readers via system libpcsclite with proper 64-bit ctypes signatures."""
    try:
        pcsc = c.CDLL("libpcsclite.so.1")
    except OSError:
        return []

    pcsc.SCardEstablishContext.argtypes = [c.c_ulong, c.c_void_p, c.c_void_p, c.POINTER(c.c_long)]
    pcsc.SCardEstablishContext.restype = c.c_long
    pcsc.SCardListReaders.argtypes = [c.c_long, c.c_char_p, c.c_char_p, c.POINTER(c.c_ulong)]
    pcsc.SCardListReaders.restype = c.c_long
    pcsc.SCardReleaseContext.argtypes = [c.c_long]
    pcsc.SCardReleaseContext.restype = c.c_long

    ctx = c.c_long()
    if pcsc.SCardEstablishContext(0, None, None, c.byref(ctx)) != 0:
        return []
    try:
        buf = c.create_string_buffer(2048)
        size = c.c_ulong(len(buf))
        if pcsc.SCardListReaders(ctx, None, buf, c.byref(size)) != 0:
            return []
        raw = buf.raw[:size.value]
        return [name.decode("utf-8", errors="replace") for name in raw.split(b"\x00") if name]
    finally:
        pcsc.SCardReleaseContext(ctx)


def inspect(*, filter_available: bool = True) -> PcscStatus:
    sock = default_socket()
    present = sock.is_socket()
    readers = []
    ignored = []
    if present:
        filtering = filter_available and filter_enabled()
        for name in list_readers():
            if filtering and is_ignored_reader(name):
                ignored.append(name)
            else:
                readers.append(name)
    return PcscStatus(
        sock,
        present,
        readers,
        has_pn533_usb_conflict(),
        has_acr122u() and not has_acsccid_driver(),
        tuple(ignored),
    )
