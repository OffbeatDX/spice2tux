"""Multi-DE display detection, refresh probing, and optional temporary rotation."""
import contextlib
from dataclasses import dataclass, field, replace
import fcntl
from itertools import combinations
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess as sp
import sys
import time
from typing import Callable, NamedTuple


# Match spice2x graphics_orientation -> KScreen rotation bits and xrandr names.
KSCREEN_ROTATION = {"0": 2, "1": 8, "2": 1, "3": 4}
KSCREEN_NAMES = {1: "none", 2: "left", 4: "inverted", 8: "right"}
XRANDR_ROTATION = {"0": "left", "1": "right", "2": "normal", "3": "inverted"}
_WAYLAND_ROTATION = {"0": "90", "1": "270", "2": "normal", "3": "180"}
_TRANSFORMS = ("normal", "90", "180", "270", "flipped", "flipped-90", "flipped-180", "flipped-270")
_PORTRAIT = {"90", "270", "flipped-90", "flipped-270", "left", "right"}
_DISPLAY_ERRORS = (OSError, sp.SubprocessError, ValueError, LookupError, TypeError,
                   AttributeError, ArithmeticError, StopIteration, RuntimeError)


class Monitor(NamedTuple):
    width: int
    height: int
    x: int
    y: int
    refresh_hz: float = 0.0


def _corner_first(monitors: dict[str, Monitor]) -> dict[str, Monitor]:
    """Without a primary monitor, Wine takes the one in the desktop's corner, or else the first."""
    main = next((name for name, mon in monitors.items() if (mon.x, mon.y) == (0, 0)), None)
    return {main: monitors[main], **monitors} if main else monitors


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
        return {primary: monitors[primary], **monitors}
    return _corner_first(monitors)


@dataclass(frozen=True)
class _Output:
    """Keep the physical mode separate from the desktop's logical geometry."""
    width: int
    height: int
    hz: float
    x: int
    y: int
    scale: float
    transform: str
    rates: tuple[float, ...] = field(default=(), compare=False)
    gdctl_args: tuple[str, ...] = ()
    multiple: bool = False

    def __post_init__(self):
        if (self.width <= 0 or self.height <= 0 or self.scale <= 0
                or not math.isfinite(self.scale) or not math.isfinite(self.hz)):
            raise ValueError("invalid display mode or scale")
        if self.transform not in _TRANSFORMS and self.transform not in XRANDR_ROTATION.values():
            raise ValueError("unknown display transform")

    def monitor(self) -> Monitor:
        w, h = self.width, self.height
        if self.transform in _PORTRAIT:
            w, h = h, w
        return Monitor(math.ceil(w / self.scale), math.ceil(h / self.scale), self.x, self.y, self.hz)


def parse_xrandr_modes_for_output(query_out: str, name: str) -> tuple[str, float, list[float]] | None:
    """Return the active mode name, starred rate and rates for that resolution.

    Use the mode line, since the connection header reports rotated dimensions.
    """
    selected = False
    for line in query_out.splitlines():
        if not line.startswith((" ", "\t")):
            selected = line.split()[:2] == [name, "connected"]
        elif selected and "*" in line:
            mode, *values = line.split()
            if not re.fullmatch(r"\d+x\d+", mode):
                return None
            rates = []
            current = None
            for value in values:
                match = re.fullmatch(r"(\d+(?:\.\d+)?)([*+]*)", value)
                if match:
                    rates.append(float(match[1]))
                    if "*" in match[2]:
                        current = rates[-1]
            if current is not None:
                return mode, current, rates
    return None


def _xrandr_output(raw: str, name: str) -> _Output:
    headers = re.findall(r"^(\S+) connected (?:primary )?(\d+)x(\d+)([+-]\d+)([+-]\d+)([^(\n]*)",
                         raw, re.M)
    _, w, h, x, y, rotation = next(header for header in headers if header[0] == name)
    rotation = rotation.strip() or "normal"
    if rotation not in XRANDR_ROTATION.values():
        raise ValueError("unknown or reflected X11 rotation")
    active = parse_xrandr_modes_for_output(raw, name)
    if active:
        mode, hz, rates = active
        w, h = mode.split("x")
    else:
        # Rotation only needs the connection header, even with custom modes.
        if rotation in _PORTRAIT:
            w, h = h, w
        hz, rates = 0.0, []
    return _Output(int(w), int(h), hz, int(x), int(y), 1.0, rotation, tuple(rates), multiple=len(headers) > 1)


