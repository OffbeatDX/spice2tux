"""Copying a setup between installations. Every game date, server and card here is invented."""
import fcntl
import json
import os
from pathlib import Path
import shutil
import struct
import tempfile
import time
import unittest
from unittest import mock

from spice2tux import commands, config, game, setups, web_gui

PE64 = b"MZ" + bytes(58) + struct.pack("<I", 64) + b"PE\0\0" + struct.pack("<H", 0x8664)


class CopySetupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        env = {"HOME": str(self.root), "XDG_DATA_HOME": str(self.root / "data"), "PATH": os.environ["PATH"]}
        patched = mock.patch.dict(os.environ, env, clear=True)
        patched.start()
        self.addCleanup(patched.stop)
        self.old, self.new = self.add("Old Cab", "KDZ"), self.add("new", "LDJ")

    def add(self, name, model, dll="bm2dx.dll"):
        folder = self.root / "Games" / name
        (folder / "modules").mkdir(parents=True)
        (folder / "modules" / dll).write_bytes(PE64)
        (folder / "prop").mkdir()
        (folder / "prop/ea3-config.xml").write_text(f"<ea3><soft><model>{model}</model></soft></ea3>")
        web_gui._register(folder)
        return folder

    def roaming(self, folder):
        return game.spicecfg_path(folder, config.game_state_dir(folder) / "prefix", None).parent

    def controls(self, folder, text="mine", options=""):
        path = self.roaming(folder) / "spicetools.xml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'<games><game name="Beatmania IIDX"><buttons><button name="{text}"/></buttons>'
                        f"<options>{options}</options></game></games>", encoding="utf-8")
        return path

    def save(self, folder, **values):
        config.save_game_config(config.game_state_dir(folder), config.GameConfig(**values))

    def load(self, folder):
        return config.load_game_config(config.game_state_dir(folder))

    def data(self, folder):
        return web_gui._game_data(config.find_registered_game(str(folder)))

    def test_settings_and_controls_are_copied(self):
        (self.old / "hook.dll").write_bytes(b"")
        (self.old / "Shared.dll").write_bytes(b"")
        (self.new / "modules/shared.dll").write_bytes(b"")
        self.save(self.old, name="My cab", audio_preset="safe", wine_prefix="", exe="custom.exe",
                  extra_spice_args=["-w", "-k", "hook.dll", "-k", "Shared.dll", "-e", f"{self.old}/prop/ea3-config.xml"])
        self.save(self.new, name="New cab")
        controls = self.controls(self.old, options=f'<option name="x" value="Z:{self.old}/x"/>'.replace("/x", "\\x"))
        extras = controls.parent / "spice2x"
        extras.mkdir()
        for name in ("spicetools_camera_control.json", "spicetools_patch_manager.json", "spicetools_card_manager.json"):
            (extras / name).write_text(name)
        (controls.parent / "spicetools_presets.xml").write_text("older place")
        self.assertFalse(self.data(self.new)["has_setup"])
        self.assertTrue(self.data(self.old)["has_setup"])
        self.assertTrue(self.data(self.old)["has_cards"])
        self.assertEqual(self.data(self.old)["series"], self.data(self.new)["series"])

        updated, notes, copied = web_gui.copy_setup(self.old, self.new)
        self.assertTrue(copied)
        saved = self.load(self.new)
        self.assertEqual((saved.name, saved.audio_preset, saved.exe), ("New cab", "safe", ""))
        self.assertEqual(saved.extra_spice_args[-1], f"{self.new}/prop/ea3-config.xml")
        self.assertIn("hook.dll", notes)
        self.assertNotIn("hared.dll", notes)
        self.assertTrue(updated["has_spicecfg"])
        copied = self.roaming(self.new)
        self.assertEqual({path.name for path in (copied / "spice2x").iterdir()},
                         {"spicetools_camera_control.json", "spicetools_presets.xml"})
        self.assertIn(str(self.old), controls.read_text())  # The other game stays as it was.
        self.assertEqual(self.load(self.old).name, "My cab")

        self.controls(self.new, "edited")
        web_gui.copy_setup(self.old, self.new, cards=True)
        self.assertTrue((copied / "spice2x/spicetools_card_manager.json").is_file())
        self.assertIn("mine", (copied / "spicetools.xml").read_text())
        backup = config.game_state_dir(self.new) / setups.BACKUP
        self.assertIn("edited", next(backup.rglob("spicetools.xml")).read_text())
        self.assertEqual(json.loads((backup / "config.json").read_text())["name"], "New cab")

    def test_paths_in_spicecfg_options_follow_the_new_folder(self):
        windows = lambda path: "Z:" + str(path).replace("/", "\\")
        self.controls(self.old, options=f'<option name="Hook" value="{windows(self.old)}\\a.dll"/>'
                                        f'<option name="Other" value="{windows(self.old)}2\\a.dll"/>')
        web_gui.copy_setup(self.old, self.new)
        text = (self.roaming(self.new) / "spicetools.xml").read_text()
        self.assertIn(windows(self.new) + "\\a.dll", text)
        self.assertIn(windows(self.old) + "2\\a.dll", text)

    def test_own_prefixes_are_left_alone(self):
        own = self.root / "Own Prefix"
        self.controls(self.old)
        self.save(self.old, fps=True)
        self.save(self.new, wine_prefix=str(own))
        _, notes, controls = web_gui.copy_setup(self.old, self.new)
        self.assertIn("weren’t copied", notes)
        self.assertFalse(controls)
        self.assertFalse(own.exists())
        self.assertEqual((self.load(self.new).fps, self.load(self.new).wine_prefix), (True, str(own)))
        # The other way round, only the settings move. The game keeps its own prefix.
        other = self.add("other", "LDJ")
        path = game.spicecfg_path(self.new, own, None)
        path.parent.mkdir(parents=True)
        path.write_text("<games/>")
        self.assertFalse(self.data(other)["has_setup"])
        web_gui.copy_setup(self.new, other)
        self.assertEqual(self.load(other).wine_prefix, "")
        self.assertEqual((self.roaming(other) / "spicetools.xml").read_text(), "<games/>")

    def test_wrong_games_running_games_and_failures_change_nothing(self):
        self.save(self.old, fps=True)
        self.controls(self.old)
        self.save(self.new, guest=True)
        before = self.controls(self.new, "keep").read_bytes()
        volt = self.add("volt", "KFC", "soundvoltex.dll")
        for source, target, reason in ((self.old, volt, "different games"), (self.old, self.old, "two different")):
            with self.assertRaisesRegex(ValueError, reason):
                web_gui.copy_setup(source, target)
        for running in (self.old, self.new):
            with (config.game_state_dir(running) / "launch.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                with self.assertRaisesRegex(ValueError, "still running"):
                    web_gui.copy_setup(self.old, self.new)
        with mock.patch.object(config, "save_game_config", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                web_gui.copy_setup(self.old, self.new)
        state = config.game_state_dir(self.new)
        self.assertEqual(list(state.glob("before-copy*")), [])
        # If the old files can't be put back either, the backup stays.
        write = setups._write

        def full(path, data):
            if "before-copy" not in str(path):
                path.write_bytes(b"")
                raise OSError("disk full")
            write(path, data)

        with mock.patch.object(setups, "_write", full), self.assertRaises(OSError):
            web_gui.copy_setup(self.old, self.new)
        kept, = (path for path in state.glob("before-copy.*/**/spicetools.xml"))
        self.assertEqual(kept.read_bytes(), before)
        write(self.roaming(self.new) / "spicetools.xml", before)
        self.assertEqual((self.roaming(self.new) / "spicetools.xml").read_bytes(), before)
        self.assertTrue(self.load(self.new).guest)
        self.assertFalse(self.load(self.new).fps)

    def test_everything_else_in_spicecfgs_file_stays(self):
        path = self.controls(self.old)
        data = (b'<?xml version="1.0" encoding="UTF-8"?>\n<!-- kept --><games><game name="Museca"/><game name="Jubeat"><options>'
                b'<option name="Hook" value="only-other.dll"/></options></game><game name="Scotto"/><game name="Beatmania IIDX">'
                b'<buttons><button devid="\x83R\x83\x93"/></buttons><options><option name="Hook" value="OLD/a&amp;b.dll"/>'
                b"</options></game></games>")
        for name in ("only-other.dll", "a&b.dll"):
            (self.old / name).write_bytes(b"")
        path.write_bytes(data.replace(b"OLD", os.fsencode(self.old)))
        _, notes, _ = web_gui.copy_setup(self.old, self.new)
        copied = (self.roaming(self.new) / "spicetools.xml").read_bytes()
        self.assertEqual(copied, data.replace(b"OLD", os.fsencode(self.new)))
        self.assertIn("a&b.dll", notes)
        self.assertNotIn("only-other", notes)
        damaged = b'<game name="X">' * 20000
        started = time.monotonic()
        self.assertEqual(setups._follow_options(damaged, self.old, self.new, "LDJ"), (damaged, []))
        self.assertLess(time.monotonic() - started, 2)

    def test_wine_drives_and_links(self):
        prefix = config.game_state_dir(self.new) / "prefix"
        self.controls(self.old)
        custom = config.game_state_dir(self.old) / "prefix/drive_c/cfg/my.xml"
        custom.parent.mkdir()
        custom.write_text("<games><game/></games>")
        self.save(self.old, extra_spice_args=["-cfgpath", "C:\\cfg\\my.xml"])
        web_gui.copy_setup(self.old, self.new)  # Before Wine has made its drives.
        self.assertEqual((prefix / "drive_c/cfg/my.xml").read_text(), custom.read_text())
        self.assertFalse((prefix / "dosdevices").exists())

        (prefix / "dosdevices").mkdir()
        (prefix / "dosdevices/z:").symlink_to("/")
        (self.old / "hook.dll").write_bytes(b"")
        self.save(self.old, extra_spice_args=["-k", f"Z:{self.old}/hook.dll".replace("/", "\\")])
        self.assertIn("hook.dll", web_gui.copy_setup(self.old, self.new)[1])

        # Files stay out of a folder that a link leads to.
        outside = self.root / "outside"
        outside.mkdir()
        roaming = self.roaming(self.new)
        shutil.rmtree(roaming)
        roaming.symlink_to(outside)
        (self.roaming(self.old) / "spicetools_presets.xml").write_text("presets")
        self.assertIn("weren’t copied", web_gui.copy_setup(self.old, self.new)[1])
        self.assertEqual(list(outside.iterdir()), [])

    def test_scripts_and_program(self):
        for name in ("run me.sh", "after.sh"):
            (self.old / name).write_text("#!/bin/sh")
            (self.old / name).chmod(0o755)
        for name in ("spice.exe", "spice64.exe"):
            (self.new / name).write_bytes(PE64)
        self.save(self.old, exe="spice.exe", pre_launch=f"{self.old}/run me.sh", post_exit=f"'{self.old}/after.sh' -x")
        notes = web_gui.copy_setup(self.old, self.new)[1]
        saved = self.load(self.new)
        self.assertEqual((saved.exe, saved.pre_launch), ("", f"{self.new}/run me.sh"))
        self.assertIn("run me.sh, after.sh", notes)

    def test_older_codes_belong_to_the_same_game(self):
        for older, newest in (("JDX", "MDX"), ("K44", "L44"), ("LBR", "MBR"), ("LDJ", "LDJ"), ("", "")):
            self.assertEqual(game.series(older), newest)

    def test_command(self):
        self.save(self.old, fps=True)
        with mock.patch("sys.stdout"):
            self.assertEqual(commands.COMMANDS["copy-setup"].run([str(self.old), str(self.new)]), 0)
        self.assertTrue(self.load(self.new).fps)
        with self.assertRaisesRegex(ValueError, "Usage"):
            commands.copy_setup([str(self.old)])


if __name__ == "__main__":
    unittest.main()
