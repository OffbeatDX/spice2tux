"""Copying a setup between installations. Every game date, server and card here is invented."""
import fcntl
import io
import json
import os
from pathlib import Path
import shutil
import struct
import tempfile
import time
import unittest
from unittest import mock

from spice2tux import __main__ as cli, commands, config, game, lights, setups, web_gui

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

    def backups(self, folder):
        return setups.backups(config.game_state_dir(folder))

    def back_up(self, folder, reason="spicecfg"):
        made = setups.back_up(folder, config.game_state_dir(folder), reason)
        setups.prune(config.game_state_dir(folder), made)
        return made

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
        self.assertEqual(self.data(self.old)["series"], self.data(self.new)["series"])

        updated, notes, copied = web_gui.copy_setup(self.old, self.new)
        self.assertTrue(copied.controls)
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
        backup = self.backups(self.new)[0]
        self.assertEqual(backup.label, "Before copying from beatmania IIDX")
        self.assertIn(b"edited", next(data for name, data in backup.files.items() if name.endswith("spicetools.xml")))
        self.assertEqual(json.loads(backup.files["config.json"])["audio_preset"], "safe")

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
        _, notes, copied = web_gui.copy_setup(self.old, self.new)
        self.assertIn("weren’t copied", notes)
        self.assertFalse(copied.controls)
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
        self.assertEqual(web_gui.list_backups(self.new)[0]["changes"], [])
        # If the old files can't be put back either, the backup stays.
        write = setups._write

        def full(path, data):
            if setups.BACKUPS not in str(path):
                path.write_bytes(b"")
                raise OSError("disk full")
            write(path, data)

        with mock.patch.object(setups, "_write", full), self.assertRaises(OSError):
            web_gui.copy_setup(self.old, self.new)
        kept, = (data for name, data in self.backups(self.new)[0].files.items() if name.endswith("spicetools.xml"))
        self.assertEqual(kept, before)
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

    def account(self, name, **more):
        return "".join(f'<option name="{key}" value="{name}"/>' for key in ("url", "p", "card0", "pinmacro1", *more))

    def test_a_game_can_keep_its_own_server_and_cards(self):
        flags = lambda name: ["-url", name, "-w", "-p", name, "-card0", name, "-urlslash", "1"]
        path = self.controls(self.old, options=self.account("theirs") + '<option name="w" value="/ENABLED"/>')
        path.write_text(path.read_text().replace("<options>", '<keypads devid1="pad" cardpath1="theirs.txt"/><options>'))
        (path.parent / "spicetools_card_manager.json").write_text("theirs")
        self.save(self.old, extra_spice_args=flags("theirs"), fps=True)
        path = self.controls(self.new, "replaced", self.account("ours"))
        path.write_text(path.read_text().replace("<options>", '<keypads cardpath2="ours.txt"/><options>'))
        (path.parent / "spicetools_card_manager.json").write_text("ours")
        self.save(self.new, extra_spice_args=["-ea", *flags("ours")])
        undo = web_gui.copy_setup(self.old, self.new, account=False)[2].undo
        text = path.read_text()
        self.assertNotIn("theirs", text)
        self.assertNotIn("replaced", text)
        self.assertEqual(game.saved_options(path, "LDJ"),
                         {"w": "/ENABLED", "url": "ours", "p": "ours", "card0": "ours", "pinmacro1": "ours"})
        self.assertIn('<keypads cardpath2="ours.txt" devid1="pad"/>', text)
        self.assertEqual((path.parent / "spicetools_card_manager.json").read_text(), "ours")
        self.assertEqual(self.load(self.new).extra_spice_args,
                         ["-w", "-url", "ours", "-p", "ours", "-card0", "ours", "-urlslash", "1"])
        web_gui.restore_setup(self.new, undo)
        self.assertIn("replaced", path.read_text())
        # With them, everything comes from the other game.
        web_gui.copy_setup(self.old, self.new, cards=True)
        self.assertNotIn("ours", path.read_text())
        self.assertIn("theirs.txt", path.read_text())
        self.assertNotIn("ours", self.load(self.new).extra_spice_args)

    def test_keeping_a_server_works_with_any_layout(self):
        name = '<game name="Beatmania IIDX"'
        option = '<option name="url" value="mine"/>'
        own = f"<games>{name}><options>{option}</options></game></games>".encode()
        kept = f"<games>{name}><options>{option}</options></game></games>"
        for data, expected in (
            (f"<games>{name}/></games>", kept),
            (f"<games>{name}></game></games>", kept),
            (f"<games>{name}><options/></game></games>", kept),
            (f"<games>{name}><options><option name='url' value='a>b'></option></options></game></games>", kept),
            ("<games/>", kept),
            ("<games></games>", kept),
            ("damaged", "damaged"),
        ):
            with self.subTest(data=data):
                self.assertEqual(setups._keep_account(data.encode(), own).decode(), expected)
        # A game without a server of its own doesn't get the other one's.
        self.assertEqual(setups._keep_account(own, b"").decode(), f"<games>{name}><options></options></game></games>")
        shift_jis = b'<games><game name="X"><buttons><button devid="\x83R"/></buttons></game></games>'
        self.assertEqual(setups._keep_account(shift_jis, b""), shift_jis)
        started = time.monotonic()
        setups._keep_account(b'<game name="X"><option ' * 20000, own)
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

    def test_restoring_and_undoing(self):
        self.save(self.new, name="Cab", fps=True)
        controls = self.controls(self.new, "first")
        extras = controls.parent / "spice2x"
        extras.mkdir()
        cards, patches = extras / "spicetools_card_manager.json", extras / "spicetools_patch_manager.json"
        cards.write_text("old cards")
        first = self.back_up(self.new)
        self.assertEqual(web_gui.list_backups(self.new)[0]["changes"], [])
        self.save(self.new, name="Renamed", guest=True)
        self.controls(self.new, "second")
        cards.write_text("new cards")
        patches.write_text("patches")
        shown, = web_gui.list_backups(self.new)
        self.assertEqual((shown["changes"], shown["cards"]),
                         (["launch settings", "controls", "options", "patches"], "replace"))

        game_data, note, undo = web_gui.restore_setup(self.new, first)
        self.assertEqual((note, game_data["has_backups"]), ("", True))
        saved = self.load(self.new)
        self.assertEqual((saved.name, saved.fps, saved.guest), ("Renamed", True, False))
        self.assertIn("first", controls.read_text())
        self.assertFalse(patches.exists())
        self.assertEqual(cards.read_text(), "new cards")
        self.assertEqual([backup.label for backup in self.backups(self.new)],
                         ["Before restoring a setup", "Before opening spicecfg"])

        web_gui.restore_setup(self.new, undo)
        self.assertTrue(self.load(self.new).guest)
        self.assertIn("second", controls.read_text())
        self.assertEqual(patches.read_text(), "patches")
        web_gui.restore_setup(self.new, first, cards=True)
        self.assertEqual(cards.read_text(), "old cards")
        with self.assertRaisesRegex(ValueError, "no longer there"):
            web_gui.restore_setup(self.new, "../config")

    def test_a_copy_onto_a_new_game_can_be_undone(self):
        self.save(self.old, fps=True)
        controls = self.controls(self.old)
        (controls.parent / "spicetools_card_manager.json").write_text("cards")
        web_gui.copy_setup(self.old, self.new, cards=True)
        backup, = web_gui.list_backups(self.new)
        self.assertEqual(backup["cards"], "remove")
        web_gui.restore_setup(self.new, backup["id"], cards=True)
        self.assertFalse(self.data(self.new)["has_setup"])
        self.assertFalse(list(self.roaming(self.new).rglob("*card_manager.json")))

    def test_options_are_read_despite_a_strange_device_name(self):
        path = self.controls(self.old, "PLACE", '<option name="iidxtdj" value="/ENABLED"/>')
        path.write_bytes(path.read_bytes().replace(b"PLACE", b"Pad \x80"))
        self.assertEqual(game.saved_options(path, "LDJ"), {"iidxtdj": "/ENABLED"})

    def test_controller_lights_come_with_the_controls(self):
        self.controls(self.old)
        old, new = (config.game_state_dir(folder) for folder in (self.old, self.new))
        (old / "prefix/system.reg").write_text(
            '[System\\\\ControlSet001\\\\Services\\\\winebus] 1\n"EnableHidraw"=str(7):"1CCF:8048\\0"\n')
        self.assertEqual(lights.enabled_ids(old / "prefix"), ["1CCF:8048"])
        _, _, copied = web_gui.copy_setup(self.old, self.new)
        self.assertEqual(lights.requested(new), {"1CCF:8048"})
        # Other controls can need the controller without its lights.
        web_gui.restore_setup(self.new, copied.undo, cards=False)
        self.assertEqual(lights.requested(new), set())

    def test_restoring_also_brings_back_how_lights_were(self):
        def enable(state, *ids):
            (state / "prefix").mkdir(parents=True, exist_ok=True)
            (state / "prefix/system.reg").write_text(
                '[System\\\\ControlSet001\\\\Services\\\\winebus] 1\n"EnableHidraw"=str(7):"'
                + "".join(f"{i}\\0" for i in ids) + '"\n')

        self.controls(self.old, "lit")
        self.controls(self.new, "unlit")
        old, new = (config.game_state_dir(folder) for folder in (self.old, self.new))
        enable(old, "1CCF:8048")
        _, _, copied = web_gui.copy_setup(self.old, self.new)
        enable(new, "1CCF:8048")  # The next launch did this.
        lights.request(new, set())
        _, _, undo = web_gui.restore_setup(self.new, copied.undo)
        self.assertEqual((lights.requested(new), lights.turned_off(new)), (set(), {"1CCF:8048"}))
        # Undoing that before a launch leaves nothing to change.
        web_gui.restore_setup(self.new, undo)
        self.assertEqual((lights.requested(new), lights.turned_off(new)), (set(), set()))
        # The same goes for controls that come from a game without lights.
        enable(old)
        self.controls(self.old, "other")
        web_gui.copy_setup(self.old, self.new)
        self.assertEqual(lights.turned_off(new), {"1CCF:8048"})

    def test_controls_from_before_fixing_lights_come_back_without_them(self):
        path = self.controls(self.new, "VID_1CCF&amp;PID_8048")
        self.controls(self.old, "other")
        state = config.game_state_dir(self.new)
        lights.request(state, {"1CCF:8048"}, new={"1CCF:8048"})  # Fix Lights did this.
        backup = self.back_up(self.new)
        self.assertEqual(self.backups(self.new)[0].lights, [])
        web_gui.copy_setup(self.new, self.old)
        self.assertEqual(lights.requested(config.game_state_dir(self.old)), set())
        (state / "prefix/system.reg").write_text(
            '[System\\\\ControlSet001\\\\Services\\\\winebus] 1\n"EnableHidraw"=str(7):"1CCF:8048\\0"\n')
        lights.applied(state, ["1CCF:8048"])
        for text in ("VID_1CCF&amp;PID_8048", "new"):  # Whether or not they were set up again.
            self.controls(self.new, text)
            self.assertIn("controls", web_gui.list_backups(self.new)[-1]["changes"])
            web_gui.restore_setup(self.new, backup)
            self.assertIn("PID_8048", path.read_text())
            self.assertEqual(lights.turned_off(state), {"1CCF:8048"})
            lights.request(state, set())

    def test_older_backups_leave_the_lights_setting_alone(self):
        self.controls(self.new, "first")
        backup = self.back_up(self.new)
        self.controls(self.new, "second")
        state = config.game_state_dir(self.new)
        lights.request(state, {"1CCF:8048"})
        found = setups.backups(state)
        found[0].lights = None
        with mock.patch.object(setups, "backups", return_value=found):
            web_gui.restore_setup(self.new, backup)
        self.assertFalse((state / lights.REQUEST).exists())

    def test_buffers_set_in_a_terminal_come_along(self):
        old, new = (config.game_state_dir(folder) for folder in (self.old, self.new))
        for state in (old, new):
            state.mkdir(parents=True, exist_ok=True)
        (old / "pw-quantum").write_text("256\n")
        (new / "asio-buffer").write_text("128\n")
        self.assertTrue(self.data(self.old)["has_setup"])

        def sizes():
            return [(new / name).read_text().strip() if (new / name).exists() else "" for name in config.SIZES]

        _, _, copied = web_gui.copy_setup(self.old, self.new)
        self.assertEqual(sizes(), ["256", ""])
        entry = config.find_registered_game(str(self.new))
        backup = next(item for item in self.backups(self.new) if item.id == copied.undo)
        self.assertEqual(setups.compare(entry, backup).parts, ["launch settings"])
        _, _, undo = web_gui.restore_setup(self.new, copied.undo)
        self.assertEqual(sizes(), ["", "128"])
        web_gui.restore_setup(self.new, undo)
        self.assertEqual(sizes(), ["256", ""])
        # A backup from before these were included doesn't change them.
        for name in config.SIZES:
            del backup.files[name]
        self.assertEqual(setups.compare(entry, backup).parts, [])

    def test_only_a_few_different_backups_are_kept(self):
        self.controls(self.new, "copied over")
        copied = self.back_up(self.new, "copy")
        self.assertEqual(self.back_up(self.new), copied)  # The same setup isn't kept twice.
        for number in range(8):
            self.controls(self.new, f"visit {number}")
            self.back_up(self.new)
            self.back_up(self.new)
        kept = self.backups(self.new)
        self.assertEqual([backup.reason for backup in kept], ["spicecfg"] * 5 + ["copy"])
        self.assertIn(b"visit 7", b"".join(filter(None, kept[0].files.values())))
        self.assertEqual(len({backup.id for backup in kept}), 6)
        path = config.game_state_dir(self.new) / setups.BACKUPS / f"{copied}.zip"
        self.assertEqual(path.stat().st_mode & 0o77, 0)  # It can have cards.
        path.write_bytes(b"damaged")
        self.assertEqual(len(self.backups(self.new)), 5)

    def test_a_failed_restore_changes_nothing(self):
        self.save(self.new, fps=True)
        controls = self.controls(self.new, "first")
        first = self.back_up(self.new)
        self.save(self.new, guest=True)
        self.controls(self.new, "second")
        with mock.patch.object(config, "save_game_config", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                web_gui.restore_setup(self.new, first)
        self.assertIn("second", controls.read_text())
        self.assertTrue(self.load(self.new).guest)
        with (config.game_state_dir(self.new) / "launch.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaisesRegex(ValueError, "still running"):
                web_gui.restore_setup(self.new, first)

    def test_restoring_leaves_own_prefixes_alone(self):
        own = self.root / "Own Prefix"
        path = game.spicecfg_path(self.new, own, None)
        path.parent.mkdir(parents=True)
        path.write_text("first")
        self.save(self.new, wine_prefix=str(own), fps=True)
        first = self.back_up(self.new)
        self.save(self.new, wine_prefix=str(own))
        path.write_text("second")
        self.assertIn("a Wine prefix you chose", web_gui.restore_setup(self.new, first)[1])
        self.assertTrue(self.load(self.new).fps)
        self.assertEqual(path.read_text(), "second")

    def test_links_that_wine_adds_later_change_nothing(self):
        drive = config.game_state_dir(self.new) / "prefix/drive_c"
        settings = drive / "users/steamuser/AppData/Roaming/spicetools.xml"
        settings.parent.mkdir(parents=True)
        settings.write_text("first")
        custom = drive / "cfg/my.xml"
        custom.parent.mkdir()
        custom.write_text("custom")
        for args in ([], ["-cfgpath", "C:\\cfg\\my.xml"],
                     ["-cfgpath", "C:\\users\\steamuser\\AppData\\Roaming\\spicetools.xml"]):
            self.save(self.new, extra_spice_args=args)
            self.back_up(self.new, "copy")
        cli.share_user_folder(drive.parent, io.StringIO())
        (drive.parent / "dosdevices").mkdir()
        (drive.parent / "dosdevices/c:").symlink_to("../drive_c")
        for backup in web_gui.list_backups(self.new):
            self.assertLessEqual(set(backup["changes"]), {"launch settings"})
            web_gui.restore_setup(self.new, backup["id"])
            self.assertEqual((settings.read_text(), custom.read_text()), ("first", "custom"))

    def test_undo_is_exact_with_other_places_and_prefixes(self):
        drive = config.game_state_dir(self.new) / "prefix/drive_c"
        custom = drive / "cfg/my.xml"
        custom.parent.mkdir(parents=True)
        custom.write_text("custom")
        self.save(self.new, extra_spice_args=["-cfgpath", "C:\\cfg\\my.xml"])
        first = self.back_up(self.new)
        custom.unlink()
        self.save(self.new)
        settings = self.controls(self.new, "later")
        undo = web_gui.restore_setup(self.new, first)[2]
        self.assertTrue(custom.is_file())
        first = web_gui.restore_setup(self.new, undo)[2]
        self.assertFalse(custom.exists())
        self.assertIn("later", settings.read_text())
        # A game that has its own prefix by now keeps it, and the files in the old one.
        self.save(self.new, wine_prefix=str(self.root / "own"))
        self.assertIn("Wine prefix", web_gui.restore_setup(self.new, first)[1])
        self.assertEqual(self.load(self.new).wine_prefix, str(self.root / "own"))
        self.assertIn("later", settings.read_text())
        self.save(self.new, wine_prefix=str(self.root / "own"), guest=True)
        self.back_up(self.new)
        self.assertEqual(list(self.backups(self.new)[0].files), ["config.json", *config.SIZES])

    def test_restoring_never_costs_the_backup_or_other_copies(self):
        for number in range(5):
            self.controls(self.new, f"copy {number}")
            self.back_up(self.new, "copy")
        copies = [backup.id for backup in self.backups(self.new)]
        self.controls(self.new, "now")
        with mock.patch.object(config, "save_game_config", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                web_gui.restore_setup(self.new, copies[-1])
        self.assertLessEqual(set(copies), {backup.id for backup in self.backups(self.new)})
        undo = web_gui.restore_setup(self.new, copies[-1])[2]
        kept = [backup.id for backup in self.backups(self.new)]
        self.assertIn(copies[-1], kept)
        for _ in range(3):
            web_gui.restore_setup(self.new, undo)
            web_gui.restore_setup(self.new, copies[-1])
        self.assertIn("copy 0", (self.roaming(self.new) / "spicetools.xml").read_text())
        self.assertEqual([backup.id for backup in self.backups(self.new)], kept)

    def test_opening_spicecfg_after_a_restore_keeps_both_setups(self):
        def has(text):
            return any(text.encode() in b"".join(filter(None, backup.files.values()))
                       for backup in self.backups(self.new))

        self.save(self.new)
        for number in range(5):
            self.controls(self.new, f"copy {number}")
            self.back_up(self.new, "copy")
        copies = self.backups(self.new)
        self.controls(self.new, "now")
        web_gui.restore_setup(self.new, copies[-1].id)
        self.back_up(self.new)
        self.assertTrue(has("copy 0"))
        web_gui.restore_setup(self.new, copies[2].id)  # From one old copy to another.
        self.back_up(self.new)
        self.assertTrue(has("copy 0") and has("copy 2") and has("now"))
        self.controls(self.new, "edited")
        self.back_up(self.new)
        self.assertTrue(has("copy 0") and has("now"))

    def test_opening_spicecfg_often_keeps_the_way_back_from_a_restore(self):
        for number in range(5):
            self.controls(self.new, f"visit {number}")
            self.back_up(self.new)
        self.controls(self.new, "visit 0")  # The oldest one.
        undo = web_gui.restore_setup(self.new, self.backups(self.new)[0].id)[2]
        for number in range(8):
            self.controls(self.new, f"later {number}")
            self.back_up(self.new)
        web_gui.restore_setup(self.new, undo)
        self.assertIn("visit 0", (self.roaming(self.new) / "spicetools.xml").read_text())

    def test_going_back_and_forth_adds_no_backups(self):
        for number in range(3):
            self.controls(self.new, f"copy {number}")
            self.back_up(self.new, "copy")
        self.controls(self.new, "visit")
        visit = self.back_up(self.new)
        self.controls(self.new, "now")
        undo = web_gui.restore_setup(self.new, visit)[2]
        visit = web_gui.restore_setup(self.new, undo)[2]  # This one stays now, however often spicecfg opens.
        kept = [backup.id for backup in self.backups(self.new)]
        self.assertEqual(len(kept), 5)
        for _ in range(3):
            self.assertEqual(web_gui.restore_setup(self.new, visit)[2], undo)
            self.assertEqual(web_gui.restore_setup(self.new, undo)[2], visit)
        self.assertEqual([backup.id for backup in self.backups(self.new)], kept)

    def test_any_earlier_restore_can_be_undone_after_many_visits(self):
        self.controls(self.new, "old")
        web_gui.restore_setup(self.new, self.back_up(self.new, "restore"))
        self.controls(self.new, "good")
        self.back_up(self.new)
        undo = web_gui.restore_setup(self.new, self.backups(self.new)[-1].id)[2]
        for number in range(8):
            self.controls(self.new, f"visit {number}")
            self.back_up(self.new)
        web_gui.restore_setup(self.new, undo)
        self.assertIn("good", (self.roaming(self.new) / "spicetools.xml").read_text())

    def test_another_prefix_or_a_failure_costs_no_backup(self):
        self.save(self.new, fps=True)
        controls = self.controls(self.new, "good")
        self.back_up(self.new)
        self.save(self.new, fps=True, wine_prefix=str(self.root / "own"))
        self.back_up(self.new)
        self.save(self.new)
        self.controls(self.new, "bad")
        web_gui.restore_setup(self.new, self.backups(self.new)[0].id)
        self.assertIn("good", controls.read_text())
        visit = self.back_up(self.new)
        with mock.patch.object(config, "save_game_config", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                web_gui.restore_setup(self.new, self.backups(self.new)[-1].id)
        self.assertIn(visit, [backup.id for backup in self.backups(self.new)])

    def test_a_clock_set_back_costs_no_backup(self):
        for number in range(5):
            self.controls(self.new, f"copy {number}")
            self.back_up(self.new, "copy")
        self.controls(self.new, "now")
        now = time.time_ns()
        with mock.patch.object(setups.time, "time_ns", return_value=now - 10**13):
            chosen = self.backups(self.new)[-1].id
            undo = web_gui.restore_setup(self.new, chosen)[2]
        self.assertLessEqual({chosen, undo}, {backup.id for backup in self.backups(self.new)})

    def test_failed_restores_never_cost_the_restored_backup(self):
        controls = self.controls(self.new, "good")
        chosen = self.back_up(self.new)
        for text in ("good", "b0", "b1", "b2", "b3"):
            self.controls(self.new, text)
            with mock.patch.object(config, "save_game_config", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    web_gui.restore_setup(self.new, chosen)
        self.controls(self.new, "b4")
        undo = web_gui.restore_setup(self.new, chosen)[2]
        self.assertIn("good", controls.read_text())
        self.assertLessEqual({chosen, undo}, {backup.id for backup in self.backups(self.new)})

    def test_files_that_were_absent_make_a_setup_different(self):
        self.controls(self.new)
        state = config.game_state_dir(self.new)
        custom = state.resolve() / "prefix/drive_c/cfg/my.xml"
        first = setups.back_up(self.new, state, "copy", also=[custom])
        custom.parent.mkdir()
        custom.write_text("later")
        self.assertNotEqual(self.back_up(self.new), first)
        self.assertEqual(len(self.backups(self.new)), 2)

    def test_cards_in_both_places_are_removed(self):
        roaming = self.controls(self.new).parent
        self.back_up(self.new)
        for folder in (roaming, roaming / "spice2x"):
            folder.mkdir(exist_ok=True)
            (folder / "spicetools_card_manager.json").write_text("cards")
        self.assertEqual(web_gui.list_backups(self.new)[0]["cards"], "remove")
        (roaming / "spice2x/spicetools_card_manager.json").unlink()
        self.back_up(self.new, "copy")  # With cards in the older place only.
        (roaming / "spice2x/spicetools_card_manager.json").write_text("copied")
        self.assertEqual(web_gui.list_backups(self.new)[0]["cards"], "replace")

    def test_settings_outside_the_prefix_stay(self):
        (self.new / "my.xml").write_text("first")
        self.save(self.new, extra_spice_args=["-cfgpath", "my.xml"], fps=True)
        first = self.back_up(self.new)
        self.save(self.new, extra_spice_args=["-cfgpath", "my.xml"])
        (self.new / "my.xml").write_text("second")
        self.assertIn("stay as they are", web_gui.restore_setup(self.new, first)[1])
        self.assertEqual((self.new / "my.xml").read_text(), "second")

    def test_a_moved_game_keeps_its_files(self):
        controls = self.controls(self.new, options=f'<option name="e" value="{self.new}/prop/ea3-config.xml"/>')
        text = controls.read_text().replace("<options>", f'<keypads cardpath1="{self.new}/card.txt"/><options>')
        controls.write_bytes(text.encode() + b"<!-- \x83\x5c -->")  # Device names aren't always UTF-8.
        self.back_up(self.new)
        before = controls.read_bytes()
        moved = self.new.with_name("moved & new")
        self.new.rename(moved)
        with mock.patch.object(config, "_save_registry", side_effect=OSError("disk full")), self.assertRaises(OSError):
            web_gui._locate(self.new, moved)
        self.assertEqual(controls.read_bytes(), before)
        updated, _ = web_gui._locate(self.new, moved)
        self.assertEqual(updated["model"], "LDJ")
        after = (self.roaming(moved) / "spicetools.xml").read_bytes()
        self.assertEqual(after, before.replace(str(self.new).encode(), str(moved).replace("&", "&amp;").encode()))
        self.assertEqual(web_gui.list_backups(moved)[0]["changes"], [])
        # Files in a prefix the player chose are theirs.
        own = self.root / "own"
        self.save(moved, wine_prefix=str(own))
        theirs = game.spicecfg_path(moved, own, None)
        theirs.parent.mkdir(parents=True)
        theirs.write_bytes(after)
        moved.rename(self.new)
        web_gui._locate(moved, self.new)
        self.assertEqual(theirs.read_bytes(), after)

    def test_without_the_account_its_files_stay_behind_too(self):
        shared = self.root / "shared.xml"
        shared.write_text('<games><game name="Beatmania IIDX"><buttons><button name="theirs"/></buttons><options>'
                          '<option name="url" value="http://theirs.example.test"/></options></game></games>')
        ea3 = self.root / "ea3.xml"
        ea3.write_text("<ea3><soft><model>KDZ</model></soft></ea3>")
        self.controls(self.new, "own", '<option name="p" value="OWN"/>')
        for path in (str(shared), "my.xml"):
            with self.subTest(path):
                (self.old / "my.xml").write_text(shared.read_text())
                self.save(self.old, extra_spice_args=["-w", "-cfgpath", path, "-e", str(ea3)])
                self.save(self.new, extra_spice_args=["-p", "MINE"])
                web_gui.copy_setup(self.old, self.new, account=False)
                self.assertEqual(self.load(self.new).extra_spice_args, ["-w", "-p", "MINE"])
                copied = (self.roaming(self.new) / "spicetools.xml").read_text()
                self.assertIn("theirs", copied)
                self.assertNotIn("example.test", copied)
                self.assertIn("OWN", copied)
                self.assertIn("example.test", shared.read_text())
        self.save(self.old, extra_spice_args=["-w", "-cfgpath", "my.xml", "-e", str(ea3)])
        self.save(self.new, extra_spice_args=["-cfgpath", "own.xml"])
        web_gui.copy_setup(self.old, self.new, account=False)
        self.assertEqual(self.load(self.new).extra_spice_args, ["-w", "-cfgpath", "own.xml"])
        web_gui.copy_setup(self.old, self.new)
        self.assertEqual(self.load(self.new).extra_spice_args, ["-w", "-cfgpath", "my.xml", "-e", str(ea3)])
        # Nor are they missed.
        (self.old / "prop/theirs.xml").write_text(ea3.read_text())
        self.controls(self.old, options='<option name="e" value="prop/theirs.xml"/>')
        self.save(self.old, extra_spice_args=["-w"])
        self.save(self.new)
        self.assertNotIn("theirs.xml", web_gui.copy_setup(self.old, self.new, account=False)[1])
        self.assertIn("theirs.xml", web_gui.copy_setup(self.old, self.new)[1])

    def test_backups_follow_a_moved_game(self):
        self.save(self.new, extra_spice_args=["-k", f"{self.new}/hook.dll"])
        self.controls(self.new, options=f'<option name="x" value="{self.new}/x.dll"/>')
        self.back_up(self.new)
        self.save(self.new, fps=True)
        moved = self.new.with_name("moved")
        self.new.rename(moved)
        web_gui._locate(self.new, moved)
        web_gui.restore_setup(moved, self.backups(moved)[0].id)
        self.assertEqual(self.load(moved).extra_spice_args, ["-k", f"{moved}/hook.dll"])
        self.assertIn(f"{moved}/x.dll", (self.roaming(moved) / "spicetools.xml").read_text())

    def test_restore_command(self):
        run = commands.COMMANDS["restore"].run
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            run([str(self.new)])
            self.assertIn("No backups", out.getvalue())
            self.save(self.new, fps=True)
            self.back_up(self.new)
            self.save(self.new)
            run([str(self.new)])
            self.assertIn("Before opening spicecfg. Changes launch settings", out.getvalue())
            self.assertEqual(run([str(self.new), "1"]), 0)
            self.assertRegex(out.getvalue(), r"To undo this: spice2tux restore \S+ 1\n")
            cards = self.roaming(self.new) / "spice2x/spicetools_card_manager.json"
            cards.parent.mkdir(parents=True)
            cards.write_text("cards")
            run([str(self.new)])
            self.assertIn("cards (only with --cards)", out.getvalue())
        self.assertTrue(self.load(self.new).fps)
        with self.assertRaisesRegex(ValueError, "number from the list"):
            run([str(self.new), "9"])

    def test_command(self):
        self.save(self.old, fps=True)
        with mock.patch("sys.stdout"):
            self.assertEqual(commands.COMMANDS["copy-setup"].run([str(self.old), str(self.new)]), 0)
        self.assertTrue(self.load(self.new).fps)
        with self.assertRaisesRegex(ValueError, "Usage"):
            commands.copy_setup([str(self.old)])


if __name__ == "__main__":
    unittest.main()
