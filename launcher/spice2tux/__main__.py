"""CLI entry point for launching and installing stock upstream spice2x."""
import contextlib
import ctypes
import fcntl
import os
from pathlib import Path
import pwd
import shutil
import signal
import subprocess as sp
import sys
import tempfile
import threading
import time

from . import amdgpu, audio, audio_health, camera, config, diagnostics, directx, display, fonts, game, hooks, inhibit, lavfilters, lights, logs, pcsc, privacy, recorder, runtime_setup, setups, shortcuts, updates

LAUNCH_OPTIONS = """
Launch options:
  --exe NAME              spice2x executable in game folder (default: spice64.exe, or spice.exe for 32-bit games)
  --runtime DIR           Linux runtime directory for DXVK/stubs/plugins
  --wine WINE             Wine or Proton to use: a name from the list of installed versions, a path to its
                          `wine`, or `auto` to ignore a saved choice (default: $SPICE2X_WINE or `auto`)
  --wine-prefix DIR       Wine prefix to use, or `auto` to ignore a saved choice
                          (default: $WINEPREFIX or per-game prefix)
  --controller-mode MODE  Set WineBus `Map Controllers` (`raw` or `mapped`) in prefix
  --audio MODE            `auto` (PipeWire ASIO if built, else WASAPI), `pipewire`, `wineasio`, or `wasapi`
  --audio-preset PRESET   Set default PipeWire and ASIO buffers (`ultra-low`, `low`, `balanced`, or `safe`)
  --pw-quantum N          PipeWire quantum request (16, 32, 64, 128, 256, 512, 1024)
  --asio-buffer N         ASIO callback block size (16, 32, 64, 128, 256, 512, 1024)
  --panel OUTPUT          XRandR output name for secondary touch panel
  --main-refresh RATE     Main screen rate the game expects: `auto`, `60`, or `120`
                          (default: `auto`; choose 60 if you use a 60 Hz patch)
  --sub-refresh RATE      Subscreen monitor rate during play: `keep`, `60`, or `120` (default: `keep`)
  --refresh-120           Same as --main-refresh 120, and turns off a saved --keep-refresh
  --keep-refresh          Keep the desktop refresh rate during play
  --dx-redist DIR         Local directory containing DirectX June 2010 .cab files
  --wine-effects          Use Wine's built-in dsdmo.dll instead of spice2tux's dsdmo.dll
  --wine-keysounds        Disable optional SpiceWMA.dll keysound decoder hook for IIDX
  --no-frame-pacing       Turn off the lower picture delay in IIDX, SOUND VOLTEX and pop'n music
  --software-recorder     Not needed anymore: IIDX Play Video records unless `-iidxnorec` is on
  --gpu-profile MODE      AMDGPU clock policy during play (`auto`, `standard`, or `peak`)
  --guest                 Enable spice2x's local guest server (`-ea`) instead of the server in prop/.
                          `-url`, `-smartea` and `-ea` in your spice2x options take priority.
  --fps                   Show DXVK FPS HUD
  --no-profile            Skip automatic game-specific window/audio defaults
  --pre-launch CMD        Script (and optional arguments) to run before the game starts, or `none` to ignore a saved one.
                          The game doesn't start if the script fails.
  --post-exit CMD         Script (and optional arguments) to run after the game exits, or `none` to ignore a saved one

Scripts run in the game folder with SPICE2TUX_GAME_DIR, SPICE2TUX_GAME_NAME,
SPICE2TUX_GAME_MODEL, SPICE2TUX_HOOK and (for post-exit) SPICE2TUX_EXIT_CODE.
"""

# From before there were commands. Shortcuts and Steam entries use these, so they need to keep working.
FLAGS_HELP = """spice2tux [options] [--] [spice2x arguments...]

Without a command, spice2tux starts the game in --game or the current directory.

Options:
  --game DIR|NAME         Game folder or saved game name (default: current directory)
  --add-game              Add the game to the saved library and exit
  --list-games            List saved games and exit
  --save-config           Save options and spice2x arguments (continues with --check)
  --list-wine             List the Wine and Proton versions found on this computer and exit
  --install-spice2x       Download official spice64.exe or spice.exe and spicecfg.exe
                          into a validated game folder and exit
  --spice2x-channel NAME  Version for --install-spice2x: `stable` or `prerelease`
                          (default: newest stable that supports Wine, else the pre-release)
  --install-nvidia-stubs  Download official 64-bit NVIDIA stub DLLs into the Linux runtime (stubs64/) and exit
  --install-dxvk          Download the latest DXVK (64-bit and 32-bit) into the runtime and exit
  --install-directx       Download and verify DirectX June 2010 libraries (64-bit and 32-bit) and exit
  --install-lavfilters    Download LAV Filters, which 32-bit IIDX needs for its videos, into the runtime and exit
  --check                 Print detected setup and diagnostics without launching
  --gui                   Open the desktop launcher (default with no arguments on a desktop)
  --setup                 Same as --gui, for shortcuts from the first release
  --diagnostics           Print setup, desktop details and full logs with private details hidden
  --fix-card-reader       Fix ACR122U driver conflicts and enable pcscd.socket (requires root)
  --create-shortcut       Add this game to the desktop applications menu
  --add-to-steam          Add this game to each local Steam library (exit Steam first)
  --version               Show version and exit
  --help                  Show the list of commands
""" + LAUNCH_OPTIONS

VALUE_FLAGS = {
    "--game", "--exe", "--runtime", "--wine", "--wine-prefix",
    "--controller-mode", "--audio", "--audio-preset", "--pw-quantum", "--asio-buffer",
    "--panel", "--dx-redist", "--gpu-profile", "--spice2x-channel",
    "--main-refresh", "--sub-refresh", "--pre-launch", "--post-exit",
}
BOOL_FLAGS = {
    "--save-config", "--list-games", "--list-wine", "--add-game",
    "--refresh-120", "--keep-refresh", "--wine-effects", "--wine-keysounds",
    "--no-frame-pacing",
    "--software-recorder", "--guest", "--fps", "--install-dxvk", "--install-directx", "--install-lavfilters",
    "--install-spice2x", "--install-nvidia-stubs",
    "--no-profile", "--check", "--diagnostics", "--fix-card-reader", "--gui", "--setup",
    "--create-shortcut", "--add-to-steam", "--version", "--help",
}


def parse_cli(argv: list[str]) -> tuple[dict, list[str]]:
    opts: dict = {}
    forwarded: list[str] = []
    it = iter(argv)
    for arg in it:
        if arg == "--":
            forwarded.extend(it)
            break
        name, sep, value = arg.partition("=")
        if name in VALUE_FLAGS:
            val = value if sep else next(it, "")
            if not val:
                raise ValueError(f"{name} requires a value")
            key = name[2:]
            if key in config.SIZES and val not in config.SIZES[key]:
                raise ValueError(f"{name} expects one of {', '.join(config.SIZES[key])}")
            if key == "audio" and val not in ("auto", "pipewire", "wineasio", "wasapi"):
                raise ValueError("--audio expects auto, pipewire, wineasio, or wasapi")
            if key == "audio-preset" and val not in config.AUDIO_PRESETS:
                raise ValueError("--audio-preset expects ultra-low, low, balanced, or safe")
            if key == "gpu-profile" and val not in ("auto", "standard", "peak"):
                raise ValueError("--gpu-profile expects auto, standard, or peak")
            if key == "main-refresh" and val not in config.MAIN_REFRESH:
                raise ValueError("--main-refresh expects auto, 60, or 120")
            if key == "sub-refresh" and val not in config.SUB_REFRESH:
                raise ValueError("--sub-refresh expects keep, 60, or 120")
            if key == "spice2x-channel" and val not in ("stable", "prerelease"):
                raise ValueError("--spice2x-channel expects stable or prerelease")
            if key == "controller-mode" and val not in ("raw", "mapped"):
                raise ValueError("--controller-mode expects raw or mapped")
            opts[key] = val
        elif arg in BOOL_FLAGS:
            opts[arg[2:]] = True
        else:
            forwarded.append(arg)
    return opts, forwarded


def merge_config_opts(saved: config.GameConfig, opts: dict) -> dict:
    defaults = {
        key.replace("_", "-"): value for key, value in vars(saved).items()
        if value and key not in ("extra_spice_args", "name")
    }
    if opts.get("refresh-120"):
        defaults |= {"keep-refresh": False, "main-refresh": "120"}
    return defaults | opts


def merge_spice_args(saved_args: list[str], cli_args: list[str]) -> list[str]:
    """Keep CLI order and append saved flags with their original spelling and values."""
    given = game.parse_spice_args(cli_args)
    merged = list(cli_args)
    i = 0
    while i < len(saved_args):
        arg = saved_args[i]
        key = game.canonical_key(arg) if arg.startswith("-") and len(arg) > 1 else None
        end = i + 1
        # Known options can have negative values. Keep other pairs like -k DLL together too.
        if key in game.VALUE_OPTIONS or (key and end < len(saved_args) and not saved_args[end].startswith("-")):
            end += 1
        if key not in given:
            merged.extend(saved_args[i:end])
        i = end
    return merged


def choose_prefix(opts: dict, state_dir: Path) -> tuple[Path, str]:
    if opts.get("wine-prefix"):
        return Path(opts["wine-prefix"]).expanduser().resolve(), "--wine-prefix"
    if os.environ.get("WINEPREFIX"):
        return Path(os.environ["WINEPREFIX"]).expanduser().resolve(), "WINEPREFIX"
    return (state_dir / "prefix").resolve(), "per-game default"


def check_own_prefix(prefix: Path, game_dir: Path) -> None:
    """Catch a wrong folder before it's saved, because Wine would fill it with a new prefix."""
    if prefix.is_relative_to(game_dir):
        raise RuntimeError("Choose a --wine-prefix outside the game folder.")
    if (prefix / "drive_c").is_dir() or not prefix.exists():
        return
    if not prefix.is_dir() or any(prefix.iterdir()):
        raise RuntimeError(f"{prefix} isn’t a Wine prefix. Choose the folder that contains drive_c, "
                           "or an empty folder to start a new one.")


def has_server_option(info: game.GameInfo) -> bool:
    """Whether spice2x's own options already choose the server. The URL in prop/ doesn't count."""
    return not info.options.keys().isdisjoint({"url", "smartea", "ea"})


def resolve_gpu_profile(opts: dict, state_dir: Path) -> str:
    if "gpu-profile" in opts:
        return opts["gpu-profile"]
    return config.load_game_config(state_dir).gpu_profile


def main_refresh(opts: dict, info: game.GameInfo) -> int | None:
    """The rate the game expects, or None to leave the screen and frame rate alone."""
    choice = opts.get("main-refresh", "auto")
    return info.refresh_hz if choice == "auto" else int(choice)


def tdj_fullscreen_resolution(info: game.GameInfo, monitors: dict[str, display.Monitor]) -> str | None:
    """Match the fullscreen back buffer to the desktop Wine sees, including Xwayland scaling."""
    if (info.profile != "LDJ" or not info.is_tdj or not monitors
            or not info.options.keys().isdisjoint({"w", "cfg", "mainmonitor", "changeres", "forceresswap",
                                                   "autoorientation"})
            or info.options.get("monitor", "0") != "0"):
        return None
    main = next(iter(monitors.values()))
    # Keep TDJ's aspect ratio and avoid shrinking the 1080p playfield.
    if main.height < 1080 or main.width * 9 != main.height * 16:
        return None
    resolution = f"{main.width},{main.height}"
    if info.options.get("forceres", resolution) != resolution:
        return None
    return resolution


def sub_refresh(opts: dict, info: game.GameInfo,
                monitors: dict[str, display.Monitor]) -> tuple[str, int] | None:
    """The subscreen's monitor and the rate chosen for it, if it should change."""
    choice = opts.get("sub-refresh", "keep")
    name = subscreen_monitor(monitors, opts.get("panel"))
    if choice == "keep" or not info.has_subscreen or name not in monitors:
        return None
    return name, int(choice)


def subscreen_monitor(monitors: dict[str, display.Monitor], panel: str | None) -> str | None:
    """The chosen monitor, or the first other one if that isn't connected or is the main one now."""
    others = list(monitors)[1:]
    return panel if panel in others else next(iter(others), None)


