"""Read-only setup probes, support reports, and explicit PC/SC repair."""
import os
from pathlib import Path
import shlex
import shutil
import subprocess as sp
import sys
import time
from typing import Iterable, NamedTuple

from . import lights, logs, pcsc, privacy


class DistroInfo(NamedTuple):
    family: str
    pretty_name: str


_FAMILIES = {
    "arch": ("arch", "archlinux", "manjaro", "endeavouros", "cachyos", "garuda"),
    "debian": ("debian", "ubuntu", "linuxmint", "pop"),
    "fedora": ("fedora", "rhel", "centos", "rocky", "almalinux", "nobara"),
    "opensuse": ("opensuse", "suse", "sles", "sled"),
    "void": ("void", "voidlinux"),
}


def detect_distro(os_release: Path = Path("/etc/os-release")) -> DistroInfo:
    """Prefer ID, then the first recognized parent in ID_LIKE. Never source the file."""
    try:
        lines = os_release.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return DistroInfo("unknown", "Unknown Linux")

    fields = {}
    for line in lines:
        key, _, value = line.partition("=")
        key = key.strip()
        if key in ("ID", "ID_LIKE", "PRETTY_NAME"):
            try:
                fields[key] = " ".join(shlex.split(value, comments=True))
            except ValueError:
                continue

    distro = fields.get("ID", "")
    name = fields.get("PRETTY_NAME") or distro or "Unknown Linux"
    for candidate in (distro, *fields.get("ID_LIKE", "").split()):
        ident = candidate.lower()
        if ident.startswith("opensuse-"):
            return DistroInfo("opensuse", name)
        for family, ids in _FAMILIES.items():
            if ident in ids:
                return DistroInfo(family, name)
    return DistroInfo("unknown", name)


_INSTALL = {
    "arch": {
        "command": "sudo pacman -S --needed",
        "vulkan": "vulkan-icd-loader",
        "vulkan-amd": "vulkan-radeon",
        "vulkan-intel": "vulkan-intel",
        "xrandr": "xorg-xrandr",
        "kscreen-doctor": "libkscreen",
        "gstreamer": "gstreamer gst-plugins-base gst-plugins-good gst-plugins-bad gst-plugins-ugly gst-libav",
        "pcsc": "pcsclite ccid acsccid",
        "acsccid": "acsccid",
        "locale": "sudo pacman -S glibc",
    },
    "debian": {
        "command": "sudo apt install",
        "vulkan": "libvulkan1",
        "vulkan-amd": "mesa-vulkan-drivers",
        "vulkan-intel": "mesa-vulkan-drivers",
        "xrandr": "x11-xserver-utils",
        "gstreamer": ("gstreamer1.0-plugins-base gstreamer1.0-plugins-good "
                      "gstreamer1.0-plugins-bad gstreamer1.0-plugins-ugly gstreamer1.0-libav"),
        "pcsc": "pcscd libccid libacsccid1",
        "acsccid": "libacsccid1",
        "locale": "sudo apt install --reinstall libc-bin",
    },
    "fedora": {
        "command": "sudo dnf install",
        "vulkan": "vulkan-loader",
        "vulkan-amd": "mesa-vulkan-drivers",
        "vulkan-intel": "mesa-vulkan-drivers",
        "xrandr": "xrandr",
        "kscreen-doctor": "libkscreen",
        "gstreamer": ("gstreamer1 gstreamer1-plugins-base gstreamer1-plugins-good "
                      "gstreamer1-plugins-bad-free gstreamer1-plugins-ugly-free "
                      "gstreamer1-plugin-libav gstreamer1-plugin-openh264"),
        "pcsc": "pcsc-lite pcsc-lite-ccid pcsc-lite-acsccid",
        "acsccid": "pcsc-lite-acsccid",
        "locale": "sudo dnf reinstall glibc-common",
    },
    "opensuse": {
        "command": "sudo zypper install",
        "vulkan": "libvulkan1",
        "vulkan-amd": "libvulkan_radeon",
        "vulkan-intel": "libvulkan_intel",
        "xrandr": "xrandr",
        "gstreamer": ("gstreamer-plugins-base gstreamer-plugins-good "
                      "gstreamer-plugins-bad gstreamer-plugins-ugly "
                      "gstreamer-plugins-libav gstreamer-plugin-openh264"),
        "pcsc": "pcsc-lite pcsc-ccid pcsc-acsccid",
        "acsccid": "pcsc-acsccid",
        "locale": "sudo zypper install --force glibc-locale-base",
    },
    "void": {
        "command": "sudo xbps-install -S",
        "vulkan": "vulkan-loader",
        "vulkan-amd": "mesa-vulkan-radeon",
        "vulkan-intel": "mesa-vulkan-intel",
        "xrandr": "xrandr",
        "gstreamer": "gstreamer1 gst-plugins-base1 gst-plugins-good1 gst-plugins-bad1 gst-plugins-ugly1 gst-libav",
        "pcsc": "pcsclite pcsc-ccid pcsc-acsccid",
        "acsccid": "pcsc-acsccid",
        "locale": "sudo xbps-install -Sf glibc",
    },
}
# These packages have the same name on every supported family.
_SAME_NAME = ("wine", "cabextract", "wlr-randr")
_GENERIC = {
    "wine": "Install 64-bit Wine 10.1 or later.",
    "vulkan": "Install the 64-bit Vulkan loader (libvulkan.so.1).",
    "gstreamer": "Install GStreamer and the base, good, bad, ugly and libav plugins.",
    "cabextract": "Install cabextract or bsdtar.",
    "locale": "Install or generate the C.UTF-8 locale.",
    "pcsc": "Install pcscd and the CCID reader driver (plus acsccid for ACS ACR122U/ACR1252U readers).",
    "acsccid": "Install the ACS CCID driver (acsccid) for ACR122U/ACR1252U readers.",
}


