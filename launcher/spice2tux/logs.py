"""Logs of recent sessions, with Play and Configure kept apart.

launcher.log or configure.log is the newest session, and .1 to .4 are the ones before it.
The last session that failed also gets a .failed name, so later sessions can't push it out.
"""
from __future__ import annotations

import contextlib
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

KEEP = 5
_KINDS = {"play": "launcher", "cfg": "configure"}


@dataclass(frozen=True)
class SavedLog:
    path: Path
    kind: str  # "play" or "cfg", like the launcher's modes.
    failed: bool
    ended: float  # Still moving if the session is running.


def log_path(state_dir: Path, kind: str = "play") -> Path:
    return state_dir / "logs" / f"{_KINDS[kind]}.log"


def _variant(path: Path, name: object) -> Path:
    return path.with_name(f"{path.stem}.{name}.log")


def rotate(path: Path) -> None:
    """Make room for a new session's log. Call this only while holding the game's lock."""
    names = [path, *(_variant(path, number) for number in range(1, KEEP))]
    for older, newer in zip(reversed(names), reversed(names[:-1])):
        with contextlib.suppress(FileNotFoundError):
            newer.replace(older)


def keep_failed(path: Path) -> None:
    """Keep this session's log until another one of its kind fails."""
    failed = _variant(path, "failed")
    failed.unlink(missing_ok=True)
    try:
        os.link(path, failed)  # Takes no space, and shows which numbered log is the same session.
    except OSError:
        shutil.copy2(path, failed)


def saved_logs(state_dir: Path) -> list[SavedLog]:
    """Every saved session once, newest first."""
    found = []
    for kind in _KINDS:
        path = log_path(state_dir, kind)
        failed_id = None
        seen = set()
        for name in ("failed", None, *range(1, KEEP)):
            candidate = _variant(path, name) if name else path
            try:
                info = candidate.stat()
            except OSError:
                continue
            file_id = (info.st_dev, info.st_ino)
            if name == "failed":
                failed_id = file_id
                failed = SavedLog(candidate, kind, True, info.st_mtime)
                continue
            seen.add(file_id)
            found.append(SavedLog(candidate, kind, file_id == failed_id, info.st_mtime))
        if failed_id and failed_id not in seen:
            found.append(failed)
    return sorted(found, key=lambda log: log.ended, reverse=True)


def latest(state_dir: Path) -> Path | None:
    return next((log.path for log in saved_logs(state_dir)), None)


def last_failed(state_dir: Path, kind: str | None = None) -> Path | None:
    return next((log.path for log in saved_logs(state_dir) if log.failed and kind in (None, log.kind)), None)
