"""Per-game settings, saved library and CLI integration."""
from contextlib import nullcontext, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from spice2tux import __main__ as cli
from spice2tux import config, game

def setUpModule():
    # Don't depend on what's plugged into this computer, or keep its screen on.
    for patch in (mock.patch.object(cli.lights, "SYS_HIDRAW", Path("/nonexistent")),
                  mock.patch.object(cli.inhibit, "inhibit_idle", lambda *_, **__: nullcontext())):
        patch.start()
        unittest.addModuleCleanup(patch.stop)



class GameTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.game = self.root / "Game Folder"
        self.game.mkdir()
        env = mock.patch.dict(os.environ, {
            "XDG_DATA_HOME": str(self.root / "data"), "WINEPREFIX": "", "SPICE2TUX_RUNTIME": "",
        })
        env.start()
        self.addCleanup(env.stop)
        self.state = config.game_state_dir(self.game)


class ConfigTests(GameTestCase):
    def test_round_trip_private_and_per_game(self):
        cfg = config.GameConfig(
            audio="wineasio", audio_preset="low", gpu_profile="peak", keep_refresh=True,
            fps=True, guest=True, panel="DP-2", controller_mode="mapped",
            wine="/opt/wine", wine_prefix="/games/pfx", wine_effects=True, wine_keysounds=True, exe="spice.exe",
            window_mode="wayland",
            pre_launch="/games/my script.sh", post_exit="/games/after",
            extra_spice_args=["-windowpos", "-1920,0", "-scard"], name="ゲーム",
        )
        path = config.save_game_config(self.state, cfg)
        self.assertEqual(path, self.state / "config.json")
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)
        self.assertEqual(path.stat().st_mode & 0o077, 0)
        self.assertEqual(config.load_game_config(self.state), cfg)
        self.assertEqual(config.load_game_config(config.game_state_dir(self.root / "other")), config.GameConfig())
        self.assertEqual(list(self.game.iterdir()), [])

    def test_interrupted_replace_leaves_previous_settings_and_no_temp_file(self):
        original = config.GameConfig(fps=True)
        path = config.save_game_config(self.state, original)
        with mock.patch.object(Path, "replace", side_effect=OSError("failed replace")):
            with self.assertRaises(OSError):
                config.save_game_config(self.state, config.GameConfig())
        self.assertEqual(list(self.state.iterdir()), [path])
        self.assertEqual(config.load_game_config(self.state), original)

    def test_missing_and_corrupt_files_are_ignored(self):
        self.assertEqual(config.load_game_config(self.state), config.GameConfig())
        self.assertFalse(self.state.exists())
        self.state.mkdir(parents=True)
        for contents in (b"{", b"[]", b"null", b"\xff"):
            with self.subTest(contents=contents):
                (self.state / "config.json").write_bytes(contents)
                self.assertEqual(config.load_game_config(self.state), config.GameConfig())

    def test_invalid_fields_do_not_discard_valid_settings(self):
        self.state.mkdir(parents=True)
        (self.state / "config.json").write_text(json.dumps({
            "unknown": 1, "audio": "broken", "audio_preset": ["low"], "gpu_profile": "high",
            "controller_mode": "bad", "guest": "false", "fps": 1, "wine": "x\x00y", "exe": {},
            "window_mode": "mac",
            "extra_spice_args": ["-url", 1], "keep_refresh": True, "panel": "HDMI-1",
        }))
        self.assertEqual(config.load_game_config(self.state), config.GameConfig(keep_refresh=True, panel="HDMI-1"))

    def test_gpu_precedence_including_explicit_auto(self):
        self.state.mkdir(parents=True)
        (self.state / "gpu-profile").write_text("peak\n")
        for contents in ({}, {"gpu_profile": None}, {"gpu_profile": "invalid"}):
            (self.state / "config.json").write_text(json.dumps(contents))
            self.assertEqual(cli.resolve_gpu_profile({}, self.state), "peak")
        for profile in ("standard", "auto"):
            config.save_game_config(self.state, config.GameConfig(gpu_profile=profile))
            self.assertEqual(cli.resolve_gpu_profile({}, self.state), profile)
            self.assertEqual(cli.resolve_gpu_profile({"gpu-profile": "peak"}, self.state), "peak")

    def test_preset_defaults_and_cli_precedence(self):
        saved = config.GameConfig(audio_preset="safe")
        for preset, frames in (("ultra-low", "16"), ("low", "32"), ("balanced", "64"), ("safe", "128")):
            with self.subTest(preset=preset):
                prefs = config.buffer_prefs(self.state, "KFC", {"audio-preset": preset}, saved)
                self.assertEqual(prefs["pw-quantum"].requested, frames)
                self.assertEqual(prefs["asio-buffer"].requested, frames)
        self.assertEqual(config.buffer_prefs(self.state, "KFC", {})["asio-buffer"].requested, "64")
        self.assertNotIn("asio-buffer", config.buffer_prefs(self.state, None, {}))
        self.assertEqual(config.buffer_prefs(self.state, None, {}, saved)["asio-buffer"].requested, "128")

    def test_buffer_overrides_apply_independently(self):
        saved = config.GameConfig(audio_preset="balanced")
        self.state.mkdir(parents=True)
        (self.state / "pw-quantum").write_text("16\n")
        (self.state / "asio-buffer").write_text("invalid\n")
        prefs = config.buffer_prefs(self.state, "LDJ", {}, saved)
        self.assertEqual(prefs["pw-quantum"].requested, "16")
        self.assertEqual(prefs["asio-buffer"].requested, "64")
        (self.state / "asio-buffer").write_text("256\n")
        opts = {"audio-preset": "safe", "pw-quantum": "32"}
        prefs = config.buffer_prefs(self.state, "LDJ", opts, saved)
        self.assertEqual(prefs["pw-quantum"].requested, "32")
        self.assertEqual(prefs["asio-buffer"].requested, "256")
        opts["asio-buffer"] = "512"
        self.assertEqual(config.buffer_prefs(self.state, "LDJ", opts, saved)["asio-buffer"].requested, "512")


