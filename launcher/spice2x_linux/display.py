"""Multi-DE display detection, refresh probing, and optional temporary rotation."""
import contextlib
from itertools import combinations
import json
import math
import os
import re
import shutil
import subprocess as sp
import sys
import time
from typing import NamedTuple


# Match Spice2x graphics_orientation -> KScreen rotation bits and xrandr names.
KSCREEN_ROTATION = {"0": 2, "1": 8, "2": 1, "3": 4}
KSCREEN_NAMES = {1: "none", 2: "left", 4: "inverted", 8: "right"}
XRANDR_ROTATION = {"0": "left", "1": "right", "2": "normal", "3": "inverted"}


class Monitor(NamedTuple):
    width: int
    height: int
    x: int
    y: int
    refresh_hz: float = 0.0


def parse_xrandr_monitors(listmonitors_out: str, query_out: str = "") -> dict[str, Monitor]:
    """Parse `xrandr --listmonitors` and optionally enrich with active refresh from `xrandr --query`."""
    rates: dict[str, float] = {}
    current_output: str | None = None
    for line in query_out.splitlines():
        if not line.startswith((" ", "\t")):
            parts = line.split()
            current_output = parts[0] if len(parts) >= 2 and parts[1] == "connected" else None
        elif current_output:
            match = re.search(r"(\d+(?:\.\d+)?)\*", line)
            if match:
                rates[current_output] = float(match.group(1))

    monitors: dict[str, Monitor] = {}
    primary: str | None = None
    for line in listmonitors_out.splitlines()[1:]:
        match = re.search(r"(\d+)/-?\d+x(\d+)/-?\d+([+-]\d+)([+-]\d+)", line)
        if match:
            name = line.split()[-1]
            w, h, x, y = map(int, match.groups())
            monitors[name] = Monitor(w, h, x, y, rates.get(name, 0.0))
            if "*" in line:
                primary = name
    if primary and primary in monitors:
        monitors = {primary: monitors[primary], **monitors}
    return monitors


def list_monitors() -> dict[str, Monitor]:
    if not shutil.which("xrandr") or not os.getenv("DISPLAY"):
        return {}
    try:
        lm = sp.run(["xrandr", "--listmonitors"], capture_output=True, text=True, timeout=5)
        if lm.returncode != 0:
            return {}
        q = sp.run(["xrandr", "--query"], capture_output=True, text=True, timeout=5)
        return parse_xrandr_monitors(lm.stdout, q.stdout if q.returncode == 0 else "")
    except (OSError, sp.SubprocessError):
        return {}


def fit_workarea(mon: Monitor) -> Monitor:
    if shutil.which("xprop") and os.getenv("DISPLAY"):
        try:
            out = sp.check_output(["xprop", "-root", "_NET_WORKAREA"], text=True, timeout=3)
            left, top, width, height = map(int, out.split("=", 1)[1].split(",")[:4])
            right = min(mon.x + mon.width, left + width)
            bottom = min(mon.y + mon.height, top + height)
            x, y = max(mon.x, left), max(mon.y, top)
            if right > x and bottom > y:
                return mon._replace(width=right - x, height=bottom - y, x=x, y=y)
        except (OSError, sp.SubprocessError, IndexError, ValueError):
            pass
    return mon


def requested_orientation(options: dict[str, str]) -> str | None:
    if "autoorientation" in options:
        val = options["autoorientation"]
        if val not in KSCREEN_ROTATION:
            raise ValueError("-autoorientation expects 0, 1, 2, or 3")
        return val
    return "0" if "adjustorientation" in options else None


def is_refresh_120(mon: Monitor | None) -> bool:
    return mon is not None and abs(mon.refresh_hz - 120.0) < 0.5


def _kde_output(name: str):
    data = json.loads(sp.check_output(["kscreen-doctor", "-j"], timeout=5))
    return next((d for d in data["outputs"] if d["name"] == name and d["enabled"]), None)