def _hyprland_output(data: dict) -> _Output:
    w, h = data["width"], data["height"]
    if data["transform"] not in range(len(_TRANSFORMS)):
        raise ValueError("unknown Hyprland transform")
    rates = []
    for mode in data.get("availableModes", []):
        match = re.fullmatch(rf"{w}x{h}@([0-9]+(?:\.[0-9]+)?)(?:Hz)?", mode, re.I)
        if match:
            rates.append(float(match[1]))
    return _Output(w, h, float(data["refreshRate"]), data["x"], data["y"],
                   float(data["scale"]), _TRANSFORMS[data["transform"]], tuple(rates))


def _wlr_output(data: dict) -> _Output:
    current = next(m for m in data["modes"] if m.get("current"))
    w, h = current["width"], current["height"]
    rates = tuple(float(m["refresh"]) for m in data["modes"] if (m["width"], m["height"]) == (w, h))
    pos = data["position"]
    return _Output(w, h, float(current["refresh"]), pos["x"], pos["y"],
                   float(data["scale"]), data["transform"], rates)


def _wayland_monitors(raw: str, parse_output: Callable) -> dict[str, Monitor]:
    monitors = {}
    primary = None
    for output in json.loads(raw):
        if output.get("disabled") or not output.get("enabled", True):
            continue
        try:
            name = output["name"]
            monitors[name] = parse_output(output).monitor()
            if output.get("primary"):
                primary = name
        except _DISPLAY_ERRORS:
            continue
    return {primary: monitors[primary], **monitors} if primary else monitors


def parse_hyprland_monitors(raw: str, unscaled: bool = False) -> dict[str, Monitor]:
    """Parse hyprctl monitors -j the way games see them. XWayland puts them side by side, whatever the real layout is."""
    monitors = _wayland_monitors(raw, lambda data: replace(_hyprland_output(data),
                                                           **({"scale": 1.0} if unscaled else {})))
    x = 0
    for name, mon in monitors.items():
        monitors[name] = mon._replace(x=x, y=0)
        x += mon.width
    return monitors


def _hyprland_monitors(raw: str) -> dict[str, Monitor]:
    unscaled = False
    if any(output.get("scale", 1) != 1 for output in json.loads(raw)):
        with contextlib.suppress(*_DISPLAY_ERRORS):
            unscaled = _xwayland_unscaled()
    return parse_hyprland_monitors(raw, unscaled)


def parse_wlr_randr_monitors(raw: str) -> dict[str, Monitor]:
    """Parse wlr-randr --json, ignoring disabled outputs and inactive modes."""
    monitors = _wayland_monitors(raw, _wlr_output)
    if any(output.get("primary") for output in json.loads(raw)):
        return monitors
    return _corner_first(monitors)


def _gnome_output(raw: str) -> tuple[str, _Output]:
    # gdctl set replaces the entire layout. Only round-trip one physical
    # monitor with one primary logical monitor, and require an exact mode ID.
    lines = [line.lstrip(" ├└│─") for line in raw.splitlines()]
    names = [line.split()[1] for line in lines if line.startswith("Monitor ")]
    if (len(names) != 1 or sum(line.startswith("Logical monitor #") for line in lines) != 1
            or "Monitors: (1)" not in lines or "Primary: yes" not in lines or "Position: (0, 0)" not in lines):
        raise ValueError("gdctl requires a single primary display")
    mode = lines[lines.index("Current mode") + 1]
    match = re.fullmatch(r"(\d+)x(\d+)@(\d+(?:\.\d+)?)(?:\+vrr)?", mode)
    props = dict(line.split(": ", 1) for line in lines if ": " in line)
    if not match or props["Transform"] not in _TRANSFORMS:
        raise ValueError("unsupported gdctl mode or transform")
    options = ["--monitor", names[0], "--mode", mode]
    for line in lines:
        key, sep, value = line.partition(" ⇒ ")
        if sep and key in ("color-mode", "rgb-range"):
            options.extend(["--" + key, value.strip()])
    return names[0], _Output(int(match[1]), int(match[2]), float(match[3]), 0, 0,
                             float(props["Scale"]), props["Transform"], gdctl_args=tuple(options))


def _gnome_monitors(raw: str) -> dict[str, Monitor]:
    name, output = _gnome_output(raw)
    return {name: output.monitor()}


def _kde_monitors(raw: str) -> dict[str, Monitor]:
    monitors = {}
    primary = None
    for output in json.loads(raw)["outputs"]:
        if not output["enabled"]:
            continue
        size, pos, scale = output["size"], output["pos"], output["scale"]
        hz = next((m["refreshRate"] for m in output.get("modes", [])
                   if m["id"] == output.get("currentModeId")), 0.0)
        name = output["name"]
        monitors[name] = Monitor(math.ceil(size["width"] / scale), math.ceil(size["height"] / scale),
                                 pos["x"], pos["y"], hz)
        if output.get("primary") or output.get("priority") == 1:
            primary = name
    return {primary: monitors[primary], **monitors} if primary else monitors