class RegistryTests(GameTestCase):
    def test_upsert_by_resolved_path_rename_and_remove(self):
        path = self.root / "library" / "games.json"
        alias = self.root / "alias"
        alias.symlink_to(self.game)
        self.assertEqual(config.load_registry(path), [])
        config.register_game(alias, "Custom", path=path)
        entries = config.register_game(self.game, "", "LDJ", "LDJ", path=path)
        self.assertEqual(entries, [config.GameEntry(str(self.game), "Custom", "LDJ", "LDJ")])
        self.assertEqual(config.load_registry(path), entries)
        config.register_game(self.game, "Renamed", path=path)
        config.register_game(self.root / "other", "Other", path=path)
        self.assertEqual(config.find_registered_game("renamed", path=path).path, str(self.game))
        self.assertTrue(config.remove_game(alias, path=path))
        self.assertFalse(config.remove_game(self.game, path=path))
        self.assertEqual([e.name for e in config.load_registry(path)], ["Other"])
        self.assertEqual(config.load_registry(), [])
        self.assertTrue(self.game.is_dir())

    def test_lookup_case_insensitive_exact_path_basename_and_name(self):
        entry, = config.register_game(self.game, "Custom Label")
        for query in (str(self.game).upper(), "game folder", "CUSTOM LABEL"):
            self.assertEqual(config.find_registered_game(query), entry)
        self.assertIsNone(config.find_registered_game("game"))
        self.assertTrue((config.data_root() / "games.json").is_file())

    def test_corrupt_registry_and_invalid_entries(self):
        path = self.root / "registry.json"
        for data in ("[", "{}", "null"):
            path.write_text(data)
            self.assertEqual(config.load_registry(path), [])
        path.write_text(json.dumps([
            {}, None, {"path": 2, "name": "bad"}, {"name": "missing path"},
            {"path": str(self.game), "name": "Valid", "profile": None, "future": True},
        ]))
        self.assertEqual(config.load_registry(path), [config.GameEntry(str(self.game), "Valid")])


    def test_games_are_named_by_title_unless_the_player_chose_a_name(self):
        def titles(folder):
            return mock.Mock(title={"ddr": "DanceDanceRevolution", "pchord": "Polaris Chord"}[folder.name]
                             ) if folder.name in ("ddr", "pchord") else None

        with mock.patch.object(game, "detect_game_data", side_effect=titles):
            self.assertEqual(config.register_game(self.root / "ddr", "", "MDX")[-1].name, "DanceDanceRevolution")
            self.assertEqual(config.register_game(self.root / "unknown", "", "")[-1].name, "unknown")
            # Older versions named these after their folder. A chosen name stays, even if it matches the folder.
            config.register_game(self.root / "pchord", "pchord", "XIF")
            config.register_game(self.root / "own/ddr", "ddr", "MDX")
            config.save_game_config(config.game_state_dir(self.root / "own/ddr"), config.GameConfig(name="ddr"))
            config.register_game(self.root / "mine/pchord", "My Cabinet", "XIF")
            names = [entry.name for entry in config.name_games()]
        self.assertEqual(names, ["DanceDanceRevolution", "unknown", "Polaris Chord", "ddr", "My Cabinet"])
        self.assertEqual([entry.name for entry in config.load_registry()], names)


