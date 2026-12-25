"""The native V4L2 camera helper for LDJ/TDJ -iidxcamhook under Wine."""
import contextlib
import os
from pathlib import Path
import select
import subprocess as sp
import tempfile

from . import config


def find_camera_daemon(runtime: Path) -> Path | None:
    candidates = [
        runtime / "bin/spice2tux-camera",
        config.bundled_runtime_dir() / "bin/spice2tux-camera",
        config.install_root() / "out/spice2tux-camera",
    ]
    return next((path for path in candidates if path.is_file() and os.access(path, os.X_OK)), None)


@contextlib.contextmanager
def run_camera_daemon(daemon: Path, log):
    """Run spice2tux-camera and yield the Wine path of the file it shares with SpiceCamera.dll."""
    # Decoded BGRA frames go through this file, so keep it in tmpfs when available.
    with tempfile.TemporaryDirectory(prefix="spice2x-camera-", dir=os.getenv("XDG_RUNTIME_DIR") or None) as folder:
        path = Path(folder) / "frames"
        with path.open("w+b") as frames:
            proc = sp.Popen([str(daemon), "--fd", str(frames.fileno())],
                            pass_fds=(frames.fileno(),), stdout=sp.PIPE, stderr=log)
            try:
                assert proc.stdout is not None
                if not select.select([proc.stdout], [], [], 3.0)[0] or proc.stdout.readline().strip() != b"ready":
                    raise RuntimeError("spice2tux-camera didn't start")
                yield "Z:" + str(path)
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
