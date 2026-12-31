from dataclasses import replace
import json
from pathlib import Path
import struct
import tempfile
import threading
import time
import unittest
from unittest import mock

from spice2tux import audio_health, config
from spice2tux.audio_health import PIPEWIRE, Monitor, Session


def session(size=(16, 16), dropouts=0, seconds=600, **values):
    return Session(1.0, PIPEWIRE, "", *size, seconds, dropouts, **values)


class MonitorTests(unittest.TestCase):
    def monitor(self, *samples):
        monitor = Monitor()
        with tempfile.TemporaryFile() as ring:
            for now, running, written, underruns, *more in samples:
                missing, card, gaps, queue = (*more, 0, 0, 0, 0)[:4]
                ring.seek(0)
                ring.write(struct.pack("<4I3I40x2I24x3I", 0, 0, 0, 0, running, written, 44100, underruns, missing,
                                       card, gaps, queue))
                ring.flush()
                monitor.sample(ring.fileno(), now)
        return monitor

    def follow(self, *samples):
        return self.monitor(*samples).counts()

    def test_starting_and_closing_are_kept_apart_from_play(self):
        self.assertEqual(self.follow(
            (10, 0, 0, 0),
            (100, 1, 0, 0),  # The game opens its sound here.
            (130, 1, 10, 4),
            (300, 1, 20, 6),
            (699, 1, 30, 7),
            (700, 1, 40, 7),
            (701, 1, 40, 8),  # The game is gone, so the bridge ran dry.
        ), {"seconds": 535, "dropouts": 2, "starting": 4, "closing": 2})

    def test_counters_can_wrap_and_short_sessions_have_no_play(self):
        self.assertEqual(self.follow((0, 1, 2**32 - 1, 1), (30, 1, 5, 3)),
                         {"seconds": 0, "dropouts": 0, "starting": 3, "closing": 0})

        counts = self.follow((0, 1, 1, 2**32 - 1), (100, 1, 2, 1), (200, 1, 3, 1))
        self.assertEqual((counts["dropouts"], counts["seconds"]), (2, 135))

    def test_the_log_says_when_dropouts_were_and_how_long(self):
        monitor = self.monitor(
            (100, 1, 1, 0, 0),
            (200, 1, 2, 2, 441),
            (201, 1, 3, 2, 882),  # The same one goes on.
            (202, 1, 4, 2, 882),
            (3800, 1, 5, 3, 926),
        )
        clock = lambda now: mock.patch.multiple(audio_health.time, time=lambda: now + 1e9, monotonic=lambda: now)
        first, second = (time.strftime("%H:%M:%S", time.localtime(1e9 + at)) for at in (200, 3800))
        with clock(4000):
            self.assertEqual(monitor.times(monitor.events), f"{first} (2, 20.0 ms), {second} (1, 1.0 ms)")
            self.assertEqual(monitor.times(monitor.events * audio_health.MAX_TIMES).count("ms"), audio_health.MAX_TIMES)
        self.assertEqual(self.monitor((100, 1, 1, 0), (200, 1, 2, 0)).events, [])

    def test_gaps_at_the_sound_card(self):
        monitor = self.monitor(
            (0, 1, 1, 0, 0, 7, 0, 0),
            (30, 1, 2, 0, 0, 7, 9, 0),  # Still loading.
            (100, 1, 3, 0, 0, 7, 11, 0),
            (200, 1, 4, 0, 0, 7, 40, 1),  # The bridge had enough of it.
            (300, 1, 5, 0, 0, 7, 41, 1),
            (605, 1, 6, 0, 0, 7, 42, 1),  # Closing.
        )
        self.assertEqual(monitor.counts(), {"seconds": 540, "dropouts": 0, "starting": 0, "closing": 0, "card": 7,
                                            "queue": 1, "lengthened": 1, "card_seconds": 400, "card_gaps": 1})
        self.assertEqual([(gap.at, gap.count) for gap in monitor.gaps], [(30, 9), (100, 2), (200, 29), (300, 1), (605, 1)])
        self.assertNotIn("ms", monitor.times(monitor.gaps))
        # Time without the card doesn't count, and neither does a card that fails to start when it's plugged in again.
        used = ((0, 1, 1, 0, 0, 7, 0, 0), (100, 1, 2, 0, 0, 7, 4, 0), (110, 1, 3, 0, 0, 0, 4, 0))
        self.assertNotIn("card", self.monitor(*used, (605, 1, 4, 0, 0, 0, 4, 0)).counts())
        back = self.monitor(*used, (305, 1, 4, 0, 0, 7, 4, 2), (605, 1, 5, 0, 0, 7, 4, 2)).counts()
        self.assertEqual((back["card_seconds"], back["card_gaps"], back["lengthened"]), (295, 0, 0))
        # Another card starts from the queue it needed before.
        moved = self.monitor((0, 1, 1, 0, 0, 7, 0, 0), (70, 1, 2, 0, 0, 0, 3, 0), (80, 1, 3, 0, 0, 9, 3, 1)).counts()
        self.assertEqual((moved["card"], moved["queue"], moved["lengthened"]), (9, 1, 0))

    def test_following_stops_with_the_session(self):
        monitor = Monitor()
        with tempfile.TemporaryFile() as ring:
            ring.write(struct.pack("<4I3I40x2I32x", 0, 0, 0, 0, 1, 5, 44100, 0, 0) + bytes(16))
            ring.flush()
            before = threading.active_count()
            with self.assertRaises(SystemExit), monitor.watch(ring.fileno(), 60):
                raise SystemExit(143)
            self.assertEqual(threading.active_count(), before)
        self.assertIsNotNone(monitor.first)  # Read once more at the end.

    def test_a_game_that_never_uses_the_bridge(self):
        self.assertEqual(self.follow((0, 0, 0, 0), (500, 0, 0, 0)), {})

    def test_offsets_match_the_shared_header(self):
        header = (Path(__file__).parents[1] / "audio/pcm_ring.h").read_text()
        body = header.split("struct pcm_ring {")[1].split("struct stereo_frame samples")[0]
        offset, found = 0, {}
        for line in body.splitlines():
            if "uint32_t" in line:
                name, _, size = line.split("uint32_t")[1].split(";")[0].strip().partition("[")
                found[name] = offset
                offset += 4 * int(size.rstrip("]") or 1)
        self.assertEqual([found[name] for name in ("running", "written", "rate", "underruns", "missing")],
                         [Monitor._RUNNING, Monitor._WRITTEN, Monitor._RATE, Monitor._UNDERRUNS, Monitor._MISSING])
        self.assertEqual([found[name] - Monitor._CARD for name in ("card", "card_gaps", "card_queue")], [0, 4, 8])
        self.assertEqual(offset, 128)


class AdviceTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.saved = config.GameConfig(audio_preset="ultra-low")

    def advice(self, *recent, profile="LDJ"):
        """Advice for these sessions, given from oldest to newest."""
        (self.state / "audio.json").unlink(missing_ok=True)
        for item in recent:
            audio_health.record(self.state, item)
        return audio_health.advice(self.state, profile, self.saved)

    def test_repeated_dropouts_suggest_the_next_buffer(self):
        bad, good = session(dropouts=12), session(dropouts=1)
        self.assertEqual(self.advice(bad, bad), {"kind": "try", "preset": "low", "sessions": 2})
        self.assertEqual(self.advice(bad, good, bad)["sessions"], 2)
        for recent in ((), (bad,), (good, good), (bad, bad, good), (bad, session(dropouts=12, seconds=100)),
                       (session(starting=30), session(closing=30)), (session((32, 32), 12), session((32, 32), 12))):
            with self.subTest(recent=recent):
                self.assertIsNone(self.advice(*recent))
        self.saved.audio = "wasapi"
        self.assertIsNone(self.advice(bad, bad))
        self.saved.audio = "auto"
        self.assertIsNone(self.advice(bad, bad, profile=""))

    def test_suggestions_never_make_either_buffer_smaller(self):
        self.saved.audio_preset = ""  # KFC defaults to 32 for PipeWire and 64 for the game.
        bad = session((32, 64), 12)
        self.assertEqual(self.advice(bad, bad, profile="KFC")["preset"], "balanced")
        self.saved.audio_preset = "safe"
        bad = session((128, 128), 12)
        self.assertIsNone(self.advice(bad, bad))

    def test_sizes_set_in_a_terminal_count(self):
        for name in ("pw-quantum", "asio-buffer"):
            (self.state / name).write_text("16\n")
        bad = session(dropouts=12)
        self.assertIsNone(self.advice(bad, bad))  # They win over every preset.

    def test_advice_names_the_size_that_changes(self):
        (self.state / "asio-buffer").write_text("64\n")
        self.saved.audio_preset = "low"
        for _ in range(2):
            audio_health.record(self.state, session((32, 64), 12))
        found = audio_health.advice_with_frames(self.state, "LDJ", self.saved)
        self.assertEqual((found["preset"], found["frames"], found["now"]), ("balanced", 64, 32))
        (self.state / "asio-buffer").unlink()
        (self.state / "pw-quantum").write_text("128\n")
        for _ in range(2):
            audio_health.record(self.state, session((128, 32), 12))
        found = audio_health.advice_with_frames(self.state, "LDJ", self.saved)
        self.assertEqual((found["preset"], found["frames"], found["now"]), ("balanced", 64, 32))

    def test_trying_a_buffer_once(self):
        bad = session(dropouts=12)
        self.assertEqual(self.advice(bad, bad, session((32, 32), trial="low")), {"kind": "keep", "preset": "low"})
        self.assertEqual(self.advice(bad, bad, session((32, 32), 12, trial="low")),
                         {"kind": "try", "preset": "balanced", "sessions": 0})
        # Too short to tell, so the first suggestion stays.
        self.assertEqual(self.advice(bad, bad, session((32, 32), seconds=60, trial="low"))["preset"], "low")
        self.saved.audio_preset = "low"
        self.assertIsNone(self.advice(bad, bad, session((32, 32), trial="low")))

    def test_trying_a_buffer_on_the_next_launch(self):
        bad = session(dropouts=12)
        self.advice(bad, bad)
        upcoming = lambda: audio_health.next_preset(self.state, "LDJ", self.saved)
        self.assertEqual(upcoming(), "")
        audio_health.try_next(self.state, "LDJ", self.saved)
        self.assertEqual(upcoming(), "low")
        # Only a session that used it counts.
        audio_health.record(self.state, bad)
        audio_health.record(self.state, Session(1.0, "Wine WASAPI", trial="low"))
        self.assertEqual(audio_health.advice(self.state, "LDJ", self.saved), {"kind": "next", "preset": "low"})
        audio_health.record(self.state, session((32, 128), trial="low"))
        audio_health.settings_changed(self.state, "LDJ", self.saved)
        self.assertEqual(upcoming(), "low")
        # Choosing a buffer or backend cancels it, even if the player goes back later.
        for key, value in (("audio_preset", "safe"), ("audio", "wasapi")):
            changed = config.GameConfig(**{"audio_preset": "ultra-low", key: value})
            audio_health.settings_changed(self.state, "LDJ", changed)
            self.assertEqual(upcoming(), "")
            self.advice(bad, bad)
            audio_health.try_next(self.state, "LDJ", self.saved)
            self.assertEqual(upcoming(), "low")
        audio_health.record(self.state, session((32, 32), trial="low"))
        self.assertEqual(upcoming(), "")
        self.assertEqual(audio_health.advice(self.state, "LDJ", self.saved)["kind"], "keep")
        for value in (3, {"preset": []}, {"preset": "huge", "from": [16, 16]}):
            (self.state / "audio.json").write_text(json.dumps({"next": value}))
            self.assertEqual(upcoming(), "")

    def test_a_finishing_game_and_a_click_both_count(self):
        bad = session(dropouts=12)
        self.advice(bad, bad)
        with audio_health._editing(self.state) as data:
            thread = threading.Thread(target=audio_health.record, args=(self.state, session(dropouts=99)))
            thread.start()
            thread.join(0.1)
            self.assertTrue(thread.is_alive())  # Waits for its turn.
            data["ignored"] = [1, 1]
        thread.join(5)
        self.assertEqual(audio_health.sessions(self.state)[0].dropouts, 99)
        self.assertEqual(audio_health._load(self.state)["ignored"], [1, 1])

    def test_trials_never_lead_to_a_smaller_buffer(self):
        bad = session(dropouts=12)
        failed = session((32, 32), 12, trial="low")
        for preset in ("balanced", "safe"):  # Saved after the trial failed.
            self.saved.audio_preset = preset
            self.assertIsNone(self.advice(bad, bad, failed))
        self.assertIsNone(self.advice(session(dropouts=12, trial="ultra-low")))
        self.saved.audio_preset = "ultra-low"
        self.assertIsNone(self.advice(session((32, 128), trial="low")))  # Not what that preset uses.
        self.assertIsNone(self.advice(session((32, 32), trial="unknown")))
        # A buffer that already failed isn't offered again.
        self.assertEqual(self.advice(bad, bad, failed, bad)["preset"], "balanced")

    def test_ignored_advice_returns_after_a_change_and_new_dropouts(self):
        size = lambda preset: int(config.AUDIO_PRESETS[preset][0])
        now = 100.0

        def play(dropouts=12, trial=""):
            nonlocal now
            now += 1
            frames = size(trial or self.saved.audio_preset)
            audio_health.record(self.state, replace(session((frames, frames), dropouts, trial=trial), ended=now))

        def choose(preset):
            nonlocal now
            now += 1
            self.saved.audio_preset = preset
            with mock.patch.object(audio_health.time, "time", return_value=now):
                audio_health.settings_changed(self.state, "LDJ", self.saved)

        advice = lambda: audio_health.advice(self.state, "LDJ", self.saved)
        play(), play()
        self.assertEqual(advice()["kind"], "try")
        audio_health.dismiss(self.state, "LDJ", self.saved)
        choose("ultra-low")  # Saving something else isn't a change of buffer.
        play(), play(trial="low"), play()
        self.assertIsNone(advice())
        play(0, trial="low")
        self.assertIsNone(advice())  # Nor is another kind of suggestion shown.
        choose("low")
        choose("ultra-low")
        self.assertIsNone(advice())  # Dropouts from before don't count.
        play()
        self.assertIsNone(advice())
        play()
        self.assertEqual(advice()["kind"], "try")

    def test_a_card_that_runs_dry_keeps_a_longer_queue(self):
        now = 100.0
        self.enterContext(mock.patch.object(audio_health.time, "time", lambda: now))

        def play(gaps=0, queue=0, card=7, size=(16, 16), seconds=600, once=False, **values):
            nonlocal now
            now += 1
            played = session(size, card=card, queue=queue, card_seconds=seconds, card_gaps=gaps, **values)
            return audio_health.record(self.state, replace(played, ended=now), once=once)

        queues = lambda size=(16, 16): audio_health.queues(self.state, size)
        self.assertFalse(play(12))
        self.assertFalse(play(2))
        self.assertFalse(play(12, seconds=100))
        self.assertFalse(play(12, card=8))
        self.assertFalse(play(12, size=(32, 32)))
        self.assertEqual(queues(), {})
        self.assertTrue(play(12))  # The second bad one of the last three with this card and buffer.
        self.assertEqual((queues(), queues((32, 32))), ({7: 1}, {}))
        for _ in range(audio_health.KEEP):
            self.assertFalse(play(queue=1))
        self.assertEqual(queues(), {7: 1})  # The delay never changes back by itself.
        play(12, queue=1)
        self.assertTrue(play(12, queue=1))
        # There is no longer one, also for a card that started with the last one.
        for card in (7, 7, 4, 4):
            self.assertFalse(play(12, card=card, queue=2))
        self.assertEqual(queues(), {7: 2})
        # The bridge made it longer during the session. Once can be a passing cause.
        self.assertFalse(play(card=9, queue=1, lengthened=1, seconds=100))
        self.assertFalse(play(card=9))
        self.assertTrue(play(card=9, queue=1, lengthened=1, seconds=100))
        self.assertEqual(queues(), {7: 2, 9: 1})
        self.assertFalse(play(card=9, queue=1, lengthened=1))
        self.assertFalse(audio_health.record(self.state, session()))
        self.assertFalse(play(12, size=(64, 64)))
        self.assertTrue(play(size=(64, 64), queue=2, lengthened=1))
        self.assertEqual(queues((64, 64)), {7: 1})  # Both needed at least this one.
        for _ in range(2):
            self.assertFalse(play(size=(32, 32), queue=2, lengthened=1, once=True))
        self.assertEqual(queues((32, 32)), {})

        # Saving another setting keeps it, and another buffer forgets it.
        audio_health.settings_changed(self.state, "LDJ", self.saved)
        self.assertEqual(queues(), {7: 2, 9: 1})
        self.assertFalse(play(12))
        audio_health.settings_changed(self.state, "LDJ", config.GameConfig(audio_preset="low"))
        self.assertEqual(queues(), {})
        self.assertFalse(play(12))  # What happened before that doesn't count either.
        self.assertTrue(play(12))
        self.assertEqual(queues(), {7: 1})

    def test_damaged_queues_are_ignored(self):
        good = {"card": 7, "size": [16, 16], "queue": 1}
        for value in (5, [3], [good | {"card": 0}], [good | {"card": "7"}], [good | {"size": 16}],
                      [good | {"size": [16, []]}], [good | {"queue": 3}], [good | {"queue": True}]):
            with self.subTest(value=value):
                (self.state / "audio.json").write_text(json.dumps({"queues": value}))
                self.assertEqual(audio_health.queues(self.state, (16, 16)), {})
                audio_health.settings_changed(self.state, "LDJ", self.saved)
        (self.state / "audio.json").write_text(json.dumps({"queues": [3, good]}))
        self.assertEqual(audio_health.queues(self.state, (16, 16)), {7: 1})

    def test_history_is_short_and_survives_damage(self):
        self.advice(*(session(dropouts=count) for count in range(audio_health.KEEP + 3)))
        kept = audio_health.sessions(self.state)
        self.assertEqual((len(kept), kept[0].dropouts), (audio_health.KEEP, audio_health.KEEP + 2))
        for text in ("", "[]", '{"sessions": 5}', '{"sessions": [1, {"ended": "x"}]}'):
            (self.state / "audio.json").write_text(text)
            self.assertEqual(audio_health.sessions(self.state), [])
        base = '"ended": 1, "backend": "PipeWire"'
        for extra, count in (("", 1), (', "seconds": 5', 1), (', "seconds": NaN', 0), (', "dropouts": -1', 0),
                             (', "block": 1.5', 0), (', "block": 1' + "0" * 400, 1), (', "trial": 3', 0)):
            (self.state / "audio.json").write_text('{"sessions": [{' + base + extra + "}]}")
            self.assertEqual(len(audio_health.sessions(self.state)), count, extra)

    def test_summaries(self):
        self.assertEqual(session(dropouts=1).summary(), "PipeWire, 16 frames, 1 dropout in 10 minutes")
        self.assertEqual(session(seconds=20).summary(), "PipeWire, 16 frames")
        self.assertIn("(PipeWire buffer 16, 2 while starting", session(seconds=30, starting=2).details())
        self.assertIn("3 more while starting, 1 while closing", session(starting=3, closing=1).details())
        self.assertIn("0 while closing; USB sound card with short queue, no gaps)", session(card=7).details())
        self.assertIn("with PipeWire’s queue, 1 gap)", session(card=7, queue=2, card_gaps=1).details())
        self.assertEqual(Session(1.0, "Wine WASAPI", "PipeWire didn’t start").details(),
                         "Wine WASAPI (PipeWire didn’t start)")


if __name__ == "__main__":
    unittest.main()