class CliTests(GameTestCase):
    def invoke(self, *args, status=0):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.run(*cli.parse_cli(list(args))), status)
        return out.getvalue()

    def test_parse_flags_and_passthrough(self):
        opts, args = cli.parse_cli(["--audio-preset=low", "--save-config", "--", "--list-games"])
        self.assertEqual(opts, {"audio-preset": "low", "save-config": True})
        self.assertEqual(args, ["--list-games"])
        with self.assertRaises(ValueError):
            cli.parse_cli(["--audio-preset", "invalid"])
        with self.assertRaises(ValueError):
            cli.parse_cli(["--window-mode", "mac"])

    def test_merge_linux_options_and_override_keep_refresh(self):
        saved = config.GameConfig(
            audio="wineasio", audio_preset="low", gpu_profile="peak", keep_refresh=True,
            panel="DP-1", wine_effects=True, controller_mode="raw", name="Label", extra_spice_args=["-w"],
        )
        self.assertTrue(cli.merge_config_opts(saved, {})["keep-refresh"])
        opts = {"refresh-120": True, "audio": "auto", "gpu-profile": "auto", "panel": "DP-2", "check": True}
        merged = cli.merge_config_opts(saved, opts)
        self.assertFalse(merged["keep-refresh"])
        self.assertEqual(merged["main-refresh"], "120")
        self.assertEqual(cli.merge_config_opts(config.GameConfig(main_refresh="60"), opts)["main-refresh"], "120")
        self.assertEqual(cli.merge_config_opts(saved, opts | {"main-refresh": "60"})["main-refresh"], "60")
        self.assertEqual(merged["audio-preset"], "low")
        self.assertEqual(merged["controller-mode"], "raw")
        self.assertTrue(merged["wine-effects"])
        self.assertNotIn("name", merged)
        self.assertNotIn("extra-spice-args", merged)
        for key in opts:
            self.assertEqual(merged[key], opts[key])
        self.assertTrue(saved.keep_refresh)

    def test_merge_spice_aliases_negative_values_and_repeated_cli_flags(self):
        saved = ["-scard", "-sp2x-windowpos", "-1920,0", "-monitor", "1", "-url", "saved",
                 "-windowborder", "1", "-sp2x-iidxtdjw"]
        args = ["-windowpos", "-800,0", "-DXMainAdapter", "2", "-url", "new", "-iidxtdjw", "-w", "-w"]
        self.assertEqual(cli.merge_spice_args(saved, args), args + ["-scard", "-windowborder", "1"])
        self.assertEqual(cli.merge_spice_args(saved, []), saved)
        self.assertEqual(cli.merge_spice_args(["-k", "old.dll"], ["-k", "new.dll"]), ["-k", "new.dll"])

    def test_add_and_list_without_wine_or_display(self):
        self.assertIn("--add-game", self.invoke("--list-games"))
        (self.game / "prop").mkdir()
        (self.game / "prop/ea3-config.xml").write_text("<ea3><soft><model>KFC</model><spec>G</spec></soft></ea3>")
        (self.game / "soundvoltex.dll").touch()
        with mock.patch.object(cli.display, "list_monitors") as monitors:
            self.assertIn(str(self.game), self.invoke("--add-game", "--game", str(self.game)))
            monitors.assert_not_called()
        entry, = config.load_registry()
        self.assertEqual((entry.model, entry.profile), ("KFC", "KFC"))
        self.assertEqual(entry.name, "SOUND VOLTEX")
        listing = self.invoke("--list-games")
        self.assertIn(entry.name, listing)
        self.assertIn(str(self.game), listing)
        self.assertFalse(self.state.exists())

    def test_reject_missing_directory(self):
        for flag in ("--add-game", "--save-config"):
            with self.assertRaisesRegex(RuntimeError, "directory"):
                self.invoke(flag, "--game", str(self.root / "missing"))
        self.assertEqual(config.load_registry(), [])

    def test_refuse_data_directory_symlinked_into_game(self):
        (self.root / "data").symlink_to(self.game)
        for flag in ("--save-config", "--add-game"):
            with self.assertRaisesRegex(RuntimeError, "XDG_DATA_HOME"):
                self.invoke(flag, "--game", str(self.game))
        self.assertEqual(list(self.game.iterdir()), [])

    def test_existing_directory_beats_matching_registry_name(self):
        other = self.root / "other"
        other.mkdir()
        config.register_game(other, str(self.game))
        self.invoke("--game", str(self.game), "--save-config", "--guest")
        self.assertTrue(config.load_game_config(self.state).guest)
        self.assertFalse(config.game_state_dir(other).exists())

    def test_save_merge_by_name_and_leave_game_untouched(self):
        config.register_game(self.game, "My Cabinet")
        output = self.invoke("--game", "my cabinet", "--save-config", "--audio-preset", "safe",
                             "--keep-refresh", "--fps", "--pw-quantum", "16", "--", "-scard", "-url", "old")
        self.assertIn(str(self.state / "config.json"), output)
        self.invoke("--game", str(self.game), "--save-config", "--refresh-120", "--audio", "wasapi",
                    "--gpu-profile", "standard", "--", "-url", "new")
        self.assertEqual(config.load_game_config(self.state), config.GameConfig(
            audio="wasapi", main_refresh="120", audio_preset="safe", gpu_profile="standard", fps=True,
            extra_spice_args=["-url", "new", "-scard"],
        ))
        self.assertEqual((self.state / "pw-quantum").read_text().strip(), "16")
        self.assertEqual(config.load_registry(), [config.GameEntry(str(self.game), "My Cabinet")])
        self.assertEqual(list(self.game.iterdir()), [])

    def test_own_wine_prefix_is_checked_saved_and_undone(self):
        own, other = self.root / "own", self.root / "documents"
        (own / "drive_c").mkdir(parents=True)
        other.mkdir()
        (other / "notes.txt").touch()
        (self.root / "empty").mkdir()

        def save(value):
            self.invoke("--game", str(self.game), "--save-config", "--wine-prefix", str(value))

        def saved():
            return config.load_game_config(self.state).wine_prefix

        for wrong, message in ((other, "drive_c"), (other / "notes.txt", "drive_c"), (self.game / "pfx", "outside")):
            with self.assertRaisesRegex(RuntimeError, message):
                save(wrong)
            self.assertEqual(saved(), "")
        for name in ("empty", "new"):
            save(self.root / name)
            self.assertEqual(saved(), str(self.root / name))
        self.assertFalse((self.root / "new").exists())
        save(os.path.relpath(own))
        self.invoke("--game", str(self.game), "--save-config", "--fps")
        self.assertEqual(saved(), str(own))
        save("auto")
        self.assertEqual(saved(), "")
        self.assertEqual(list(self.game.iterdir()), [])

    def test_launch_uses_the_saved_prefix_unless_another_is_given(self):
        (self.game / "spice64.exe").touch()
        own, other, shell = (self.root / name for name in ("own", "other", "shell"))
        config.save_game_config(self.state, config.GameConfig(wine_prefix=str(own)))
        with (
            mock.patch.dict(os.environ, {"SPICE2X_WINE": "my-wine", "WINEPREFIX": str(shell), "LC_ALL": "es_ES.UTF-8"}),
            mock.patch.object(cli.display, "list_monitors", return_value={}),
            mock.patch.object(cli.shutil, "which", return_value="/opt/my-wine"),
            mock.patch.object(cli, "prepare_prefix") as prepare,
            mock.patch.object(cli, "emulate_display_modes"),
            mock.patch.object(cli, "set_window_mode"),
            mock.patch.object(cli, "replace_japanese_fonts"),
            mock.patch.object(cli.sp, "Popen") as popen,
        ):
            popen.return_value.wait.return_value = 0
            for args, expected in (((), own), (("--wine-prefix", str(other)), other), (("--wine-prefix", "auto"), shell)):
                self.invoke("--game", str(self.game), *args)
                self.assertEqual(popen.call_args.kwargs["env"]["WINEPREFIX"], str(expected))
                # Setting up the prefix and playing use the same language, whatever the desktop's is.
                for env in (popen.call_args.kwargs["env"], prepare.call_args.args[1]):
                    self.assertEqual(env["LC_ALL"], "C.UTF-8")
        self.assertEqual(config.load_game_config(self.state).wine_prefix, str(own))

    @mock.patch.object(cli.display, "list_monitors", return_value={})
    @mock.patch.object(cli, "check_setup", return_value=("report", True))
    def test_save_continues_to_check(self, check, monitors):
        opts = ["--game", str(self.game), "--save-config", "--audio-preset", "balanced"]
        self.assertIn("report", self.invoke(*opts, "--check"))
        self.assertEqual(check.call_args.args[-1]["pw-quantum"].requested, "64")
        self.assertEqual(len(config.load_registry()), 1)

    @mock.patch.object(cli.display, "list_monitors", return_value={})
    @mock.patch.object(cli, "check_setup", return_value=("report", True))
    def test_check_registers_only_on_success_with_executable(self, check, monitors):
        opts = ["--game", str(self.game), "--check"]
        self.invoke(*opts)
        self.assertEqual(config.load_registry(), [])
        (self.game / "spice64.exe").touch()
        check.return_value = ("failed", False)
        self.invoke(*opts, status=1)
        self.assertEqual(config.load_registry(), [])
        check.return_value = ("passed", True)
        with mock.patch.object(config, "register_game", side_effect=OSError("read only")):
            with redirect_stderr(io.StringIO()) as err:
                self.assertIn("passed", self.invoke(*opts))
            self.assertIn("read only", err.getvalue())
        self.invoke(*opts)
        self.assertEqual(config.load_registry()[0].path, str(self.game))

    def test_launch_uses_saved_defaults_cli_overrides_and_registers(self):
        (self.game / "spice.exe").touch()
        config.save_game_config(self.state, config.GameConfig(
            name="Cabinet", exe="spice.exe", fps=True, extra_spice_args=["-scard", "-url", "old"],
        ))
        with (
            mock.patch.dict(os.environ, {"SPICE2X_WINE": "my-wine"}),
            mock.patch.object(cli.display, "list_monitors", return_value={}),
            mock.patch.object(cli.shutil, "which", return_value="/opt/my-wine") as which,
            mock.patch.object(cli, "prepare_prefix"),
            mock.patch.object(cli, "emulate_display_modes"),
            mock.patch.object(cli, "set_window_mode"),
            mock.patch.object(cli, "replace_japanese_fonts"),
            mock.patch.object(cli.sp, "Popen") as popen,
        ):
            popen.return_value.wait.return_value = 0
            self.invoke("--game", str(self.game), "--", "-url", "new")
        which.assert_called_once_with("my-wine")
        expected = ["/opt/my-wine", "spice.exe", "-url", "new", "-scard", "-runas", "user"]
        self.assertEqual(popen.call_args.args[0], expected)
        self.assertEqual(popen.call_args.kwargs["env"]["DXVK_HUD"], "fps")
        self.assertEqual(config.find_registered_game("cabinet").path, str(self.game))
        self.assertEqual(list(self.game.iterdir()), [self.game / "spice.exe"])
