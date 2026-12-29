"""Controllers with HID lights.

Two things keep spice2x from seeing these lights. Linux only lets root open the controller's hidraw device,
and Wine reads game controllers through SDL, which leaves the lights out, unless its EnableHidraw setting
lists the controller.
"""
import os
import re
from collections.abc import Collection
from pathlib import Path
from typing import NamedTuple

SYS_HIDRAW = Path("/sys/class/hidraw")
DEV = Path("/dev")
# uaccess rules only work in files that sort before systemd's 73-seat-late.rules.
UDEV_RULE = Path("/etc/udev/rules.d/70-spice2tux-lights.rules")
REQUEST = "turn-on-lights"

_MOUSE, _KEYBOARD = 0x00010002, 0x00010006
_JOYSTICK, _GAMEPAD, _LED, _BUTTON, _ORDINAL = 0x00010004, 0x00010005, 0x08, 0x09, 0x0A
# Some controller firmware leaves out what the part with the lights is.
_UNDEFINED = 0x00010000
# Rumble and force feedback. Vendor pages (0xFF00 and up) are left out too: they're PlayStation-style data.
_NOT_LIGHTS = (0x0E, 0x0F)
# Light boards that spice2x knows by ID: Minimaid and PacDrive.
_BOARDS = {(0xBEEF, 0x5730), *((0xD209, pid) for pid in range(0x1500, 0x1508))}


class Controller(NamedTuple):
    vid: int
    pid: int
    name: str
    nodes: tuple[Path, ...]
    # Wine only uses hidraw by itself for a part that doesn't start as a joystick, gamepad, mouse or keyboard.
    needs_hidraw: bool

    @property
    def id(self) -> str:
        return f"{self.vid:04X}:{self.pid:04X}"

    @property
    def accessible(self) -> bool:
        return all(os.access(node, os.R_OK | os.W_OK) for node in self.nodes)


def parse_descriptor(data: bytes) -> tuple[list[int], bool]:
    """Return the usages of the top-level collections in order, and whether any has outputs that look like lights."""
    top: list[int] = []
    lights = False
    page = depth = current = pos = 0
    pages: list[int] = []
    usages: list[int] = []
    while pos < len(data):
        prefix = data[pos]
        if prefix == 0xFE:  # Long item
            pos += 3 + (data[pos + 1] if pos + 1 < len(data) else 0)
            continue
        size = (0, 1, 2, 4)[prefix & 3]
        value = int.from_bytes(data[pos + 1:pos + 1 + size], "little")
        pos += 1 + size
        tag = prefix & 0xFC
        if tag == 0x04:  # Usage Page
            page = value
        elif tag == 0xA4:  # Push
            pages.append(page)
        elif tag == 0xB4 and pages:  # Pop
            page = pages.pop()
        elif tag in (0x08, 0x18):  # Usage, Usage Minimum
            usages.append(value if size == 4 else page << 16 | value)
        elif tag == 0xA0:  # Collection
            if not depth:
                current = usages[0] if usages else 0
                top.append(current)
            depth += 1
        elif tag == 0xC0:  # End Collection
            depth = max(0, depth - 1)
        elif tag == 0x90 and not value & 1:  # Output that isn't padding
            # A keyboard's Num Lock and a headset's mute light don't count.
            if current in (_JOYSTICK, _GAMEPAD) or current >> 16 in (_LED, _ORDINAL):
                lights |= any(u >> 16 not in _NOT_LIGHTS and u >> 16 < 0xFF00 for u in usages)
            elif current == _UNDEFINED:  # This could be anything, so only take the usual kinds of lights.
                lights |= any(u >> 16 in (_LED, _BUTTON, _ORDINAL) for u in usages)
        if prefix & 0x0C == 0:  # Main items end the current list of usages.
            usages = []
    return top, lights


def _name(text: str) -> str:
    """Drop a product name's repeated maker, as in "YuanCon YuanCon"."""
    words = text.split()
    half = len(words) // 2
    return " ".join(words[half:] if half and words[:half] == words[half:] else words) or "controller"


def find() -> list[Controller]:
    """Connected controllers with lights that spice2x can use."""
    devices: dict[tuple[int, int], list] = {}
    try:
        entries = sorted(SYS_HIDRAW.iterdir(), key=lambda entry: (len(entry.name), entry.name))
    except OSError:
        return []
    for entry in entries:
        try:
            uevent = (entry / "device/uevent").read_text(errors="replace")
            descriptor = (entry / "device/report_descriptor").read_bytes()
        except OSError:
            continue
        if not (match := re.search(r"^HID_ID=\w+:(\w+):(\w+)$", uevent, re.M)):
            continue
        name = re.search(r"^HID_NAME=(.*)$", uevent, re.M)
        key = int(match[1], 16), int(match[2], 16)
        devices.setdefault(key, []).append(
            (DEV / entry.name, name[1] if name else "", *parse_descriptor(descriptor)))
    found = []
    for (vid, pid), parts in devices.items():
        if (vid, pid) not in _BOARDS and not any(lights for *_, lights in parts):
            continue
        needs_hidraw = any(lights and top[:1] and top[0] in (_JOYSTICK, _GAMEPAD, _MOUSE, _KEYBOARD)
                           for *_, top, lights in parts)
        # The buttons can be on another interface. Wine's setting moves every joystick with this ID to hidraw.
        nodes = [node for node, _, top, lights in parts
                 if lights or (vid, pid) in _BOARDS or needs_hidraw and {_JOYSTICK, _GAMEPAD} & set(top)]
        found.append(Controller(vid, pid, _name(parts[0][1]), tuple(nodes), needs_hidraw))
    return found


