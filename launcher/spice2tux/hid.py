"""Opt-in HID output reports for 64-bit spice2x under Wine."""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import re
import subprocess as sp

from . import config, game, runtime_setup

WINEBUS = r"HKLM\System\CurrentControlSet\Services\WineBus"


def usb_devices(sysfs: Path = Path("/sys/class/hidraw"), dev: Path = Path("/dev")) -> list[dict]:
    """WineBus selects all USB interfaces matching the same VID:PID."""
    found = {}
    for node in sorted(sysfs.glob("hidraw*")):
        try:
            lines = (node / "device/uevent").read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue  # A controller can disappear during the scan.
        props = dict(line.split("=", 1) for line in lines if "=" in line)
        match = re.fullmatch(r"0003:0000([0-9A-F]{4}):0000([0-9A-F]{4})", props.get("HID_ID", "").upper())
        if not match:  # BUS_USB only
            continue
        usb_id = ":".join(match.groups())
        entry = found.setdefault(usb_id, {"id": usb_id, "name": props.get("HID_NAME") or "USB HID device",
                                          "accessible": 0, "total": 0})
        entry["total"] += 1
        if os.access(dev / node.name, os.R_OK | os.W_OK):
            entry["accessible"] += 1
    return sorted(found.values(), key=lambda device: (device["name"].casefold(), device["id"]))


def devices(value: str) -> str:
    if not value:
        return ""
    ids = [item.strip() for item in value.split(",")]
    if not all(re.fullmatch(r"[a-fA-F0-9]{4}:[a-fA-F0-9]{4}", item) for item in ids):
        raise ValueError("Enter HID lighting USB IDs as VID:PID, separated by commas (e.g. 1CCF:8048).")
    return ",".join(dict.fromkeys(item.upper() for item in ids))


def enable_hidraw(wine: str, env: dict[str, str], ids: str, log) -> None:
    # Query the key so a missing value is distinguishable from a failed query.
    query = sp.run([wine, "reg", "query", WINEBUS], env=env, stdout=sp.PIPE, stderr=log, check=True)
    existing = []
    for line in query.stdout.splitlines():
        fields = line.split(None, 2)
        if not fields or fields[0].lower() != b"enablehidraw":
            continue
        if fields[1:2] != [b"REG_MULTI_SZ"]:
            raise RuntimeError("WineBus EnableHidraw is not REG_MULTI_SZ. Check the prefix in regedit.")
        if len(fields) == 3:
            existing = fields[2].decode("ascii").split(r"\0")
        break
    combined = existing + [item for item in devices(ids).split(",") if item not in existing]
    if combined == existing:
        return
    print("Enabling WineBus hidraw for", ids, file=log, flush=True)
    sp.run([wine, "reg", "add", WINEBUS, "/v", "EnableHidraw", "/t", "REG_MULTI_SZ",
            "/d", r"\0".join(combined), "/f"], env=env, stdout=log, stderr=sp.STDOUT, check=True)
    # WineBus reads this list on startup. Let the server save the registry and exit.
    server = env.get("WINESERVER") or str(Path(wine).with_name("wineserver"))
    try:
        sp.run([server, "-w"], env=env, stdout=log, stderr=sp.STDOUT, timeout=30, check=True)
    except sp.TimeoutExpired:
        raise RuntimeError("Close other programs using this Wine prefix, then retry HID lighting.") from None


@contextmanager
def proxy(prefix: Path, plugin: Path):
    """Use the selected Wine's own HID implementation, including after a Wine upgrade."""
    system = runtime_setup.system_dir(prefix, "x64")
    target = system / "hid.dll"
    original = system / "hid_wine.dll"
    plugin = plugin.resolve()
    # Two games can share a custom prefix. Only recover an interrupted launch
    # after checking that no other launcher is using this proxy.
    lock = os.open(system, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("HID lighting is already in use in this Wine prefix.") from None
        if os.path.lexists(original):
            if target.is_symlink() and target.resolve() == plugin and original.is_file():
                original.replace(target)
            else:
                raise RuntimeError(f"{original} already exists. Check for another HID proxy in this prefix.")
        if game.pe_machine(target) != "x64" or runtime_setup.native_dll(prefix, "hid.dll"):
            raise RuntimeError(f"HID lighting needs Wine's original 64-bit {target}.")
        target.rename(original)
        try:
            target.symlink_to(plugin)
            yield
        finally:
            if not os.path.lexists(target) or (target.is_symlink() and target.resolve() == plugin):
                original.replace(target)
            else:
                raise RuntimeError(f"{target} changed while running. Wine's original is at {original}.")
    finally:
        os.close(lock)


def plugin_path(runtime: Path, folder: Path, arch: str) -> Path:
    if arch != "x64":
        raise RuntimeError("HID lighting requires 64-bit spice2x. Use spice64.exe for configuration too.")
    if any(p.name.lower() in ("hid.dll", "hid_wine.dll") for p in folder.iterdir()):
        raise RuntimeError("Move the existing HID DLLs out of the game folder before enabling HID lighting.")
    plugin = config.runtime_file(runtime, "plugins", "SpiceHID.dll")
    if not plugin:
        raise RuntimeError("Missing SpiceHID.dll. Install the HID lighting plugin (make hid-dll && make install).")
    return plugin