def _monitor_at(position: str, monitors: dict[str, display.Monitor]) -> str | None:
    """The other monitor that has this "x,y" on it, counted from the main one's corner."""
    try:
        x, y = map(int, position.split(","))
    except ValueError:
        return None
    main, *others = monitors
    x, y = x + monitors[main].x, y + monitors[main].y
    return next((name for name in others if 0 <= x - monitors[name].x < monitors[name].width
                 and 0 <= y - monitors[name].y < monitors[name].height), None)


def window_monitors(info: game.GameInfo, monitors: dict[str, display.Monitor], panel: str | None,
                    final_args: list[str]) -> tuple[str | None, str | None]:
    """The monitors for the game and its subscreen, or None where the player chose or there's no choice."""
    given = info.options.keys()
    if "cfg" in given or not monitors:
        return None, None
    main = next(iter(monitors))
    sub = subscreen_monitor(monitors, panel)
    if info.profile == "LDJ" and not info.is_tdj:
        # It opens a second window here too, and both flicker if they share a monitor. A saved position is only
        # for TDJ mode's subscreen.
        pass
    elif not info.has_subscreen:
        sub = None
    elif position := next((value for key, value in info.options.items() if "wsubpos" in key), None):
        sub = _monitor_at(position, monitors) or display.IN_PLACE
    elif len(monitors) == 1:
        # Full screen has spice2x's own subscreen overlay. In a window, it may fit beside the game.
        sub = display.IN_PLACE if any("wsub" in arg for arg in (*given, *final_args)) else display.HIDDEN
    return (main if given.isdisjoint({"monitor", "mainmonitor", "windowpos"}) else None), sub


def touch_monitors(monitors: dict[str, display.Monitor]) -> str:
    """The real monitors, from the main one's corner, for the subscreen touch plugin."""
    main = next(iter(monitors.values()), None)
    return ";".join(f"{m.x - main.x},{m.y - main.y},{m.width},{m.height}" for m in monitors.values())


def strip_orientation_args(args: list[str]) -> list[str]:
    """Remove orientation flags once the host has already rotated the desktop."""
    out: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg.startswith("-"):
            k = game.canonical_key(arg)
            if k == "autoorientation":
                i += 2 if i + 1 < len(args) and not args[i + 1].startswith("-") else 1
                continue
            if k == "adjustorientation":
                i += 1
                continue
        out.append(arg)
        i += 1
    return out


def build_spice_args(
    user_args: list[str],
    info: game.GameInfo,
    monitors: dict[str, display.Monitor],
    *,
    panel: str | None = None,
    fullscreen_resolution: str | None = None,
    asio_driver: str | None = None,
    use_wasapi_shared: bool = False,
    guest_fallback: bool = False,
    host_rotated: bool = False,
    inject_wma_hook: bool = False,
    inject_camera_hook: bool = False,
    inject_xif_fixes: bool = False,
    inject_rec_fixes: bool = False,
    inject_sub_touch: bool = False,
    inject_frame_pacing: bool = False,
) -> list[str]:
    """Compose spice2x arguments without clobbering user settings."""
    given = info.options.keys()
    windowed = "w" in given  # spice2x's own option decides. Without it, the game runs in full screen.
    defaults: list[str] = []

    def add(flag: str, *values: str) -> None:
        if flag not in given:
            defaults.extend(("-" + flag, *values))

    # Most game data comes with a server URL in prop/, so guest mode has to win over it.
    if guest_fallback and not has_server_option(info):
        add("ea")

    # Wine 11+ split-token UAC makes is_running_as_admin() return false, which
    # causes spice64.exe to fork-and-exit via ShellExecuteW("runas"), breaking
    # PipeWire daemon lifetime, display restoration, and launch locks.
    add("runas", "user")

    if "cfg" not in given and inject_wma_hook and info.model == "LDJ":
        defaults.extend(("-k", "SpiceWMA.dll"))
    if "cfg" not in given and inject_camera_hook and info.model == "LDJ" and "iidxtdjcamhook" in given:
        defaults.extend(("-k", "SpiceCamera.dll"))
    if "cfg" not in given and inject_xif_fixes and info.model == "XIF":
        defaults.extend(("-k", "SpiceXIF.dll"))
    if "cfg" not in given and inject_rec_fixes and info.model == "REC":
        defaults.extend(("-k", "SpiceREC.dll"))
    # LDJ opens a second window outside TDJ mode too. KFC's subscreen has its own window even with one monitor.
    if ("cfg" not in given and inject_sub_touch and (info.has_subscreen or info.profile == "LDJ")
            and (len(monitors) > 1 or (windowed and info.profile == "KFC"))):
        defaults.extend(("-k", "SpiceTouch.dll"))
    if "cfg" not in given and inject_frame_pacing and info.model in ("LDJ", "KFC", "M39"):
        defaults.extend(("-k", "SpicePacing.dll"))

    if info.model in ("MDX", "L44") and "cfg" not in given and audio.use_bridge("auto", info.options):
        # Wine finds the default sound device by comparing pointers, but spice2x wraps each device
        # in a new object. MDX then crashes when a background video starts, and L44 at startup.
        add("audiohookdisable")
    if info.model == "REC" and "cfg" not in given and audio.use_bridge("auto", info.options):
        # Wine can't open the sound device in exclusive mode, and the game doesn't make a sound without it.
        add("wasapishared")

    if windowed and info.model in ("MDX", "REC") and "cfg" not in given:
        add("windowborder", "1")
        if monitors and given.isdisjoint(("ddrsd", "o")):  # 4:3 mode would be stretched.
            mon = next(iter(monitors.values()))
            add("windowsize", f"{mon.width},{mon.height}")
            add("windowpos", "0,0")

    if info.profile and "cfg" not in given:
        if asio_driver:
            if info.profile == "LDJ":
                add("iidxasio", asio_driver)
            elif info.profile == "KFC":
                add("sdvxasio", asio_driver)
            else:
                add("asioconvert", asio_driver)
            add("asiodownmix", "front")
        elif use_wasapi_shared:
            add("wasapishared")

        if not windowed and fullscreen_resolution:
            add("forceres", fullscreen_resolution)
        if not windowed and info.model == "KFC" and monitors and "forceresswap" not in given and (
                host_rotated or "autoorientation" not in given):
            mon = next(iter(monitors.values()))
            if mon.width > mon.height:  # The game stops if the screen has no portrait mode.
                add("sdvxlandscape")
        if windowed:
            add("windowborder", "1")
        if windowed and monitors:
            main_name = next(iter(monitors))
            mon = monitors[main_name]
            w, h, x, y = mon.width, mon.height, mon.x, mon.y
            if info.profile == "KFC" and w > h and "sdvxlandscape" not in given:
                fitted = display.fit_workarea(mon)
                w, h, x, y = fitted.width, fitted.height, fitted.x, fitted.y
                width = h * 9 // 16
                x += (w - width) // 2
                w = width
            add("windowsize", f"{w},{h}")
            # Wine counts from the main monitor's corner, not the desktop's.
            add("windowpos", f"{x - mon.x},{y - mon.y}")

            sub_name = subscreen_monitor(monitors, panel)
            if sub_name and info.has_subscreen:
                sub = monitors[sub_name]
                prefix = {"LDJ": "iidx", "KFC": "sdvx", "M39": "popn"}[info.profile]
                add(prefix + "wsubsize", f"{sub.width},{sub.height}")
                add(prefix + "wsubpos", f"{sub.x - mon.x},{sub.y - mon.y}")
                add(prefix + "wsubborderless")
            nosub = {"LDJ": "iidxnosub", "M39": "popnnosub"}.get(info.profile)
            if (nosub and info.has_subscreen and len(monitors) == 1
                    and not any(key.startswith(("iidxwsub", "popnwsub")) for key in given)):
                # The main window would cover the subscreen's, and spice2x only offers its subscreen
                # overlay without that window.
                add(nosub)
            beside = mon.x + mon.width - (x + w)
            if (info.profile == "KFC" and info.has_subscreen and len(monitors) == 1 and beside >= 320
                    and not any(key.startswith("sdvxwsub") for key in given)):
                # KFC has no overlay in windowed mode, and its subscreen would open on top of the game.
                # Put it in the empty space to the right of the portrait picture.
                height = beside * 9 // 16
                add("sdvxwsubsize", f"{beside},{height}")
                add("sdvxwsubpos", f"{x + w - mon.x},{y + h - height - mon.y}")
                add("sdvxwsubborderless")

    forwarded = strip_orientation_args(user_args) if host_rotated else list(user_args)
    return forwarded + defaults


def _wine_path(p: Path) -> str:
    return "Z:" + str(p.resolve()).replace("/", "\\")


def _link_prefix_dlls(prefix: Path, dlls: dict[str, Path], log, arch: str = "x64") -> list[str]:
    """Symlink Linux-only DLLs into the prefix's system folder without touching the game folder."""
    sys32 = runtime_setup.system_dir(prefix, arch)
    linked: list[str] = []
    if not sys32.is_dir():
        return linked
    for name, src in dlls.items():
        if not src.is_file():
            continue
        target = sys32 / f"{name}.dll"
        try:
            if target.is_symlink() and target.resolve() == src.resolve():
                linked.append(name)
                continue
            # A link can be Proton's own, or left from another copy of Spice2Tux.
            ours = target.is_symlink() and (not target.exists() or "spice2tux" in str(target.resolve()).lower())
            if ours:
                target.unlink()
            elif os.path.lexists(target):
                # Preserve the prefix's own system32 DLLs by moving to .wine-orig once.
                backup = sys32 / f"{name}.dll.wine-orig"
                if not os.path.lexists(backup):
                    target.rename(backup)
                else:
                    target.unlink()
            target.symlink_to(src.resolve())
            linked.append(name)
        except OSError as err:
            print(f"Runtime DLL {name}: {err}", file=log, flush=True)
    return linked


def _restore_missing_dll(prefix: Path, name: str, arch: str) -> None:
    """Bring back Wine's own DLL when the file its link points to is gone, such as Proton's DXVK."""
    target = runtime_setup.system_dir(prefix, arch) / name
    if target.is_symlink() and not target.exists():
        original = target.with_name(name + ".wine-orig")
        with contextlib.suppress(OSError):
            if original.is_file():
                original.replace(target)
            else:
                target.unlink()


def _dsdmo_path(runtime: Path, arch: str) -> Path | None:
    return config.runtime_file(runtime, "plugins", *(["x32"] if arch == "x86" else []), "dsdmo.dll")


def _pcsc_filter_path(runtime: Path) -> str | None:
    filename = "libspice2tux-pcsc-filter.so"
    lib = config.runtime_file(runtime, "lib", filename) or config.install_root() / "out" / filename
    if not lib.is_file():
        return None
    path = str(lib.resolve())
    # LD_PRELOAD has no escaping for separators inside a filename.
    if ":" in path or any(c.isspace() for c in path):
        return None
    return path


# Wine picks fonts by language, and LDJ's boot screen gets the wrong ones in Spanish or Korean, for example.
# Japanese looks the same as English, but if that locale isn't installed, Wine can't open some folders with
# accents or Japanese characters in their name. This one is English, and comes with glibc.
GAME_LOCALE = "C.UTF-8"


def _game_d3dx9_24(info: game.GameInfo, game_dir: Path, arch: str) -> list[str]:
    """`["d3dx9_24"]` if the game ships a copy it can load. Wine's own can't load meshes, which stops JDZ."""
    for folder in dict.fromkeys((info.modules_dir, game_dir)):
        with contextlib.suppress(OSError):
            if any(p.name.casefold() == "d3dx9_24.dll" and game.pe_machine(p) == arch for p in folder.iterdir()):
                return ["d3dx9_24"]
    return []