_QUERIES = {
    "hyprctl": ["hyprctl", "monitors", "-j"],
    "wlr-randr": ["wlr-randr", "--json"],
    "kscreen-doctor": ["kscreen-doctor", "-j"],
    "gdctl": ["gdctl", "show", "--properties"],
    "xrandr": ["xrandr", "--query"],
}


def _query(tool: str) -> str:
    return sp.check_output(_QUERIES[tool], text=True, timeout=5, stderr=sp.PIPE)


def _wayland_tools():
    if os.getenv("HYPRLAND_INSTANCE_SIGNATURE"):
        yield "hyprctl"
    if os.getenv("WAYLAND_DISPLAY"):
        yield "wlr-randr"


def _list_xrandr_monitors() -> dict[str, Monitor]:
    lm = sp.run(["xrandr", "--listmonitors"], capture_output=True, text=True, timeout=5)
    if lm.returncode:
        return {}
    try:
        q = sp.run(["xrandr", "--query"], capture_output=True, text=True, timeout=5)
        query = q.stdout if q.returncode == 0 else ""
    except (OSError, sp.SubprocessError):
        query = ""
    return parse_xrandr_monitors(lm.stdout, query)


_WLROOTS_DESKTOPS = {"sway", "river", "wayfire", "labwc", "niri", "wlroots"}


def missing_tool(monitors: dict[str, Monitor], orient_code: str | None, hz: int | None) -> str | None:
    """The tool this desktop needs to rotate or change rate, if it isn't installed.

    Pass no rate when the refresh rate should stay as it is.
    """
    primary = next(iter(monitors.values()), None)
    if orient_code is None and (hz is None or (primary and _near(primary.refresh_hz, hz))):
        return None
    desktops = set(os.getenv("XDG_CURRENT_DESKTOP", "").lower().split(":"))
    if os.getenv("WAYLAND_DISPLAY"):
        if "kde" in desktops:
            tool = "kscreen-doctor"
        elif desktops & _WLROOTS_DESKTOPS:
            tool = "wlr-randr"
        elif "gnome" in desktops and orient_code is not None:
            tool = "gdctl"  # Spice2Tux can't change GNOME's refresh rate.
        else:
            return None
    elif os.getenv("DISPLAY") and not shutil.which("kscreen-doctor"):
        tool = "xrandr"
    else:
        return None
    return None if shutil.which(tool) else tool


def fastest_rate(name: str) -> float | None:
    """The highest rate at the current resolution, or None if this desktop doesn't list them."""
    if shutil.which("kscreen-doctor"):
        try:
            if output := _kde_output(name):
                size = next(m["size"] for m in output["modes"] if m["id"] == output["currentModeId"])
                return max(float(m["refreshRate"]) for m in output["modes"] if m["size"] == size)
        except _DISPLAY_ERRORS:
            pass
    # XWayland only lists the current mode.
    tools = _wayland_tools() if os.getenv("WAYLAND_DISPLAY") else ("xrandr",)
    for tool in tools:
        if shutil.which(tool):
            try:
                return max(_read_output(tool, name).rates, default=None)
            except _DISPLAY_ERRORS:
                continue
    return None


def list_monitors() -> dict[str, Monitor]:
    if os.getenv("DISPLAY") and shutil.which("xrandr"):
        try:
            monitors = _list_xrandr_monitors()
            if monitors:
                return monitors
        except _DISPLAY_ERRORS:
            pass

    parsers = {"hyprctl": _hyprland_monitors, "wlr-randr": parse_wlr_randr_monitors,
               "kscreen-doctor": _kde_monitors, "gdctl": _gnome_monitors}
    for tool in (*_wayland_tools(), "kscreen-doctor", "gdctl"):
        if tool == "gdctl" and not os.getenv("WAYLAND_DISPLAY"):
            continue
        if not shutil.which(tool):
            continue
        try:
            monitors = parsers[tool](_query(tool))
            if monitors:
                return monitors
        except _DISPLAY_ERRORS:
            continue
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


def _near(rate: float, hz: int) -> bool:
    return abs(rate - hz) < 0.5


def _kde_output(name: str):
    data = json.loads(_query("kscreen-doctor"))
    return next((d for d in data["outputs"] if d["name"] == name and d["enabled"]), None)


def _kde_set_mode(name: str, mode_id: str) -> None:
    sp.run(["kscreen-doctor", f"output.{name}.mode.{mode_id}"], timeout=8, check=True)


class KScreenLayout(NamedTuple):
    rotation: int
    x: int
    y: int
    width: int
    height: int
    scale: float


