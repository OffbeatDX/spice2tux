"""How the sound held up in recent sessions, and whether a larger buffer would help.

The PipeWire bridge counts every time it runs out of sound to play. Following that count during a session
tells dropouts in play apart from the ones while a game loads or closes, which nobody hears as crackling.
"""
from __future__ import annotations

from collections.abc import Callable
import contextlib
from dataclasses import asdict, dataclass, fields
import fcntl
import json
import math
import os
from pathlib import Path
import struct
import threading
import time

from . import config

KEEP = 10
STARTING = 60  # Seconds of sound at the start that count as loading.
CLOSING = 5
MIN_SESSION = 60  # Anything shorter was a failed launch or a quick look.
MIN_PLAY = 180  # Seconds of play needed to judge a buffer.
MAX_TIMES = 60  # Moments with dropouts to list in the log.

PIPEWIRE = "PipeWire"
Size = tuple[int, int]  # PipeWire's buffer, then the game's.


@dataclass(frozen=True)
class Session:
    ended: float
    backend: str
    reason: str = ""  # Why it wasn't PipeWire, if it should have been.
    quantum: int = 0
    block: int = 0
    seconds: int = 0  # Of play, without starting and closing.
    dropouts: int = 0
    starting: int = 0
    closing: int = 0
    trial: str = ""  # The preset, if it was only used for this session.

    @property
    def size(self) -> Size:
        return self.quantum, self.block

    @property
    def judged(self) -> bool:
        return self.backend == PIPEWIRE and self.seconds >= MIN_PLAY

    @property
    def crackled(self) -> bool:
        """Whether dropouts were common enough to notice: at least three, and one every five minutes."""
        return self.dropouts >= 3 and self.dropouts * 300 >= self.seconds

    def summary(self) -> str:
        if self.backend != PIPEWIRE:
            return self.backend + (f" ({self.reason})" if self.reason else "")
        text = f"{PIPEWIRE}, {self.block} frames"
        if self.seconds < MIN_SESSION:
            return text
        minutes = round(self.seconds / 60)
        count = f"{self.dropouts or 'no'} dropout{'' if self.dropouts == 1 else 's'}"
        return f"{text}, {count} in {minutes} minute{'' if minutes == 1 else 's'}"

    def details(self) -> str:
        """The summary with everything that helps when reading someone's report."""
        if self.backend != PIPEWIRE:
            return self.summary()
        more = " more" if self.seconds >= MIN_SESSION else ""
        return (f"{self.summary()} (PipeWire buffer {self.quantum}, "
                f"{self.starting}{more} while starting, {self.closing} while closing)")


@dataclass
class Dropouts:
    at: float  # When they were noticed, up to a second later.
    count: int
    missing: int  # Frames.


