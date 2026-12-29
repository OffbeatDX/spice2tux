"""A player's own scripts to run before a game starts and after it exits."""
import os
from pathlib import Path
import shlex
import subprocess as sp

LABELS = {"pre-launch": "Pre-launch script", "post-exit": "Post-exit script"}


def resolve_script(value: str) -> Path:
    try:
        return Path(value).expanduser().resolve()
    except RuntimeError:  # There's no such user.
        raise ValueError(f"Can't find the home folder in {value}.") from None


def _check_executable(path: Path, label: str) -> Path:
    if not path.exists():
        raise ValueError(f"Can't find the {label.lower()} {path}.")
    if path.is_dir():
        raise ValueError(f"{path} is a folder, not a script.")
    if not path.is_file():
        raise ValueError(f"{path} isn't a regular file.")
    if not os.access(path, os.X_OK):
        raise ValueError(f"{path} isn't executable. Run: chmod +x {shlex.quote(str(path))}")
    return path


def validate_script(value: str, label: str = "Script") -> Path:
    return _check_executable(resolve_script(value), label)


def parse_command(value: str, label: str = "Script") -> tuple[Path, list[str]]:
    """Split a script path and optional launch arguments, without invoking a shell."""
    text = value.strip()
    if not text:
        raise ValueError(f"Enter a path for the {label.lower()}.")
    # Keep unquoted paths with spaces or special characters working when no arguments follow.
    try:
        direct = resolve_script(text)
        if direct.exists():
            return direct, []
    except OSError:
        pass
    try:
        tokens = shlex.split(text)
    except ValueError:
        raise ValueError(f"Check the quotes and backslashes in {label.lower()}.") from None
    if not tokens:
        raise ValueError(f"Enter a path for the {label.lower()}.")
    return resolve_script(tokens[0]), tokens[1:]


def validate_command(value: str, label: str = "Script") -> tuple[Path, list[str]]:
    path, args = parse_command(value, label)
    return _check_executable(path, label), args


def format_command(path: Path, args: list[str] | tuple[str, ...] = ()) -> str:
    # Without arguments, only a path that shlex.split can't read needs quotes.
    return shlex.join([str(path), *args]) if args or any(c in str(path) for c in "'\"\\") else str(path)


def script_path(value: str) -> Path | None:
    """Return the script path without its arguments, or None if the text can't be parsed."""
    try:
        return parse_command(value)[0]
    except (OSError, RuntimeError, ValueError):
        return None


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


def run_script(path: Path, args: list[str] | tuple[str, ...] = (), *, phase: str, game_dir: Path, game_name: str,
               model: str, log, exit_code: int | None = None) -> int:
    cmd = [str(path), *args]
    print(f"Running {phase} script: {shlex.join(cmd) if args else path}", file=log, flush=True)
    proc = sp.Popen(cmd, cwd=game_dir, env=hook_env(game_dir, game_name, model, phase, exit_code=exit_code),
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