def build_environment(
    opts: dict,
    prefix: Path,
    log_dir: Path,
    runtime: Path,
    info: game.GameInfo,
    *,
    linked_dlls: list[str],
    load_recorder_dll: bool,
    synced_refresh: bool,
    refresh_hz: int | None,
    host_rotated: bool,
    asio_ring_path: str | None = None,
    record_frames: str | None = None,
    camera_shm_path: str | None = None,
) -> dict[str, str]:
    env = os.environ | {"LC_ALL": GAME_LOCALE}
    env["WINEPREFIX"] = str(prefix)
    env["DXVK_LOG_PATH"] = str(log_dir)
    env.setdefault("WINEDEBUG", "-all")

    # It also makes card reads work under Wine, so SPICE2TUX_ALLOW_YUBIKEY is left for the filter itself to check.
    if pcsc_filter := _pcsc_filter_path(runtime):
        existing = env.get("LD_PRELOAD", "").replace(":", " ").split()
        env["LD_PRELOAD"] = ":".join([pcsc_filter] + [p for p in existing if p != pcsc_filter])

    overrides = ["winemenubuilder.exe=d", "mscoree,mshtml="]
    if opts.get("wine-effects"):
        overrides.insert(0, "dsdmo=b")
    for name in linked_dlls:
        overrides.insert(0, f"{name}=n,b")

    winepath_parts: list[str] = []
    env.pop("SPICE_IIDX_RECORD", None)
    if load_recorder_dll:
        rec_dll = config.runtime_file(runtime, "plugins", "record", "nvEncodeAPI64.dll")
        if rec_dll:
            env["SPICE_IIDX_RECORD"] = "aac" if "iidxnorec" in info.options else "1"
            winepath_parts.append(_wine_path(rec_dll.parent))
            overrides.insert(0, "nvencodeapi64=n,b")

    for plugins_dir in config.runtime_plugin_dirs(runtime):
        winepath_parts.append(_wine_path(plugins_dir))

    if env.get("WINEPATH"):
        winepath_parts.append(env["WINEPATH"])

    if info.model in ("LDJ", "KFC"):
        for root in dict.fromkeys((runtime, config.bundled_runtime_dir())):
            stubs = root / "stubs64"
            if stubs.is_dir():
                winepath_parts.append(_wine_path(stubs))

    if winepath_parts:
        env["WINEPATH"] = ";".join(winepath_parts)

    existing_overrides = env.get("WINEDLLOVERRIDES", "")
    env["WINEDLLOVERRIDES"] = ";".join(filter(None, [*overrides, existing_overrides]))

    alsa_conf = audio.find_alsa_conf(runtime)
    if alsa_conf and info.profile:
        env.setdefault("ALSA_CONFIG_PATH", str(alsa_conf))
        env.setdefault("PIPEWIRE_LATENCY", "128/48000")

    if asio_ring_path:
        env["SPICE_ASIO_RING"] = asio_ring_path
    else:
        env.pop("SPICE_ASIO_RING", None)

    if load_recorder_dll and "iidxnorec" not in info.options and record_frames:
        env["SPICE_RECORD_FRAMES"] = record_frames
    else:
        env.pop("SPICE_RECORD_FRAMES", None)

    if camera_shm_path:
        env["SPICE_CAMERA_SHM"] = camera_shm_path
    else:
        env.pop("SPICE_CAMERA_SHM", None)

    if host_rotated:
        env["SPICE2X_HOST_ORIENTATION"] = "1"
    else:
        env.pop("SPICE2X_HOST_ORIENTATION", None)

    if refresh_hz and "cfg" not in info.options:
        env.setdefault("DXVK_CONFIG", display.dxvk_config(synced_refresh, refresh_hz))

    if opts.get("fps"):
        env["DXVK_HUD"] = "fps"
    return env


def _wineserver(wine: str, env: dict[str, str]) -> str:
    return env.get("WINESERVER") or str(Path(wine).with_name("wineserver"))


def set_controller_mode(wine: str, env: dict[str, str], mode: str, game_dir: Path, log) -> None:
    value = "0" if mode == "raw" else "1"
    sp.run(
        [wine, "reg", "add", r"HKLM\System\CurrentControlSet\Services\winebus",
         "/v", "Map Controllers", "/t", "REG_DWORD", "/d", value, "/f"],
        cwd=game_dir, env=env, stdout=log, stderr=sp.STDOUT, check=True,
    )
    server = _wineserver(wine, env)
    with contextlib.suppress(OSError, sp.SubprocessError):
        sp.run([server, "-w"], env=env, stdout=log, stderr=sp.STDOUT, timeout=6, check=True)


LAST_WINE = ".spice2tux-wine"