# These distros leave WMA Pro out of their own FFmpeg, so their GStreamer packages aren't enough.
WMA_PRO_SOURCES = {
    "fedora": "Fedora also needs libavcodec-freeworld from RPM Fusion for this.",
    "opensuse": "openSUSE also needs the codecs from Packman for this.",
}


def install_hint(family: str, topic: str) -> str:
    packages = _INSTALL.get(family)
    if not packages or (topic not in packages and topic not in _SAME_NAME):
        return _GENERIC.get(topic, "Use your distribution's package manager.")
    if topic == "locale":  # Its package is always installed, so it has to be reinstalled.
        return packages[topic]
    return f"{packages['command']} {packages.get(topic, topic)}"


def has_locale(name: str) -> bool:
    """Whether programs can use a UTF-8 locale. A new process notices one that was just installed."""
    try:
        result = sp.run(["locale", "charmap"], env=os.environ | {"LC_ALL": name},
                        capture_output=True, text=True, timeout=5)
    except (OSError, sp.TimeoutExpired):
        return True  # Unknown, so don't raise a false alarm.
    return result.stdout.strip() == "UTF-8"


# Runs in its own process because it loads the GPU driver.
_VULKAN_PROBE = """
import ctypes as c
vk = c.CDLL("libvulkan.so.1")
class Info(c.Structure):
    _fields_ = [("type", c.c_int), ("next", c.c_void_p), ("flags", c.c_uint32), ("app", c.c_void_p),
                ("nlayers", c.c_uint32), ("layers", c.c_void_p), ("nexts", c.c_uint32), ("exts", c.c_void_p)]
instance, count = c.c_void_p(), c.c_uint32()
result = vk.vkCreateInstance(c.byref(Info(type=1)), None, c.byref(instance))
if result == -9:  # VK_ERROR_INCOMPATIBLE_DRIVER
    print("none")
elif result == 0 and vk.vkEnumeratePhysicalDevices(instance, c.byref(count), None) == 0:
    devices = (c.c_void_p * count.value)()
    if vk.vkEnumeratePhysicalDevices(instance, c.byref(count), devices) == 0:
        types = []
        for device in devices:
            props = c.create_string_buffer(4096)
            vk.vkGetPhysicalDeviceProperties(c.c_void_p(device), props)
            types.append(c.c_uint32.from_buffer(props, 16).value)
        print("none" if not types else "software" if set(types) == {4} else "ok")
"""


def check_vulkan_driver() -> str:
    """`ok`, `software`, `none`, or `unknown` when the probe itself fails."""
    try:
        result = sp.run([sys.executable, "-I", "-c", _VULKAN_PROBE], stdin=sp.DEVNULL, stdout=sp.PIPE,
                        stderr=sp.DEVNULL, text=True, timeout=10)
    except (OSError, sp.SubprocessError):
        return "unknown"
    status = result.stdout.strip()
    return status if status in ("ok", "software", "none") else "unknown"


