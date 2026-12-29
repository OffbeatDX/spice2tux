"""Whether a newer Spice2Tux, spice2x or DXVK is out on GitHub. Only the launcher window asks."""
from contextlib import suppress
from http.client import HTTPException
import json
import re
import threading
import time
from typing import Callable
import urllib.request

from . import config, runtime_setup

_API = "https://api.github.com/repos/OffbeatDX/spice2tux/releases?per_page=30"
_RELEASE = "https://github.com/OffbeatDX/spice2tux/releases/tag/v"
_INTERVAL = 60 * 60
_LIMIT = 4 * 1024 * 1024
_lock = threading.Lock()  # Two windows can open at once.


def _numbers(version: object) -> tuple[int, ...]:
    """A release's version as numbers. Anything else, such as another tag, is empty."""
    if not isinstance(version, str):
        return ()
    match = re.fullmatch(r"v?(\d{4})\.(\d{1,2})\.(\d{1,2})\.(\d{1,5})", version, re.ASCII)
    return tuple(map(int, match.groups())) if match else ()


def _newest() -> str:
    request = urllib.request.Request(_API, headers={"User-Agent": "spice2tux"})
    with urllib.request.urlopen(request, timeout=10) as response:
        data = response.read(_LIMIT + 1)
    if len(data) > _LIMIT:
        raise ValueError("The release list is too large")
    releases = json.loads(data)
    if not isinstance(releases, list):
        raise ValueError("Invalid release list")
    found = [numbers for release in releases
             if isinstance(release, dict) and not release.get("draft") and not release.get("prerelease")
             and (numbers := _numbers(release.get("tag_name")))]
    return ".".join(map(str, max(found, default=())))


def _saved(name: str) -> dict:
    saved = config._read_json(config.release_check_file())
    found = saved.get(name) if isinstance(saved, dict) else None
    return found if isinstance(found, dict) else {}


def _ask(name: str, fetch: Callable[[], object]) -> object:
    """The newest answer from GitHub, asking at most once an hour."""
    with _lock:
        saved = _saved(name)
        newest, checked, now = saved.get("newest"), saved.get("checked"), time.time()
        # The clock can have been ahead during the last check.
        if not isinstance(checked, (int, float)) or not 0 <= now - checked < _INTERVAL:
            # Being offline doesn't matter here. The last answer still counts.
            with suppress(OSError, ValueError, RuntimeError, HTTPException):
                newest = fetch()
            path = config.release_check_file()
            everything = config._read_json(path)
            everything = everything if isinstance(everything, dict) else {}
            with suppress(OSError):
                config._atomic_write(path, json.dumps(everything | {name: {"checked": now, "newest": newest}}) + "\n")
    return newest


def newer_release(installed: str) -> str:
    """The newest release if it's newer than `installed`, or nothing."""
    # A local build has more after the release it's based on, such as ".r41.g1a2b3c4", and is newer than it.
    current = _numbers(re.sub(r"\.r\d+\..*", "", installed))
    if not current:
        return ""  # A source checkout has no version.
    found = _numbers(_ask("spice2tux", _newest))
    return ".".join(map(str, found)) if found > current else ""


def release_url(version: str) -> str:
    return _RELEASE + version


def check_components() -> bool:
    """Look for new spice2x and DXVK releases. Returns whether the setup checks have something new to go by."""
    before = spice2x_releases(), dxvk_release()
    _ask("spice2x", lambda: [[release.channel, release.tag] for release in runtime_setup.spice2x_releases(timeout=10)])
    _ask("dxvk", lambda: runtime_setup.latest_dxvk(timeout=10)[0])
    return (spice2x_releases(), dxvk_release()) != before


def spice2x_releases() -> list[runtime_setup.Spice2xRelease]:
    """The releases found by the last check, without their downloads. Never goes online."""
    newest = _saved("spice2x").get("newest")
    return [runtime_setup.Spice2xRelease(*release, "", "") for release in (newest if isinstance(newest, list) else [])
            if isinstance(release, list) and len(release) == 2 and release[0] in ("stable", "prerelease")
            and isinstance(release[1], str) and re.fullmatch(r"\d\d-\d\d-\d\d", release[1], re.ASCII)]


def dxvk_release() -> str:
    """The newest DXVK version found by the last check, or nothing. Never goes online."""
    newest = _saved("dxvk").get("newest")
    match = re.fullmatch(r"v?(\d{1,4}(?:\.\d{1,4}){1,2})", newest, re.ASCII) if isinstance(newest, str) else None
    return match[1] if match else ""
