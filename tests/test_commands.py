"""Terminal commands and the guided setup."""
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import fcntl
import io
import os
from pathlib import Path
import shlex
import shutil
import struct
import subprocess as sp
import sys
import tempfile
import unittest
from unittest import mock

from spice2tux import __main__ as cli
from spice2tux import commands, config, display, shortcuts, web_gui

PE64 = b"MZ" + bytes(58) + struct.pack("<I", 64) + b"PE\0\0" + struct.pack("<H", 0x8664) + bytes(64)


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        env = {"HOME": str(self.root), "XDG_DATA_HOME": str(self.root / "data"), "PATH": os.environ["PATH"]}
        self.stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
        self.stack.enter_context(mock.patch.object(display, "list_monitors", return_value={}))
        self.stack.enter_context(mock.patch.object(cli.signal, "signal"))
        self.run_game = self.stack.enter_context(mock.patch.object(cli, "run", return_value=0))
        self.stdin = self.stack.enter_context(mock.patch("sys.stdin"))
        self.stdin.isatty.return_value = False
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.root)
        self.iidx = self.add_game("Arcade/iidx-main", "LDJ", "bm2dx.dll")

    def add_game(self, folder, model, dll):
        path = self.root / folder
        (path / "modules").mkdir(parents=True)
        (path / "prop").mkdir()
        (path / "modules" / dll).write_bytes(PE64)
        (path / "spice64.exe").touch()
        (path / "prop/ea3-config.xml").write_text(
            f"<ea3><soft><model>{model}</model><spec>D</spec></soft></ea3>")
        return path

    def saved(self, folder=None):
        return config.load_game_config(config.game_state_dir(folder or self.iidx))

    def invoke(self, *args, status=0, answers=None):
        """Run a command, answering its questions in order. Returns what it printed."""
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out), mock.patch("builtins.input") as ask:
            ask.side_effect = answers or []
            self.assertEqual(cli.entrypoint(list(args)), status, out.getvalue())
            self.assertEqual(ask.call_count, len(answers or []))
        return out.getvalue()

    def test_every_command_has_help(self):
        overview = self.invoke("help")
        for name in commands.COMMANDS:
            self.assertIn(f"  {name} ", overview)
            text = self.invoke("help", name)
            self.assertTrue(text.startswith(f"Usage: spice2tux {name}"))
            self.assertEqual(self.invoke(name, "--help"), text)
        self.assertEqual(self.invoke("-h"), overview)
        for flag in (*cli.VALUE_FLAGS, *cli.BOOL_FLAGS):
            self.assertIn(f"  {flag} ", self.invoke("help", "flags"))

    def test_flags_without_a_command_still_reach_run(self):
        self.invoke("--game", str(self.iidx), "--", "-cfg")
        self.run_game.assert_called_once_with({"game": str(self.iidx)}, ["-cfg"])

    def test_mistakes_get_a_suggestion(self):
        self.invoke("add", str(self.iidx))
        for args, hint in ((["lst"], "Did you mean list?"), (["iidx-main"], "spice2tux play iidx-main"),
                           (["play", "iidx-main", "--fsp"], "Did you mean --fps?"), (["play", "--gui"], "--gui"),
                           (["settings", "iidx-main", "fsp=on"], "Did you mean fps?"), (["play", "nope"], "Arcade/iidx-main"),
                           (["install", "dxkv"], "dxvk"), (["install", "dxvk", "iidx-main"], "only goes with spice2x")):
            with self.subTest(args=args):
                self.assertIn(hint, self.invoke(*args, status=1))
        self.run_game.assert_not_called()

    def test_one_fix_for_two_controllers_is_offered_once(self):
        items = [{"id": "controller_lights", "label": name, "status": "recommended", "detail": detail,
                  "action": "fix-lights", "action_label": "Fix Lights"}
                 for name, detail in (("One", "Needs permission."), ("Two", "Set up its controls again."))]
        output = io.StringIO()
        with (mock.patch.object(web_gui, "_check", return_value={"items": items}), redirect_stdout(output),
              mock.patch.object(commands, "confirm", return_value=False) as confirm):
            commands.fix_problems(self.iidx, False, set())
        confirm.assert_called_once()
        self.assertIn("One: Needs permission.", output.getvalue())
        self.assertIn("Two: Set up its controls again.", output.getvalue())

    def test_dxvk_goes_back_with_a_command(self):
        item = {"id": "dxvk", "label": "DXVK", "status": "ok", "detail": "Version 3.2.", "action": "switch-dxvk"}
        output = io.StringIO()
        with redirect_stdout(output):
            commands.show_checks({"items": [item]}, self.iidx)
        self.assertIn("spice2tux install dxvk --previous", output.getvalue())
        with (mock.patch.object(web_gui.runtime_setup, "switch_dxvk", return_value="3.1") as switch,
              redirect_stdout(output)):
            self.assertEqual(commands.install(["dxvk", "--previous"]), 0)
            for args in (["spice2x", "--previous"], ["dxvk", "directx", "--previous"], ["dxvk", "--previous", "--stable"]):
                with self.subTest(args=args), self.assertRaisesRegex(ValueError, "install dxvk --previous"):
                    commands.install(args)
        switch.assert_called_once()
        self.assertIn("Your games now use DXVK 3.1.", output.getvalue())

    def test_log_prints_the_chosen_session(self):
        self.invoke("add", str(self.iidx))
        self.assertIn("No log yet", self.invoke("log", status=1))
        self.assertIn("No failed launch", self.invoke("log", "--failed", status=1))
        self.assertIn("No saved logs", self.invoke("log", "--list", status=1))
        folder = config.game_state_dir(self.iidx) / "logs"
        folder.mkdir(parents=True, exist_ok=True)
        for name in ("launcher.log", "launcher.failed.log", "configure.log"):
            (folder / name).write_text(name + "\n")
        self.assertEqual(self.invoke("log"), "launcher.log\n")
        self.assertEqual(self.invoke("log", "iidx-main", "--failed"), "launcher.failed.log\n")
        self.assertEqual(self.invoke("log", "--configure"), "configure.log\n")
        self.assertIn("No failed launch", self.invoke("log", "--configure", "--failed", status=1))
        self.assertEqual(len(self.invoke("log", "--list").splitlines()), 3)
        listed = self.invoke("log", "--list", "--failed").splitlines()
        self.assertEqual(len(listed), 1)
        self.assertIn("launcher.failed.log", listed[0])

    def test_report_can_leave_the_logs_out(self):
        checked = {"support_report": "Setup", "support_logs": "Recent log"}
        with mock.patch.object(web_gui, "_check", return_value=checked):
            self.assertEqual(self.invoke("report", str(self.iidx), "--no-log"), "Setup\n")
            printed = self.invoke("report", str(self.iidx))
            self.assertTrue(printed.startswith("Setup\n"))
            self.assertNotIn("Recent log", printed)
            self.assertEqual(Path(printed.splitlines()[-1]).read_text(), "Setup\n\nRecent log\n")

    def test_only_launches_open_an_error_window(self):
        with mock.patch.object(cli.diagnostics, "show_error_dialog") as dialog:
            self.invoke("check", "nope", status=1)
            dialog.assert_not_called()
            self.invoke("play", "nope", status=1)
            dialog.assert_called_once()

    def test_games_are_found_by_folder_name_code_or_part(self):
        self.invoke("add", str(self.iidx), "My Cabinet")
        sdvx = self.add_game("Arcade/sdvx", "KFC", "soundvoltex.dll")
        self.invoke("add", str(sdvx))
        for query in ("iidx-main", "IIDX-Main", "my cabinet", "ldj", "iidx", "cab", str(self.iidx), "Arcade/iidx-main"):
            with self.subTest(query=query):
                self.assertEqual(commands.find_game(query), self.iidx)
        self.assertIn(str(sdvx), self.invoke("play", status=1))
        os.chdir(sdvx)
        self.assertEqual(commands.find_game(None), sdvx)
        config.remove_game(sdvx)
        os.chdir(self.root)
        self.assertEqual(commands.find_game(None), self.iidx)

    def test_ambiguous_names_ask_or_list_the_choices(self):
        other = self.add_game("Arcade/iidx-old", "LDJ", "bm2dx.dll")
        for folder in (self.iidx, other):
            self.invoke("add", str(folder))
        self.assertEqual(commands.find_game("iidx-old"), other)
        output = self.invoke("play", "ldj", status=1)
        self.assertIn(str(self.iidx), output)
        self.assertIn(str(other), output)
        self.stdin.isatty.return_value = True
        self.invoke("play", "ldj", answers=["5", "2"])
        self.run_game.assert_called_once_with({"game": str(other)}, [], show_log=True)

    def test_play_and_configure_pass_options_and_spice2x_flags(self):
        self.invoke("add", str(self.iidx))
        path = {"game": str(self.iidx)}
        for args, opts, flags in (
            (["play", "iidx-main", "--fps", "-windowpos", "-800,0"], {"fps": True}, ["-windowpos", "-800,0"]),
            (["play", "--audio", "wasapi", "iidx-main", "-w"], {"audio": "wasapi"}, ["-w"]),
            (["play", "--", "--fps"], {}, ["--fps"]),
            (["configure", "iidx-main"], {}, ["-cfg"]),
        ):
            with self.subTest(args=args):
                self.invoke(*args)
                self.run_game.assert_called_with(path | opts, flags, show_log=args[0] == "play")
        (self.iidx / "spice64.exe").unlink()
        self.run_game.reset_mock()
        self.assertIn("spice2tux setup iidx-main", self.invoke("play", status=1))
        self.run_game.assert_not_called()

    def test_settings_save_show_and_reset(self):
        self.invoke("add", str(self.iidx))
        self.invoke("settings", "iidx-main", "fps=on", "main-refresh=60", "flags=-scard -url 'a b'", "name=Cab")
        saved = self.saved()
        self.assertEqual((saved.fps, saved.main_refresh, saved.extra_spice_args), (True, "60", ["-scard", "-url", "a b"]))
        self.assertEqual(config.load_registry()[0].name, "Cab")
        self.assertRegex(self.invoke("settings"), r"\* fps +on")
        self.invoke("settings", "fps=default", "flags=", "name=default")
        self.assertEqual(self.saved(), config.GameConfig(main_refresh="60"))
        self.assertEqual(config.load_registry()[0].name, "beatmania IIDX")

    def test_launch_scripts_are_checked_saved_and_cleared(self):
        self.invoke("add", str(self.iidx))
        script = self.root / "my script.sh"
        script.touch()
        for bad, hint in ((script, "chmod +x"), (self.root / "nope", "Can't find the post-exit script"), (self.root, "is a folder")):
            with self.subTest(bad=bad):
                self.assertIn(hint, self.invoke("settings", "fps=on", f"post-exit={bad}", status=1))
                self.assertEqual(self.saved(), config.GameConfig())
        script.chmod(0o755)
        self.assertRegex(self.invoke("settings"), r"(?m)^  pre-launch +none ")
        for clear in ("default", "none", ""):
            self.invoke("settings", "pre-launch=my script.sh", "post-exit=~/my script.sh")
            self.assertEqual(self.saved(), config.GameConfig(pre_launch=str(script), post_exit=str(script)))
            shown = self.invoke("settings")
            self.assertIn(f"* pre-launch        {script} ", shown)
            self.assertIn(f"* post-exit         {script} ", shown)
            self.invoke("settings", f"pre-launch={clear}", f"post-exit={clear}")
            self.assertEqual(self.saved(), config.GameConfig())
        self.invoke("settings", "pre-launch='my script.sh' --mode 'high res'")
        self.assertEqual(self.saved().pre_launch, f"'{script}' --mode 'high res'")
        self.invoke("settings", "pre-launch=none")
        self.invoke("play", "iidx-main", "--pre-launch", "none")
        self.assertEqual(self.run_game.call_args.args[0]["pre-launch"], "none")
        for topic in ("play", "settings"):
            text = self.invoke("help", topic)
            for var in ("SPICE2TUX_GAME_DIR", "SPICE2TUX_HOOK", "SPICE2TUX_EXIT_CODE"):
                self.assertIn(var, text)

    def test_one_bad_setting_saves_nothing(self):
        self.invoke("add", str(self.iidx))
        for bad in ("audio=loud", "guest=maybe", "wine=nope", "exe=nope.exe", "flags='", "pw-quantum=7", "asio-buffer=64",
                    f"wine-prefix={self.iidx}/prefix"):
            with self.subTest(bad=bad):
                self.invoke("settings", "fps=on", bad, status=1)
                self.assertEqual(self.saved(), config.GameConfig())

    def test_remove_works_after_the_folder_is_gone(self):
        self.invoke("add", str(self.iidx))
        self.iidx.rename(self.root / "moved")
        self.assertIn("folder not found", self.invoke("list"))
        self.invoke("remove", str(self.iidx))
        self.assertEqual(config.load_registry(), [])

    def test_locate_brings_everything_along(self):
        self.invoke("add", str(self.iidx), "Cab")
        inside = self.iidx / "my config.xml"
        self.invoke("settings", f"flags=-cfgpath {shlex.quote(str(inside))} -e {self.iidx}2/x.xml", "fps=on")
        self.invoke("shortcut")
        old_state = config.game_state_dir(self.iidx)
        (old_state / "prefix").mkdir()
        (old_state / "prefix/user.reg").write_text("mine")
        new = self.root / "Drive two/iidx"
        new.parent.mkdir()
        self.assertIn("still in", self.invoke("locate", str(self.iidx), str(self.iidx), status=1))
        self.iidx.rename(new)
        self.assertIn("spice2tux locate GAME FOLDER", self.invoke("list"))
        other = self.add_game("Arcade/other", "KFC", "soundvoltex.dll")
        self.assertIn("not Cab", self.invoke("locate", "Cab", str(other), status=1))
        # Settings from an earlier time in the new place are kept, just not used.
        config.save_game_config(config.game_state_dir(new), config.GameConfig(name="Earlier"))

        self.assertIn(str(new), self.invoke("locate", "Cab", str(new)))
        entry, = config.load_registry()
        self.assertEqual((entry.path, entry.name, entry.moved_from), (str(new), "Cab", [str(self.iidx)]))
        saved = self.saved(new)
        self.assertTrue(saved.fps)
        self.assertEqual(saved.extra_spice_args, ["-cfgpath", str(new / "my config.xml"), "-e", f"{self.iidx}2/x.xml"])
        self.assertEqual((config.game_state_dir(new) / "prefix/user.reg").read_text(), "mine")
        self.assertEqual(config.load_game_config(old_state).name, "Earlier")
        shortcut, = (self.root / "data/applications").glob("*.desktop")
        self.assertIn(f'--game "{new}"', shortcut.read_text())
        self.assertNotIn(str(self.iidx), shortcut.read_text())
        self.assertTrue(shortcuts.remove_desktop_shortcut(new, "Cab"))

        # Another launcher can still have the old folder.
        self.invoke("play", str(self.iidx))
        self.assertEqual(self.run_game.call_args.args[0]["game"], str(new))
        self.assertEqual(config.find_registered_game(str(self.iidx)), entry)
        for written in (f"{self.iidx}/", "Arcade/../Arcade/iidx-main/"):
            self.invoke("play", written)
            self.assertEqual(self.run_game.call_args.args[0]["game"], str(new))
        # Once another game is there, the old folder belongs to that one.
        self.add_game("Arcade/iidx-main", "KFC", "soundvoltex.dll")
        self.invoke("add", str(self.iidx))
        self.assertEqual(config.load_registry()[0].moved_from, [])
        self.invoke("remove", str(self.iidx))
        shutil.rmtree(self.iidx)
        # Moving it back leaves no trace of the detour.
        new.rename(self.iidx)
        self.invoke("locate", "Cab", str(self.iidx))
        self.assertEqual(config.load_registry()[0].moved_from, [str(new)])

    def test_moving_back_keeps_shortcuts_and_a_new_game_gets_no_old_settings(self):
        new = self.root / "Arcade/moved"
        apps = Path(os.environ["XDG_DATA_HOME"]) / "applications"
        self.invoke("add", str(self.iidx), "Cab")
        web_gui.shortcuts.create_desktop_shortcut(self.iidx, "Cab", "/bin/spice2tux")
        shown = [path.read_text() for path in apps.iterdir()]
        for old, target in ((self.iidx, new), (new, self.iidx)):
            old.rename(target)
            with mock.patch.object(web_gui.shortcuts, "move_steam_shortcuts", return_value=0) as steam:
                self.invoke("locate", str(old), str(target))
            self.assertEqual([call.args[0] for call in steam.call_args_list], [old])
        self.assertEqual([path.read_text() for path in apps.iterdir()], shown)

        # Removing a game keeps its settings for its folder. Another game that moves there doesn't get them.
        self.invoke("remove", "Cab")
        self.iidx.rename(new)
        config.register_game(new, "Fresh", "LDJ")
        new.rename(self.iidx)
        self.iidx.with_name("link").symlink_to(self.iidx)
        self.invoke("locate", str(new), str(self.iidx.with_name("link")))
        self.assertFalse(config.game_state_dir(self.iidx).exists())
        self.assertEqual(config.load_game_config(config.game_state_dir(new)).name, "Cab")
        # A link in a saved game's place doesn't hide the game from these commands.
        self.iidx.rename(new)
        self.iidx.symlink_to(new)
        self.assertIn("folder not found", self.invoke("list"))
        self.invoke("remove", str(self.iidx))
        self.assertEqual(config.load_registry(), [])

    def test_a_link_in_the_old_place_finds_the_moved_game(self):
        new, other = self.root / "moved", self.root / "other link"
        self.invoke("add", str(self.iidx), "Cab")
        self.invoke("settings", str(self.iidx), "fps=on")
        self.iidx.rename(new)
        self.iidx.symlink_to(new)
        other.symlink_to(self.iidx)
        self.invoke("play", str(other))
        self.assertEqual(self.run_game.call_args.args[0]["game"], str(new))
        entry, = config.load_registry()
        self.assertEqual((entry.path, entry.name, entry.moved_from), (str(new), "Cab", [str(self.iidx)]))
        self.assertTrue(self.saved(new).fps)
        self.invoke("play", str(self.iidx))  # Nothing is left to do.
        self.assertEqual(config.load_registry(), [entry])

        # A name works too, but locating or removing it never moves anything first.
        new.rename(self.root / "again")
        new.symlink_to(self.root / "again")
        self.invoke("locate", "Cab", str(self.root / "again"))
        self.assertEqual(config.load_registry()[0].path, str(self.root / "again"))
        (self.root / "again").rename(self.root / "third")
        (self.root / "again").symlink_to(self.root / "third")
        self.invoke("play", "Cab")
        self.assertEqual(config.load_registry()[0].path, str(self.root / "third"))

    def test_other_commands_follow_the_link_too(self):
        new = self.root / "moved"
        self.invoke("add", str(self.iidx), "Cab")
        self.iidx.rename(new)
        self.iidx.symlink_to(new)
        self.invoke("restore", str(self.iidx))
        self.assertEqual(config.load_registry()[0].path, str(new))

    def test_two_launches_at_once_move_a_game_once(self):
        new = self.root / "moved"
        self.invoke("add", str(self.iidx), "Cab")
        self.invoke("settings", str(self.iidx), "fps=on")
        self.iidx.rename(new)
        self.iidx.symlink_to(new)
        locate, move = web_gui._locate, config.move_game

        def first_locate(*args):
            locate(*args)
            return locate(*args)

        def first_move(*args):
            move(*args)
            return move(*args)

        for target, name, twice in ((web_gui, "_locate", first_locate), (config, "move_game", first_move)):
            with mock.patch.object(target, name, side_effect=twice):
                self.assertEqual(web_gui.follow_link(self.iidx), new)
            entry, = config.load_registry()
            self.assertEqual(entry.path, str(new))
            self.assertTrue(self.saved(new).fps)
            self.iidx.unlink()
            new.rename(self.iidx)
            locate(new, self.iidx)
            self.iidx.rename(new)
            self.iidx.symlink_to(new)

    def test_a_link_to_another_game_keeps_the_settings_apart(self):
        self.invoke("add", str(self.iidx), "Cab")
        other = self.add_game("Arcade/other", "KFC", "soundvoltex.dll")
        shutil.rmtree(self.iidx)
        self.iidx.symlink_to(other)
        self.invoke("play", str(self.iidx))
        self.assertEqual(self.run_game.call_args.args[0]["game"], str(other))
        self.assertEqual([entry.path for entry in config.load_registry()], [str(self.iidx)])

    def test_locate_refuses_a_running_game_and_undoes_a_failed_move(self):
        self.invoke("add", str(self.iidx), "Cab")
        new = self.root / "moved"
        self.iidx.rename(new)
        state = config.game_state_dir(self.iidx)
        with (state / "launch.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertIn("still running", self.invoke("locate", "Cab", str(new), status=1))
        cfg = config.load_game_config(state)
        cfg.extra_spice_args = ["-cfgpath", f"{self.iidx}/x.xml"]
        config.save_game_config(state, cfg)
        with mock.patch.object(config, "_save_registry", side_effect=OSError("disk full")):
            self.assertIn("disk full", self.invoke("locate", "Cab", str(new), status=1))
        self.assertEqual(self.saved().extra_spice_args, cfg.extra_spice_args)
        # The same goes for a move that stops halfway, with settings in both places.
        earlier = config.game_state_dir(new)
        config.save_game_config(earlier, config.GameConfig(name="Earlier"))
        rename = Path.rename

        def fail(before, after):
            if before == state and after == earlier:
                raise OSError("busy")
            return rename(before, after)

        with mock.patch.object(Path, "rename", fail):
            self.assertIn("busy", self.invoke("locate", "Cab", str(new), status=1))
        self.assertEqual(config.load_game_config(earlier).name, "Earlier")
        self.assertEqual(len(list(state.parent.iterdir())), 2)
        shutil.rmtree(earlier)
        self.assertEqual(config.load_registry()[0].path, str(self.iidx))
        self.assertEqual(self.saved().name, "Cab")
        self.assertFalse(config.game_state_dir(new).exists())

    def test_shortcut_keeps_following_the_saved_settings(self):
        self.invoke("add", str(self.iidx), "Cab")
        self.invoke("settings", "flags=-scard")
        self.invoke("shortcut")
        entry, = (self.root / "data/applications").glob("*.desktop")
        self.assertIn("Name=Cab", entry.read_text())
        self.assertNotIn("-scard", entry.read_text())
        with mock.patch.object(shortcuts, "add_to_steam") as steam:
            entry.unlink()
            self.invoke("shortcut", "--steam")
            steam.assert_called_once()
            self.assertFalse(entry.exists())

    def test_locate_game_accepts_nearby_folders(self):
        arcade = self.iidx.parent
        for text in (str(self.iidx), f"'{self.iidx}'", str(arcade), str(self.iidx / "modules")):
            with self.subTest(text=text):
                self.assertEqual(commands.locate_game(text), self.iidx)
        self.add_game("Arcade/sdvx", "KFC", "soundvoltex.dll")
        with self.assertRaisesRegex(ValueError, "more than one game"):
            commands.locate_game(str(arcade))
        with self.assertRaisesRegex(ValueError, "no game"):
            commands.locate_game(str(self.root))

    def test_add_all_skips_games_already_added(self):
        arcade = self.iidx.parent
        sdvx = self.add_game("Arcade/sdvx", "KFC", "soundvoltex.dll")
        (arcade / "empty").mkdir()
        (arcade / "link").symlink_to(sdvx)
        self.assertIn("--all", self.invoke("add", str(arcade), status=1))
        self.invoke("add", str(self.iidx), "My IIDX")
        out = self.invoke("add", str(arcade), "--all")
        self.assertIn(f"Already in your library: {self.iidx}", out)
        self.assertEqual([(entry.path, entry.name) for entry in config.load_registry()],
                         [(str(self.iidx), "My IIDX"), (str(sdvx), "SOUND VOLTEX")])
        self.invoke("add", str(self.root), "--all", status=1)
        self.invoke("add", str(arcade), "Name", "--all", status=1)

    def checks(self, *rounds):
        """Setup check results, one per call, each a list of (id, status, action)."""
        results = []
        for items in rounds:
            results.append({"ok": all(status != "blocking" for _, status, _ in items), "summary": "", "items": [
                {"id": key, "label": key, "status": status, "detail": "Why.",
                 **({"action": action, "action_label": "Install " + key} if action else {})}
                for key, status, action in items]})
        return mock.patch.object(web_gui, "_check", side_effect=results)

    def test_setup_needs_a_terminal_unless_told_yes(self):
        self.assertIn("--yes", self.invoke("setup", str(self.iidx), status=1))
        missing, done = [("dxvk", "blocking", "install-dxvk")], [("dxvk", "ok", None)]
        with self.checks(missing, done), mock.patch.object(commands, "run_fix", return_value=True) as fix:
            self.assertIn("spice2tux play iidx-main", self.invoke("setup", "--yes", str(self.iidx)))
            fix.assert_called_once_with("install-dxvk", self.iidx, True)
        self.run_game.assert_not_called()

    def test_setup_yes_updates_dxvk_and_keeps_the_new_one(self):
        with (self.checks([("dxvk", "recommended", "install-dxvk")], [("dxvk", "ok", "switch-dxvk")]),
              mock.patch.object(commands, "run_fix", return_value=True) as fix):
            self.invoke("setup", "--yes", str(self.iidx))
        fix.assert_called_once_with("install-dxvk", self.iidx, True)

    def test_setup_yes_leaves_system_changes_to_the_player(self):
        reader = [("card_reader", "recommended", "fix-card-reader")]
        with self.checks(reader), mock.patch.object(commands, "run_fix") as fix:
            self.assertIn("spice2tux fix-card-reader", self.invoke("setup", "--yes", str(self.iidx)))
            fix.assert_not_called()

    def test_spice2x_updates_need_an_answer(self):
        item = {"id": "spice_exe", "label": "spice2x", "status": "recommended", "detail": "Version 26-12-28 is out.",
                "action": "install-spice2x", "action_label": "Update spice2x", "update": "prerelease"}
        result = {"ok": True, "summary": "", "items": [item]}
        with (mock.patch.object(web_gui, "_check", return_value=result),
              mock.patch.object(commands, "install_spice2x") as install):
            self.assertIn("spice2tux install spice2x iidx-main --prerelease",
                          self.invoke("setup", "--yes", str(self.iidx)))
            install.assert_not_called()
            with redirect_stdout(io.StringIO()), mock.patch("builtins.input", side_effect=["y"]):
                commands.fix_problems(self.iidx, False, set())
            install.assert_called_once_with(self.iidx, "update")
            # Turning on a card reader later can make a declined update required.
            install.reset_mock()
            skipped = set()
            with redirect_stdout(io.StringIO()), mock.patch("builtins.input", side_effect=["n", "y"]):
                commands.fix_problems(self.iidx, False, skipped)
                install.assert_not_called()
                item.update(status="blocking")
                commands.fix_problems(self.iidx, False, skipped)
            install.assert_called_once()

    def test_setup_walks_through_everything(self):
        self.stdin.isatty.return_value = True
        missing, done = [("dxvk", "blocking", "install-dxvk")], [("dxvk", "ok", None)]
        reader = [("card_reader", "recommended", "fix-card-reader")]
        with (self.checks(missing, done, reader), mock.patch.dict(os.environ, {"DISPLAY": ":0"}),
              mock.patch.object(commands, "ask_folder", side_effect=["", "/nope", str(self.iidx)]),
              mock.patch.object(commands, "run_fix", return_value=True) as fix):
            self.invoke("setup", answers=[
                "Cab", "", "y", "2", "5", "2",  # Name, install DXVK, change settings
                "", "n", "y", "y"])  # spicecfg, card reader, menu entry, play
        self.assertEqual([call.args[0] for call in fix.call_args_list], ["install-dxvk"])
        saved = self.saved()
        self.assertEqual((saved.name, saved.controller_mode, saved.audio_preset, saved.main_refresh),
                         ("Cab", "mapped", "safe", "60"))
        self.assertEqual([call.args[1] for call in self.run_game.call_args_list], [["-cfg"], []])
        self.assertEqual(len(list((self.root / "data/applications").glob("*.desktop"))), 1)

    def test_setup_can_switch_back_to_an_arcade_controller(self):
        self.invoke("add", str(self.iidx))
        for answers, mode in ((["2", "", ""], "mapped"), (["1", "", ""], "raw"), (["", "", ""], "raw")):
            with redirect_stdout(io.StringIO()), mock.patch("builtins.input", side_effect=answers):
                commands._ask_settings(self.iidx)
            self.assertEqual(self.saved().controller_mode, mode)

    def test_output_can_be_cut_short(self):
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb") as closed:
            result = sp.run([sys.executable, "-B", commands.LAUNCHER_BIN, "help", "flags"], stdout=closed, stderr=sp.PIPE)
        self.assertEqual((result.returncode, result.stderr), (0, b""))

    def test_setup_stops_when_something_is_still_missing(self):
        self.stdin.isatty.return_value = True
        missing, manual = [("dxvk", "blocking", "install-dxvk")], [("wine", "blocking", None)]
        with self.checks(missing + manual, missing + manual), mock.patch.object(
                commands, "run_fix", side_effect=RuntimeError("Offline")):
            output = self.invoke("setup", str(self.iidx), status=1, answers=["", "y", "y", "n"])
        self.assertIn("Offline", output)
        self.assertIn("then run: spice2tux setup iidx-main", output)
        self.run_game.assert_not_called()

    def test_running_out_of_answers_is_not_a_crash(self):
        self.stdin.isatty.return_value = True
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()), mock.patch("builtins.input", side_effect=EOFError):
            self.assertEqual(cli.entrypoint(["setup"]), 1)


if __name__ == "__main__":
    unittest.main()