def _kde_layout() -> dict[str, KScreenLayout]:
    return _parse_kde_layout(_query("kscreen-doctor"))


def _parse_kde_layout(raw: str, unscaled: bool = False) -> dict[str, KScreenLayout]:
    """The monitors as they are, or with the sizes they would have at 100 %."""
    data = json.loads(raw)
    result: dict[str, KScreenLayout] = {}
    for output in data["outputs"]:
        if not output["enabled"]:
            continue
        if output.get("replicationSource"):
            raise ValueError("mirrored displays")
        pos, size, scale = output["pos"], output["size"], 1 if unscaled else output["scale"]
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


def _unscaled_layout(before: dict[str, KScreenLayout], full: dict[str, KScreenLayout]) -> dict[str, KScreenLayout]:
    """Move the monitors as far as their full sizes need, so they still touch without overlapping."""
    def overlap(a: int, a_size: int, b: int, b_size: int, margin: int = 1) -> bool:
        return a < b + b_size - margin and b < a + a_size - margin  # Scaled sizes are rounded up by up to a pixel.

    xs: dict[str, int] = {}
    for name, screen in sorted(before.items(), key=lambda item: item[1].x):
        # Keep the distance to the nearest monitor on the left, and only stay clear of the others.
        left = [(max(screen.x - before[other].x - before[other].width, 0), x + full[other].width)
                for other, x in xs.items() if overlap(screen.y, screen.height, before[other].y, before[other].height)]
        xs[name] = max([sum(min(left)), *(end for _, end in left)]) if left else screen.x

    ys: dict[str, int] = {}
    for name, screen in sorted(before.items(), key=lambda item: item[1].y):
        above, ends = [], []
        for other, y in ys.items():
            old, end = before[other], y + full[other].height
            if overlap(screen.y, screen.height, old.y, old.height):
                continue  # They're side by side.
            if overlap(screen.x, screen.width, old.x, old.width):
                above.append((max(screen.y - old.y - old.height, 0), end))
            if overlap(xs[name], full[name].width, xs[other], full[other].width, margin=0):
                ends.append(end)
        ys[name] = max([sum(min(above)) if above else screen.y, *ends])
    return {name: screen._replace(x=xs[name], y=ys[name]) for name, screen in full.items()}


def _apply_kde_layout(before: dict[str, KScreenLayout], after: dict[str, KScreenLayout]) -> None:
    changes = []
    for key, new in after.items():
        old = before[key]
        if new.rotation != old.rotation:
            changes.append(f"output.{key}.rotation.{KSCREEN_NAMES[new.rotation]}")
        if new.scale != old.scale:
            changes.append(f"output.{key}.scale.{new.scale}")
        if (new.x, new.y) != (old.x, old.y):
            changes.append(f"output.{key}.position.{new.x},{new.y}")
    sp.run(["kscreen-doctor", *changes], check=True, timeout=8, stdout=sp.DEVNULL)


class _Change(NamedTuple):
    before: _Output | dict[str, _Output] | dict[str, KScreenLayout] | str
    after: _Output | dict[str, _Output] | dict[str, KScreenLayout] | str
    read: Callable
    apply: Callable
    wake_xwayland: bool = False


def _kde_change(name: str, orient_code: str | None, hz: int) -> _Change:
    if orient_code is not None:
        before = _kde_layout()
        after = compute_rotated_layout(before, name, KSCREEN_ROTATION[orient_code])
        return _Change(before, after, _kde_layout, _apply_kde_layout)

    output = _kde_output(name)
    if not output:
        raise KeyError(name)
    old = output["currentModeId"]
    current = next(m for m in output["modes"] if m["id"] == old)
    target = min((m for m in (current, *output["modes"])
                  if m["size"] == current["size"] and _near(m["refreshRate"], hz)),
                 key=lambda m: abs(m["refreshRate"] - hz), default={"id": None})["id"]
    if target is None:
        raise ValueError(f"no {hz} Hz mode at the current resolution")
    return _Change(old, target, lambda: _kde_output(name)["currentModeId"],
                   lambda previous, mode: _kde_set_mode(name, mode))


def _read_output(tool: str, name: str) -> _Output:
    raw = _query(tool)
    if tool == "xrandr":
        return _xrandr_output(raw, name)
    if tool == "gdctl":
        connector, output = _gnome_output(raw)
        # With one physical and one logical monitor, XWayland's synthetic
        # name is unambiguous. Keep the actual connector in gdctl_args.
        if connector != name and not re.fullmatch(r"XWAYLAND\d+", name):
            raise ValueError("gdctl connector does not match the primary display")
        return output

    data = next(d for d in json.loads(raw) if d["name"] == name
                and d.get("enabled", True) and not d.get("disabled"))
    if tool == "hyprctl":
        if data.get("mirrorOf") not in (None, "none", ""):
            raise ValueError("mirrored display")
        return _hyprland_output(data)
    return _wlr_output(data)