def _touch(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.touch()


def finish_idle_wine(wine: str, env: dict[str, str], log) -> None:
    """Let an idle Wine close after the screen turned.

    For a few seconds after its last program closes, Wine doesn't notice screen changes. A game started
    then sees the old layout and can't open its window. A Wine that's in use does notice them.
    """
    with contextlib.suppress(OSError, sp.SubprocessError):
        sp.run([_wineserver(wine, env), "-w"], env=env, stdout=log, stderr=sp.STDOUT, timeout=15)


def finish_previous_wine(wine: str, env: dict[str, str], prefix: Path, log) -> None:
    """Let the last Wine version leave the prefix. A different one can't start while it's still there."""
    try:
        previous = (prefix / LAST_WINE).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        previous = ""
    server = _wineserver(wine, env)
    if previous and previous != wine and os.access(server, os.X_OK):
        print(f"Wine changed from {previous} to {wine}", file=log, flush=True)
        try:
            # Wine can idle for about 15 seconds after its last program closes.
            sp.run([server, "-w"], env=env, stdout=log, stderr=sp.STDOUT, timeout=30)
        except sp.TimeoutExpired:
            raise RuntimeError("Another Windows program is still using this game’s Wine prefix with a different "
                               "Wine version. Close it, then try again.") from None
    prefix.mkdir(mode=0o700, parents=True, exist_ok=True)
    (prefix / LAST_WINE).write_text(wine, encoding="utf-8")


def set_controller_lights(wine: str, env: dict[str, str], prefix: Path, settings: Path, state_dir: Path,
                          game_dir: Path, log) -> None:
    """Have Wine read controllers with lights through hidraw. See lights.py."""
    current = lights.enabled_ids(prefix)
    asked, off = lights.requested(state_dir), lights.turned_off(state_dir)
    wanted = lights.wanted_ids(lights.find(), asked, prefix, settings, off)
    if sorted(wanted) == sorted(current):
        lights.applied(state_dir, wanted)
        return
    key = r"HKLM\System\CurrentControlSet\Services\winebus"
    command = (["add", key, "/v", "EnableHidraw", "/t", "REG_MULTI_SZ", "/d", r"\0".join(wanted), "/f"] if wanted
               else ["delete", key, "/v", "EnableHidraw", "/f"])
    print(f"Controller lights: {', '.join(wanted) or 'off'}", file=log, flush=True)
    result = sp.run([wine, "reg", *command], cwd=game_dir, env=env, stdout=log, stderr=sp.STDOUT, check=False)
    if result.returncode == 0:
        lights.applied(state_dir, wanted)
    # Wine only reads this when it starts.
    server = _wineserver(wine, env)
    with contextlib.suppress(OSError, sp.SubprocessError):
        sp.run([server, "-w"], env=env, stdout=log, stderr=sp.STDOUT, timeout=30)


def share_user_folder(prefix: Path, log) -> None:
    """Proton always runs as "steamuser", so give it the same settings folder that other Wine versions use."""
    users = prefix / "drive_c/users"
    mine, proton = users / pwd.getpwuid(os.getuid()).pw_name, users / "steamuser"
    if mine == proton or mine.is_symlink() or proton.is_symlink():
        return
    if not proton.exists():
        mine.mkdir(parents=True, exist_ok=True)
        proton.symlink_to(mine.name)
    elif not mine.exists():
        mine.symlink_to(proton.name)
    else:
        print(f"Proton and other Wine versions have separate settings in {users}", file=log, flush=True)


def prepare_prefix(wine: str, env: dict[str, str], prefix: Path, default_prefix: Path,
                   profile: str | None, game_dir: Path, controller_mode: str | None, log) -> None:
    if (prefix / "user.reg").is_file():
        if controller_mode:
            set_controller_mode(wine, env, controller_mode, game_dir, log)
        return
    prefix.mkdir(mode=0o700, parents=True, exist_ok=True)
    sp.run([wine, "wineboot", "-u"], env=env, cwd=game_dir, stdout=log, stderr=sp.STDOUT, check=True)
    if profile:
        for key, val in (("Graphics", "x11"), ("Audio", "alsa")):
            sp.run(
                [wine, "reg", "add", r"HKCU\Software\Wine\Drivers", "/v", key,
                 "/t", "REG_SZ", "/d", val, "/f"],
                cwd=game_dir, env=env, stdout=log, stderr=sp.STDOUT, check=True,
            )
    if controller_mode or (profile and prefix == default_prefix):
        set_controller_mode(wine, env, controller_mode or "raw", game_dir, log)


def emulate_display_modes(wine: str, env: dict[str, str], prefix: Path, game_dir: Path, log) -> None:
    """Let Wine scale a fullscreen game instead of changing the monitor's resolution.

    Xwayland can reject the change, which kills the game before its window appears. It can also
    keep the desktop's resolution, and then clicks on the subscreen overlay land in the wrong place.
    """
    with contextlib.suppress(OSError):
        if '"EmulateModeset"' in (prefix / "user.reg").read_text(errors="replace"):
            return  # Already set, or the player's own choice.
    # Set it for the whole prefix: Wine's other processes restore the resolution when the game exits.
    sp.run([wine, "reg", "add", r"HKCU\Software\Wine\X11 Driver", "/v", "EmulateModeset", "/t", "REG_SZ", "/d", "Y", "/f"],
           cwd=game_dir, env=env, stdout=log, stderr=sp.STDOUT, check=False)


def replace_japanese_fonts(wine: str, env: dict[str, str], prefix: Path, log) -> None:
    """Point the Japanese Windows fonts that older games ask for at installed ones. See fonts.py."""
    replacements = fonts.missing_replacements(prefix)
    if not replacements:
        return
    print(f"Japanese fonts: {', '.join(sorted(set(replacements.values())))}", file=log, flush=True)
    try:
        # Wine can always reach drive_c, even if the prefix has no Z: drive.
        with tempfile.NamedTemporaryFile(dir=prefix / "drive_c", prefix="spice2tux-", suffix=".reg") as file:
            file.write(fonts.registry_file(replacements))
            file.flush()
            sp.run([wine, "reg", "import", Path(file.name).name],
                   cwd=prefix / "drive_c", env=env, stdout=log, stderr=sp.STDOUT, check=False)
    except OSError as err:
        print(f"Could not set up Japanese fonts: {err}", file=log, flush=True)


def crashed_while_starting(status: int, log_path: Path) -> bool:
    """Whether spice2x hit its startup race, where hooking DLLs collides with its MIDI scan.

    Wine reports the access violation (0xC0000005) as 5. Later crashes reach spice2x's own handler.
    """
    if status != 5:
        return False
    text = log_path.read_text(errors="replace")
    return "I:hooks::lang: initializing" in text and "I:signal: attached" not in text


@contextlib.contextmanager
def watch_iidx_mode(log_path: Path, *, interval: float = 1, limit: float = 120):
    """Warn once if IIDX starts in a different mode than spice2x is set to."""
    done = threading.Event()

    def watch() -> None:
        deadline = time.monotonic() + limit
        while not done.wait(interval) and time.monotonic() < deadline:
            if problem := diagnostics.iidx_mode_problem(log_path):
                diagnostics.show_warning(problem)
                return

    threading.Thread(target=watch, daemon=True).start()
    try:
        yield
    finally:
        done.set()


@contextlib.contextmanager
def copy_log(log_path: Path, fd: int, *, interval: float = 0.1):
    """Copy the log to a file descriptor as it grows. A slow or closed terminal never holds up the game."""
    done = threading.Event()

    def copy() -> None:
        stopped = False
        with contextlib.suppress(OSError), log_path.open("rb") as log:  # Such as a closed pipe.
            while not stopped:
                stopped = done.wait(interval)  # Read once more after the game closes.
                while chunk := log.read(65536):
                    data = memoryview(chunk)
                    while data:
                        data = data[os.write(fd, data):]

    thread = threading.Thread(target=copy, daemon=True)
    thread.start()
    timeout = None
    try:
        yield
    except BaseException:
        timeout = 0.5  # Being stopped can't wait for a paused terminal.
        raise
    finally:
        done.set()
        thread.join(timeout)


def _has_lib(name: str) -> bool:
    try:
        ctypes.CDLL(name)
        return True
    except OSError:
        return False


def _wine_version(wine_exe: str) -> str:
    return runtime_setup.wine_version(wine_exe)


VIDEO_MODELS = ("KFC", "LDJ", "REC", "XIF", "UJK")


def requires_gstreamer(info: game.GameInfo, arch: str) -> bool:
    # 64-bit games that play videos through Wine's Media Foundation / GStreamer pipeline
    # can lose video playback or crash (such as KFC on animated backgrounds) without it.
    return arch == "x64" and info.model in VIDEO_MODELS and "cfg" not in info.options


def uses_wma_hook(info: game.GameInfo, arch: str, runtime: Path, opts: dict) -> bool:
    """Whether SpiceWMA.dll decodes the game's notes, without Wine or GStreamer."""
    return (
        "cfg" not in info.options
        and info.model == "LDJ"
        and arch == "x64"
        and not opts.get("wine-keysounds")
        and "audiohookdisable" not in info.options
        and config.runtime_file(runtime, "plugins", "SpiceWMA.dll") is not None
    )


def uses_frame_pacing(info: game.GameInfo, arch: str, runtime: Path, opts: dict, synced: bool) -> bool:
    """Whether SpicePacing.dll has the game read the controls later in each frame. It only helps with vsync."""
    return (
        synced
        and info.model in ("LDJ", "KFC", "M39")
        and arch == "x64"
        and not opts.get("no-frame-pacing")
        and os.environ.get("SPICE2TUX_FRAME_PACING") != "0"  # For comparisons.
        and config.runtime_file(runtime, "plugins", "SpicePacing.dll") is not None
    )


def wma_sound(info: game.GameInfo, arch: str, runtime: Path, opts: dict) -> str:
    """Whether the game's songs or notes are WMA files that Wine has to decode, as a checklist status."""
    if "cfg" in info.options:
        return ""
    if info.model in ("KFC", "REC"):
        return "blocking" if arch == "x64" else "recommended"
    # The 32-bit versions have no WMA files.
    if info.model == "LDJ" and arch == "x64" and not uses_wma_hook(info, arch, runtime, opts):
        return "recommended"
    return ""


def _gstreamer_state(ok: bool | None, missing: list[str]) -> str:
    return "available" if ok else f"unknown ({missing[0]})" if ok is None else "missing " + ", ".join(missing)


def _missing_video_detail(ok: bool | None, missing: list[str], *, required: bool) -> str:
    return _missing_gstreamer_detail(
        ok,
        "Install GStreamer for in-game video playback; without it, videos can fail or crash the game."
        if required else "Install GStreamer for in-game H.264 video playback.", missing)


def _missing_gstreamer_detail(ok: bool | None, lead: str, missing: list[str]) -> str:
    if ok is None:
        return f"{lead} ({missing[0]}.)"
    return f"{lead} Missing {', '.join(missing)}."


def check_setup(
    game_dir: Path,
    exe_name: str,
    runtime: Path,
    state_dir: Path,
    info: game.GameInfo,
    wine: str,
    prefix: Path,
    prefix_source: str,
    monitors: dict[str, display.Monitor],
    opts: dict,
    buffers: dict,
) -> tuple[str, bool]:
    report, ok, _ = inspect_setup(game_dir, exe_name, runtime, state_dir, info, wine, prefix,
                                  prefix_source, monitors, opts, buffers, gui=False)
    return report, ok


def _check_dxvk(dxvk: Path, source: str, runtime: Path, old_wine: bool, lines: list[str], notes: list[str],
                checks: diagnostics.SetupChecklist) -> None:
    """Show which DXVK the game uses. The shared one can be updated, or switched back if a game breaks."""
    full = runtime_setup.dxvk_version(dxvk)
    version, newest = full.partition("-")[0], updates.dxvk_release()
    lines.append(f"DXVK              {dxvk} ({source}{', ' + full if full else ''})")
    where = {
        "runtime": "Shared across your games",
        "game folder": "Included in the game folder",
        "Proton/Lutris cache": "Provided by Proton or Lutris",
        "Wine prefix": "Installed in the Wine prefix",
    }.get(source, str(dxvk))
    detail = f"Version {version}. {where}." if version else where
    kept, previous = runtime_setup.previous_dxvk(runtime)
    # DXVK 3 doesn't run on older Wine.
    if (source in ("runtime", "Proton/Lutris cache") and not old_wine
            and runtime_setup.newer_dxvk(full, previous, newest)):
        notes.append(f"DXVK {newest} is out. Run --install-dxvk to update.")
        checks.add("dxvk", "DXVK", "recommended",
                   f"Version {newest} is out, and you have {version}. It’s shared across your games. "
                   "You can go back if one stops working.",
                   action="install-dxvk", action_label="Update DXVK")
    elif kept and source == "runtime":
        other = previous.partition("-")[0]
        newer = runtime_setup.dxvk_numbers(previous) > runtime_setup.dxvk_numbers(full)
        label = f"Use {other} Again" if newer else f"Go Back to {other}" if other not in ("", version) else "Go Back"
        checks.add("dxvk", "DXVK", "ok", f"{detail.removesuffix('.')}. " + (
            f"You went back from {other}." if newer else "If a game stopped working after the update, go back."),
                   action="switch-dxvk", action_label=label)
    else:
        checks.add("dxvk", "DXVK", "ok", detail)


def inspect_setup(
    game_dir: Path,
    exe_name: str,
    runtime: Path,
    state_dir: Path,
    info: game.GameInfo,
    wine: str,
    prefix: Path,
    prefix_source: str,
    monitors: dict[str, display.Monitor],
    opts: dict,
    buffers: dict,
    *,
    gui: bool = True,
) -> tuple[str, bool, diagnostics.SetupChecklist]:
    """Run each probe once and keep CLI instructions out of the web report."""
    distro = diagnostics.detect_distro()
    checks = diagnostics.SetupChecklist(distro.family)

    def hint(topic: str) -> str:
        return "\n      " + diagnostics.install_hint(distro.family, topic)

    lines = [
        f"Game folder       {game_dir}",
        f"spice2x           {game_dir / exe_name}" if gui else f"spice2x exe       {game_dir / exe_name}",
        f"Profile           {info.display_name}",
        f"Wine prefix       {prefix} ({prefix_source})",
        f"Linux runtime     {runtime}",
        f"Logs              {state_dir / 'logs'}",
        "",
    ]
    errors: list[str] = []
    notes: list[str] = []
    stubs, _ = runtime_setup.find_nvidia_stubs(runtime)
    needed_stubs = runtime_setup.missing_nvidia_dlls(info, game_dir, prefix)
    if (info.model == "LDJ" and "cfg" not in info.options
            and config.runtime_file(runtime, "plugins", "record", "nvEncodeAPI64.dll")):
        # The IIDX recorder supplies its own copy. Even -iidxnorec needs its AAC transform.
        needed_stubs = [name for name in needed_stubs if name != "nvEncodeAPI64.dll"]
    missing_stubs = [name for name in needed_stubs if name not in stubs]
    detected = game.detect_game_data(game_dir)
    title = (game.GAMES[info.model].display_name if info.model in game.GAMES
             else detected.title if detected else "This game")
    arch = game.game_arch(game_dir, exe_name)
    # Without DXVK, 64-bit SDVX can't start, and IIDX and NOSTALGIA are missing graphics.
    # Older 32-bit versions are untested.
    needs_dxvk = arch == "x64" and info.model in ("LDJ", "KFC", "M39", "UJK", "PAN", "REC")
    dxvk_name = info.dxvk_dlls[0]
    needs_directx = arch == "x64" and info.model in ("LDJ", "KFC", "PAN")
    # Installing writes the standard name, so it can't replace a renamed executable.
    can_change = detected is not None and detected.spice_exe == exe_name
    if not (game_dir / exe_name).is_file():
        action = None
        if detected:
            advice = f"Detected {detected.title} ({detected.arch})."
            if (game_dir / detected.spice_exe).is_file():
                detail = (f"{detected.title} ({detected.arch}) has {detected.spice_exe}, "
                          f"but the launcher is looking for {exe_name}.")
            else:
                detail = f"Adds {detected.spice_exe} to this folder for {detected.title} ({detected.arch})."
                if missing_stubs:
                    detail += " Also adds the NVIDIA stubs it needs to start."
                action = "install-spice2x"
                advice += " Run --install-spice2x."
            if exe_name != detected.spice_exe:
                advice += f" Launch with --exe {detected.spice_exe}."
        else:
            advice = "Download stock upstream spice2x into the game folder."
            detail = f"Choose a folder with the game’s DLL files or a modules folder. You can also put {exe_name} here."
        errors.append(f"Missing {exe_name} in {game_dir}. {advice}")
        checks.add("spice_exe", "spice2x", "blocking", detail, action=action)
        spice_adds_stubs = action is not None
    elif "scard" in info.options and not runtime_setup.supports_wine(game_dir / exe_name):
        spice_adds_stubs = False
        errors.append(f"This {exe_name} is too old to use a card reader on Linux, and can crash at startup. "
                      + ("Run --install-spice2x to replace it." if can_change else "Replace it with a newer spice2x."))
        checks.add("spice_exe", f"spice2x {runtime_setup.SPICE2X_MIN} or newer", "blocking",
                   "This version crashes on Linux when a card reader is on. " + (
                       f"Updating replaces {exe_name} and spicecfg.exe, and keeps your settings." if can_change else
                       f"Replace {exe_name} with a newer spice2x."),
                   action="install-spice2x" if can_change else None, action_label="Update spice2x")
    elif can_change and (newer := runtime_setup.newer_spice2x(game_dir / exe_name, updates.spice2x_releases())):
        spice_adds_stubs = False
        notes.append(f"spice2x {newer.tag} is out. Run --install-spice2x --spice2x-channel {newer.channel} to update.")
        checks.add("spice_exe", "spice2x", "recommended",
                   f"Version {newer.tag} is out. Updating replaces {exe_name} and spicecfg.exe, and keeps your settings.",
                   action="install-spice2x", action_label="Update spice2x", update=newer.channel)
    else:
        spice_adds_stubs = False
        checks.add("spice_exe", "spice2x", "ok", f"{exe_name} is in the game folder.",
                   action="install-spice2x" if can_change else None, action_label="Change version")

    if name := game.unused_ea3_default(game_dir, info.options):
        detail = f"{name} is missing from the game’s prop folder. Copy it there from prop/defaults."
        notes.append(detail.replace("’", "'"))
        checks.add("ea3_config", "EA3 config", "recommended", detail)
    if paths := game.cabinet_paths(game_dir):
        detail = (f"prop/avs-config.xml uses folders from an arcade cabinet: {', '.join(paths)}. The game can crash at "
                  "startup without them. Change them to folders inside the game, such as ./dev/nvram and ./dev/raw.")
        notes.append(detail)
        checks.add("avs_config", "AVS config", "recommended", detail)

    wine_exe = shutil.which(wine)
    old_wine = False
    if not wine_exe and opts.get("wine"):
        errors.append(f"Cannot find {wine}. Choose another with --wine NAME, or --wine auto. "
                      "See --list-wine." + hint("wine"))
        checks.add("wine", "Wine", "blocking",
                   "The Wine version chosen for this game is missing. Choose another in Advanced.")
    elif not wine_exe:
        errors.append(f"Cannot find {wine}. Install 64-bit Wine 10.1+ or pass --wine PATH." + hint("wine"))
        checks.add("wine", "Wine", "blocking", "Install 64-bit Wine 10.1 or later to run Windows games.", package="wine")
    else:
        ver = _wine_version(wine_exe)
        lines.append(f"Wine              {wine_exe} ({ver})")
        version = runtime_setup.parse_wine_version(ver)
        old_wine = bool(version and version < (10, 1))
        if old_wine:
            notes.append(f"DXVK 3 requires Wine 10.1 or later. Upgrade {ver} or pass --wine PATH to a newer build.")
            checks.add("wine", "Wine", "recommended",
                       f"Upgrade Wine {version[0]}.{version[1]} to 10.1 or later for DXVK 3.")
        else:
            checks.add("wine", "Wine", "ok", f"Version {version[0]}.{version[1]}" if version else wine_exe)

    if diagnostics.has_locale(GAME_LOCALE):
        lines.append(f"Locale            {GAME_LOCALE}")
        checks.add("locale", "English locale", "ok", f"{GAME_LOCALE} keeps fonts right in every language")
    else:
        notes.append(f"The {GAME_LOCALE} locale is missing. Without it, Wine can't open some folders with accents or "
                     "Japanese characters in their name." + hint("locale"))
        checks.add("locale", "English locale", "recommended",
                   f"Reinstall {GAME_LOCALE}. Without it, Wine can’t open some folders with accents or Japanese "
                   "characters in their name.", package="locale")

    dxvk, source = runtime_setup.find_dxvk(game_dir, runtime, dxvk_name, arch=arch)
    if not dxvk and not (game_dir / dxvk_name).exists():
        dxvk, source = runtime_setup.native_dll(prefix, dxvk_name, b"DXVK", arch), "Wine prefix"
    if not _has_lib("libvulkan.so.1"):
        errors.append("Install the 64-bit Vulkan loader and your GPU Vulkan driver." + hint("vulkan"))
        checks.add("vulkan", "Vulkan", "blocking",
                   "Install the 64-bit Vulkan loader and your graphics driver.", package="vulkan")
    elif (driver := diagnostics.check_vulkan_driver()) in ("none", "software"):
        topic = diagnostics.vulkan_driver_topic()
        advice = hint(topic) if topic else ""
        if driver == "none" and (dxvk or needs_dxvk):
            errors.append("No Vulkan driver found for your graphics card, and DXVK needs one." + advice)
            checks.add("vulkan", "Vulkan", "blocking",
                       "Install the Vulkan driver for your graphics card.", package=topic)
        elif driver == "none":
            notes.append("No Vulkan driver found for your graphics card. DXVK won't work without one." + advice)
            checks.add("vulkan", "Vulkan", "recommended",
                       "Install the Vulkan driver for your graphics card. DXVK won’t work without it.", package=topic)
        else:
            notes.append("Vulkan is running on the CPU, so games will be very slow." + advice)
            checks.add("vulkan", "Vulkan", "recommended",
                       "Vulkan is running on your CPU, so games will be very slow. "
                       "Install the driver for your graphics card.", package=topic)
    else:
        checks.add("vulkan", "Vulkan", "ok",
                   "Graphics driver found" if driver == "ok" else "64-bit loader installed")
    if dxvk:
        _check_dxvk(dxvk, source, runtime, old_wine, lines, notes, checks)
    elif (game_dir / dxvk_name).exists():
        (errors if needs_dxvk else notes).append(
            f"Game {dxvk_name} is not a valid {arch} DLL and blocks DXVK overrides from --install-dxvk.")
        checks.add("dxvk", "DXVK", "blocking" if needs_dxvk else "recommended",
                   f"The game’s {dxvk_name} isn’t a valid {'32' if arch == 'x86' else '64'}-bit file, and it’s used instead of shared DXVK. "
                   "Rename or remove it.")
    elif needs_dxvk:
        errors.append(f"{title} needs DXVK. Run --install-dxvk to install it.")
        checks.add("dxvk", "DXVK", "blocking",
                   "Without it, the game may not start or parts of the picture can go missing.",
                   action="install-dxvk")
    else:
        notes.append("No DXVK found. WineD3D will be used. Run --install-dxvk to install DXVK.")
        checks.add("dxvk", "DXVK", "recommended",
                   "Run the game’s graphics through Vulkan instead of Wine’s slower renderer.", action="install-dxvk")

    if info.model == "UJK" and not config.runtime_file(runtime, "plugins", "d3d10warp.dll"):
        errors.append(f"{title} needs Spice2Tux's d3d10warp.dll, because Wine doesn't have one. "
                      "Reinstall Spice2Tux, or run make plugins if you built it yourself.")
        checks.add("d3d10warp", "d3d10warp.dll", "blocking",
                   "The game can’t start without this file, and Wine doesn’t have it. Reinstall Spice2Tux to add it.")
    if info.model == "XIF" and not config.runtime_file(runtime, "plugins", "SpiceXIF.dll"):
        errors.append(f"{title} has no sound without Spice2Tux's SpiceXIF.dll. "
                      "Reinstall Spice2Tux, or run make plugins if you built it yourself.")
        checks.add("xif", "SpiceXIF.dll", "blocking",
                   "The game has no sound without this file. Reinstall Spice2Tux to add it.")
    if info.model == "REC" and not config.runtime_file(runtime, "plugins", "SpiceREC.dll"):
        errors.append(f"{title} crashes when its videos change without Spice2Tux's SpiceREC.dll. "
                      "Reinstall Spice2Tux, or run make plugins if you built it yourself.")
        checks.add("rec", "SpiceREC.dll", "blocking",
                   "The game crashes when its videos change without this file. Reinstall Spice2Tux to add it.")

    video_ok, missing_video = diagnostics.check_gstreamer_h264()
    lines.append("Video (H.264)     " + _gstreamer_state(video_ok, missing_video))
    if not video_ok:
        # Not being able to check doesn't mean that anything is missing, so don't keep anyone from playing.
        required = video_ok is False and requires_gstreamer(info, arch)
        detail = _missing_video_detail(video_ok, missing_video, required=required)
        (errors if required else notes).append(detail + hint("gstreamer"))
        checks.add("gstreamer", "In-game video", "blocking" if required else "recommended",
                   detail, package="gstreamer")
    else:
        checks.add("gstreamer", "In-game video", "ok", "H.264 playback via GStreamer")

    if needs_wma := wma_sound(info, arch, runtime, opts):
        wma_ok, missing_wma = diagnostics.check_gstreamer_wma(pro=info.model != "LDJ")  # LDJ has WMA 2.
        lines.append("Sound (WMA)       " + _gstreamer_state(wma_ok, missing_wma))
        if not wma_ok:
            detail = _missing_gstreamer_detail(
                wma_ok, "Install GStreamer’s plugins for WMA sound; without them, songs and other sounds can be silent.", missing_wma)
            if source := diagnostics.WMA_PRO_SOURCES.get(distro.family) if info.model != "LDJ" else None:
                detail += " " + source
                needs_wma = "recommended"  # The command alone can't fix it, so don't keep anyone from playing.
            if wma_ok is None:
                needs_wma = "recommended"
            (errors if needs_wma == "blocking" else notes).append(detail + hint("gstreamer"))
            checks.add("wma", "Game sound", needs_wma, detail, package="gstreamer")
        else:
            checks.add("wma", "Game sound", "ok", "WMA playback via GStreamer")

    if monitors:
        desc = ", ".join(
            f"{k} ({m.width}x{m.height}" + (f" @ {m.refresh_hz:.0f}Hz)" if m.refresh_hz else ")")
            for k, m in monitors.items()
        )
        lines.append(f"Displays          {desc}")
        panel = opts.get("panel")
        if panel and info.has_subscreen and panel not in list(monitors)[1:]:
            notes.append(f"The touch panel can't use {panel}, because it " +
                         ("is your main monitor." if panel in monitors else "isn't connected.") +
                         (" The next monitor is used instead." if len(monitors) > 1 else ""))
    else:
        notes.append("No XRandR displays detected (Wayland native Wine or missing xrandr).")
    refresh_hz = None if "cfg" in info.options else main_refresh(opts, info)
    orient = None
    if "cfg" not in info.options:
        with contextlib.suppress(ValueError):  # An invalid rotation is reported at launch.
            orient = display.requested_orientation(info.options)
    if refresh_hz:
        lines.append(f"Main screen       {refresh_hz} Hz expected during play")
    if refresh_hz or orient is not None:
        keep = opts.get("keep-refresh")
        tool = display.missing_tool(monitors, orient, None if keep else refresh_hz)
        if not tool and not keep and (sub := sub_refresh(opts, info, monitors)):
            tool = display.missing_tool({sub[0]: monitors[sub[0]]}, None, sub[1])
        if tool:
            notes.append(f"Install {tool} to change the refresh rate or rotate the screen during play." + hint(tool))
            checks.add("display", "Display control", "recommended",
                       "Rotating the screen needs gdctl, which comes with GNOME 48 or later." if tool == "gdctl" else
                       f"Install {tool} so Spice2Tux can set the refresh rate and rotation while you play.",
                       package=tool)
        main_name = next(iter(monitors), None)
        if refresh_hz and main_name and 0 < monitors[main_name].refresh_hz < refresh_hz - 1:
            fastest = display.fastest_rate(main_name)
            if fastest and fastest < refresh_hz - 1:
                detail = (f"Your monitor can’t reach the game’s {refresh_hz} Hz at this resolution. "
                          "If you use a 60 Hz patch, set the screen refresh rate to 60 Hz.")
                notes.append(detail if gui else detail.replace(
                    "set the screen refresh rate to 60 Hz", "add --main-refresh 60"))
                checks.add("refresh", "Monitor refresh rate", "recommended", detail)

    if info.model == "L44" and monitors and "cfg" not in info.options:
        # spice2x can only resize Direct3D games, and Wine has no 768x1360 mode to switch to.
        mon = next(iter(monitors.values()))
        width, height = mon.width, mon.height
        if orient is not None:
            width, height = sorted((width, height), reverse=orient in ("2", "3"))
        if width < 768 or height < 1360:
            detail = "This game always draws at 768x1360, so the bottom buttons are off your screen. "
            notes.append(detail + "Add -autoorientation 0 or 1 to rotate the screen while you play.")
            checks.add("screen_size", "Screen size", "recommended",
                       detail + "Choose a portrait display orientation in the game’s settings.")

    pw_daemon = audio.find_pipewire_daemon(runtime)
    asio_dll = audio.find_asio_dll(runtime)
    audio_mode = opts.get("audio", "auto")
    no_pipewire = False
    if gui and not audio.use_bridge("auto", info.options):
        audio_path = "spice2x audio settings"
        audio_detail = audio_path
    elif not info.profile or (gui and "cfg" in info.options):  # Only known games use the bridge.
        audio_path = "Wine WASAPI"
        audio_detail = audio_path
    elif audio_mode == "wineasio":
        audio_path = audio_detail = "WineASIO"
    elif pw_daemon and asio_dll and audio_mode in ("auto", "pipewire"):
        no_pipewire = not audio.pipewire_available()
        if no_pipewire:
            audio_detail = "Wine WASAPI (PipeWire isn't running)"
        else:
            audio_path = "PipeWire ASIO bridge"
            audio_detail = f"{audio_path} ({pw_daemon})"
    else:
        audio_path = "Wine WASAPI"
        audio_detail = "Wine ALSA/PipeWire WASAPI"
        if not _has_lib("libpipewire-0.3.so.0"):
            audio_detail += " (libpipewire missing)"
    lines.append(f"Audio             {audio_detail}")
    if no_pipewire:
        notes.append("PipeWire isn't running, so games will use Wine's normal audio, which has more delay.")
        checks.add("audio", "Audio", "recommended",
                   "PipeWire isn’t running, so games will use Wine’s normal audio, which has more delay. "
                   "Install or start PipeWire for low-latency audio.")
    else:
        checks.add("audio", "Audio", "ok", audio_path)

    if info.model in ("LDJ", "KFC"):
        if missing_stubs:
            errors.append(f"{title} can't start without {', '.join(missing_stubs)}. Wine doesn't include "
                          "NVIDIA's DLLs on any GPU. Run --install-nvidia-stubs.")
            if not spice_adds_stubs:
                checks.add("nvidia_stubs", "NVIDIA stubs", "blocking",
                           f"{title} can’t start without these files, and Wine doesn’t include them.",
                           action="install-nvidia-stubs")
        elif needed_stubs:
            folders = dict.fromkeys(str(stubs[name].parent) for name in needed_stubs)
            lines.append(f"NVIDIA stubs      {', '.join(needed_stubs)} ({', '.join(folders)})")
            checks.add("nvidia_stubs", "NVIDIA stubs", "ok", "Shared across your games")
    if info.model in ("JDZ", "KDZ", "LDJ", "KFC"):
        dsdmo = _dsdmo_path(runtime, arch)
        lines.append(
            f"DirectSound FX    {dsdmo} (prefix-linked)"
            if dsdmo and not opts.get("wine-effects")
            else "DirectSound FX    Wine built-in"
        )
    if info.model == "LDJ":
        wma = config.runtime_file(runtime, "plugins", "SpiceWMA.dll")
        lines.append(
            f"IIDX WMA decoder  {wma} " + ("(automatic)" if gui else "(auto -k SpiceWMA.dll)")
            if wma and not opts.get("wine-keysounds")
            else "IIDX WMA decoder  Wine built-in"
        )
        if "iidxtdjcamhook" in info.options:
            cam_dll = config.runtime_file(runtime, "plugins", "SpiceCamera.dll")
            cam_bin = camera.find_camera_daemon(runtime)
            if cam_dll and cam_bin:
                lines.append(f"IIDX camera hook  {cam_dll} " + ("(automatic)" if gui else "(auto -k SpiceCamera.dll)"))
            else:
                notes.append("IIDX Cam Hook is on, but SpiceCamera.dll or spice2tux-camera is missing. Run `make plugins`.")
    gpu_profile = resolve_gpu_profile(opts, state_dir)
    if gpu_profile in ("standard", "peak"):
        lines.append(f"AMDGPU clocks     {gpu_profile}" + ("" if gui else " (saved or --gpu-profile)"))

    if buffers:
        buf_summary = ", ".join(f"{b.label} {b.requested}f" for b in buffers.values())
        lines.append(f"Audio buffers     {buf_summary}")
    if recent := audio_health.sessions(state_dir):
        lines.append(f"Last session      {recent[0].details()}")

    if {info.profile, info.model} & {"LDJ", "KFC", "PAN"}:
        dx_found = directx.available(game_dir, runtime / "directx", opts.get("dx-redist"), arch)
        needed_libs = [lib for lib in directx.LIBS
                       if not runtime_setup.native_dll(prefix, f"{lib}.dll", arch=arch)]
        missing = [f"{lib}.dll" for lib in needed_libs if lib not in dx_found]
        has_cabs = any(dx_found[lib].suffix.lower() == ".cab" for lib in needed_libs if lib in dx_found)
        if missing:
            (errors if needs_directx else notes).append(
                "DirectX June 2010 missing for Live2D/shaders: " + ", ".join(missing)
                + ". Run --install-directx to install.")
        elif has_cabs:
            lines.append("DirectX Jun2010   cabinets found")
        else:
            lines.append("DirectX Jun2010   available")
        if (missing or has_cabs) and not (shutil.which("cabextract") or shutil.which("bsdtar")):
            (errors if needs_directx else notes).append(
                "DirectX cabinet extraction needs cabextract or bsdtar." + hint("cabextract"))
            checks.add("directx", "DirectX June 2010", "blocking" if needs_directx else "recommended",
                       "Install cabextract or bsdtar to unpack DirectX.", package="cabextract")
        elif missing:
            checks.add("directx", "DirectX June 2010", "blocking" if needs_directx else "recommended",
                       f"{title} can’t start without it." if info.model == "PAN" else
                       "Without it, Live2D animations and shader effects can break.", action="install-directx")
        else:
            checks.add("directx", "DirectX June 2010", "ok", "Live2D animations and shader effects")

    if directx.needs_xact(info, game_dir, arch) and not runtime_setup.native_dll(prefix, "xactengine2_10.dll"):
        reason = f"{title} can’t start without the 64-bit XACT sound engine, and its com folder doesn’t have it."
        source = directx.available(game_dir, runtime / "directx", opts.get("dx-redist"), xact=True).get("xactengine2_10")
        if source is None:
            errors.append("64-bit xactengine2_10.dll missing from com/. Run --install-directx to install.")
            checks.add("directx", "DirectX June 2010", "blocking", reason, action="install-directx")
        elif source.suffix == ".cab" and not (shutil.which("cabextract") or shutil.which("bsdtar")):
            errors.append("DirectX cabinet extraction needs cabextract or bsdtar." + hint("cabextract"))
            checks.add("directx", "DirectX June 2010", "blocking",
                       f"{reason} Install cabextract or bsdtar to unpack it.", package="cabextract")
        else:
            lines.append("XACT sound        64-bit, from DirectX June 2010")
            checks.add("directx", "DirectX June 2010", "ok", "64-bit XACT sound engine")

    if lavfilters.needed(info, arch):
        if lavfilters.find(runtime) or lavfilters.ready(prefix):
            lines.append("LAV Filters       available")
            checks.add("lavfilters", "LAV Filters", "ok", "Videos play inside the game")
        else:
            errors.append("LAV Filters is missing, so videos open in a separate window instead of in the game. "
                          "Run --install-lavfilters to install it.")
            checks.add("lavfilters", "LAV Filters", "blocking",
                       "Without it, videos open in a separate window instead of in the game.",
                       action="install-lavfilters")

    sc = pcsc.inspect(filter_available=_pcsc_filter_path(runtime) is not None)
    missing_pcscd = not sc.socket_present and not shutil.which("pcscd")
    checks.card_reader(sc, "scard" in info.options, missing_pcscd)
    if sc.pn533_conflict:
        notes.append("ACR122U is bound to pn533_usb. Blacklist and unload the conflicting NFC drivers.")
    if sc.acr122u_missing_acsccid:
        notes.append("ACR122U detected without the acsccid driver; FeliCa reads may fail with generic ccid." + hint("acsccid"))
    if sc.socket_present:
        readers = ", ".join(sc.readers) or "pcscd running, no usable readers"
        if sc.ignored_readers:
            readers += f" (ignored: {', '.join(sc.ignored_readers)})"
        lines.append("PC/SC readers     " + readers)
    else:
        lines.append(f"PC/SC             system pcscd not active ({sc.socket_path})"
                     + ("" if gui else "; optional for -scard"))
        if missing_pcscd:
            notes.append("For card readers, install pcscd and the CCID driver." + hint("pcsc"))
    if diagnostics.card_reader_fix_commands(sc):
        notes.append("Run spice2tux --fix-card-reader to configure PC/SC for -scard.")
    if diagnostics.pcscd_needs_starting(sc):
        notes.append("On Void, enable the pcscd service with runit." if distro.family == "void"
                     else "For card readers, start your system's pcscd service.")

    controllers = lights.find()
    asked, off = lights.requested(state_dir), lights.turned_off(state_dir)
    settings = game.spicecfg_path(game_dir, prefix, info.options.get("cfgpath"))
    checks.controller_lights(controllers, asked, prefix, settings, off)
    for controller in controllers:
        state = ("blocked by Linux permissions" if not controller.accessible
                 else "off until its controls are set up again"
                 if controller.id not in asked and lights.loses_controls(controller, prefix, settings, off) else "ready")
        lines.append(f"Controller lights {controller.name} ({controller.id}): {state}")
    if any(item["id"] == "controller_lights" and item["status"] != "ok" for item in checks.items):
        notes.append("Run `spice2tux fix-lights` to use your controller's lights.")

    for flag, label in hooks.LABELS.items():
        if script := opts.get(flag):
            try:
                script = hooks.format_command(*hooks.validate_command(script, label))
            except (OSError, RuntimeError, ValueError) as err:
                errors.append(str(err))
                checks.add(flag.replace("-", "_"), label, "blocking", str(err))
            lines.append(f"{label:<17} {script}")

    if info.ea3_service_url:
        detail = ""
        if not has_server_option(info):
            if opts.get("guest"):
                detail = " (not used in guest mode)"
            elif not gui:
                detail = " (not overridden unless --guest or -url)"
        lines.append("EA3 service URL   configured in prop/" + detail)

    if gui:
        lines.append("")
        lines.extend(f"{item['label']}: {item['detail']}" for item in checks.items if item["status"] != "ok")
        lines.append(checks.summary)
        return "\n".join(lines), not errors, checks
    if errors or notes:
        lines.append("")
    lines.extend("Fix   " + e for e in errors)
    lines.extend("Note  " + n for n in notes)
    lines.append("Setup needs attention." if errors else "Basic checks passed.")
    return "\n".join(lines), not errors, checks


def app_version() -> str:
    root = Path(__file__).resolve().parents[2]
    try:
        ver = (root / "VERSION").read_text(encoding="ascii").strip()
        if ver:
            return ver
    except (OSError, UnicodeError):
        pass
    return "dev"


def run(opts: dict, spice_args: list[str], *, show_log: bool = False) -> int:
    if opts.get("help"):
        from . import commands
        print(commands.help_text(), end="")
        return 0
    if opts.get("version"):
        print(f"spice2tux {app_version()}")
        return 0
    if opts.get("list-games"):
        entries = config.name_games()
        if not entries:
            print("No saved games yet. Use --game DIR --add-game to add one.")
        for entry in entries:
            print(f"{entry.name}\t{entry.path}")
        return 0
    if opts.get("list-wine"):
        runtime = Path(opts["runtime"]).expanduser().resolve() if opts.get("runtime") else config.runtime_dir()
        runners = [r for r in runtime_setup.discover_wine_runners(runtime) if r.runs]
        if not runners:
            print("No Wine or Proton found. Install 64-bit Wine 10.1 or later.")
        automatic, _ = runtime_setup.pick_wine(runners)
        for r in runners:
            mark = "\t(automatic)" if str(r.path) == automatic else ""
            print(f"{r.name}\t{r.version_text}\t{r.source}\t{r.path}{mark}")
        return 0
    if opts.get("fix-card-reader"):
        from . import commands
        return commands.fix_card_reader([])

    game_dir = Path(opts.get("game") or ".").expanduser().resolve()
    if opts.get("game") and not game_dir.is_dir():
        entry = config.find_registered_game(opts["game"]) or config.find_registered_game(str(game_dir))
        if entry:
            game_dir = Path(entry.path).resolve()
    if config.linked_game(game_dir):
        from . import web_gui
        game_dir = web_gui.follow_link(game_dir)
    if opts.get("spice2x-channel") and not opts.get("install-spice2x"):
        raise ValueError("--spice2x-channel needs --install-spice2x")
    components = {"install-dxvk": "dxvk", "install-directx": "directx", "install-lavfilters": "lavfilters",
                  "install-nvidia-stubs": "stubs64"}
    if opts.get("install-spice2x") or any(opts.get(flag) for flag in components):
        runtime = Path(opts["runtime"]).expanduser().resolve() if opts.get("runtime") else config.runtime_dir()
        exe_name = opts.get("exe") or game.default_exe(game_dir)
        if opts.get("game") or opts.get("install-spice2x") or (game_dir / exe_name).is_file():
            for flag, component in components.items():
                if opts.get(flag) and (runtime / component).resolve().is_relative_to(game_dir):
                    raise RuntimeError("Choose a --runtime outside the game folder.")
        if opts.get("install-spice2x"):
            print("Checking game data and installing spice2x...", flush=True)
            result = runtime_setup.install_spice2x(
                game_dir, runtime, include_nvidia_stubs=bool(opts.get("install-nvidia-stubs")),
                channel=opts.get("spice2x-channel"),
            )
            print(f"Installed spice2x {result.tag} for {result.detected.title} at "
                  f"{result.spice_exe_path} and {result.spicecfg_path}")
            if result.tag < runtime_setup.SPICE2X_MIN:
                print(f"Warning: versions before {runtime_setup.SPICE2X_MIN} can crash on Linux when a card reader is on.")
            if result.spice_exe_path.name != exe_name:
                print(f"Launch with --exe {result.spice_exe_path.name}.")
            if result.stubs_installed:
                print(f"Installed NVIDIA stubs at {runtime / 'stubs64'}")
        elif opts.get("install-nvidia-stubs"):
            print("Downloading NVIDIA stubs...", flush=True)
            _, tag = runtime_setup.install_nvidia_stubs(runtime)
            print(f"Installed NVIDIA stubs from spice2x {tag} at {runtime / 'stubs64'}")
        if opts.get("install-dxvk"):
            print("Downloading DXVK...", flush=True)
            dll, tag = runtime_setup.install_dxvk(runtime)
            print(f"Installed DXVK {tag} at {dll}")
        if opts.get("install-directx"):
            print("Downloading and verifying DirectX June 2010...", flush=True)
            installed = runtime_setup.install_directx(runtime)
            print("Installed DirectX June 2010 libraries:", ", ".join(map(str, installed.values())))
        if opts.get("install-lavfilters"):
            print("Downloading LAV Filters...", flush=True)
            print(f"Installed LAV Filters {lavfilters.VERSION} at {runtime_setup.install_lavfilters(runtime)}")
        return 0
    if opts.get("gui") or opts.get("setup"):
        from . import web_gui
        return web_gui.serve_gui(initial_game=game_dir if opts.get("game") else None)
    registering = opts.get("add-game") or opts.get("save-config")
    if registering and not game_dir.is_dir():
        raise RuntimeError(f"Game directory not found: {game_dir}")

    state_dir = config.game_state_dir(game_dir)
    saved = config.load_game_config(state_dir)
    explicit_opts, explicit_args = set(opts), spice_args
    opts = merge_config_opts(saved, opts)
    spice_args = merge_spice_args(saved.extra_spice_args, spice_args)
    exe_name = opts.get("exe") or game.default_exe(game_dir)
    if registering or (game_dir / exe_name).is_file():
        if any(p.resolve().is_relative_to(game_dir) for p in (config.data_root(), state_dir)):
            raise RuntimeError("Set XDG_DATA_HOME outside the game directory")
    runtime = Path(opts["runtime"]).expanduser().resolve() if opts.get("runtime") else config.runtime_dir()
    if opts.get("wine"):
        opts["wine"] = "" if opts["wine"] == "auto" else runtime_setup.resolve_wine_name(opts["wine"], runtime)
        if opts.get("save-config") and opts["wine"] and "/" not in opts["wine"] and not shutil.which(opts["wine"]):
            raise RuntimeError(f"Cannot find {opts['wine']}. See --list-wine for the versions on this computer.")
    log_dir = state_dir / "logs"
    if opts.get("wine-prefix") == "auto":
        opts["wine-prefix"] = ""
    prefix, prefix_source = choose_prefix(opts, state_dir)
    if opts.get("save-config") and opts.get("wine-prefix"):
        check_own_prefix(prefix, game_dir)
        opts["wine-prefix"] = str(prefix)
    for flag, label in hooks.LABELS.items():
        if opts.get(flag) == "none":
            opts[flag] = ""
        if opts.get("save-config") and flag in explicit_opts and opts.get(flag):
            opts[flag] = hooks.format_command(*hooks.validate_command(opts[flag], label))
    default_prefix = (state_dir / "prefix").resolve()

    info = game.resolve_game(game_dir, prefix, spice_args, use_profiles=not opts.get("no-profile"))
    if opts.get("create-shortcut") or opts.get("add-to-steam"):
        launcher = Path(__file__).resolve().parents[2] / "bin/spice2tux"
        name = saved.name or (info.display_name if info.model else game_dir.name)
        # Saved flags are added when the game starts. They can be private, and may change later.
        extra_args = ["--", *explicit_args] if explicit_args else []
        if opts.get("create-shortcut"):
            print(shortcuts.create_desktop_shortcut(game_dir, name, launcher, extra_args=extra_args))
        if opts.get("add-to-steam"):
            for path in shortcuts.add_to_steam(game_dir, name, launcher, extra_args=extra_args):
                print(path)
        return 0

    buffers = config.buffer_prefs(state_dir, info.profile, opts)
    if opts.get("save-config"):
        for key in vars(saved):
            flag = key.replace("_", "-")
            if flag in opts:
                setattr(saved, key, opts[flag])
        saved.extra_spice_args = spice_args
        path = config.save_game_config(state_dir, saved)
        for pref in buffers.values():
            if pref.override:
                pref.save(pref.override)
        audio_health.settings_changed(state_dir, info.profile, saved)
        print(f"Saved game configuration to {path}")
    if registering:
        config.register_game(game_dir, saved.name, info.model, info.profile)
        print(f"Registered game: {game_dir}")
        if not opts.get("save-config") or not opts.get("check"):
            return 0

    def auto_register() -> None:
        if not registering:
            try:
                config.register_game(game_dir, saved.name, info.model, info.profile)
            except OSError as err:
                print(f"Could not update saved games: {err}", file=sys.stderr)

    wine, _ = runtime_setup.select_wine(opts.get("wine") or os.environ.get("SPICE2X_WINE"), runtime)
    monitors = display.list_monitors()

    if opts.get("check") or opts.get("diagnostics"):
        report, ok = check_setup(
            game_dir, exe_name, runtime, state_dir, info, wine, prefix, prefix_source, monitors, opts, buffers
        )
        if opts.get("diagnostics"):
            print(diagnostics.build_support_report(report, logs.log_path(state_dir),
                                                   failed_log=logs.last_failed(state_dir),
                                                   private=privacy.configured(info)))
            return 0
        if ok and (game_dir / exe_name).is_file():
            auto_register()
        print(report)
        return 0 if ok else 1

    if not (game_dir / exe_name).is_file():
        raise RuntimeError(f"Missing {exe_name} in {game_dir}")

    # A buffer chosen with Try Once. One given on the command line still wins.
    trial = ""
    if ("cfg" not in info.options and explicit_opts.isdisjoint({"audio-preset", "pw-quantum", "asio-buffer"})
            and opts.get("audio", "auto") in ("auto", "pipewire") and audio.use_bridge("auto", info.options)):
        trial = audio_health.next_preset(state_dir, info.profile, saved)
        if trial:
            buffers = config.buffer_prefs(state_dir, info.profile, opts | {"audio-preset": trial})
    resolved_wine = shutil.which(wine)
    if not resolved_wine:
        raise RuntimeError(f"Cannot find Wine executable: {wine}. See --list-wine.")
    wine = os.path.abspath(resolved_wine)

    # Check both scripts first, so a wrong post-exit path can't leave the pre-launch script's changes in place.
    scripts: dict[str, tuple[Path, list[str]]] = {}
    if "cfg" not in info.options:
        for flag, label in hooks.LABELS.items():
            if opts.get(flag):
                try:
                    scripts[flag] = hooks.validate_command(opts[flag], label)
                except ValueError as err:
                    raise RuntimeError(str(err)) from None

    state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    log_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    log_path = logs.log_path(state_dir, "cfg" if "cfg" in info.options else "play")

    rc = post_rc = 0
    post_error = ""
    game_rc: int | None = None  # Stays None if the game never ran.

    def run_script(phase: str) -> int:
        script, args = scripts[phase]
        name = saved.name or game.default_name(game_dir, info.model, game.date_code(game_dir, prefix, info.options))
        return hooks.run_script(script, args=args, phase=phase, game_dir=game_dir, model=info.model, log=log,
                                game_name=name, exit_code=game_rc)

    def run_post_exit() -> None:
        nonlocal post_rc, post_error
        try:
            post_rc = run_script("post-exit")
        except (OSError, sp.SubprocessError) as err:
            post_rc = 1
            post_error = f"Could not run post-exit script: {err}"
            print(post_error, file=log, flush=True)
            if rc or sys.exc_info()[0] is not None:
                print(post_error, file=sys.stderr, flush=True)

    def finish_log(_type, err, _traceback) -> None:
        # Being stopped raises SystemExit, which isn't a failure.
        failed = isinstance(err, Exception)
        with contextlib.suppress(OSError):
            if failed:
                print(f"spice2tux: {err}", file=log, flush=True)
            if failed or rc or post_rc:
                logs.keep_failed(log_path)

    # The output finishes last, so a paused terminal can't delay restoring the display or keep the game locked.
    with contextlib.ExitStack() as output, contextlib.ExitStack() as stack:
        lock_file = stack.enter_context((state_dir / "launch.lock").open("a"))
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f"spice2x is already running for {game_dir}") from None

        logs.rotate(log_path)
        log = stack.enter_context(log_path.open("w"))
        stack.push(finish_log)
        if show_log and sys.stdout:  # There's none if it was closed, as in `>&-`.
            sys.stdout.flush()
            output.enter_context(copy_log(log_path, sys.stdout.fileno()))
        print(f"Game folder: {game_dir} ({info.display_name})", file=log, flush=True)
        print(f"Wine prefix: {prefix}", file=log, flush=True)

        if "cfg" in info.options:
            try:
                setups.prune(state_dir, setups.back_up(game_dir, state_dir, "spicecfg"))
            except (OSError, RuntimeError, ValueError) as err:
                print(f"Could not back up this setup: {err}", file=log, flush=True)

        if "pre-launch" in scripts:
            if status := run_script("pre-launch"):
                raise RuntimeError(f"Pre-launch script exited with status {status}.")
            monitors = display.list_monitors() or monitors  # The script may have changed them.
        if "post-exit" in scripts:
            # Everything set up after this is undone before the script runs, even if the launch fails or is stopped.
            stack.callback(run_post_exit)

        # Prepare prefix first so system32 exists for non-destructive DLL symlinking.
        boot_env = os.environ | {"LC_ALL": GAME_LOCALE}
        boot_env["WINEPREFIX"] = str(prefix)
        boot_env.setdefault("WINEDEBUG", "-all")
        boot_env["WINEDLLOVERRIDES"] = "winemenubuilder.exe=d;mscoree,mshtml="
        if prefix != default_prefix and not (prefix / "drive_c").is_dir():
            check_own_prefix(prefix, game_dir)
        finish_previous_wine(wine, boot_env, prefix, log)
        share_user_folder(prefix, log)
        prepare_prefix(wine, boot_env, prefix, default_prefix,
                       info.profile or (info.model if info.model in game.GAMES else None),
                       game_dir, opts.get("controller-mode"), log)
        set_controller_lights(wine, boot_env, prefix, game.spicecfg_path(game_dir, prefix, info.options.get("cfgpath")),
                              state_dir, game_dir, log)
        windowed = "w" in info.options
        if not windowed and "cfg" not in info.options:
            emulate_display_modes(wine, boot_env, prefix, game_dir, log)
        arch = game.game_arch(game_dir, exe_name)
        # 64-bit LDJ names one of these fonts too, but also asks for a Japanese character set, so its text already works.
        if arch == "x86":
            replace_japanese_fonts(wine, boot_env, prefix, log)

        # Collect Linux-only DLL overlays strictly inside prefix/runtime (never touch game_dir).
        prefix_dlls: dict[str, Path] = {}
        for name in info.dxvk_dlls:
            dxvk, _ = runtime_setup.find_dxvk(game_dir, runtime, name, arch=arch)
            if dxvk and not (game_dir / name).exists():
                prefix_dlls[name.removesuffix(".dll")] = dxvk
            elif not dxvk:
                _restore_missing_dll(prefix, name, arch)
        dsdmo = _dsdmo_path(runtime, arch)
        if not opts.get("wine-effects") and dsdmo:
            prefix_dlls["dsdmo"] = dsdmo
        if info.model == "UJK" and (warp := config.runtime_file(runtime, "plugins", "d3d10warp.dll")):
            prefix_dlls["d3d10warp"] = warp
        if info.model in ("LDJ", "KFC", "PAN"):
            dx = directx.prepare(game_dir, runtime / "directx", opts.get("dx-redist"), log, arch)
            for lib_name, dll_path in dx.items():
                if dll_path.parent != game_dir:
                    prefix_dlls[lib_name] = dll_path
        if directx.needs_xact(info, game_dir, arch) and not runtime_setup.native_dll(prefix, "xactengine2_10.dll"):
            for dll_path in directx.prepare(game_dir, runtime / "directx", opts.get("dx-redist"), log, xact=True).values():
                directx.register_xact(wine, boot_env, dll_path, log)
        if lavfilters.needed(info, arch) and (folder := lavfilters.find(runtime)):
            lavfilters.register(wine, boot_env, prefix, folder, log)
        # Only the TDJ DLL can record. The LDJ one doesn't load the encoder, even with a patch that forces TDJ mode.
        load_recorder_dll = (info.model == "LDJ" and arch == "x64"
                             and "cfg" not in info.options
                             and "nvencodeapi64.dll" in game.imported_dlls(info.modules_dir / game.GAMES["LDJ"].dll))
        if load_recorder_dll and any(p.name.casefold() == "nvencodeapi64.dll" for p in game_dir.iterdir() if p.is_file()):
            load_recorder_dll = False
        rec_dll = config.runtime_file(runtime, "plugins", "record", "nvEncodeAPI64.dll")
        # Proton-based Wine has disabled NVIDIA DLLs in system32 that hide ours on WINEPATH.
        # Their names can be lowercase, so replace the file that's there instead of adding another.
        stubs, _ = runtime_setup.find_nvidia_stubs(runtime)
        sys32 = prefix / "drive_c/windows/system32"
        existing = {p.name.casefold(): p for p in sys32.iterdir()} if sys32.is_dir() else {}
        for name in runtime_setup.missing_nvidia_dlls(info, game_dir, prefix):
            use_recorder = name == "nvEncodeAPI64.dll" and load_recorder_dll and rec_dll
            source = rec_dll if use_recorder else stubs.get(name)
            entry = existing.get(name.casefold())
            if source and entry:
                prefix_dlls[entry.stem] = source
        linked = _link_prefix_dlls(prefix, prefix_dlls, log, arch)

        tuned = bool(info.profile) and "cfg" not in info.options
        host_rotated = False
        refresh_hz = None if "cfg" in info.options else main_refresh(opts, info)
        request_refresh = bool(refresh_hz) and not opts.get("keep-refresh")
        orient = None if "cfg" in info.options else display.requested_orientation(info.options)
        turned_back = config.data_root() / "display-turned-back"
        with contextlib.suppress(OSError):
            if time.time() - turned_back.stat().st_mtime < 15:  # The last game's screen only just turned back.
                finish_idle_wine(wine, boot_env, log)
        scaled = "cfg" not in info.options and display.scaled_xwayland()
        if orient is not None or request_refresh or scaled:
            owns_display = stack.enter_context(display.claim(config.data_root() / "display.lock", log))
            request_refresh = request_refresh and owns_display
            if owns_display and (orient is not None or scaled):
                before = monitors
                turned = contextlib.ExitStack()
                stack.push(turned)
                if scaled:
                    monitors = stack.enter_context(display.unscaled_xwayland(monitors, display.list_monitors, log))
                if orient is not None:
                    monitors, host_rotated = stack.enter_context(
                        display.temporary_orientation(monitors, orient, display.list_monitors, log)
                    )
                if monitors != before:
                    turned.callback(_touch, turned_back)  # Runs after the screen is back.
                    finish_idle_wine(wine, boot_env, log)
            if orient is not None:
                # spice2x mustn't turn a screen another game is using. Wine also can't rotate one
                # whose modes it emulates or one on Wayland, and spice2x stops if it asks.
                host_rotated = (host_rotated or not owns_display or not info.profile
                                or bool(os.getenv("WAYLAND_DISPLAY")))

        synced_refresh = bool(refresh_hz) and stack.enter_context(
            display.temporary_refresh(monitors, request_refresh, log=log, hz=refresh_hz)
        )
        if request_refresh:
            if sub := sub_refresh(opts, info, monitors):
                stack.enter_context(display.temporary_refresh(monitors, True, log=log, hz=sub[1], name=sub[0]))
            monitors = display.list_monitors() or monitors

        gpu_profile = resolve_gpu_profile(opts, state_dir)
        if tuned and gpu_profile in ("standard", "peak"):
            try:
                stack.enter_context(amdgpu.hold_pstate(gpu_profile, log))
            except (OSError, AttributeError, RuntimeError) as err:
                print(f"AMDGPU: {err}; continuing with default clocks.", file=log, flush=True)

        if "cfg" not in info.options:
            stack.enter_context(inhibit.inhibit_idle(f"Playing {info.display_name}", log=log))

        # Optional PipeWire ASIO bridge or WineASIO (talks to unmodified spice64.exe via standard ASIO flags).
        audio_mode = opts.get("audio", "auto")
        asio_driver: str | None = None
        asio_ring_path: str | None = None
        use_wasapi_shared = False
        audio_monitor = audio_health.Monitor()
        audio_error = ""
        audio_size = (0, 0)
        audio_started = float("inf")  # Until the game starts.

        def finish_audio() -> None:
            if time.monotonic() - audio_started < audio_health.MIN_SESSION:
                return
            counts = audio_monitor.counts()
            reason = ""
            if asio_ring_path and counts:
                backend = audio_health.PIPEWIRE
            elif asio_ring_path:
                backend, reason = "Not PipeWire", "the game didn’t use the PipeWire bridge"
            elif asio_driver:
                backend = asio_driver
            elif not audio.use_bridge("auto", info.options):
                backend = "spice2x audio settings"
            else:
                backend, reason = "Wine WASAPI", audio_error
            preset = trial or (opts.get("audio-preset", "") if "audio-preset" in explicit_opts else "")
            session = audio_health.Session(
                time.time(), backend, reason, *audio_size, **counts, trial="" if preset == saved.audio_preset else preset)
            with contextlib.suppress(OSError):
                print(f"Audio: {session.details()}", file=log, flush=True)
                for name, events in (("Dropouts", audio_monitor.events), ("USB sound card gaps", audio_monitor.gaps)):
                    if events:
                        print(f"{name} at {audio_monitor.times(events)}", file=log, flush=True)
                once = audio_size != audio_health.saved_size(state_dir, info.profile, saved)
                if audio_health.record(state_dir, session, once=once):
                    print("The USB sound card ran dry too often, so it gets a longer queue from now on, with a few "
                          "milliseconds more delay. To try the short one again, choose another buffer and then go back.",
                          file=log, flush=True)

        if tuned:
            stack.callback(finish_audio)  # Runs once the bridge has stopped.
        if tuned and audio.use_bridge(audio_mode, info.options):
            if audio_mode == "wineasio":
                asio_driver = "WineASIO"
            else:
                pw_bin = audio.find_pipewire_daemon(runtime)
                asio_dll = audio.find_asio_dll(runtime)
                audio_error = "the PipeWire bridge isn’t available"
                if pw_bin and asio_dll and arch == "x64" and (audio_mode == "pipewire" or info.profile in ("LDJ", "KFC", "M39")):
                    audio_error = "PipeWire didn’t start"
                    if audio.register_asio_dll(wine, boot_env, asio_dll, log):
                        block = (
                            buffers["asio-buffer"].requested
                            if "asio-buffer" in buffers
                            else config.ASIO_DEFAULTS.get(info.profile or "", "64")
                        )
                        quantum = buffers["pw-quantum"].requested
                        rate = game.GAMES[info.profile].default_rate if info.profile in game.GAMES else 44100
                        audio_size = int(quantum), int(block)
                        node_name = f"spice2x.{(info.profile or 'audio').lower()}"
                        try:
                            asio_ring_path = stack.enter_context(
                                audio.run_pipewire_daemon(
                                    pw_bin,
                                    quantum=quantum,
                                    block=block,
                                    rate=rate,
                                    node_name=node_name,
                                    label=info.display_name,
                                    measure_delay=(info.profile == "LDJ"),
                                    monitor=audio_monitor,
                                    queues=audio_health.queues(state_dir, audio_size),
                                    log=log,
                                )
                            )
                            asio_driver = "Spice2x PipeWire"
                        except (OSError, RuntimeError) as err:
                            print(f"PipeWire ASIO: {err}; falling back to WASAPI.", file=log, flush=True)
                if asio_driver is None:
                    use_wasapi_shared = True

        record_frames: str | None = None
        if (load_recorder_dll and rec_dll and "iidxnorec" not in info.options
                and (encoder := recorder.find_encoder(runtime))):
            try:
                record_frames = stack.enter_context(recorder.run_encoder(encoder, log))
            except (OSError, RuntimeError) as err:
                print(f"Play Video: {err}; recording with the CPU.", file=log, flush=True)

        camera_shm_path: str | None = None
        inject_camera = (
            "cfg" not in info.options
            and info.model == "LDJ"
            and arch == "x64"
            and "iidxtdjcamhook" in info.options
            and config.runtime_file(runtime, "plugins", "SpiceCamera.dll") is not None
        )
        if inject_camera:
            if cam_bin := camera.find_camera_daemon(runtime):
                try:
                    camera_shm_path = stack.enter_context(camera.run_camera_daemon(cam_bin, log))
                except (OSError, RuntimeError) as err:
                    print(f"Camera hook: {err}; continuing without SpiceCamera.dll.", file=log, flush=True)
                    inject_camera = False
            else:
                inject_camera = False

        inject_wma = uses_wma_hook(info, arch, runtime, opts)

        # At desktop size TDJ can sync the main display and present the touchscreen independently.
        fullscreen_resolution = tdj_fullscreen_resolution(info, monitors) if synced_refresh else None
        # Vsync runs slow while Wine scales a full screen game (58 FPS instead of 60 or 120).
        synced = synced_refresh and (windowed or fullscreen_resolution is not None)
        env = build_environment(
            opts, prefix, log_dir, runtime, info,
            linked_dlls=[*linked, *_game_d3dx9_24(info, game_dir, arch)],
            load_recorder_dll=load_recorder_dll,
            synced_refresh=synced,
            refresh_hz=refresh_hz,
            host_rotated=host_rotated,
            asio_ring_path=asio_ring_path,
            record_frames=record_frames,
            camera_shm_path=camera_shm_path,
        )
        final_args = build_spice_args(
            spice_args, info, monitors,
            panel=opts.get("panel"),
            fullscreen_resolution=fullscreen_resolution,
            asio_driver=asio_driver,
            use_wasapi_shared=use_wasapi_shared,
            guest_fallback=bool(opts.get("guest")),
            host_rotated=host_rotated,
            inject_wma_hook=inject_wma,
            inject_camera_hook=inject_camera,
            inject_xif_fixes=config.runtime_file(runtime, "plugins", "SpiceXIF.dll") is not None,
            inject_rec_fixes=config.runtime_file(runtime, "plugins", "SpiceREC.dll") is not None,
            inject_sub_touch=arch == "x64" and config.runtime_file(runtime, "plugins", "SpiceTouch.dll") is not None,
            inject_frame_pacing=uses_frame_pacing(info, arch, runtime, opts, synced),
        )
        env["SPICE_TOUCH_MONITORS"] = "" if windowed or not info.has_subscreen else touch_monitors(monitors)
        env["SPICE_SCREEN_RATE"] = str(refresh_hz) if synced else ""  # SpicePacing.dll needs it for M39 and KFC.
        cmd = [wine, exe_name, *final_args]
        print("Launching:", " ".join(privacy.mask_args(cmd)), file=log, flush=True)

        if info.model == "LDJ" and "cfg" not in info.options:
            stack.enter_context(watch_iidx_mode(log_path))
        stack.enter_context(display.place_windows(exe_name, *window_monitors(
            info, monitors, opts.get("panel"), final_args), game="cfg" not in info.options))
        audio_started = time.monotonic()
        for attempts_left in (2, 1, 0):
            rc = 0
            proc = sp.Popen(cmd, cwd=game_dir, env=env, stdout=log, stderr=sp.STDOUT)
            try:
                auto_register()
                rc = proc.wait()
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=6)
                    except sp.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                game_rc = proc.returncode
            if not attempts_left or not crashed_while_starting(rc, log_path):
                break
            print("spice2x crashed while starting; trying again.", file=log, flush=True)

    if rc:
        message = f"spice2x exited with status {rc}."
        print(f"{message} See {log_path}", file=sys.stderr)
        diagnostics.show_error_dialog("Spice2Tux", message, log_path)
    elif post_rc:
        message = post_error or f"Post-exit script exited with status {post_rc}."
        print(f"{message} See {log_path}", file=sys.stderr)
        diagnostics.show_error_dialog("Spice2Tux", message, log_path)
        rc = post_rc
    return rc if rc >= 0 else 128 - rc