def _kde_set_mode(name: str, mode_id: str) -> None:
    sp.run(["kscreen-doctor", f"output.{name}.mode.{mode_id}"], timeout=8, check=True)
    time.sleep(0.5)


@contextlib.contextmanager
def temporary_refresh_120(monitors: dict[str, Monitor], request_switch: bool, log=None):
    """Yield whether the primary display is running at ~120 Hz.

    Works on ALL desktops (not just KDE): on non-KDE desktops, reads the actual
    XRandR refresh rate so a 120 Hz GNOME/Hyprland/Sway/X11 monitor is detected
    correctly instead of falsely forcing presentInterval=0.
    """
    primary_name = next(iter(monitors), None)
    primary_mon = monitors.get(primary_name) if primary_name else None

    if not request_switch or not primary_name or not shutil.which("kscreen-doctor"):
        yield is_refresh_120(primary_mon)
        return

    old_mode = target_mode = None
    old_hz = None
    errors = (OSError, sp.SubprocessError, ValueError, KeyError, TypeError, StopIteration)
    try:
        output = _kde_output(primary_name)
        if output:
            old_mode = output["currentModeId"]
            current = next(m for m in output["modes"] if m["id"] == old_mode)
            old_hz = current.get("refreshRate")
            target_mode = next(
                (m["id"] for m in (current, *output["modes"])
                 if m["size"] == current["size"] and abs(m["refreshRate"] - 120.0) < 0.1),
                None,
            )
    except errors as err:
        print(f"Keeping desktop refresh rate ({err}).", file=log or sys.stderr, flush=True)

    changed = target_mode is not None and target_mode != old_mode
    synced = (target_mode is not None and old_mode == target_mode) or is_refresh_120(primary_mon)
    try:
        if changed:
            try:
                _kde_set_mode(primary_name, target_mode)
                now = _kde_output(primary_name)
                synced = now is not None and now["currentModeId"] == target_mode
                if synced and log is not None:
                    hz_label = f"{old_hz:.0f}Hz" if isinstance(old_hz, (int, float)) else str(old_mode)
                    print(f"Refresh rate: {primary_name} {hz_label} -> 120Hz", file=log, flush=True)
            except errors as err:
                changed = False
                print(f"Could not switch to 120 Hz ({err}); continuing with desktop mode.", file=log or sys.stderr, flush=True)
        yield synced
    finally:
        if changed and old_mode is not None:
            try:
                now = _kde_output(primary_name)
                if now and now["currentModeId"] == target_mode:
                    _kde_set_mode(primary_name, old_mode)
                    if log is not None:
                        hz_label = f"{old_hz:.0f}Hz" if isinstance(old_hz, (int, float)) else str(old_mode)
                        print(f"Refresh rate: restored {primary_name} -> {hz_label}", file=log, flush=True)
            except errors as err:
                print(f"Could not restore desktop refresh rate ({err}).", file=log or sys.stderr, flush=True)


class KScreenLayout(NamedTuple):
    rotation: int
    x: int
    y: int
    width: int
    height: int
    scale: float


def _kde_layout() -> dict[str, KScreenLayout]:
    data = json.loads(sp.check_output(["kscreen-doctor", "-j"], timeout=5))
    result: dict[str, KScreenLayout] = {}
    for output in data["outputs"]:
        if not output["enabled"]:
            continue
        if output.get("replicationSource"):
            raise ValueError("mirrored displays")
        pos, size, scale = output["pos"], output["size"], output["scale"]
        result[output["name"]] = KScreenLayout(
            output["rotation"], pos["x"], pos["y"],
            math.ceil(size["width"] / scale),
            math.ceil(size["height"] / scale),
            scale,
        )
    return result