def _set_hyprland_outputs(outputs: dict[str, _Output]) -> None:
    keywords, lua = [], []
    for name, new in outputs.items():
        mode, position = f"{new.width}x{new.height}@{new.hz}", f"{new.x}x{new.y}"
        transform = _TRANSFORMS.index(new.transform)
        keywords.append(f"{name},{mode},{position},{new.scale},transform,{transform}")
        lua.append(f'hl.monitor({{output="{name}", mode="{mode}", position="{position}", '
                   f'scale={new.scale}, transform={transform}}})')
    _hyprctl(["keyword", "monitor", *keywords] if len(keywords) == 1
             else ["--batch", " ; ".join(f"keyword monitor {spec}" for spec in keywords)], " ".join(lua))


def _hyprctl(keyword: list[str], lua: str) -> None:
    # Hyprland with a Lua config refuses the first command, and older versions don't know the second.
    # hyprctl exits with 0 either way, so go by its answers.
    for args in (keyword, ["eval", lua]):
        out = sp.run(["hyprctl", *args], check=True, timeout=8, stdout=sp.PIPE, text=True).stdout
        answers = {line.strip() for line in out.splitlines() if line.strip()}
        if answers == {"ok"}:
            return
        if answers != {"unknown request"}:
            break
    raise RuntimeError(f"hyprctl: {out.strip()}")


def _hyprland_layout() -> dict[str, _Output]:
    return {data["name"]: _hyprland_output(data) for data in json.loads(_query("hyprctl"))
            if not data.get("disabled") and data.get("mirrorOf") in (None, "none", "")}


def _xwayland_unscaled() -> bool:
    option = json.loads(sp.check_output(["hyprctl", "getoption", "xwayland:force_zero_scaling", "-j"],
                                        text=True, timeout=5, stderr=sp.PIPE))
    return bool(option.get("bool", option.get("int")))


def _on_kde_wayland() -> bool:
    return bool(os.getenv("WAYLAND_DISPLAY") and "kde" in os.getenv("XDG_CURRENT_DESKTOP", "").lower().split(":")
                and shutil.which("kscreen-doctor"))


def scaled_xwayland() -> bool:
    """Whether display scaling gives games a screen of another size than the monitor has, and resizes the result.

    Hyprland's is smaller. KDE's is larger, on every monitor as soon as one of them is scaled.
    """
    if _on_kde_wayland():
        try:
            return any(screen.scale != 1 for screen in _kde_layout().values())
        except _DISPLAY_ERRORS:
            return False
    if not os.getenv("HYPRLAND_INSTANCE_SIGNATURE") or not shutil.which("hyprctl"):
        return False
    try:
        return any(output.scale != 1 for output in _hyprland_layout().values()) and not _xwayland_unscaled()
    except _DISPLAY_ERRORS:
        return False


def _set_xwayland_unscaled(unscaled: bool) -> None:
    value = "true" if unscaled else "false"
    _hyprctl(["keyword", "xwayland:force_zero_scaling", value],
             f"hl.config({{xwayland={{force_zero_scaling={value}}}}})")
    # XWayland only finds out when a monitor's settings change.
    for name, output in _hyprland_layout().items():
        if output.scale != 1:
            _set_hyprland_outputs({name: _nudge_rate(output)})
            time.sleep(0.2)
            _set_hyprland_outputs({name: output})
            break


@contextlib.contextmanager
def _unscaled_kde(monitors: dict[str, Monitor], refresh_monitors, log):
    """Set every monitor to 100 %, since KDE can't leave only games unscaled."""
    with contextlib.ExitStack() as stack:
        current = monitors
        try:
            raw = _query("kscreen-doctor")
            before = _parse_kde_layout(raw)
            after = _unscaled_layout(before, _parse_kde_layout(raw, unscaled=True))
            if before != after:
                stack.enter_context(_temporary_change(_Change(before, after, _kde_layout, _apply_kde_layout), log))
                for _ in range(20):
                    current = refresh_monitors() or current
                    if current.keys() == after.keys() and all(mon[:4] == after[name][3:5] + after[name][1:3]
                                                              for name, mon in current.items()):
                        break
                    time.sleep(0.1)
                if log is not None:
                    print("Display scaling: 100 % while the game runs", file=log, flush=True)
        except _DISPLAY_ERRORS as err:
            stack.close()
            current = monitors
            print(f"Could not turn off display scaling for the game ({err}).", file=log or sys.stderr, flush=True)
        yield current