def vulkan_driver_topic(drm: Path = Path("/sys/class/drm")) -> str | None:
    """Package topic for this GPU's driver. NVIDIA setups differ too much to suggest one."""
    vendors = set()
    for path in drm.glob("card*/device/vendor"):
        try:
            vendors.add(path.read_text(encoding="ascii").strip())
        except OSError:
            continue
    if "0x10de" in vendors:
        return None
    return "vulkan-amd" if "0x1002" in vendors else "vulkan-intel" if "0x8086" in vendors else None


# Runs in its own process so GStreamer and its plugins stay out of the launcher.
_GSTREAMER_PROBE = """
import ctypes as c, sys
try:
    gst = c.CDLL("libgstreamer-1.0.so.0")
except OSError:
    sys.exit(2)
gst.gst_init_check.argtypes = [c.c_void_p, c.c_void_p, c.c_void_p]
gst.gst_init_check.restype = c.c_int
gst.gst_registry_get.restype = c.c_void_p
gst.gst_element_factory_get_type.restype = c.c_size_t
gst.gst_registry_find_feature.argtypes = [c.c_void_p, c.c_char_p, c.c_size_t]
gst.gst_registry_find_feature.restype = c.c_void_p
gst.gst_object_unref.argtypes = [c.c_void_p]
if not gst.gst_init_check(None, None, None):
    sys.exit(3)
registry = gst.gst_registry_get()
factory = gst.gst_element_factory_get_type()
for name in sys.argv[1:]:
    feature = gst.gst_registry_find_feature(registry, name.encode(), factory)
    if feature:
        gst.gst_object_unref(feature)
        print(name)
"""


def _check_gstreamer(core: tuple[str, ...], decoders: tuple[str, ...], decoder_name: str) -> tuple[bool | None, list[str]]:
    """Whether every `core` element and at least one of the `decoders` is installed, with what's missing.

    None means it couldn't check, such as when GStreamer takes too long to look through its plugins the first time.
    """
    try:
        result = sp.run([sys.executable, "-I", "-c", _GSTREAMER_PROBE, *core, *decoders],
                        stdin=sp.DEVNULL, stdout=sp.PIPE, stderr=sp.DEVNULL, text=True, timeout=10)
    except (OSError, sp.SubprocessError):
        return None, ["GStreamer check failed or timed out"]
    if result.returncode == 2:
        return False, ["GStreamer (libgstreamer-1.0.so.0)"]
    if result.returncode != 0:
        return None, ["GStreamer check failed"]
    found = set(result.stdout.splitlines())
    missing = [e for e in core if e not in found]
    if not any(e in found for e in decoders):
        missing.append(f"{decoder_name} decoder (e.g. {decoders[0]})")
    return not missing, missing


def check_gstreamer_h264() -> tuple[bool | None, list[str]]:
    return _check_gstreamer(("qtdemux", "h264parse", "uridecodebin"),
                            ("avdec_h264", "openh264dec", "vah264dec", "vaapih264dec", "nvh264dec"), "H.264")


def check_gstreamer_wma(*, pro: bool) -> tuple[bool | None, list[str]]:
    """Wine opens WMA with the system's GStreamer. Proton does too, because it's started without its own script."""
    return _check_gstreamer(("asfdemux",), ("avdec_wmapro",) if pro else ("avdec_wmav2",),
                            "WMA Pro" if pro else "WMA")


def _has_systemd() -> bool:
    """Whether systemd is running, like its own sd_booted()."""
    return Path("/run/systemd/system").is_dir()


def card_reader_fix_commands(sc: pcsc.PcscStatus) -> list[str]:
    """Build a root script from fixed commands only, never from device names or paths."""
    commands = []
    if sc.pn533_conflict:
        commands.extend([
            'printf "blacklist pn533\\nblacklist pn533_usb\\nblacklist nfc\\n" > /etc/modprobe.d/blacklist-pn533.conf',
            "modprobe -r pn533_usb pn533 nfc",
        ])
    if not sc.socket_present and _has_systemd():
        commands.append("systemctl enable --now pcscd.socket")
    return commands


def pcscd_needs_starting(sc: pcsc.PcscStatus) -> bool:
    """Whether the player has to start the service, because only systemd is supported here."""
    return not sc.socket_present and not _has_systemd()


