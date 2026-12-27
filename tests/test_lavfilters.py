import hashlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import zipfile

from spice2tux import game, lavfilters, runtime_setup as setup

NAMES = (*lavfilters.FILTERS, *lavfilters.DLLS, *lavfilters.OTHER_FILES)


def pe(machine=0x014C):
    return b"MZ".ljust(0x3C, b"\0") + (64).to_bytes(4, "little") + b"PE\0\0" + machine.to_bytes(2, "little")


class LavFiltersTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.runtime = self.root / "runtime"
        self.prefix = self.root / "prefix"
        (self.prefix / "drive_c/windows/syswow64").mkdir(parents=True)
        (self.prefix / "dosdevices").mkdir()
        (self.prefix / "dosdevices/z:").symlink_to("/")
        (self.prefix / "dosdevices/c:").symlink_to("../drive_c")

    def install(self, files=None, sha256=None):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as release:
            for name, data in (files or dict.fromkeys(NAMES, pe())).items():
                release.writestr(name, data)
        data = archive.getvalue()
        with mock.patch("urllib.request.urlopen", return_value=io.BytesIO(data)):
            return setup.install_lavfilters(self.runtime, sha256=sha256 or hashlib.sha256(data).hexdigest())

    def registry(self, folder, *, node="Wow6432Node\\\\", names=tuple(lavfilters.FILTERS)):
        """Write a prefix registry the way Wine does."""
        lines = ["WINE REGISTRY Version 2", ""]
        for name in names:
            path = f"{folder}\\{name}".replace("\\", "\\\\")
            lines += [f"[Software\\\\Classes\\\\{node}CLSID\\\\{lavfilters.FILTERS[name]}\\\\InprocServer32] 1798376630",
                      "#time=1dd9602b798ddbe", f'@="{path}"', '"ThreadingModel"="Both"', ""]
        (self.prefix / "system.reg").write_text("\n".join(lines))

    def z_path(self, folder):
        return "Z:" + str(folder).replace("/", "\\")

    def test_only_old_iidx_needs_it(self):
        def needed(model, arch):
            return lavfilters.needed(game.GameInfo(model, "A", None, self.root, {}, ""), arch)

        for model in ("LDJ", "JDZ", "KDZ"):
            self.assertTrue(needed(model, "x86"))
        self.assertFalse(needed("LDJ", "x64"))
        self.assertFalse(needed("L44", "x86"))

    def test_install(self):
        self.assertIsNone(lavfilters.find(self.runtime))
        folder = self.install(dict.fromkeys(NAMES, pe()) | {"LAVAudio.ax": pe(), "../evil.dll": pe()})
        self.assertEqual(lavfilters.find(self.runtime), folder)
        self.assertEqual({p.name for p in folder.iterdir()}, set(NAMES))
        (folder / "avcodec-lav-61.dll").unlink()
        self.assertIsNone(lavfilters.find(self.runtime))

    def test_bad_downloads_change_nothing(self):
        good = dict.fromkeys(NAMES, pe())
        for files, sha256, error in (
            (good, "0" * 64, "SHA-256"),
            (good | {"LAVVideo.ax": pe(0x8664)}, None, "valid x86"),
            ({"LAVVideo.ax": pe()}, None, "Invalid LAV Filters archive"),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(RuntimeError, error):
                self.install(files, sha256)
            self.assertFalse((self.runtime / "lavfilters").exists())

    def test_ready_only_while_the_registered_files_exist(self):
        self.assertFalse(lavfilters.ready(self.prefix))
        folder = self.install()
        self.registry(self.z_path(folder))
        self.assertTrue(lavfilters.ready(self.prefix))
        self.registry(self.z_path(folder), names=["LAVVideo.ax"])
        self.assertFalse(lavfilters.ready(self.prefix))
        self.registry(self.z_path(folder), node="")  # Only the 64-bit filters.
        self.assertFalse(lavfilters.ready(self.prefix))
        self.registry(self.z_path(self.root / "moved"))
        self.assertFalse(lavfilters.ready(self.prefix))

    def test_a_copy_from_winetricks_counts(self):
        folder = self.prefix / "drive_c/LAV Filters/x86"
        folder.mkdir(parents=True)
        for name in lavfilters.FILTERS:
            (folder / name).write_bytes(pe())
        self.registry(r"C:\LAV Filters\x86")
        self.assertTrue(lavfilters.ready(self.prefix))

    def test_register_once_and_never_stop_the_game(self):
        folder = self.install()
        for result, logged in ((mock.Mock(returncode=0), False), (mock.Mock(returncode=3), True), (OSError("gone"), True)):
            log = io.StringIO()
            with mock.patch("subprocess.run", side_effect=[result]) as run:
                lavfilters.register("wine", {}, self.prefix, folder, log)
            self.assertEqual(run.call_args.args[0], ["wine", "regsvr32", "/s",
                                                     *(self.z_path(folder / name) for name in lavfilters.FILTERS)])
            self.assertEqual("couldn't" in log.getvalue(), logged)
        self.registry(self.z_path(folder))
        with mock.patch("subprocess.run") as run:
            lavfilters.register("wine", {}, self.prefix, folder, io.StringIO())
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