@contextlib.contextmanager
def unscaled_xwayland(monitors: dict[str, Monitor], refresh_monitors, log):
    """Give games the monitors' real resolution, and yield the monitors.

    With a scaled monitor, Hyprland tells them that the screen is smaller. A full screen game stops when that
    leaves less than the resolution it needs. KDE makes them draw a larger picture than the screen can show.
    """
    if _on_kde_wayland():
        with _unscaled_kde(monitors, refresh_monitors, log) as current:
            yield current
        return
    try:
        try:
            _set_xwayland_unscaled(True)
            for _ in range(20):
                time.sleep(0.1)
                if (updated := refresh_monitors()) and updated != monitors:
                    monitors = updated
                    break
        except _DISPLAY_ERRORS as err:
            print(f"Could not turn off display scaling for the game ({err}).", file=log or sys.stderr, flush=True)
        yield monitors
    finally:
        try:
            if _xwayland_unscaled():
                _set_xwayland_unscaled(False)
        except _DISPLAY_ERRORS as err:
            print(f"Could not restore display scaling ({err}).", file=log or sys.stderr, flush=True)


def _set_hyprland_layout(before: dict[str, _Output], after: dict[str, _Output]) -> None:
    _set_hyprland_outputs({name: new for name, new in after.items() if new != before[name]})


def _rotate_hyprland_layout(before: dict[str, _Output], name: str, transform: str) -> dict[str, _Output]:
    """Turn one monitor and move the ones right of it or below it, so none of them overlap."""
    def screen(output: _Output) -> KScreenLayout:
        w, h = round(output.width / output.scale), round(output.height / output.scale)
        if output.transform in _PORTRAIT:
            w, h = h, w
        return KScreenLayout(8 if output.transform in _PORTRAIT else 1, output.x, output.y, w, h, output.scale)

    moved = compute_rotated_layout({key: screen(output) for key, output in before.items()}, name,
                                   8 if transform in _PORTRAIT else 1)
    after = {key: replace(output, x=moved[key].x, y=moved[key].y) for key, output in before.items()}
    return after | {name: replace(after[name], transform=transform)}


def _set_output(tool: str, name: str, old: _Output, new: _Output) -> None:
    mode = f"{new.width}x{new.height}"
    if tool == "hyprctl":
        _set_hyprland_outputs({name: new})
        return
    if tool == "gdctl":
        args = [tool, "set", "--logical-monitor", "--primary", "--scale", str(new.scale),
                "--transform", new.transform, *new.gdctl_args]
    else:
        args = [tool, "--output", name]
        if old.transform != new.transform:
            args.extend(["--rotate" if tool == "xrandr" else "--transform", new.transform])
        elif tool == "xrandr":
            args.extend(["--mode", mode, "--rate", str(new.hz)])
        else:
            args.extend(["--mode", f"{mode}@{new.hz}"])
    sp.run(args, check=True, timeout=8, stdout=sp.DEVNULL)


def _change_for(monitors: dict[str, Monitor], orient_code: str | None, hz: int = 120,
                name: str | None = None) -> _Change:
    name = name or next(iter(monitors))
    # Utilities may be installed for another session. Probe before choosing
    # a backend, but never retry a failed write through a second utility.
    if shutil.which("kscreen-doctor"):
        try:
            return _kde_change(name, orient_code, hz)
        except (OSError, sp.SubprocessError, json.JSONDecodeError, KeyError, StopIteration):
            pass

    tools = [tool for tool in _wayland_tools() if shutil.which(tool)]
    if os.getenv("WAYLAND_DISPLAY"):
        if orient_code is not None and shutil.which("gdctl"):
            tools.append("gdctl")
    elif os.getenv("DISPLAY") and shutil.which("xrandr"):
        tools.append("xrandr")

    for tool in tools:
        try:
            before = _read_output(tool, name)
            break
        except _DISPLAY_ERRORS as err:
            if tool == tools[-1]:
                reason = str(err) or "no matching active output"
                raise ValueError(f"{tool} could not read {name}: {reason}") from err
    else:
        raise ValueError("no supported display controller")

    if orient_code is None:
        rate = min((rate for rate in (before.hz, *before.rates) if _near(rate, hz)),
                   key=lambda rate: abs(rate - hz), default=None)
        if rate is None:
            raise ValueError(f"no {hz} Hz mode at the current resolution")
        if before.hz <= 0:
            raise ValueError("unknown original refresh rate")
        after = replace(before, hz=rate)
    else:
        target = (XRANDR_ROTATION if tool == "xrandr" else _WAYLAND_ROTATION)[orient_code]
        swaps = (before.transform in _PORTRAIT) != (target in _PORTRAIT)
        if tool == "xrandr" and swaps and (len(monitors) > 1 or before.multiple):
            raise ValueError("multi-monitor X11 rotation could overlap displays")
        if tool == "gdctl" and len(monitors) > 1:
            raise ValueError("gdctl requires a single display")
        after = replace(before, transform=target)
        if tool == "hyprctl" and swaps and len(layout := _hyprland_layout()) > 1:
            return _Change(layout, _rotate_hyprland_layout(layout, name, target),
                           _hyprland_layout, _set_hyprland_layout, wake_xwayland=True)

    return _Change(before, after, lambda: _read_output(tool, name),
                   lambda old, new: _set_output(tool, name, old, new),
                   wake_xwayland=tool == "hyprctl" and orient_code is not None)