def compute_rotated_layout(before: dict[str, KScreenLayout], name: str, target_rot: int) -> dict[str, KScreenLayout]:
    main = before[name]
    if main.rotation not in KSCREEN_NAMES:
        raise ValueError("reflected primary display")
    after = before.copy()
    after[name] = main._replace(rotation=target_rot)
    if (main.rotation in (2, 8)) == (target_rot in (2, 8)):
        return after

    after[name] = after[name]._replace(width=main.height, height=main.width)
    delta = main.height - main.width
    for key, screen in before.items():
        if key != name:
            x = screen.x + (delta if screen.x >= main.x + main.width else 0)
            y = screen.y - (delta if screen.y >= main.y + main.height else 0)
            after[key] = screen._replace(x=x, y=y)
    for a, b in combinations(after.values(), 2):
        if (a.x < b.x + b.width and b.x < a.x + a.width
                and a.y < b.y + b.height and b.y < a.y + a.height):
            raise ValueError("displays would overlap")
    return after


def _apply_kde_layout(before: dict[str, KScreenLayout], after: dict[str, KScreenLayout]) -> None:
    changes = []
    for key, new in after.items():
        old = before[key]
        if new.rotation != old.rotation:
            changes.append(f"output.{key}.rotation.{KSCREEN_NAMES[new.rotation]}")
        if (new.x, new.y) != (old.x, old.y):
            changes.append(f"output.{key}.position.{new.x},{new.y}")
    sp.run(["kscreen-doctor", *changes], check=True, timeout=8, stdout=sp.DEVNULL)


@contextlib.contextmanager
def temporary_orientation(monitors: dict[str, Monitor], orient_code: str, refresh_monitors, log):
    """Attempt temporary rotation on KDE. Yields (monitors, handled_by_host).

    Unlike earlier prototypes, `handled_by_host` is True ONLY when rotation
    succeeded or the display was already in the requested orientation, so
    non-KDE desktops are never wrongly told to suppress fallback rotation.
    """
    name = next(iter(monitors), None)
    target = KSCREEN_ROTATION[orient_code]
    errors = (OSError, sp.SubprocessError, ValueError, KeyError, TypeError, ZeroDivisionError)

    def report(msg: str, warn: bool = False) -> None:
        print(f"Rotate Monitor: {msg}", file=log, flush=True)
        if warn:
            print(f"Rotate Monitor: {msg}", file=sys.stderr)

    try:
        if not name or not shutil.which("kscreen-doctor"):
            raise ValueError("kscreen-doctor or XRandR unavailable")
        before = _kde_layout()
        after = compute_rotated_layout(before, name, target)
    except errors as err:
        report(f"keeping desktop orientation ({err})", True)
        yield monitors, False
        return

    if before == after:
        report(f"{name} already set to {KSCREEN_NAMES[target]}")
        yield monitors, True
        return

    try:
        report(f"{name} {KSCREEN_NAMES[before[name].rotation]} -> {KSCREEN_NAMES[target]}")
        _apply_kde_layout(before, after)
        current = monitors
        for _ in range(20):
            time.sleep(0.1)
            current = refresh_monitors()
            if (next(iter(current), None) == name and current.keys() == monitors.keys()
                    and (current[name].width > current[name].height) == (after[name].width > after[name].height)):
                break
        else:
            raise RuntimeError("XRandR did not reflect rotated geometry")
        if _kde_layout() != after:
            raise RuntimeError("KDE did not apply requested display layout")
        yield current, True
    finally:
        try:
            now = _kde_layout()
            if now == after:
                _apply_kde_layout(after, before)
                report("restored previous layout")
            elif now != before:
                report("display layout changed externally; leaving new layout")
        except errors as err:
            report(f"could not restore display layout ({err})", True)


def dxvk_config(synced_120hz: bool) -> str:
    if synced_120hz:
        return "d3d9.maxFrameLatency = 1"
    return "d3d9.maxFrameRate = 120; d3d9.presentInterval = 0; d3d9.maxFrameLatency = 1"
