"""Uninstalling: what goes, what stays, and when it refuses."""
from contextlib import redirect_stderr, redirect_stdout
import fcntl
import io
import os
from pathlib import Path
import subprocess as sp
import tempfile
import unittest
from unittest import mock

from spice2tux import __main__ as cli
from spice2tux import config, shortcuts, uninstall

ROOT = Path(__file__).resolve().parents[1]


class UninstallTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.share = self.home / ".local/share"
        self.data = self.share / "spice2tux"
        self.link = self.home / ".local/bin/spice2tux"
        self.env = {"HOME": str(self.home), "PATH": os.environ["PATH"]}
        env = mock.patch.dict(os.environ, self.env, clear=True)
        env.start()
        self.addCleanup(env.stop)
        running = mock.patch.object(shortcuts, "is_steam_running", return_value=False)
        self.steam_running = running.start()
        self.addCleanup(running.stop)

        self.game = self.home / "Games/iidx"
        self.game.mkdir(parents=True)
        (self.game / "spice64.exe").write_text("spice2x")
        self.state = config.game_state_dir(self.game)
        self.vdf = self.share / "Steam/userdata/123/config/shortcuts.vdf"

    def install(self, **env):
        sp.run(["bash", ROOT / "install.sh"], env=self.env | env, check=True, capture_output=True)

    def play(self):
        """Leave behind what adding, setting up and playing a game does."""
        config.register_game(self.game, "IIDX", "LDJ", "LDJ")
        config.save_game_config(self.state, config.GameConfig(fps=True))
        prefix = self.state / "prefix"
        (prefix / "dosdevices").mkdir(parents=True)
        (prefix / "dosdevices/z:").symlink_to("/")
        (prefix / "dosdevices/g:").symlink_to(self.game)
        (self.state / "launch.lock").touch()
        dxvk = self.data / "runtime/dxvk/d3d9.dll"
        dxvk.parent.mkdir(parents=True, exist_ok=True)
        dxvk.touch()
        (self.home / "Desktop").mkdir()
        shortcuts.create_desktop_shortcut(self.game, "IIDX", self.link, desktop_copy=True)
        self.vdf.parent.mkdir(parents=True)
        self.vdf.write_bytes(shortcuts.dump_binary_vdf({"shortcuts": {
            "0": {"AppName": "Other", "Exe": '"/usr/bin/other"', "tags": {"0": "favorite"}}}}))
        shortcuts.add_to_steam(self.game, "IIDX", self.link)
        entries = self.steam()
        entries["2"] = {"appname": "Wrapped", "exe": "gamescope", "LaunchOptions": f"-- {self.link} --game x",
                        "tags": {"0": "spice2tux"}}
        entries["3"] = {"AppName": "Last", "Exe": "/opt/last"}
        self.vdf.write_bytes(shortcuts.dump_binary_vdf({"shortcuts": entries}))

    def steam(self):
        return shortcuts.parse_binary_vdf(self.vdf.read_bytes())["shortcuts"]

    def script(self, *args, installer=False, status=0, **env):
        command = ["bash", ROOT / "install.sh", "--uninstall"] if installer else [self.link, "uninstall"]
        result = sp.run([*command, *args], env=self.env | env, stdin=sp.DEVNULL, capture_output=True, text=True)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def invoke(self, *args, status=0, root=None):
        out = io.StringIO()
        with (redirect_stdout(out), redirect_stderr(out),
              mock.patch.object(uninstall, "program_root", return_value=(root, "Remove the package."))):
            self.assertEqual(cli.entrypoint(["uninstall", *args]), status, out.getvalue())
        return out.getvalue()

    def assert_integrations_gone(self):
        self.assertFalse(os.path.lexists(self.link))
        self.assertEqual(list(self.share.rglob("*.desktop")) + list(self.home.glob("Desktop/*")), [])
        self.assertEqual(list(self.share.rglob("spice2tux.svg")), [])
        self.assertEqual({k: v.get("AppName") for k, v in self.steam().items()}, {"0": "Other", "1": "Last"})
        self.assertEqual((self.game / "spice64.exe").read_text(), "spice2x")

    # Steam really is running on some developers' machines, so real processes only check when there's nothing in it.
    def without_steam(self):
        shortcuts.remove_from_steam([self.vdf])

    def test_both_routes_keep_settings_and_can_reinstall(self):
        self.play()
        self.without_steam()
        for installer in (False, True):
            with self.subTest(installer=installer):
                self.install()
                self.assertIn("--purge", self.script("--yes", installer=installer))
                self.assert_integrations_gone()
                self.assertEqual({p.name for p in self.data.iterdir()}, {"games", "games.json", "runtime"})
                self.assertEqual([p.name for p in (self.data / "runtime").iterdir()], ["dxvk"])
                self.assertTrue(config.load_game_config(self.state).fps)
                self.assertTrue((self.state / "prefix/dosdevices/g:").is_symlink())

    def test_both_routes_purge_everything(self):
        self.play()
        self.without_steam()
        for installer in (False, True):
            with self.subTest(installer=installer):
                self.install()
                config.save_game_config(self.state, config.GameConfig())
                config.save_sidebar_width(300)
                config.release_check_file().touch()
                self.script("--purge", "--yes", installer=installer)
                self.assertFalse(self.data.exists())
                self.assert_integrations_gone()

    def test_installer_finds_custom_folders(self):
        env = {"SPICE2TUX_HOME": str(self.home / "apps/s2t"), "SPICE2TUX_BIN_DIR": str(self.home / "tools")}
        self.install(**env)
        self.assertTrue((self.home / "tools/spice2tux").exists())
        self.script("--yes", installer=True, **env)
        self.assertEqual([*(self.home / "tools").iterdir(), *(self.home / "apps").iterdir()], [])
        self.assertIn("nothing to remove", self.script(installer=True, **env))

    def test_installer_rejects_mistakes_without_installing(self):
        for args in (["--uninstal"], ["--purge"], ["--uninstall", "--prge"]):
            result = sp.run(["bash", ROOT / "install.sh", *args], env=self.env, capture_output=True)
            self.assertEqual(result.returncode, 2, args)
        self.assertFalse(self.data.exists())

    def test_packaged_program_is_left_to_the_package_manager(self):
        self.play()
        self.assertIn("Remove the package.", self.invoke("--yes"))
        self.assert_integrations_gone()
        self.assertTrue((self.data / "games.json").is_file())
        self.assertIn("nothing to remove", self.invoke())
        root = Path("/usr/lib/spice2tux")
        with (mock.patch.object(config, "install_root", return_value=root),
              mock.patch.object(uninstall.shutil, "which", return_value="pacman"),
              mock.patch.object(uninstall.sp, "run", return_value=sp.CompletedProcess([], 0, "spice2tux-bin\n"))):
            self.assertEqual(uninstall.program_root(),
                             (None, "To remove the program too, run: sudo pacman -R spice2tux-bin"))

    def test_source_checkout_is_never_the_program(self):
        root, advice = uninstall.program_root()
        self.assertIsNone(root)
        self.assertIn(str(ROOT), advice)
        self.install()
        self.assertEqual(uninstall.program_root(), (self.data, ""))

    def snapshot(self):
        return {p: p.lstat().st_mtime_ns for p in self.home.rglob("*")}

    def test_refusals_remove_nothing(self):
        self.play()
        before = self.snapshot()
        with mock.patch("sys.stdin", io.StringIO()):  # Tests can run in a terminal, where this would ask.
            self.assertIn("--yes", self.invoke(status=1))
        self.steam_running.return_value = True
        self.assertIn("Exit Steam", self.invoke("--yes", status=1))
        self.steam_running.return_value = False
        with (self.state / "launch.lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertIn("still running", self.invoke("--yes", status=1))
        self.assertIn("--prge", self.invoke("--prge", status=1))
        with mock.patch("sys.stdin") as stdin, mock.patch("builtins.input", side_effect=["", "n", EOFError]) as ask:
            stdin.isatty.return_value = True
            for _ in range(3):
                self.assertIn("Nothing was removed", self.invoke("--purge", status=1))
            self.assertEqual(ask.call_count, 3)
        self.assertEqual(self.snapshot(), before)

    def test_ctrl_c_at_the_installers_question(self):
        self.play()
        before = self.snapshot()
        with (redirect_stdout(io.StringIO()), mock.patch("sys.stdin"),
              mock.patch("builtins.input", side_effect=KeyboardInterrupt)):
            self.assertEqual(uninstall.from_installer(str(self.data), str(self.link.parent)), 130)
        self.assertEqual(self.snapshot(), before)

    def test_purge_refuses_when_a_game_is_inside(self):
        inside = self.state / "prefix/drive_c/iidx"
        inside.mkdir(parents=True)
        config.register_game(inside, "Inside")
        self.assertIn("Inside", self.invoke("--purge", "--yes", status=1))
        self.assertTrue(inside.is_dir())

    def test_purge_leaves_unknown_files(self):
        self.play()
        (self.data / "games/my notes").mkdir()
        self.assertIn("didn't make", self.invoke("--purge", "--yes"))
        self.assertEqual([p.name for p in self.data.rglob("*")], ["games", "my notes"])

    def test_own_prefix_gets_its_dlls_back_even_with_purge(self):
        self.play()
        prefix = self.home / "my prefix"
        system = prefix / "drive_c/windows/system32"
        system.mkdir(parents=True)
        (self.data / "runtime/dxvk/d3d11.dll").touch()
        for name in ("d3d9.dll", "d3d11.dll"):
            (system / name).symlink_to(self.data / "runtime/dxvk" / name)
        (system / "d3d9.dll.wine-orig").write_text("wine")
        (system / "theirs.dll").symlink_to(self.game / "spice64.exe")
        config.save_game_config(self.state, config.GameConfig(wine_prefix="~/my prefix"))
        (self.data / "display.lock").touch()
        (self.data / "display-turned-back").touch()
        self.assertIn(f"stays in {prefix}", self.invoke("--purge", "--yes"))
        self.assertEqual({p.name for p in system.iterdir()}, {"d3d9.dll", "theirs.dll"})
        self.assertEqual((system / "d3d9.dll").read_text(), "wine")
        self.assertFalse(self.data.exists())

    def test_unreadable_steam_library_is_reported_and_kept(self):
        self.play()
        self.vdf.write_bytes(b"broken")
        self.assertIn("from Steam yourself", self.invoke("--yes"))
        self.assertEqual(self.vdf.read_bytes(), b"broken")

    def test_program_stays_when_something_fails(self):
        self.play()
        self.install()
        with mock.patch.object(shortcuts, "remove_from_steam", side_effect=OSError("Read-only")):
            self.assertIn("still installed", self.invoke("--yes", status=1, root=self.data))
        self.assertTrue(self.link.exists())
        self.invoke("--yes", root=self.data)
        self.assert_integrations_gone()


if __name__ == "__main__":
    unittest.main()