def _as_sudo(commands: list[str]) -> list[str]:
    # The shell opening a system file must also run as root.
    return [f"sudo sh -c {shlex.quote(cmd)}" if ">" in cmd else f"sudo {cmd}" for cmd in commands]


def _admin_request(summary: str, commands: list[str], explain: dict[str, str], undo: str) -> dict | None:
    """Everything to show someone before asking for their password. `commands` is exactly what runs as root."""
    if not commands:
        return None
    steps = [{"text": next(text for start, text in explain.items() if cmd.startswith(start)), "command": cmd}
             for cmd in commands]
    return {"summary": summary, "steps": steps, "commands": commands, "manual": "\n".join(_as_sudo(commands)),
            "undo": undo}


def card_reader_admin(sc: pcsc.PcscStatus) -> dict | None:
    undo = []
    if sc.pn533_conflict:
        undo.append("sudo rm /etc/modprobe.d/blacklist-pn533.conf")
    if not sc.socket_present and _has_systemd():
        undo.append("sudo systemctl disable --now pcscd.socket")
    return _admin_request("Linux needs to use its smart card service for your reader. This affects every app.",
                          card_reader_fix_commands(sc), {
        "printf": "Create one file that stops Linux from loading its NFC drivers, which take over the reader",
        "modprobe": "Unload those NFC drivers now, so you don’t have to restart",
        "systemctl": "Start the smart card service, now and whenever your computer starts",
    }, "\n".join(undo))


def lights_admin(controllers: list[lights.Controller]) -> dict | None:
    names = " and ".join(f"{c.name} ({c.id})" for c in controllers if not c.accessible)
    return _admin_request(f"Linux only lets administrators control the lights on your {names}. "
                          "This lets you and the apps you run use this controller directly.",
                          lights.access_commands(controllers), {
        "printf": "Create one file with a rule for this controller. It doesn’t open up your other devices",
        "udevadm control": "Have Linux read the new rule",
        "udevadm trigger": "Apply it now, so you don’t have to unplug the controller",
        "udevadm settle": "Wait until that’s done",
    }, f"sudo rm {lights.UDEV_RULE}")


_ACTION_LABELS = {
    "install-spice2x": "Install spice2x",
    "install-nvidia-stubs": "Install NVIDIA Stubs",
    "install-dxvk": "Install DXVK",
    "switch-dxvk": "Switch DXVK",
    "install-directx": "Install DirectX",
    "install-lavfilters": "Install LAV Filters",
    "fix-card-reader": "Fix Card Reader",
    "fix-lights": "Fix Lights",
}