def enabled_ids(prefix: Path) -> list[str]:
    """The controllers in Wine's EnableHidraw setting for this prefix."""
    section = False
    try:
        with (prefix / "system.reg").open(encoding="utf-8", errors="replace") as reg:
            for line in reg:
                if line.startswith("["):
                    if section:
                        break
                    section = line.lower().startswith(r"[system\\controlset001\\services\\winebus]")
                elif section and (match := re.match(r'"EnableHidraw"=str\(7\):"(.*)"', line, re.I)):
                    # Wine writes the separator as \0, or as \000 when a digit follows it.
                    return [value.upper() for value in re.split(r"\\(?:000|0)", match[1]) if value]
    except OSError:
        pass
    return []


def is_bound(controller_id: str, settings: Path) -> bool:
    """Whether spicecfg has anything set up for this controller."""
    try:
        text = settings.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    vid, _, pid = controller_id.partition(":")
    return re.search(rf"VID_{re.escape(vid)}&amp;PID_{re.escape(pid)}\b", text, re.I) is not None


def loses_controls(controller: Controller, prefix: Path, settings: Path, off: Collection[str] = ()) -> bool:
    """Whether turning on the lights means setting up the controls again.

    The controller gets another name in spicecfg, and its buttons can be in a different order. `off` has the
    controllers that the next launch turns off.
    """
    enabled = controller.id in enabled_ids(prefix) and controller.id not in off
    return controller.needs_hidraw and not enabled and is_bound(controller.id, settings)


def _requests(state_dir: Path) -> set[str]:
    try:
        return set((state_dir / REQUEST).read_text(encoding="utf-8").split())
    except (OSError, UnicodeError):
        return set()


def requested(state_dir: Path) -> set[str]:
    """Controllers whose lights were asked for in this game, even though their controls need a new setup."""
    return {item.removeprefix("+") for item in _requests(state_dir) if not item.startswith("-")}


def new_setups(state_dir: Path) -> set[str]:
    """The requested controllers whose controls are still from before their lights."""
    return {item[1:] for item in _requests(state_dir) if item.startswith("+")}


def turned_off(state_dir: Path) -> set[str]:
    """Controllers that this game's controls need without lights, because they were set up that way."""
    return {item[1:] for item in _requests(state_dir) if item.startswith("-")}


def planned_ids(state_dir: Path, prefix: Path) -> set[str]:
    """The controllers in Wine's setting once the next launch has changed it."""
    return set(enabled_ids(prefix)) - turned_off(state_dir) | requested(state_dir)


def control_ids(state_dir: Path, prefix: Path) -> set[str]:
    """The controllers whose lights were on when this game's controls were set up."""
    return planned_ids(state_dir, prefix) - new_setups(state_dir)


def follow_controls(state_dir: Path, prefix: Path, ids: set[str]) -> None:
    """Use lights on the next launch the way they were when these controls were set up."""
    enabled = set(enabled_ids(prefix))
    request(state_dir, ids - enabled, enabled - ids)


def applied(state_dir: Path, ids: Collection[str]) -> None:
    """Forget what the launch did. Wine's setting now has these controllers."""
    asked, new = requested(state_dir), new_setups(state_dir)
    if turned_off(state_dir) or asked & set(ids):
        request(state_dir, asked - set(ids), new=new)


def request(state_dir: Path, ids: set[str], off: Collection[str] = (), new: Collection[str] = ()) -> None:
    """Remember this until the next launch, which is when Wine's setting changes.

    `new` has the ones in `ids` whose controls need a new setup.
    """
    if ids or off:
        state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        lines = [f"+{i}" if i in new else i for i in sorted(ids)] + [f"-{i}" for i in sorted(off)]
        (state_dir / REQUEST).write_text("\n".join(lines) + "\n", encoding="utf-8")
    else:
        (state_dir / REQUEST).unlink(missing_ok=True)


def wanted_ids(controllers: list[Controller], asked: set[str], prefix: Path, settings: Path,
               off: Collection[str] = ()) -> list[str]:
    """What EnableHidraw should be. Other controllers that someone added themselves stay."""
    controllers = [c for c in controllers if c.needs_hidraw]
    ids = [i for i in enabled_ids(prefix)
           if i not in {c.id for c in controllers} and not (i in off and is_bound(i, settings))]
    for controller in controllers:
        # Without access, Wine would hide the whole controller and not just its lights.
        if controller.accessible and (
                controller.id in asked or not loses_controls(controller, prefix, settings, off)):
            ids.append(controller.id)
    return ids


def access_commands(controllers: list[Controller]) -> list[str]:
    """Build a root script that lets the logged-in user open these controllers. Only their IDs go in it."""
    blocked = {c.id for c in controllers if not c.accessible}
    if not blocked:
        return []
    try:
        blocked |= set(re.findall(r'KERNELS=="\*:([0-9A-F]{4}:[0-9A-F]{4})\.\*"', UDEV_RULE.read_text()))
    except (OSError, UnicodeError):
        pass
    lines = [f'KERNEL=="hidraw*", KERNELS=="*:{i}.*", TAG+="uaccess"' for i in sorted(blocked)]
    return [
        "printf '%s\\n' " + " ".join(f"'{line}'" for line in ["# Controller lights, added by Spice2Tux", *lines])
        + f" > {UDEV_RULE}",
        "udevadm control --reload",
        "udevadm trigger --subsystem-match=hidraw",
        "udevadm settle",
    ]