def _applied(now, new) -> bool:
    if now == new:
        return True
    if isinstance(new, dict):
        return now.keys() == new.keys() and all(_applied(now[name], new[name]) for name in new)
    # Hyprland rounds advertised mode rates to fewer digits than the
    # active rate. Remember the exact readback for the external-change guard.
    return (isinstance(new, _Output) and abs(now.hz - new.hz) < 0.01
            and all(_near(now.hz, hz) == _near(new.hz, hz) for hz in (60, 120)) and replace(now, hz=new.hz) == new)


def _set_and_verify(change: _Change, old, new):
    change.apply(old, new)
    for _ in range(20):
        time.sleep(0.1)
        now = change.read()
        if _applied(now, new):
            return now
    raise RuntimeError("display did not apply the requested settings")


def _nudge_rate(output: _Output) -> _Output:
    """A rate that's a hair off, which picks the same mode."""
    return replace(output, hz=round(output.hz + 0.001, 3))


def _nudge_back(change: _Change):
    if isinstance(change.before, _Output):
        return _nudge_rate(change.before)
    return {name: _nudge_rate(output) if output.transform != change.after[name].transform else output
            for name, output in change.before.items()}


def _restore(change: _Change, applied, log) -> None:
    try:
        now = change.read()
    except (OSError, sp.SubprocessError, json.JSONDecodeError):
        # Retry a transient query failure before restoring. Never replay a
        # whole GNOME configuration without checking for a new monitor.
        try:
            now = change.read()
        except (OSError, sp.SubprocessError, json.JSONDecodeError):
            if isinstance(change.before, _Output) and change.before.gdctl_args:
                raise
            now = None

    if now == change.before:
        return
    if applied is not None and now is not None and now != applied:
        print("Display settings changed externally, leaving new settings.", file=log or sys.stderr)
        return
    previous = change.after
    if applied is None and isinstance(now, dict) and now.keys() == change.before.keys():
        previous = now  # The change may have been made in part.
    if change.wake_xwayland:
        # Hyprland leaves XWayland thinking that the screen is still turned until another setting changes.
        nudged = _nudge_back(change)
        with contextlib.suppress(*_DISPLAY_ERRORS):
            _set_and_verify(change, change.after, nudged)
            previous = nudged
    _set_and_verify(change, previous, change.before)
    if log is not None:
        print("Restored previous display settings.", file=log, flush=True)


@contextlib.contextmanager
def _temporary_change(change: _Change, log):
    # Even a timed-out command may have changed the display. Start the
    # finally block's protection before the first write.
    applied = None
    try:
        applied = _set_and_verify(change, change.before, change.after)
        yield
    finally:
        try:
            _restore(change, applied, log)
        except _DISPLAY_ERRORS as err:
            print(f"Could not restore display settings ({err}).", file=log or sys.stderr, flush=True)


HIDDEN, IN_PLACE = "", "."  # Not on any monitor, and where the game puts it.


def _open_on(monitor: str) -> str:
    """The rule that opens a window on a monitor, without the focus and the cursor going there too.

    Only a workspace can be chosen that way, so it's the one that the monitor shows now.
    """
    try:
        shown = next(data["activeWorkspace"] for data in json.loads(_query("hyprctl")) if data["name"] == monitor)
        name = str(shown["id"]) if shown["id"] > 0 else f'name:{shown["name"]}'
        return f"workspace={json.dumps(name + ' silent', ensure_ascii=False)}, "
    except _DISPLAY_ERRORS:
        return f'monitor="{monitor}", '


