import io
import json
import os
import tempfile
import unittest
from unittest import mock

from spice2tux import config, updates


class UpdateTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.now = 1_000_000.0
        self.answer = [{"tag_name": "v2026.12.27.1"}]
        for patch in (mock.patch.dict(os.environ, {"XDG_DATA_HOME": folder.name}),
                      mock.patch.object(updates.time, "time", side_effect=lambda: self.now)):
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(updates.urllib.request, "urlopen", side_effect=self.respond)
        self.urlopen = patch.start()
        self.addCleanup(patch.stop)

    def respond(self, *_args, **_kwargs):
        if isinstance(self.answer, Exception):
            raise self.answer
        return io.BytesIO(self.answer if isinstance(self.answer, bytes) else json.dumps(self.answer).encode())

    def later(self, installed="2026.12.24.1"):
        self.now += updates._INTERVAL
        return updates.newer_release(installed)

    def test_compares_versions_as_numbers(self):
        self.answer = [{"tag_name": "v2026.12.9.2"}, {"tag_name": "v2026.12.10.1"}, {"tag_name": "v2026.2.28.10"}]
        for installed, newer in (("2026.12.9.2", True), ("2026.12.10.1", False), ("2026.12.10.2", False),
                                 ("2027.1.1.1", False), ("2026.12.9.2.r41.g1a2b3c4", True),
                                 ("2026.12.10.1.r3.g1a2b3c4.dirty", False)):
            with self.subTest(installed=installed):
                self.assertEqual(updates.newer_release(installed), "2026.12.10.1" if newer else "")

    def test_ignores_everything_but_stable_releases(self):
        self.answer = [{"tag_name": "third-party-sources"}, {"tag_name": "v2027.1.1.1", "draft": True},
                       {"tag_name": "v2027.1.2.1", "prerelease": True}, {"tag_name": None}, "v2027.1.3.1",
                       {"tag_name": "v2027.1.4.1-rc1"}, {"tag_name": "v2026.12.27.1"}]
        self.assertEqual(updates.newer_release("2026.12.24.1"), "2026.12.27.1")
        self.answer = []
        self.assertEqual(self.later(), "")

    def test_a_source_checkout_never_asks(self):
        for version in ("dev", "", "main"):
            self.assertEqual(updates.newer_release(version), "")
        self.urlopen.assert_not_called()

    def test_asks_once_an_hour_and_remembers_the_answer(self):
        for _ in range(3):
            self.assertEqual(updates.newer_release("2026.12.24.1"), "2026.12.27.1")
        self.assertEqual(updates.newer_release("2026.12.27.1"), "")  # Updated since then.
        self.assertEqual(self.urlopen.call_count, 1)
        self.assertEqual(self.later(), "2026.12.27.1")
        self.assertEqual(self.urlopen.call_count, 2)
        self.now -= 1  # The clock was ahead.
        updates.newer_release("2026.12.24.1")
        self.assertEqual(self.urlopen.call_count, 3)
        config.release_check_file().write_text(json.dumps(
            {"spice2tux": {"checked": self.now, "newest": "v2026.12.27.1"}}))
        self.assertEqual(updates.newer_release("2026.12.24.1"), "2026.12.27.1")
        config.release_check_file().write_text('{"spice2tux": {"checked": "x", "newest": 3}, "spice2x": 3}')
        self.assertEqual(updates.newer_release("2026.12.24.1"), "2026.12.27.1")

    def test_failures_stay_quiet_and_keep_the_last_answer(self):
        self.answer = OSError("offline")
        self.assertEqual(updates.newer_release("2026.12.24.1"), "")
        self.assertEqual(updates.newer_release("2026.12.24.1"), "")
        self.assertEqual(self.urlopen.call_count, 1)  # It doesn't keep trying either.
        self.answer = [{"tag_name": "v2026.12.27.1"}]
        self.assertEqual(self.later(), "2026.12.27.1")
        for answer in (TimeoutError(), updates.HTTPException(), b"<html>", b"\xff", {"message": "rate limit"},
                       b" " * (updates._LIMIT + 1)):
            with self.subTest(answer=str(answer)[:20]):
                self.answer = answer
                self.assertEqual(self.later(), "2026.12.27.1")
        with mock.patch.object(config, "_atomic_write", side_effect=OSError):
            self.assertEqual(self.later(), "2026.12.27.1")

    def test_spice2x_releases_are_remembered_for_the_setup_checks(self):
        def release(tag, pre):
            return {"tag_name": tag, "prerelease": pre, "assets": [{
                "name": f"spice2x-{tag}.zip", "browser_download_url": f"https://github.com/{tag}",
                "digest": "sha256:" + "a" * 64}]}

        def saved():
            return [(r.channel, r.tag) for r in updates.spice2x_releases()]

        self.assertEqual(saved(), [])
        self.answer = OSError("offline")
        self.assertFalse(updates.check_components())
        self.now += updates._INTERVAL
        self.answer = [release("26-12-07", False), release("26-12-28", True)]
        self.assertTrue(updates.check_components())
        found = [("prerelease", "26-12-28"), ("stable", "26-12-07")]
        self.assertEqual(saved(), found)
        calls = self.urlopen.call_count
        self.assertFalse(updates.check_components())
        self.assertEqual(self.urlopen.call_count, calls)
        # The two checks don't replace each other's answers.
        self.answer = [{"tag_name": "v2026.12.27.1"}]
        self.assertEqual(updates.newer_release("2026.12.24.1"), "2026.12.27.1")
        self.assertEqual(saved(), found)
        for answer in (OSError("offline"), [], b"<html>"):
            self.now += updates._INTERVAL
            self.answer = answer
            self.assertFalse(updates.check_components())
            self.assertEqual(saved(), found)
        for newest in (3, [3, ["stable"], ["nightly", "26-12-28"], ["stable", 3], ["stable", "../"]]):
            config.release_check_file().write_text(json.dumps({"spice2x": {"newest": newest}}))
            self.assertEqual(saved(), [])

    def test_dxvk_release_is_remembered_for_the_setup_checks(self):
        self.assertEqual(updates.dxvk_release(), "")
        found = ("v3.3", "https://github.com/dxvk", "0" * 64)
        with (mock.patch.object(updates.runtime_setup, "latest_dxvk", return_value=found) as latest,
              mock.patch.object(updates.runtime_setup, "spice2x_releases", side_effect=OSError("offline"))):
            self.assertTrue(updates.check_components())
            self.assertEqual(updates.dxvk_release(), "3.3")
            self.assertFalse(updates.check_components())
            latest.assert_called_once()
            latest.side_effect = RuntimeError("Invalid DXVK release metadata")
            self.now += updates._INTERVAL
            self.assertFalse(updates.check_components())
            self.assertEqual(updates.dxvk_release(), "3.3")
        for newest in (3, "", "nightly", "v3", "3.2; rm", ["3.3"]):
            config.release_check_file().write_text(json.dumps({"dxvk": {"newest": newest}}))
            self.assertEqual(updates.dxvk_release(), "")


if __name__ == "__main__":
    unittest.main()
