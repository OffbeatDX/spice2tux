"""Whether a newer Spice2Tux is out on GitHub. Only the launcher window asks."""
from contextlib import suppress
from http.client import HTTPException
import json
import os
import re
import threading
import time
import urllib.request

from . import config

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


def newer_release(installed: str) -> str:
    """The newest release if it's newer than `installed`, or nothing. Asks GitHub at most once an hour."""
    # A local build has more after the release it's based on, such as ".r41.g1a2b3c4", and is newer than it.
    current = _numbers(re.sub(r"\.r\d+\..*", "", installed))
    if not current:
        return ""  # A source checkout has no version.
    path = config.release_check_file()
    with _lock:
        saved = config._read_json(path)
        saved = saved if isinstance(saved, dict) else {}
        newest, checked, now = saved.get("newest"), saved.get("checked"), time.time()
        # The clock can have been ahead during the last check.
        if not isinstance(checked, (int, float)) or not 0 <= now - checked < _INTERVAL:
            # Being offline doesn't matter here. The last answer still counts.
            with suppress(OSError, ValueError, HTTPException):
                newest = _newest()
            with suppress(OSError):
                config._atomic_write(path, json.dumps({"checked": now, "newest": newest}) + "\n")
    return newest if _numbers(newest) > current else ""


def release_url(version: str) -> str:
    return _RELEASE + version


def how_to_update() -> str:
    root = config.install_root()
    if os.access(root, os.W_OK) and not root.is_relative_to("/usr"):
        return "Download it from the release page and extract it, then run ./install.sh in its folder."
    if package := config.package_owner(root):
        return (f"Update the {package} package like your other AUR packages. "
                "It can take a little while to show up there after a release.")
    return "Update it with your package manager. It can take a while to show up there after a release."
