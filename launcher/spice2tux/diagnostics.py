"""Read-only setup probes, support reports, and explicit PC/SC repair."""
from collections import deque
import os
from pathlib import Path
import shlex
import shutil
import subprocess as sp
import sys
from typing import NamedTuple

from . import game, pcsc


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
        "gstreamer": "gstreamer gst-plugins-base gst-plugins-good gst-plugins-bad gst-libav",
        "pcsc": "pcsclite ccid acsccid",
        "acsccid": "acsccid",
    },
    "debian": {
        "command": "sudo apt install",
        "vulkan": "libvulkan1",
        "gstreamer": ("gstreamer1.0-tools gstreamer1.0-plugins-base gstreamer1.0-plugins-good "
                      "gstreamer1.0-plugins-bad gstreamer1.0-libav"),
        "pcsc": "pcscd libccid libacsccid1",
        "acsccid": "libacsccid1",
    },
    "fedora": {
        "command": "sudo dnf install",
        "vulkan": "vulkan-loader",
        "gstreamer": ("gstreamer1 gstreamer1-plugins-base gstreamer1-plugins-good "
                      "gstreamer1-plugins-bad-free gstreamer1-plugin-openh264"),
        "pcsc": "pcsc-lite pcsc-lite-ccid pcsc-lite-acsccid",
        "acsccid": "pcsc-lite-acsccid",
    },
    "opensuse": {
        "command": "sudo zypper install",
        "vulkan": "libvulkan1",
        "gstreamer": ("gstreamer-utils gstreamer-plugins-base gstreamer-plugins-good "
                      "gstreamer-plugins-bad gstreamer-plugin-openh264"),
        "pcsc": "pcsc-lite pcsc-ccid pcsc-acsccid",
        "acsccid": "pcsc-acsccid",
    },
    "void": {
        "command": "sudo xbps-install -S",
        "vulkan": "vulkan-loader",
        "gstreamer": "gstreamer1 gst-plugins-base1 gst-plugins-good1 gst-plugins-bad1 gst-libav",
        "pcsc": "pcsclite pcsc-ccid pcsc-acsccid",
        "acsccid": "pcsc-acsccid",
    },
}
_GENERIC = {
    "wine": "Install 64-bit Wine 10.1 or later.",
    "vulkan": "Install the 64-bit Vulkan loader (libvulkan.so.1).",
    "gstreamer": "Install GStreamer tools and the base, good, bad and libav plugins.",
    "cabextract": "Install cabextract or bsdtar.",
    "pcsc": "Install pcscd and the CCID reader driver (plus acsccid for ACS ACR122U/ACR1252U readers).",
    "acsccid": "Install the ACS CCID driver (acsccid) for ACR122U/ACR1252U readers.",
}


def install_hint(family: str, topic: str) -> str:
    packages = _INSTALL.get(family)
    if not packages or topic not in _GENERIC:
        return _GENERIC.get(topic, "Use your distribution's package manager.")
    # Wine and cabextract have the same package name on all supported families.
    return f"{packages['command']} {packages.get(topic, topic)}"


def check_gstreamer_h264() -> tuple[bool, list[str]]:
    inspect = shutil.which("gst-inspect-1.0")
    if not inspect:
        return False, ["gst-inspect-1.0 (GStreamer)"]

    def available(element: str) -> bool:
        return sp.run([inspect, element], stdout=sp.DEVNULL, stderr=sp.DEVNULL, timeout=5).returncode == 0

    decoders = ("avdec_h264", "openh264dec", "vah264dec", "vaapih264dec", "nvh264dec")
    try:
        missing = [e for e in ("qtdemux", "h264parse", "uridecodebin") if not available(e)]
        if not any(available(e) for e in decoders):
            missing.append("H.264 decoder (e.g. avdec_h264)")
    except (OSError, sp.SubprocessError):
        return False, ["gst-inspect-1.0 failed or timed out"]
    return not missing, missing


def profile_hint(info: game.GameInfo) -> str | None:
    if (info.model == "LDJ" and info.profile is None
            and info.options.keys().isdisjoint({"iidxtdj", "iidxtdjw"})):
        return ("For automatic PipeWire ASIO, WMA keysounds and 120 Hz sync in beatmania IIDX, "
                "pass -iidxtdj or enable TDJ mode in SpiceCfg.")
    return None


def card_reader_fix_commands(sc: pcsc.PcscStatus) -> list[str]:
    """Build a root script from fixed commands only, never from device names or paths."""
    commands = []
    if sc.pn533_conflict:
        commands.extend([
            'printf "blacklist pn533\\nblacklist pn533_usb\\nblacklist nfc\\n" > /etc/modprobe.d/blacklist-pn533.conf',
            "modprobe -r pn533_usb pn533 nfc",
        ])
    if not sc.socket_present:
        commands.append("systemctl enable --now pcscd.socket")
    return commands


def _has_display() -> bool:
    return bool(os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY"))


def apply_card_reader_fix(sc: pcsc.PcscStatus) -> tuple[bool, str]:
    commands = card_reader_fix_commands(sc)
    if not commands:
        return True, "PC/SC card reader setup already looks good."

    if _has_display() and shutil.which("pkexec"):
        try:
            result = sp.run(["pkexec", "sh", "-eu", "-c", "\n".join(commands)],
                            capture_output=True, text=True, errors="replace")
        except (OSError, sp.SubprocessError) as err:
            return False, f"Could not run the PC/SC repair: {err}"
        if result.returncode:
            reason = (result.stderr or "").strip() or f"pkexec exited with status {result.returncode}"
            return False, f"PC/SC repair failed: {reason}"
        return True, "PC/SC setup updated. Reconnect the reader and run --check."

    # The shell opening the blacklist file must also run as root.
    manual = [f"sudo sh -c {shlex.quote(cmd)}" if ">" in cmd else f"sudo {cmd}" for cmd in commands]
    return False, "Run these commands to set up the PC/SC card reader:\n" + "\n".join(manual)


def sanitize_text(text: str, home: Path | None = None) -> str:
    directory = str(home or Path.home())
    return text.replace(directory, "~") if directory != "/" else text


def build_support_report(check_report: str, log_path: Path, distro: DistroInfo | None = None,
                         *, max_log_lines: int = 60) -> str:
    distro = distro or detect_distro()
    desktop = os.getenv("XDG_CURRENT_DESKTOP") or "unknown"
    session = os.getenv("XDG_SESSION_TYPE") or "unknown"
    sections = [f"OS: {distro.pretty_name}\nDesktop: {desktop} ({session})", check_report]
    try:
        if max_log_lines > 0 and log_path.is_file():
            with log_path.open(encoding="utf-8", errors="replace") as log:
                tail = "".join(deque(log, maxlen=max_log_lines))
            sections.append(f"{log_path} (last {max_log_lines} lines)\n{tail.rstrip()}")
    except OSError:
        sections.append(f"Could not read {log_path}")
    return sanitize_text("\n\n".join(sections))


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
