"""Desktop and Steam shortcut tests isolated from the user's home and Steam library."""
import io
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

from spice2tux import __main__ as cli
from spice2tux import config, shortcuts


ROOT = Path(__file__).resolve().parents[1]


class ShortcutFormatTests(unittest.TestCase):
    def test_desktop_exec_quotes_then_escapes_for_key_file(self):
        args = ["/my bin/spice2tux", "--game", '50% "mix"', r"C:\games", "$a`b`", "", "%U"]
        self.assertEqual(
            shortcuts.desktop_exec_quote(args),
            r'"/my bin/spice2tux" --game "50%% \\"mix\\"" "C:\\\\games" "\\$a\\`b\\`" "" "%%U"',
        )
        self.assertEqual(shortcuts.desktop_exec_quote(["line\nbreak"]), r'"line\nbreak"')
        with self.assertRaises(ValueError):
            shortcuts.desktop_exec_quote(["bad\0arg"])

    def test_binary_vdf_wire_format(self):
        entry = {"AppName": "音楽", "appid": 0xFE010203, "tags": {"0": "Arcade"}, "empty": {}}
        expected = {"shortcuts": {"0": entry}}
        wire = (
            b"\x00shortcuts\0\x000\0\x01AppName\0" + "音楽".encode("utf-8") +
            b"\0\x02appid\0\x03\x02\x01\xfe\x00tags\0\x010\0Arcade\0\x08"
            b"\x00empty\0\x08\x08\x08\x08"
        )
        self.assertEqual(shortcuts.dump_binary_vdf(expected), wire)
        self.assertEqual(shortcuts.parse_binary_vdf(wire), expected)
        self.assertEqual(shortcuts.dump_binary_vdf(shortcuts.parse_binary_vdf(wire)), wire)

    def test_reject_invalid_binary_vdf(self):
        for data in (b"", b"\x01name\0no terminator", b"\x02n\0\x00", b"\x03n\0", b"\x08extra",
                     b"\x00shortcuts\0\x08", b"\x01a\0b\0\x01a\0c\0\x08"):
            with self.subTest(data=data), self.assertRaises(ValueError):
                shortcuts.parse_binary_vdf(data)
        for value in ("bad\0name", -1, 2**32, 0.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                shortcuts.dump_binary_vdf({"x": value})

    def test_steam_appid_includes_exe_quotes_and_utf8_name(self):
        self.assertEqual(shortcuts.steam_shortcut_appid('"/usr/bin/spice2tux"', "音楽"), 0xE5364F2A)


class SteamProcessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.pid_file = self.home / ".steam/steam.pid"
        self.pid_file.parent.mkdir(parents=True)
        self.proc = Path(tmp.name) / "proc"
        self.proc.mkdir()

    def process(self, pid, comm="steam", cmdline=b"", state="S (sleeping)"):
        folder = self.proc / pid
        folder.mkdir()
        (folder / "comm").write_text(comm + "\n")
        (folder / "cmdline").write_bytes(cmdline)
        (folder / "status").write_text(f"Name:\t{comm}\nState:\t{state}\n")
        return folder

    def test_pid_file_checks_live_comm_or_command_before_scanning(self):
        self.process("123")
        self.process("456", "client", b"/opt/Steam/steam\0-silent\0")
        with mock.patch.object(Path, "iterdir", side_effect=AssertionError("unexpected scan")):
            for pid in ("123", "456"):
                with self.subTest(pid=pid):
                    self.pid_file.write_text(pid + "\n")
                    self.assertTrue(shortcuts.is_steam_running(self.home, self.proc))

    def test_scan_with_missing_malformed_or_stale_pid(self):
        self.process("123", "steamwebhelper", b"steamwebhelper\0/usr/bin/steam\0")
        self.process("self")
        for value in (None, b"\xff", b"self", b"999", b"123"):
            with self.subTest(value=value):
                if value is not None:
                    self.pid_file.write_bytes(value)
                self.assertFalse(shortcuts.is_steam_running(self.home, self.proc))
        self.process("456")
        self.assertTrue(shortcuts.is_steam_running(self.home, self.proc))
        self.pid_file.write_text("invalid")
        self.assertTrue(shortcuts.is_steam_running(self.home, self.proc))

    def test_scan_finds_executable_basename_without_pid_file(self):
        process = self.process("123", "client")
        (process / "exe").symlink_to("/opt/Steam/steam")
        self.assertTrue(shortcuts.is_steam_running(self.home, self.proc))

    def test_zombie_ignored_by_pid_file_and_scan(self):
        self.pid_file.write_text("123")
        self.process("123", state="Z (zombie)")
        self.assertFalse(shortcuts.is_steam_running(self.home, self.proc))
        self.process("456")
        self.assertTrue(shortcuts.is_steam_running(self.home, self.proc))

    def test_other_users_steam_is_ignored(self):
        self.pid_file.write_text("123")
        self.process("123")
        with mock.patch.object(os, "getuid", return_value=os.getuid() + 1):
            self.assertFalse(shortcuts.is_steam_running(self.home, self.proc))

    def test_missing_proc_and_disappearing_processes(self):
        self.assertFalse(shortcuts.is_steam_running(self.home, self.proc / "missing"))
        (self.proc / "123").mkdir()
        (self.proc / "456").symlink_to(self.proc / "gone")
        self.assertFalse(shortcuts.is_steam_running(self.home, self.proc))
        self.process("789")
        self.assertTrue(shortcuts.is_steam_running(self.home, self.proc))


class ShortcutTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.game = self.root / "Game 1"
        self.game.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        self.share = self.root / "share"
        self.launcher = self.root / "my bin/spice2tux"
        self.user = self.home / ".local/share/Steam/userdata/123"
        self.vdf = self.user / "config/shortcuts.vdf"
        self.backup = self.user / "config/shortcuts.vdf.bak"
        env = mock.patch.dict(os.environ, HOME=str(self.home), XDG_DATA_HOME=str(self.share))
        env.start()
        self.addCleanup(env.stop)
        running = mock.patch.object(shortcuts, "is_steam_running", return_value=False)
        self.steam_running = running.start()
        self.addCleanup(running.stop)

    def test_slug_is_safe_stable_and_distinguishes_folders(self):
        name = "../My Game!*"
        slug = shortcuts.slugify(name, self.game)
        self.assertRegex(slug, r"^my-game-[a-f0-9]+$")
        self.assertNotEqual(slug, shortcuts.slugify(name, self.root / "Game 2"))
        alias = self.root / "alias"
        alias.symlink_to(self.game)
        self.assertEqual(slug, shortcuts.slugify(name, alias))
        self.assertRegex(shortcuts.slugify("音楽", self.game), r"^game-[a-f0-9]+$")

    def test_desktop_entry_actions_copy_and_removal(self):
        desktop = self.home / "Desktop"
        desktop.mkdir()
        path = shortcuts.create_desktop_shortcut(
            self.game, "Beat Mix", self.launcher, extra_args=["--", "-w"], desktop_copy=True,
        )
        self.assertEqual(path.parent, self.share / "applications")
        self.assertRegex(path.name, r"^spice2tux-beat-mix-[a-f0-9]+\.desktop$")
        text = path.read_text(encoding="utf-8")
        base = f'Exec="{self.launcher}" --game "{self.game}"'
        for line in ("[Desktop Entry]", "Type=Application", "Name=Beat Mix (spice2x)",
                     base + " -- -w", "Icon=spice2tux", "Categories=Game;", "Terminal=false",
                     "StartupNotify=true", "Actions=Configure;"):
            self.assertIn(line, text.splitlines())
        self.assertIn(f"[Desktop Action Configure]\nName=Configure\n{base} -- -cfg\n", text)
        copy = desktop / path.name
        self.assertEqual(copy.read_bytes(), path.read_bytes())
        self.assertEqual(copy.stat().st_mode & 0o777, 0o755)
        self.assertTrue(shortcuts.remove_desktop_shortcut(self.game, "Beat Mix"))
        self.assertFalse(path.exists())
        self.assertFalse(copy.exists())
        self.assertFalse(shortcuts.remove_desktop_shortcut(self.game, "Beat Mix"))
        self.assertEqual(list(self.game.iterdir()), [])

    def test_shortcut_replaces_the_one_from_before_a_rename(self):
        desktop = self.home / "Desktop"
        desktop.mkdir()
        other = self.root / "Game 2"
        other.mkdir()
        kept = shortcuts.create_desktop_shortcut(other, "Mix", self.launcher)
        for name in ("Mix", "Mix 2"):
            path = shortcuts.create_desktop_shortcut(self.game, name, self.launcher, desktop_copy=True)
        self.assertEqual({p.name for p in kept.parent.iterdir()}, {kept.name, path.name})
        self.assertEqual([p.name for p in desktop.iterdir()], [path.name])
        # The applications folder can be the desktop itself.
        moved = shortcuts.create_desktop_shortcut(self.game, "Mix 3", self.launcher, applications_dir=desktop)
        self.assertEqual(list(desktop.iterdir()), [moved])

    def test_old_shortcut_survives_when_the_new_one_is_refused(self):
        path = shortcuts.create_desktop_shortcut(self.game, "Mix", self.launcher)
        inside = self.game / path.name
        inside.touch()
        (self.home / "Desktop").symlink_to(self.game)
        with self.assertRaises(ValueError):
            shortcuts.create_desktop_shortcut(self.game, "Mix 2", self.launcher, desktop_copy=True)
        self.assertTrue(path.is_file())
        self.assertTrue(inside.is_file())

    def test_custom_applications_dir_and_missing_desktop(self):
        apps = self.root / "other"
        name = "Mix\nExec=wrong"
        path = shortcuts.create_desktop_shortcut(
            self.game, name, self.launcher, applications_dir=apps, desktop_copy=True,
        )
        self.assertEqual(path.parent, apps)
        self.assertIn(r"Name=Mix\nExec=wrong (spice2x)", path.read_text().splitlines())
        self.assertFalse((self.home / "Desktop").exists())
        self.assertTrue(shortcuts.remove_desktop_shortcut(self.game, name, applications_dir=apps))

    def test_refuse_destinations_in_game_folder(self):
        alias = self.root / "alias"
        alias.symlink_to(self.game)
        with self.assertRaises(ValueError):
            shortcuts.create_desktop_shortcut(self.game, "Mix", self.launcher, applications_dir=alias / "apps")
        with self.assertRaises(ValueError):
            shortcuts.add_to_steam(self.game, "Mix", self.launcher, userdata_dirs=[alias])
        self.assertEqual(list(self.game.iterdir()), [])

    def test_discover_steam_users_and_skip_aliases(self):
        self.user.mkdir(parents=True)
        for invalid in ("0", "anonymous", "other1"):
            (self.user.parent / invalid).mkdir()
        (self.user.parent / "456").touch()
        alternate = self.home / ".steam/steam/userdata"
        alternate.mkdir(parents=True)
        (alternate / "123").symlink_to(self.user)
        (alternate / "456").mkdir()
        flatpak = self.home / ".var/app/com.valvesoftware.Steam/.local/share/Steam/userdata/789"
        flatpak.mkdir(parents=True)
        users = [self.user, alternate / "456", flatpak]
        self.assertEqual(shortcuts.find_steam_userdata_dirs(self.home), users)
        paths = shortcuts.add_to_steam(self.game, "Mix", self.launcher)
        self.assertEqual(paths, [user / "config/shortcuts.vdf" for user in users])
        for path in paths:
            self.assertTrue(path.is_file())
            self.assertFalse(path.with_suffix(".vdf.bak").exists())

    def test_running_steam_blocks_shortcut_and_backup_writes(self):
        self.steam_running.return_value = True
        self.vdf.parent.mkdir(parents=True)
        original = shortcuts.dump_binary_vdf({"shortcuts": {}})
        self.vdf.write_bytes(original)
        with self.assertRaises(RuntimeError) as error:
            shortcuts.add_to_steam(self.game, "Mix", self.launcher, userdata_dirs=[self.user])
        self.assertEqual(str(error.exception), (
            "Steam is currently running. Close Steam first, then try again so Steam doesn't overwrite "
            "your new shortcut on exit."
        ))
        self.assertEqual(self.vdf.read_bytes(), original)
        self.assertFalse(self.backup.exists())

    def test_skip_running_check_after_caller_checked_steam(self):
        shortcuts.add_to_steam(self.game, "Mix", self.launcher, userdata_dirs=[self.user], check_running=False)
        self.steam_running.assert_not_called()
        self.assertTrue(self.vdf.is_file())

    def test_no_steam_users(self):
        with self.assertRaisesRegex(RuntimeError, "No Steam userdata"):
            shortcuts.add_to_steam(self.game, "Mix", self.launcher)
        self.user.mkdir(parents=True)
        with self.assertRaisesRegex(RuntimeError, "No Steam userdata"):
            shortcuts.add_to_steam(self.game, "Mix", self.launcher, userdata_dirs=[])

    def test_steam_from_scratch(self):
        args = ["--", "-p", "one player's game", "-scard"]
        paths = shortcuts.add_to_steam(self.game, "Mix", self.launcher, extra_args=args, userdata_dirs=[self.user])
        self.assertEqual(paths, [self.vdf])
        self.assertFalse(self.backup.exists())
        exe = f'"{self.launcher}"'
        expected = {
            "appid": shortcuts.steam_shortcut_appid(exe, "Mix"), "AppName": "Mix",
            "Exe": exe, "StartDir": f'"{self.game}"',
            "LaunchOptions": f'--game "{self.game}" ' + shlex.join(args),
            "IsHidden": 0, "AllowDesktopConfig": 1, "AllowOverlay": 1,
            "OpenVR": 0, "Devkit": 0, "LastPlayTime": 0, "tags": {"0": "spice2tux"},
        }
        self.assertEqual(shortcuts.parse_binary_vdf(self.vdf.read_bytes()), {"shortcuts": {"0": expected}})
        self.assertEqual(list(self.game.iterdir()), [])

    def test_steam_preserves_other_shortcuts_and_first_backup(self):
        self.vdf.parent.mkdir(parents=True)
        other = {"AppName": "Mix", "Exe": '"/bin/other"', "LaunchOptions": f'--game "{self.game}"'}
        different_game = {"Exe": f'"{self.launcher}"', "LaunchOptions": f'--game "{self.game}0"'}
        original = shortcuts.dump_binary_vdf({"shortcuts": {"0": other, "2": different_game}})
        self.vdf.write_bytes(original)
        shortcuts.add_to_steam(self.game, "Mix", self.launcher)
        self.assertEqual(self.backup.read_bytes(), original)
        shortcuts.add_to_steam(self.game, "Renamed", self.launcher, extra_args=["-w"])
        updated = self.vdf.read_bytes()
        shortcuts.add_to_steam(self.game, "Renamed", self.launcher, extra_args=["-w"])
        self.assertEqual(self.vdf.read_bytes(), updated)
        entries = shortcuts.parse_binary_vdf(updated)["shortcuts"]
        self.assertEqual(set(entries), {"0", "2", "3"})
        self.assertEqual(entries["0"], other)
        self.assertEqual(entries["2"], different_game)
        self.assertEqual(entries["3"]["AppName"], "Renamed")
        self.assertEqual(entries["3"]["LaunchOptions"], f'--game "{self.game}" -w')
        self.assertEqual(self.backup.read_bytes(), original)

    def test_steam_preserves_play_history_settings_and_tags(self):
        self.vdf.parent.mkdir(parents=True)
        existing = {
            "appname": "Old", "exe": '"spice2tux"', "LaunchOptions": shlex.join(["--game", str(self.game)]),
            "LastPlayTime": 789, "AllowOverlay": 0, "tags": {"0": "Favorites"}, "icon": "custom.png",
        }
        self.vdf.write_bytes(shortcuts.dump_binary_vdf({"shortcuts": {"0": existing}}))
        shortcuts.add_to_steam(self.game, "Mix", self.launcher)
        entries = shortcuts.parse_binary_vdf(self.vdf.read_bytes())["shortcuts"]
        self.assertEqual(list(entries), ["0"])
        self.assertEqual(entries["0"]["appname"], "Mix")
        self.assertNotIn("AppName", entries["0"])
        self.assertEqual(entries["0"]["exe"], f'"{self.launcher}"')
        self.assertEqual(entries["0"]["tags"], {"0": "Favorites", "1": "spice2tux"})
        for key in ("LastPlayTime", "AllowOverlay", "icon"):
            self.assertEqual(entries["0"][key], existing[key])

    def test_steam_matches_manual_shortcuts_by_game_option_or_working_directory(self):
        self.vdf.parent.mkdir(parents=True)
        for options in ("", f'--fps --game="{self.game}"', "-- -w"):
            with self.subTest(options=options):
                manual = {"Exe": "spice2tux", "StartDir": f'"{self.game}"', "LaunchOptions": options}
                other = dict(manual, LaunchOptions=f'--game "{self.game}0"')
                self.vdf.write_bytes(shortcuts.dump_binary_vdf({"shortcuts": {"0": other, "1": manual}}))
                shortcuts.add_to_steam(self.game, "Mix", self.launcher)
                entries = shortcuts.parse_binary_vdf(self.vdf.read_bytes())["shortcuts"]
                self.assertEqual(list(entries), ["0", "1"])
                self.assertEqual(entries["0"], other)
                self.assertEqual(entries["1"]["AppName"], "Mix")

    def test_moved_game_keeps_its_steam_entry(self):
        self.vdf.parent.mkdir(parents=True)
        new = self.root / "New $place/Game"
        plain = self.root / "plain"
        other = {"Exe": "spice2tux", "LaunchOptions": f'--game "{self.game}0"'}
        for old, options, expected in (
            (self.game, f'--game "{self.game}" -- -w', f"--game {shortcuts._double_quote(str(new))} -- -w"),
            (self.game, f"--fps '--game={self.game}'", None),
            (self.game, f'gamescope -W 1920 -- %command% --game "{self.game}/" -- -w',
             f"gamescope -W 1920 -- %command% --game {shortcuts._double_quote(str(new))} -- -w"),
            (self.game, f'A="$HOME" %command% --fps --game "{self.game}" -- -e "{self.game}2/x"',
             f'A="$HOME" %command% --fps --game {shortcuts._double_quote(str(new))} -- -e "{self.game}2/x"'),
            # Files in the folder keep their own quoting.
            (self.game, f"""--game "{self.game}" -- -e '{self.game}/50% $x.xml' -k {plain}/a.dll""",
             f"""--game {shortcuts._double_quote(str(new))} -- -e '{new}/50% $x.xml' -k {plain}/a.dll"""),
            (plain, f"--game {plain} -- -e {plain}/prop/x.xml -k {plain}2/a.dll",
             f"--game {shortcuts._double_quote(str(new))} -- -e {shortcuts._double_quote(str(new / 'prop/x.xml'))} -k {plain}2/a.dll"),
            (plain, f"--game {plain} --fps", f"--game {shortcuts._double_quote(str(new))} --fps"),
        ):
            with self.subTest(options=options):
                entry = {"appid": 7, "AppName": "Mine", "Exe": '"/usr/bin/spice2tux"', "StartDir": f'"{old}/"',
                         "LaunchOptions": options, "LastPlayTime": 5}
                original = shortcuts.dump_binary_vdf({"shortcuts": {"0": other, "1": entry}})
                self.vdf.write_bytes(original)
                self.steam_running.return_value = True
                with self.assertRaises(RuntimeError):
                    shortcuts.move_steam_shortcuts(old, new, self.launcher)
                self.assertEqual(self.vdf.read_bytes(), original)
                self.assertEqual(shortcuts.move_steam_shortcuts(self.root / "unknown", new, self.launcher), 0)
                self.steam_running.return_value = False
                self.assertEqual(shortcuts.move_steam_shortcuts(old, new, self.launcher), 1)
                entries = shortcuts.parse_binary_vdf(self.vdf.read_bytes())["shortcuts"]
                self.assertEqual(entries["0"], other)
                self.assertEqual(entries["1"]["StartDir"], shortcuts._double_quote(str(new)))
                self.assertTrue(shortcuts._matches_game(entries["1"], new, ""))
                self.assertEqual({k: entries["1"][k] for k in ("appid", "AppName", "LastPlayTime")},
                                 {"appid": 7, "AppName": "Mine", "LastPlayTime": 5})
                if expected:
                    self.assertEqual(entries["1"]["LaunchOptions"], expected)

    def test_moved_game_keeps_its_menu_and_desktop_shortcuts(self):
        (self.home / "Desktop").mkdir()
        new = self.root / "50% $new"
        shortcuts.create_desktop_shortcut(self.game, "Mix", self.launcher, extra_args=["--", "-w"], desktop_copy=True)
        self.assertEqual(shortcuts.move_desktop_shortcuts(self.game, new), 2)
        expected = shortcuts.create_desktop_shortcut(new, "Mix", self.launcher, extra_args=["--", "-w"],
                                                     applications_dir=self.root / "expected")
        for folder in (self.share / "applications", self.home / "Desktop"):
            path, = folder.glob("*.desktop")
            self.assertEqual((path.name, path.read_text()), (expected.name, expected.read_text()))
        self.assertTrue(os.access(path, os.X_OK))
        # The new place can contain the old one's path, and other paths can start with it.
        old, inside = Path("/games/a"), Path("/mnt/New /games/a sub")
        quote = lambda value: shortcuts.desktop_exec_quote([value])
        self.assertEqual(shortcuts._follow_move('Exec=s --game "/games/a" -- -e /games/a2/x /games/a', old, inside, quote),
                         f'Exec=s --game "{inside}" -- -e /games/a2/x "{inside}"')
        for old in (Path("/games/a"), Path("/games/a b"), Path("/games/50% $a's")):
            for new in (Path("/mnt/b"), Path("/mnt/games/a/b c"), Path("/games/a/50% $b's")):
                for file in ("prop/x.xml", "50% $x \"y's\\z.xml"):
                    with self.subTest(old=old, new=new, file=file):
                        line = lambda folder: "Exec=" + shortcuts.desktop_exec_quote(
                            ["s", "--game", str(folder), "--", "-e", str(folder / file)])
                        moved = shortcuts._follow_move(line(old), old, new, quote)
                        self.assertEqual(moved.replace('"', ""), line(new).replace('"', ""))
                        steam = lambda folder: shlex.join(["--game", str(folder), "--", "-e", str(folder / file)])
                        moved = shortcuts._follow_move(steam(old), old, new, shortcuts._double_quote)
                        # Python leaves the backslash in "\\$", unlike a shell.
                        self.assertEqual(shlex.split(moved)[-1].replace("\\$", "$"), str(new / file))

    def test_moved_shortcuts_survive_links_and_a_move_back(self):
        apps = self.root / "applications"
        new = self.root / "moved"
        shortcuts.create_desktop_shortcut(self.game, "Game", self.launcher, applications_dir=apps)
        original = next(apps.iterdir()).read_text()
        self.assertEqual(shortcuts.move_desktop_shortcuts(self.game, self.game, apps), 0)
        self.game.rename(new)
        self.game.symlink_to(new)
        self.assertEqual(shortcuts.move_desktop_shortcuts(self.game, new, apps), 1)
        path, = apps.iterdir()
        self.assertIn(str(new), path.read_text())
        self.game.unlink()
        new.rename(self.game)
        self.assertEqual(shortcuts.move_desktop_shortcuts(new, self.game, apps), 1)
        self.assertEqual(next(apps.iterdir()).read_text(), original)

    def test_steam_library_that_cannot_be_read_is_reported(self):
        self.vdf.parent.mkdir(parents=True)
        self.vdf.write_bytes(b"broken")
        with self.assertRaises(ValueError):
            shortcuts.move_steam_shortcuts(self.game, self.root / "new", self.launcher)
        self.assertEqual(self.vdf.read_bytes(), b"broken")

    def test_steam_invalid_file_never_overwritten(self):
        self.vdf.parent.mkdir(parents=True)
        for data in (b"\0shortcuts\0\x08", b"\x01shortcuts\0invalid\0\x08"):
            self.vdf.write_bytes(data)
            with self.assertRaisesRegex(ValueError, "shortcuts.vdf"):
                shortcuts.add_to_steam(self.game, "Mix", self.launcher)
            self.assertEqual(self.vdf.read_bytes(), data)
            self.assertFalse(self.backup.exists())

    def test_steam_failed_replace_preserves_original_and_cleans_temp_file(self):
        self.vdf.parent.mkdir(parents=True)
        original = shortcuts.dump_binary_vdf({"shortcuts": {}})
        self.vdf.write_bytes(original)
        self.backup.write_bytes(original)
        with mock.patch.object(Path, "replace", side_effect=OSError), self.assertRaises(OSError):
            shortcuts.add_to_steam(self.game, "Mix", self.launcher)
        self.assertEqual(self.vdf.read_bytes(), original)
        self.assertEqual(set(self.vdf.parent.iterdir()), {self.vdf, self.backup})

    def test_cli_writes_both_without_launch_and_forwards_spice_args(self):
        self.user.mkdir(parents=True)
        config.save_game_config(config.game_state_dir(self.game), config.GameConfig(
            name="My Cabinet", extra_spice_args=["-card0", "private"]))  # These are added when it starts.
        args = ["--game", str(self.game), "--create-shortcut", "--add-to-steam", "--", "-w", "--check"]
        with mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertEqual(cli.run(*cli.parse_cli(args)), 0)
        desktop, steam = map(Path, stdout.getvalue().splitlines())
        self.assertEqual(steam, self.vdf)
        self.assertIn(f'--game "{self.game}" -- -w --check\n', desktop.read_text())
        entry = shortcuts.parse_binary_vdf(steam.read_bytes())["shortcuts"]["0"]
        self.assertEqual(entry["AppName"], "My Cabinet")
        self.assertEqual(shlex.split(entry["LaunchOptions"]), ["--game", str(self.game), "--", "-w", "--check"])
        self.assertEqual(list(self.game.iterdir()), [])

    def test_installer_respects_data_home_and_overrides(self):
        env = {"HOME": str(self.home), "PATH": os.environ["PATH"], "XDG_DATA_HOME": str(self.share),
               "SPICE2TUX_BIN_DIR": str(self.launcher.parent)}
        for custom_root in (False, True):
            with self.subTest(custom_root=custom_root):
                install_root = self.share / "spice2tux"
                if custom_root:
                    install_root = self.root / "custom install"
                    env["SPICE2TUX_HOME"] = str(install_root)
                install_root.mkdir(parents=True, exist_ok=True)
                (install_root / "VERSION").write_text("2026.1.1")  # From an older release.
                subprocess.run(["bash", ROOT / "install.sh"], env=env, check=True, capture_output=True)
                self.assertEqual(self.launcher.resolve(), install_root / "bin/spice2tux")
                self.assertEqual((install_root / "VERSION").exists(), (ROOT / "VERSION").exists())
                lines = (self.share / "applications/spice2tux.desktop").read_text().splitlines()
                for line in ("[Desktop Entry]", "Type=Application", "Name=Spice2Tux",
                             "Comment=Run spice2x arcade games on Linux", f'Exec="{self.launcher}"',
                             "Icon=spice2tux", "Categories=Game;Utility;", "Terminal=false"):
                    self.assertIn(line, lines)
                icon = (self.share / "icons/hicolor/scalable/apps/spice2tux.svg").read_bytes()
                self.assertEqual(icon, (ROOT / "assets/spice2tux.svg").read_bytes())
                self.assertEqual(icon, (install_root / "assets/spice2tux.svg").read_bytes())
                self.assertLess(len(icon), 8192)
                self.assertEqual(ET.fromstring(icon).get("viewBox"), "0 0 128 128")
                self.assertEqual(list(self.home.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
