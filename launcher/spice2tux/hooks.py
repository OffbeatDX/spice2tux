"""A player's own scripts to run before a game starts and after it exits."""
import os
from pathlib import Path
import shlex
import subprocess as sp

LABELS = {"pre-launch": "Pre-launch script", "post-exit": "Post-exit script"}


def resolve_script(value: str) -> Path:
    return Path(value).expanduser().resolve()


def validate_script(value: str, label: str = "Script") -> Path:
    path = resolve_script(value)
    if not path.exists():
        raise ValueError(f"Can't find the {label.lower()} {path}.")
    if path.is_dir():
        raise ValueError(f"{path} is a folder, not a script.")
    if not path.is_file():
        raise ValueError(f"{path} isn't a regular file.")
    if not os.access(path, os.X_OK):
        raise ValueError(f"{path} isn't executable. Run: chmod +x {shlex.quote(str(path))}")
    return path


def hook_env(game_dir: Path, game_name: str, model: str, phase: str, *, exit_code: int | None = None) -> dict[str, str]:
    """The player's own environment, without anything set for Wine."""
    env = os.environ | {
        "SPICE2TUX_GAME_DIR": str(game_dir),
        "SPICE2TUX_GAME_NAME": game_name,
        "SPICE2TUX_GAME_MODEL": model,
        "SPICE2TUX_HOOK": phase,
    }
    env.pop("SPICE2TUX_EXIT_CODE", None)
    if phase == "post-exit":
        env["SPICE2TUX_EXIT_CODE"] = "" if exit_code is None else str(exit_code)
    return env


def run_script(path: Path, *, phase: str, game_dir: Path, game_name: str, model: str, log,
               exit_code: int | None = None) -> int:
    print(f"Running {phase} script: {path}", file=log, flush=True)
    proc = sp.Popen([str(path)], cwd=game_dir, env=hook_env(game_dir, game_name, model, phase, exit_code=exit_code),
                    stdin=sp.DEVNULL, stdout=log, stderr=sp.STDOUT)
    try:
        proc.wait()
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=6)
            except sp.TimeoutExpired:
                proc.kill()
                proc.wait()
    if proc.returncode:
        print(f"{phase} script exited with status {proc.returncode}", file=log, flush=True)
    return proc.returncode
