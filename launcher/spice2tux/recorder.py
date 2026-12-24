"""The helper that encodes IIDX Play Video on the graphics card. Wine programs can't reach its encoder."""
import contextlib
import os
from pathlib import Path
import select
import subprocess as sp
import tempfile

from . import config


def find_encoder(runtime: Path) -> Path | None:
    candidates = [
        runtime / "bin/spice2tux-encoder",
        config.bundled_runtime_dir() / "bin/spice2tux-encoder",
        config.install_root() / "out/spice2tux-encoder",
    ]
    return next((path for path in candidates if path.is_file() and os.access(path, os.X_OK)), None)


@contextlib.contextmanager
def run_encoder(encoder: Path, log):
    """Run spice2tux-encoder and yield the Wine path of the file it shares with nvEncodeAPI64.dll."""
    # Frames go through this file, so it has to be in memory. It only grows while the game records.
    with tempfile.TemporaryDirectory(prefix="spice2x-video-", dir=os.getenv("XDG_RUNTIME_DIR") or None) as folder:
        path = Path(folder) / "frames"
        with path.open("w+b") as frames:
            proc = sp.Popen([str(encoder), "--fd", str(frames.fileno())],
                            pass_fds=(frames.fileno(),), stdout=sp.PIPE, stderr=log)
            try:
                assert proc.stdout is not None
                if not select.select([proc.stdout], [], [], 3.0)[0] or proc.stdout.readline().strip() != b"ready":
                    raise RuntimeError("spice2tux-encoder didn't start")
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