@contextlib.contextmanager
def place_windows(exe_name: str, main: str | None, sub: str | None, game: bool = True):
    """Open the game on the main monitor and its subscreen on the given one, for as long as it runs.

    Hyprland opens them on the focused monitor instead, whatever position they ask for. With one monitor
    it also puts the subscreen on top of a full screen game. It draws its own border and round corners
    around borderless windows too.
    """
    if not os.getenv("HYPRLAND_INSTANCE_SIGNATURE") or not shutil.which("hyprctl"):
        yield
        return
    rules = []
    # Hyprland matches the whole class and title.
    match = f"class={json.dumps(re.escape(exe_name.lower()))}"
    title = ".*[Ss]ub( [Ss]creen)?"
    if game:
        rules.append(("look", match, "rounding=0, border_size=0, no_shadow=true"))
    if main:
        rules.append(("main", f'{match}, title="negative:{title}"', f'monitor="{main}"'))
    if sub is not None:
        where = ('workspace="special:spice2tux silent", ' if sub == HIDDEN
                 else "" if sub == IN_PLACE else _open_on(sub))
        rules.append(("sub", f'{match}, title="{title}"',
                      where + "float=true, no_initial_focus=true"))

    def apply(enabled: str) -> None:
        # Older versions and other kinds of config don't know this command, and then nothing changes.
        with contextlib.suppress(OSError, sp.SubprocessError):
            sp.run(["hyprctl", "eval", " ".join(
                f'hl.window_rule({{name="spice2tux-{os.getpid()}-{name}", match={{{which}}}, {effects}, enabled={enabled}}})'
                for name, which, effects in rules)], timeout=8, check=False, stdout=sp.DEVNULL, stderr=sp.DEVNULL)

    if not rules:
        yield
        return
    try:
        apply("true")
        yield
    finally:
        apply("false")


@contextlib.contextmanager
def claim(lock_path: Path, log=None):
    """Yield whether this game may change the display.

    Two games that both do would each put back what the other one set, so the first one keeps it to itself.
    """
    try:
        lock = lock_path.open("a")
    except OSError:
        yield True
        return
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            owned = True
        except BlockingIOError:
            print("Another game is changing the display settings, so they stay as they are.",
                  file=log or sys.stderr, flush=True)
            owned = False
        except OSError:
            owned = True
        yield owned


@contextlib.contextmanager
def temporary_refresh(monitors: dict[str, Monitor], request_switch: bool, log=None, hz: int = 120,
                      name: str | None = None):
    """Yield whether a display, the primary one by default, is running at about the given rate."""
    name = name or next(iter(monitors), None)
    synced = name in monitors and _near(monitors[name].refresh_hz, hz)
    with contextlib.ExitStack() as stack:
        if request_switch and name and not synced:
            try:
                change = _change_for(monitors, None, hz, name)
                if change.before != change.after:
                    stack.enter_context(_temporary_change(change, log))
                    if log is not None:
                        print(f"Refresh rate: {name} -> {hz} Hz", file=log, flush=True)
                synced = True
            except _DISPLAY_ERRORS as err:
                print(f"Could not switch {name} to {hz} Hz ({err}). Keeping desktop mode.",
                      file=log or sys.stderr, flush=True)
        yield synced


@contextlib.contextmanager
def temporary_orientation(monitors: dict[str, Monitor], orient_code: str, refresh_monitors, log):
    """Yield (monitors, handled_by_host) only claiming a verified rotation."""
    with contextlib.ExitStack() as stack:
        current, handled = monitors, False
        try:
            if not monitors:
                raise ValueError("no active display")
            name = next(iter(monitors))
            target = XRANDR_ROTATION[orient_code]
            change = _change_for(monitors, orient_code)
            if change.before != change.after:
                stack.enter_context(_temporary_change(change, log))
                expected = change.after if isinstance(change.after, _Output) else change.after[name]
                if isinstance(expected, _Output):
                    expected = expected.monitor()
                landscape = expected.width > expected.height
                for _ in range(20):
                    updated = refresh_monitors()
                    if (next(iter(updated), None) == name and updated.keys() == monitors.keys()
                            and (updated[name].width > updated[name].height) == landscape):
                        current = updated
                        break
                    time.sleep(0.1)
                else:
                    raise RuntimeError("monitor geometry did not reflect the rotation")
            print(f"Rotate Monitor: {name} set to {target}", file=log, flush=True)
            handled = True
        except Exception as err:
            # The caller's refresh callback can also fail. Roll back before
            # yielding, and leave exceptions from the game itself untouched.
            stack.close()
            current = monitors
            print(f"Rotate Monitor: keeping desktop orientation ({err})", file=log or sys.stderr, flush=True)
        yield current, handled


def dxvk_config(synced: bool, hz: int = 120) -> str:
    if synced:
        return "d3d9.maxFrameLatency = 1"
    return f"d3d9.maxFrameRate = {hz}; d3d9.presentInterval = 0; d3d9.maxFrameLatency = 1"