class SetupChecklist:
    """User-facing results of a single read-only setup inspection."""

    def __init__(self, family: str):
        self.family = family
        self.items: list[dict] = []

    def add(self, key: str, label: str, status: str, detail: str, *,
            action: str | None = None, action_label: str | None = None,
            package: str | None = None, admin: dict | None = None, update: str | None = None) -> None:
        item = {
            "id": key, "label": label, "status": status, "detail": detail,
            "shared": key in ("wine", "locale", "vulkan", "dxvk", "directx", "lavfilters", "nvidia_stubs", "gstreamer", "wma",
                              "card_reader"),
        }
        if action:
            item.update(action=action, action_label=action_label or _ACTION_LABELS[action])
        if update:
            item["update"] = update  # The channel it's on.
        if admin:
            item["admin"] = admin
        if package and (package in _INSTALL.get(self.family, ()) or
                        self.family in _INSTALL and package in _SAME_NAME):
            item["command"] = install_hint(self.family, package)
        self.items.append(item)

    def card_reader(self, sc: pcsc.PcscStatus, enabled: bool, missing_pcscd: bool) -> None:
        label = "Smart card reader"
        if not (enabled or sc.pn533_conflict or sc.acr122u_missing_acsccid):
            return  # Readers are turned on in spicecfg. Without one, there's nothing to check.
        if missing_pcscd:
            self.add("card_reader", label, "recommended",
                     "Install PC/SC and the drivers for your reader.", package="pcsc")
        elif sc.acr122u_missing_acsccid:
            self.add("card_reader", label, "recommended",
                     "Install the ACS driver so your ACR122U can read FeliCa cards reliably.", package="acsccid")
        elif not sc.socket_present and not card_reader_fix_commands(sc):
            self.add("card_reader", label, "recommended", "Enable the pcscd service with runit." if self.family == "void"
                     else "Start your system’s pcscd service.")
        elif card_reader_fix_commands(sc):
            detail = ("Your ACR122U is using the NFC driver. Switch to PC/SC to read cards." if sc.pn533_conflict
                      else "Start the PC/SC service to use your reader.")
            self.add("card_reader", label, "recommended", detail, action="fix-card-reader",
                     admin=card_reader_admin(sc))
        elif not sc.readers:
            self.add("card_reader", label, "recommended", "Plug in your reader, then click Check Again.")
        else:
            self.add("card_reader", label, "ok", "Your reader is connected.")

    def controller_lights(self, controllers: list[lights.Controller], asked: set[str], prefix: Path,
                          settings: Path, off: set[str] = frozenset()) -> None:
        for controller in controllers:
            resets = controller.id not in asked and lights.loses_controls(controller, prefix, settings, off)
            if controller.accessible and not resets:
                self.add("controller_lights", "Controller lights", "ok",
                         f"Choose what lights up on your {controller.name} in spicecfg, under Lights.")
                continue
            detail = f"Your {controller.name} has lights, but games can’t use them yet."
            if resets:
                detail += " If you fix them, you’ll need to set up its controls again in spicecfg."
            self.add("controller_lights", "Controller lights", "recommended", detail, action="fix-lights",
                     admin=lights_admin(controllers))

    @property
    def status(self) -> str:
        statuses = {item["status"] for item in self.items}
        if "blocking" in statuses:
            return "blocking"
        return "recommended" if "recommended" in statuses else "ready"

    @property
    def summary(self) -> str:
        blocking = [item["label"] for item in self.items if item["status"] == "blocking"]
        recommended = sum(item["status"] == "recommended" for item in self.items)
        if len(blocking) == 1:
            return f"You need {blocking[0]} to play."
        if blocking:
            return f"{len(blocking)} steps left before you can play."
        if recommended:
            return f"Ready to play · {recommended} {'improvement' if recommended == 1 else 'improvements'} available"
        return "Ready to play"


