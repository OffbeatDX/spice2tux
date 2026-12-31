"""PipeWire bridge daemon and Wine ASIO driver lifecycle."""
import contextlib
import ctypes
import os
from pathlib import Path
import select
import shutil
import struct
import subprocess as sp
import tempfile
import time

from . import audio_health, config


def find_pipewire_daemon(runtime: Path) -> Path | None:
    candidates = [
        runtime / "bin/spice2tux-pipewire",
        config.bundled_runtime_dir() / "bin/spice2tux-pipewire",
        config.install_root() / "out/spice2tux-pipewire",
        shutil.which("spice2tux-pipewire"),
    ]
    for cand in candidates:
        if cand and Path(cand).is_file() and os.access(cand, os.X_OK):
            return Path(cand)
    return None


def pipewire_available() -> bool:
    """Whether the bridge can load libpipewire and find a PipeWire socket."""
    try:
        ctypes.CDLL("libpipewire-0.3.so.0")
    except OSError:
        return False
    if os.getenv("PIPEWIRE_REMOTE"):
        return True  # A custom server. Leave it to the bridge.
    folders = (os.getenv("PIPEWIRE_RUNTIME_DIR"), os.getenv("XDG_RUNTIME_DIR"), "/run/pipewire")
    return any((Path(folder) / "pipewire-0").is_socket() for folder in folders if folder)


def find_asio_dll(runtime: Path) -> Path | None:
    candidates = [
        runtime / "plugins/SpicePipeWireASIO.dll",
        config.bundled_runtime_dir() / "plugins/SpicePipeWireASIO.dll",
        config.install_root() / "out/plugins/SpicePipeWireASIO.dll",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def find_alsa_conf(runtime: Path) -> Path | None:
    candidates = [
        runtime / "alsa.conf",
        config.bundled_runtime_dir() / "alsa.conf",
        config.install_root() / "audio/alsa.conf",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def register_asio_dll(wine: str, env: dict[str, str], dll_path: Path, log) -> bool:
    """Idempotently register SpicePipeWireASIO.dll inside the Wine prefix."""
    win_path = "Z:" + str(dll_path.resolve()).replace("/", "\\")
    try:
        res = sp.run(
            [wine, "regsvr32", "/s", win_path],
            env=env, stdout=log, stderr=sp.STDOUT, timeout=20,
        )
    except (OSError, sp.SubprocessError) as err:
        print(f"PipeWire ASIO: {err}", file=log, flush=True)
        return False
    if res.returncode != 0:
        print(f"PipeWire ASIO: regsvr32 failed ({res.returncode})", file=log, flush=True)
        return False
    return True


def use_bridge(audio_mode: str, spice_options: dict[str, str]) -> bool:
    if audio_mode == "wasapi":
        return False
    explicit_conflict = {
        "iidxasio", "sdvxasio", "iidxsounddevice", "audiohookdisable",
        "audiobackend", "audiodummy", "asiodriverid", "asioconvert",
        "wasapishared", "lowlatencysharedaudio", "exclusivebuffer",
        "downmix", "resample",
    }
    return explicit_conflict.isdisjoint(spice_options)


def automatic_backend(profile: str | None, options: dict[str, str], runtime: Path) -> str:
    """What the automatic setting would use right now."""
    if not use_bridge("auto", options):
        return "spice2x’s own settings"
    if profile and find_pipewire_daemon(runtime) and find_asio_dll(runtime) and pipewire_available():
        return "PipeWire ASIO"
    return "WASAPI"


@contextlib.contextmanager
def run_pipewire_daemon(
    daemon_bin: Path,
    *,
    quantum: str,
    block: str,
    rate: int,
    node_name: str,
    label: str,
    measure_delay: bool,
    monitor: audio_health.Monitor,
    queues: dict[int, int],
    log,
):
    """Spawn spice2tux-pipewire backed by a private tmpfs ring and yield its Wine Z: path."""
    with tempfile.TemporaryDirectory(prefix="spice2x-pcm-", dir=os.getenv("XDG_RUNTIME_DIR") or None) as folder:
        ring_path = Path(folder) / "stereo.pcm"
        with ring_path.open("w+b") as ring:
            ring.truncate(65536)
            cmd = [
                str(daemon_bin),
                "--fd", str(ring.fileno()),
                "--quantum", str(quantum),
                "--block", str(block),
                "--rate", str(rate),
                "--latency-rate", "48000",
                "--name", node_name,
                "--label", label,
            ]
            if measure_delay:
                cmd.append("--measure-delay")
            for card, queue in queues.items():
                cmd += ["--usb-queue", f"{card}:{queue}"]
            proc = sp.Popen(cmd, pass_fds=(ring.fileno(),), stdout=sp.PIPE, stderr=log)
            try:
                assert proc.stdout is not None
                if not select.select([proc.stdout], [], [], 3.0)[0] or proc.stdout.readline().strip() != b"ready":
                    raise RuntimeError("PipeWire stream did not reach streaming state")
                time.sleep(0.1)
                callbacks, frames = struct.unpack("<II", os.pread(ring.fileno(), 8, 76))
                if not callbacks or not (0 < frames <= 1024) or proc.poll() is not None:
                    raise RuntimeError(f"PipeWire callbacks stalled or unsupported period ({frames} frames)")
                with monitor.watch(ring.fileno()):
                    yield "Z:" + str(ring_path)
            finally:
                if proc.stdout:
                    proc.stdout.close()
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except sp.TimeoutExpired:
                        proc.kill()
                        proc.wait()