class Monitor:
    """Follows the bridge's counters from outside, without touching the sound."""

    # From audio/pcm_ring.h.
    _RUNNING = 16
    _WRITTEN = 20
    _RATE = 24
    _UNDERRUNS = 68
    _MISSING = 72

    def __init__(self) -> None:
        self.first: float | None = None  # When the game started playing sound.
        self.last = 0.0  # When it last did.
        self.events: list[Dropouts] = []
        self._written = self._underruns = self._missing = 0
        self._rate = 0

    def sample(self, fd: int, now: float) -> None:
        running, written, self._rate = struct.unpack("<III", os.pread(fd, 12, self._RUNNING))
        underruns, missing = struct.unpack("<II", os.pread(fd, 8, self._UNDERRUNS))
        if running == 1 and self.first is None:
            self.first = self.last = now
        if written != self._written:
            self.last = now
            self._written = written
        if underruns != self._underruns:
            self.events.append(Dropouts(now, (underruns - self._underruns) % 2**32, 0))
            self._underruns = underruns
        if missing != self._missing and self.events:
            self.events[-1].missing += (missing - self._missing) % 2**32  # A long one can still be going on.
        self._missing = missing

    @contextlib.contextmanager
    def watch(self, fd: int, interval: float = 1.0):
        stop = threading.Event()

        def follow() -> None:
            with contextlib.suppress(OSError, struct.error):
                while not stop.wait(interval):
                    self.sample(fd, time.monotonic())

        thread = threading.Thread(target=follow, daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join()
            with contextlib.suppress(OSError, struct.error):
                self.sample(fd, time.monotonic())

    def counts(self) -> dict[str, int]:
        if self.first is None:
            return {}
        begin, end = self.first + STARTING, self.last - CLOSING
        starting = sum(event.count for event in self.events if event.at < begin)
        closing = sum(event.count for event in self.events if event.at >= begin and event.at > end)
        total = sum(event.count for event in self.events)
        return {"seconds": max(0, round(end - begin)), "dropouts": total - starting - closing,
                "starting": starting, "closing": closing}

    def times(self) -> str:
        """When the latest dropouts were, to compare with what the player noticed and the rest of the log."""
        since = time.time() - time.monotonic()
        listed = []
        for event in self.events[-MAX_TIMES:]:
            length = f", {event.missing * 1000 / self._rate:.1f} ms" if self._rate else ""
            listed.append(f"{time.strftime('%H:%M:%S', time.localtime(since + event.at))} ({event.count}{length})")
        return ", ".join(listed)


def _path(state_dir: Path) -> Path:
    return state_dir / "audio.json"


def _load(state_dir: Path) -> dict:
    data = config._read_json(_path(state_dir))
    return data if isinstance(data, dict) else {}


def _valid(value: object, kind: str) -> bool:
    if kind == "str":
        return isinstance(value, str)
    return (type(value) is int or kind == "float" and type(value) is float and math.isfinite(value)) and value >= 0


def sessions(state_dir: Path) -> list[Session]:
    """Recent sessions, newest first."""
    return _sessions(_load(state_dir))


def _sessions(data: dict) -> list[Session]:
    saved = data.get("sessions")
    found = []
    for item in saved if isinstance(saved, list) else []:
        if not isinstance(item, dict):
            continue
        values = {field.name: item.get(field.name, field.default) for field in fields(Session)}
        if all(_valid(values[field.name], field.type) for field in fields(Session)):
            found.append(Session(**values))
    return found


@contextlib.contextmanager
def _editing(state_dir: Path):
    """Change the saved data. A game can finish while the player answers a suggestion, so take turns."""
    state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (state_dir / "audio.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        before = _load(state_dir)
        data = dict(before)
        yield data
        if data != before:
            config._atomic_write(_path(state_dir), json.dumps(data, indent=2) + "\n")


def record(state_dir: Path, session: Session) -> None:
    with _editing(state_dir) as data:
        data["sessions"] = [asdict(item) for item in [session, *_sessions(data)][:KEEP]]
        # A launch that failed or couldn't use PipeWire didn't test the buffer, so the next one still will.
        upcoming = data.get("next")
        if (session.backend == PIPEWIRE and isinstance(upcoming, dict) and upcoming.get("preset") == session.trial
                and upcoming.get("size") == list(session.size)):
            data["next"] = None


def _at_least(new: Size, old: Size) -> bool:
    return new[0] >= old[0] and new[1] >= old[1]


def _advice(recent: list[Session], size: Callable[[str], Size], current: Size) -> dict | None:
    judged = [session for session in recent if session.judged]
    if not judged:
        return None
    newest = judged[0]
    base, count = current, 0
    # A one-off smaller buffer, or sizes that don't match the preset, say nothing about a larger one.
    if (newest.trial in config.AUDIO_PRESETS and newest.size == size(newest.trial)
            and newest.size != current and _at_least(newest.size, current)):
        if not newest.crackled:
            return {"kind": "keep", "preset": newest.trial}
        base = newest.size  # That wasn't enough either.
    else:
        same = [session for session in judged if session.size == current][:3]
        count = sum(session.crackled for session in same)
        if count < 2 or not same[0].crackled:
            return None
    failed = {session.size for session in judged if session.crackled}
    for preset in config.AUDIO_PRESETS:
        new = size(preset)
        if new != base and _at_least(new, base) and new not in failed:
            return {"kind": "try", "preset": preset, "sessions": count}
    return None


def _sizes(state_dir: Path, profile: str | None) -> Callable[[str], Size]:
    def size(preset: str) -> Size:
        # Sizes set one by one in a terminal win over a preset, so ask for what would really be used.
        prefs = config.buffer_prefs(state_dir, profile, {"audio-preset": preset})
        return int(prefs["pw-quantum"].requested), int(prefs["asio-buffer"].requested)
    return size


def next_preset(state_dir: Path, profile: str | None, saved: config.GameConfig) -> str:
    """The buffer the player chose to try on the next launch, unless they've changed the setting since."""
    upcoming = _load(state_dir).get("next")
    if not isinstance(upcoming, dict) or profile not in config.ASIO_DEFAULTS:
        return ""
    preset = upcoming.get("preset")
    current = _sizes(state_dir, profile)(saved.audio_preset)
    return preset if preset in tuple(config.AUDIO_PRESETS) and upcoming.get("from") == list(current) else ""


def advice(state_dir: Path, profile: str | None, saved: config.GameConfig) -> dict | None:
    """A buffer worth trying ("try"), one waiting for the next launch ("next"), or one that worked ("keep")."""
    if saved.audio not in ("auto", "pipewire") or profile not in config.ASIO_DEFAULTS:
        return None
    if preset := next_preset(state_dir, profile, saved):
        return {"kind": "next", "preset": preset}
    size = _sizes(state_dir, profile)
    current = size(saved.audio_preset)
    data = _load(state_dir)
    if data.get("ignored") == list(current):
        return None
    since = data.get("since")
    since = since if _valid(since, "float") else 0
    return _advice([session for session in _sessions(data) if session.ended > since], size, current)


def advice_with_frames(state_dir: Path, profile: str | None, saved: config.GameConfig) -> dict | None:
    """The advice with the size it would really use ("frames") and the one in use ("now"), for the player."""
    if not (found := advice(state_dir, profile, saved)):
        return None
    size = _sizes(state_dir, profile)
    new, now = size(found["preset"]), size(saved.audio_preset)
    # A size set in a terminal stays, and then only the other one changes.
    changed = 0 if new[1] == now[1] else 1
    return found | {"frames": new[changed], "now": now[changed]}


def try_next(state_dir: Path, profile: str | None, saved: config.GameConfig) -> None:
    """Use the suggested buffer for the next launch, from any launcher."""
    found = advice(state_dir, profile, saved)
    if found and found["kind"] == "try":
        size = _sizes(state_dir, profile)
        with _editing(state_dir) as data:
            data["next"] = {"preset": found["preset"], "size": list(size(found["preset"])),
                            "from": list(size(saved.audio_preset))}


def settings_changed(state_dir: Path, profile: str | None, saved: config.GameConfig) -> None:
    """Forget a waiting trial for good once the player picks another buffer or backend.

    Another buffer also brings back ignored suggestions, but only for what happens from now on.
    """
    if profile not in config.ASIO_DEFAULTS:
        return
    saved_data = _load(state_dir)
    changes = {}
    if saved_data.get("next") and (
            saved.audio not in ("auto", "pipewire") or not next_preset(state_dir, profile, saved)):
        changes["next"] = None
    if saved_data.get("ignored") and saved_data["ignored"] != list(_sizes(state_dir, profile)(saved.audio_preset)):
        changes |= {"ignored": None, "since": time.time()}
    if changes:
        with _editing(state_dir) as data:
            data.update(changes)


def dismiss(state_dir: Path, profile: str | None, saved: config.GameConfig) -> None:
    """Cancel a waiting trial, or stop suggestions until the player changes the buffer."""
    if found := advice(state_dir, profile, saved):
        current = _sizes(state_dir, profile)(saved.audio_preset)
        with _editing(state_dir) as data:
            data.update({"next": None} if found["kind"] == "next" else {"ignored": list(current)})