_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)


def _on_signal(signum, _frame):
    # Closing a terminal sends more than one. Another one must not interrupt restoring the display.
    # Unlike SIG_IGN, programs started from here don't inherit this.
    for sig in _SIGNALS:
        signal.signal(sig, lambda *_: None)
    raise SystemExit(128 + signum)


def main(argv: list[str] | None = None) -> int:
    for sig in _SIGNALS:
        signal.signal(sig, _on_signal)
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        if os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY"):
            from . import web_gui
            return web_gui.serve_gui()
        argv = ["help"]
    if argv == ["-h"]:
        argv = ["help"]
    if argv[0] == "--uninstall":
        argv = ["uninstall", *argv[1:]]
    if not argv[0].startswith("-"):
        from . import commands
        return commands.main(argv)
    opts, spice_args = parse_cli(argv)
    return run(opts, spice_args)


def entrypoint(argv: list[str] | None = None) -> int:
    try:
        return main(argv)
    except (OSError, ValueError, RuntimeError, sp.SubprocessError) as err:
        message = f"spice2tux: {err}"
        print(message, file=sys.stderr)
        first = (sys.argv[1:] if argv is None else argv)[:1]
        # Shortcuts can start games without a terminal. A script running another command shouldn't wait on a window.
        if not first or first[0].startswith("-") or first[0] in ("play", "configure"):
            diagnostics.show_error_dialog("Spice2Tux", message)
        return 1


if __name__ == "__main__":
    sys.exit(entrypoint())