def _has_display() -> bool:
    return bool(os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY"))


def _run_as_root(commands: list[str], repair: str, subject: str) -> str:
    """Return what went wrong, or an empty string."""
    if _has_display() and shutil.which("pkexec"):
        try:
            result = sp.run(["pkexec", "sh", "-eu", "-c", "\n".join(commands)],
                            capture_output=True, text=True, errors="replace")
        except (OSError, sp.SubprocessError) as err:
            return f"Could not run the {repair}: {err}"
        if result.returncode:
            reason = (result.stderr or "").strip() or f"pkexec exited with status {result.returncode}"
            return f"{repair[0].upper()}{repair[1:]} failed: {reason}"
        return ""

    return f"Run these commands to set up {subject}:\n" + "\n".join(_as_sudo(commands))


_CHANGED = "Your devices changed, so this needs different commands now. Check your setup again."


def apply_card_reader_fix(sc: pcsc.PcscStatus, approved: list[str] | None = None) -> tuple[bool, str]:
    """`approved` is what the player was shown. Never run anything else as root."""
    commands = card_reader_fix_commands(sc)
    if not commands:
        if pcscd_needs_starting(sc):
            return False, "Start your system’s pcscd service to use your reader."
        return True, "PC/SC card reader setup already looks good."
    if approved is not None and approved != commands:
        return False, _CHANGED
    if problem := _run_as_root(commands, "PC/SC repair", "the PC/SC card reader"):
        return False, problem
    if pcscd_needs_starting(sc):
        return True, "PC/SC setup updated. Start your system’s pcscd service, reconnect the reader and run --check."
    return True, "PC/SC setup updated. Reconnect the reader and run --check."


def apply_lights_fix(controllers: list[lights.Controller], approved: list[str] | None = None) -> tuple[bool, str]:
    if not controllers:
        return False, "Plug in a controller with lights, then try again."
    if commands := lights.access_commands(controllers):
        if approved is not None and approved != commands:
            return False, _CHANGED
        if problem := _run_as_root(commands, "controller lights setup", "your controller’s lights"):
            return False, problem
        if not all(c.accessible for c in controllers):
            return False, "Unplug your controller and plug it back in, then try again."
    return True, "Your lights are ready. Choose what lights up in spicecfg, under Lights."


def support_sections(check_report: str, log_path: Path, distro: DistroInfo | None = None,
                     *, failed_log: Path | None = None, private: Iterable[str] = ()) -> tuple[str, str]:
    """The setup and the logs, apart so players can leave the logs out. Private details are hidden.

    `private` has values to hide besides the ones found in the text.
    """
    distro = distro or detect_distro()
    desktop = os.getenv("XDG_CURRENT_DESKTOP") or "unknown"
    session = os.getenv("XDG_SESSION_TYPE") or "unknown"
    setup = f"OS: {distro.pretty_name}\nDesktop: {desktop} ({session})\n\n{check_report}"
    paths = [(log_path, "last session")]
    try:
        if failed_log and not (log_path.is_file() and failed_log.samefile(log_path)):
            ended = time.strftime("%Y-%m-%d %H:%M", time.localtime(failed_log.stat().st_mtime))
            paths.append((failed_log, f"last failure, {ended}"))
    except OSError:
        pass  # A new launch can move the logs at any time.
    sections = []
    private = {*private, *privacy.find_private(setup)}
    for path, note in paths:
        try:
            if path.is_file():
                sections.append(f"{path} ({note})\n{logs.read_full(path).strip()}")
                # The server can be named anywhere, even in a part that's left out, and repeated in a form that's
                # hard to spot.
                with path.open(encoding="utf-8", errors="replace") as log:
                    for _ in range(64):  # A log this long is broken, so don't read on forever.
                        if not (lines := log.readlines(1024 * 1024)):
                            break
                        private |= privacy.find_private("".join(lines))
        except OSError:
            sections.append(f"Could not read {path}")
    saved = "\n\n".join(sections)
    return privacy.hide(setup, private), privacy.hide(saved, private)


def build_support_report(check_report: str, log_path: Path, distro: DistroInfo | None = None,
                         *, failed_log: Path | None = None, private: Iterable[str] = ()) -> str:
    return "\n\n".join(filter(None, support_sections(check_report, log_path, distro, failed_log=failed_log,
                                                     private=private)))


# spice2x logs one of these when IIDX opens its I/O, a few seconds after launch.
_IIDX_MODE_PROBLEMS = {
    b"W:iidx: game is using LDJ I/O but spice TDJ mode is turned on!":
        "TDJ mode is on, but the game is running in LDJ mode. This can happen after a game update turns patches off. "
        "In spicecfg, turn on the Force TDJ Mode patch for this game version, or turn off IIDX TDJ Mode.",
    b"W:iidx: game is using TDJ I/O but spice TDJ mode is turned off!":
        "The game is running in TDJ mode, but TDJ mode is off in spice2x. "
        "In spicecfg, turn on IIDX TDJ Mode, or turn on the Force LDJ Mode patch for this game version.",
}


def iidx_mode_problem(log_path: Path) -> str:
    """How to fix IIDX running in a different mode than spice2x is set to, or "" if there's no sign of it."""
    try:
        with log_path.open("rb") as log:
            start = log.read(1024 * 1024)  # The log keeps growing during play, but this comes early.
    except OSError:
        return ""
    return next((advice for line, advice in _IIDX_MODE_PROBLEMS.items() if line in start), "")


def show_warning(message: str) -> None:
    """Warn during play without taking focus from the game."""
    if sys.stderr is not None:
        print(f"Warning: {message}", file=sys.stderr, flush=True)
        if sys.stderr.isatty():
            return
    if _has_display() and (notify := shutil.which("notify-send")):
        try:
            sp.run([notify, "--app-name=Spice2Tux", "--icon=spice2tux", "Spice2Tux", message],
                   stdout=sp.DEVNULL, stderr=sp.DEVNULL, timeout=5)
        except (OSError, sp.SubprocessError):
            pass


def show_error_dialog(title: str, message: str, log_path: Path | None = None) -> bool:
    if not _has_display() or (sys.stderr is not None and sys.stderr.isatty()):
        return False
    if log_path is not None:
        message += f"\n\nSee {log_path} for details."
    if shutil.which("kdialog"):
        cmd = ["kdialog", "--error", message, "--title", title]
    elif shutil.which("zenity"):
        cmd = ["zenity", "--error", "--no-markup", "--title", title, "--text", message]
    else:
        return False
    try:
        return sp.run(cmd, stderr=sp.DEVNULL).returncode == 0
    except (OSError, sp.SubprocessError):
        return False
