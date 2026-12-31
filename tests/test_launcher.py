"""Unit tests verifying improved spice2tux launcher behavior and bug fixes."""
import contextlib
import io
import os
from pathlib import Path
import signal
import struct
import tempfile
import threading
import unittest
from unittest import mock

from spice2tux import __main__ as cli
from spice2tux import audio, camera, config, directx, display, game, pcsc, recorder

def setUpModule():
    # Don't depend on what's plugged into this computer, what fonts are installed, or keep its screen on.
    for patch in (mock.patch.object(cli.lights, "SYS_HIDRAW", Path("/nonexistent")),
                  mock.patch.object(cli.inhibit, "inhibit_idle", lambda *_, **__: contextlib.nullcontext()),
                  mock.patch.object(cli, "replace_japanese_fonts")):
        patch.start()
        unittest.addModuleCleanup(patch.stop)



os.environ.pop("HYPRLAND_INSTANCE_SIGNATURE", None)  # Launches here mustn't reach a real desktop.


class LauncherTests(unittest.TestCase):
    def test_pcsc_filter_only_changes_game_environment(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"HOME": tmp}, clear=True):
            root = Path(tmp)
            runtime = root / "runtime"
            lib = runtime / "lib/libspice2tux-pcsc-filter.so"
            info = game.GameInfo("LDJ", "D", None, root / "m", {"scard": ""}, "")

            def environment():
                return cli.build_environment(
                    {}, root / "pfx", root / "logs", runtime, info,
                    linked_dlls=[], load_recorder_dll=False, synced_refresh=False, refresh_hz=120, host_rotated=False,
                )

            with mock.patch.object(config, "install_root", return_value=root / "src"):
                self.assertNotIn("LD_PRELOAD", environment())
                built = root / "src/out" / lib.name
                built.parent.mkdir(parents=True)
                built.touch()
                self.assertEqual(environment()["LD_PRELOAD"], str(built))
            lib.parent.mkdir(parents=True)
            lib.touch()
            self.assertEqual(environment()["LD_PRELOAD"], str(lib))
            self.assertNotIn("LD_PRELOAD", os.environ)

            original = f"first.so  {lib}:second.so::\tthird.so {lib}"
            os.environ["LD_PRELOAD"] = original
            os.environ["SPICE2TUX_ALLOW_YUBIKEY"] = "0"
            self.assertEqual(environment()["LD_PRELOAD"], f"{lib}:first.so:second.so:third.so")
            self.assertEqual(os.environ["LD_PRELOAD"], original)
            os.environ["SPICE2TUX_ALLOW_YUBIKEY"] = "1"
            os.environ["LD_PRELOAD"] = "first.so second.so"
            self.assertEqual(environment()["LD_PRELOAD"], f"{lib}:first.so:second.so")

    def test_pcsc_inspect_separates_ignored_readers_in_order(self):
        names = ["Vendor YUBIKEY 00", "ACS ACR122U 00 00", "yubico CCID", "Sony PaSoRi"]
        self.assertEqual([pcsc.is_ignored_reader(name) for name in names], [True, False, True, False])
        with (
            mock.patch.dict(os.environ, {"SPICE2TUX_ALLOW_YUBIKEY": ""}),
            mock.patch.object(Path, "is_socket", return_value=True),
            mock.patch.object(pcsc, "list_readers", return_value=names),
            mock.patch.object(pcsc, "has_pn533_usb_conflict", return_value=False),
            mock.patch.object(pcsc, "has_acr122u", return_value=False),
        ):
            status = pcsc.inspect()
            self.assertEqual(status.readers, [names[1], names[3]])
            self.assertEqual(status.ignored_readers, (names[0], names[2]))
            self.assertEqual(pcsc.inspect(filter_available=False).readers, names)
            os.environ["SPICE2TUX_ALLOW_YUBIKEY"] = "yes"
            status = pcsc.inspect()
            self.assertEqual(status.readers, names)
            self.assertEqual(status.ignored_readers, ())

    def test_parse_spice_args_preserves_negative_windowpos(self):
        parsed = game.parse_spice_args(["-windowpos", "-1920,0", "-w", "-sp2x-iidxtdjw"])
        self.assertEqual(parsed["windowpos"], "-1920,0")
        self.assertIn("w", parsed)
        self.assertIn("iidxtdjw", parsed)
        self.assertNotIn("1920,0", parsed)

    def test_parse_and_merge_spice_args_preserve_new_value_options(self):
        parsed = game.parse_spice_args(["-buffersizeunits", "frames", "-iidxrealtekvefx", "software"])
        self.assertEqual(parsed, {"buffersizeunits": "frames", "iidxrealtekvefx": "software"})
        merged = cli.merge_spice_args(
            ["-buffersizeunits", "ms", "-iidxrealtekvefx", "native"],
            ["-buffersizeunits", "frames"],
        )
        self.assertEqual(merged, ["-buffersizeunits", "frames", "-iidxrealtekvefx", "native"])

    def test_only_guest_mode_overrides_ea3_configured_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "prop").mkdir()
            (root / "modules").mkdir()
            (root / "modules/popn.dll").write_bytes(b"MZ")
            (root / "modules/libaio-iob2_video.dll").write_bytes(b"MZ")
            (root / "prop/ea3-config.xml").write_text(
                "<ea3><soft><model>M39</model><spec>D</spec></soft>"
                "<network><services>https://example.network/services</services></network></ea3>"
            )
            info = game.resolve_game(root, root / "prefix", [])
            self.assertEqual(info.profile, "M39")
            self.assertEqual(info.ea3_service_url, "https://example.network/services")

            args = cli.build_spice_args([], info, {}, guest_fallback=False)
            self.assertNotIn("-ea", args)
            self.assertNotIn("-cmdoverride", args)
            self.assertNotIn("-s", args)

            args = cli.build_spice_args([], info, {}, guest_fallback=True)
            self.assertEqual(args.count("-ea"), 1)
            self.assertNotIn("-url", args)

            # spice2x's own server options win, from the command line or from spicecfg.
            for flags in (["-url", "http://localhost:8083"], ["-smartea"], ["-ea"]):
                with self.subTest(flags=flags):
                    chosen = game.resolve_game(root, root / "prefix", flags)
                    args = cli.build_spice_args(flags, chosen, {}, guest_fallback=True)
                    self.assertEqual(args.count("-ea"), flags.count("-ea"))
            for option in ("url", "smartea", "ea"):
                with self.subTest(spicecfg=option):
                    chosen = info._replace(options={option: ""})
                    self.assertNotIn("-ea", cli.build_spice_args([], chosen, {}, guest_fallback=True))

    def test_popn_uses_popnwsub_not_sdvxwsub(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "prop").mkdir()
            (root / "modules").mkdir()
            (root / "modules/popn.dll").write_bytes(b"MZ")
            (root / "modules/libaio-iob2_video.dll").write_bytes(b"MZ")
            (root / "prop/ea3-config.xml").write_text(
                "<ea3><soft><model>M39</model><spec>D</spec></soft></ea3>"
            )
            info = game.resolve_game(root, root / "prefix", ["-w"])
            monitors = {
                "DP-1": display.Monitor(1920, 1080, 0, 0, 120.0),
                "HDMI-1": display.Monitor(1280, 720, 1920, 0, 60.0),
            }
            args = cli.build_spice_args([], info, monitors)
            self.assertIn("-popnwsubsize", args)
            self.assertIn("1280,720", args)
            self.assertIn("-popnwsubpos", args)
            self.assertIn("-popnwsubborderless", args)
            self.assertNotIn("-sdvxwsubsize", args)

    def test_windowed_mode_comes_from_spice2x_options(self):
        def info(model, profile=None, **options):
            return game.GameInfo(model, "A", profile, Path("/m"), options, "")

        monitors = {"A": display.Monitor(2560, 1440, 0, 0, 120.0), "B": display.Monitor(1920, 1080, 2560, 0, 60.0)}
        tdj = info("LDJ", "LDJ", iidxtdj="")
        for target in (tdj, info("LDJ", "LDJ"), info("KFC", "KFC"), info("M39", "M39"), info("MDX"), info("REC"), info("PAN")):
            args = cli.build_spice_args([], target, monitors)
            self.assertFalse([arg for arg in args if arg == "-w" or "window" in arg or "wsub" in arg], target.model)
            # The option is already in spicecfg or the player's flags, so it isn't added again.
            target.options["w"] = ""
            args = cli.build_spice_args([], target, monitors)
            self.assertNotIn("-w", args)
            self.assertEqual("-windowsize" in args, target.model != "PAN", target.model)
        # The player's own window settings win.
        args = cli.build_spice_args([], info("LDJ", "LDJ", w="", windowborder="0", windowsize="1280,720"), monitors)
        self.assertNotIn("-windowborder", args)
        self.assertNotIn("-windowsize", args)

        args = cli.build_spice_args([], info("LDJ", "LDJ", iidxtdj=""), monitors, asio_driver="Spice2x PipeWire")
        self.assertEqual(args, ["-runas", "user", "-iidxasio", "Spice2x PipeWire", "-asiodownmix", "front"])
        # A landscape screen has no portrait mode for KFC.
        portrait = {"A": display.Monitor(1440, 2560, 0, 0, 120.0)}
        for screens, options, expected in ((monitors, {}, True), (portrait, {}, False), (monitors, {"w": ""}, False),
                                           (monitors, {"autoorientation": "1"}, False)):
            args = cli.build_spice_args([], info("KFC", "KFC", **options), screens)
            self.assertEqual("-sdvxlandscape" in args, expected, (screens, options))

    def test_tdj_fullscreen_respects_display_and_spicecfg_choices(self):
        main = display.Monitor(2560, 1440, 0, 0, 120.0)
        screens = {"DP": main, "HDMI": display.Monitor(1920, 1080, 2560, 0, 60.0)}
        info = game.GameInfo("LDJ", "A", "LDJ", Path("/m"), {"iidxtdjw": ""}, "")
        self.assertEqual(cli.tdj_fullscreen_resolution(info, screens), "2560,1440")
        self.assertIsNone(cli.tdj_fullscreen_resolution(info, {}))
        self.assertIsNone(cli.tdj_fullscreen_resolution(info._replace(profile=None), screens))
        self.assertIsNone(cli.tdj_fullscreen_resolution(info._replace(options={}), screens))
        for width, height in ((1280, 720), (3440, 1440), (1080, 1920)):
            with self.subTest(width=width, height=height):
                other = {"DP": main._replace(width=width, height=height)}
                self.assertIsNone(cli.tdj_fullscreen_resolution(info, other))
        for option in ("cfg", "w", "monitor", "mainmonitor", "autoorientation", "forceresswap", "changeres"):
            with self.subTest(option=option):
                target = info._replace(options=info.options | {option: "1"})
                self.assertIsNone(cli.tdj_fullscreen_resolution(target, screens))
        saved = info._replace(options=info.options | {"forceres": "2560,1440"})
        resolution = cli.tdj_fullscreen_resolution(saved, screens)
        self.assertEqual(resolution, "2560,1440")
        self.assertNotIn("-forceres", cli.build_spice_args([], saved, screens, fullscreen_resolution=resolution))

    def test_touch_plugin_loads_for_a_subscreen_on_a_second_monitor(self):
        one = {"A": display.Monitor(2560, 1440, 0, 0, 120.0)}
        two = one | {"B": display.Monitor(1920, 1080, 2560, 0, 60.0)}
        # It also closes the game along with the subscreen, so any second window needs it.
        for model, options, monitors, expected in (
            ("LDJ", {"iidxtdj": ""}, two, True), ("LDJ", {"iidxtdj": "", "w": ""}, two, True),
            ("LDJ", {"iidxtdj": ""}, one, False), ("LDJ", {}, two, True), ("LDJ", {"cfg": ""}, two, False),
            ("KFC", {}, two, True), ("KFC", {"w": ""}, two, True), ("KFC", {"w": ""}, one, True),
            ("KFC", {}, one, False), ("MDX", {}, two, False),
            ("M39", {}, two, True), ("M39", {"w": ""}, two, True), ("M39", {"w": ""}, one, False),
        ):
            info = game.GameInfo(model, "A", model, Path("/m"), options, "")
            args = cli.build_spice_args([], info, monitors, inject_sub_touch=True)
            self.assertEqual("SpiceTouch.dll" in args, expected, (model, options, len(monitors)))
        moved = {"A": display.Monitor(1920, 1080, 1920, 0, 60.0), "B": display.Monitor(1920, 1080, 0, 200, 60.0)}
        self.assertEqual(cli.touch_monitors(moved), "0,0,1920,1080;-1920,200,1920,1080")
        self.assertEqual(cli.touch_monitors({}), "")

    def test_frame_pacing_plugin_needs_vsync(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ):
            os.environ.pop("SPICE2TUX_FRAME_PACING", None)
            runtime = Path(tmp)
            info = game.GameInfo("LDJ", "A", "LDJ", Path("/m"), {"iidxtdj": "", "k": "mine.dll"}, "")

            def used(info=info, arch="x64", synced=True, opts={}):
                return cli.uses_frame_pacing(info, arch, runtime, opts, synced)

            self.assertFalse(used())  # Not built.
            (runtime / "plugins").mkdir()
            (runtime / "plugins/SpicePacing.dll").touch()
            self.assertTrue(used())
            self.assertFalse(used(synced=False))
            self.assertFalse(used(arch="x86"))
            self.assertFalse(used(opts={"no-frame-pacing": True}))
            self.assertFalse(used(info._replace(model="MDX", profile=None)))
            for model in ("KFC", "M39"):
                other = game.GameInfo(model, "A", model, Path("/m"), {}, "")
                self.assertTrue(used(other))
                self.assertIn("SpicePacing.dll", cli.build_spice_args([], other, {}, inject_frame_pacing=True))
            for value, expected in (("0", False), ("1", True), ("", True)):
                os.environ["SPICE2TUX_FRAME_PACING"] = value
                self.assertEqual(used(), expected)
            args = cli.build_spice_args(["-k", "mine.dll"], info, {}, inject_frame_pacing=True)
            self.assertEqual([args[i + 1] for i, arg in enumerate(args) if arg == "-k"], ["mine.dll", "SpicePacing.dll"])
            self.assertNotIn("SpicePacing.dll", cli.build_spice_args([], info, {}))
            info = info._replace(options={"cfg": ""})
            self.assertNotIn("SpicePacing.dll", cli.build_spice_args(["-cfg"], info, {}, inject_frame_pacing=True))

    def test_one_monitor_uses_the_subscreen_overlay(self):
        one = {"A": display.Monitor(2560, 1440, 0, 0, 120.0)}
        two = one | {"B": display.Monitor(1920, 1080, 2560, 0, 60.0)}

        def nosub(model, monitors, **options):
            info = game.GameInfo(model, "A", model, Path("/m"), options | {"w": ""}, "")
            return [arg for arg in cli.build_spice_args([], info, monitors) if arg.endswith("nosub")]

        self.assertEqual(nosub("LDJ", one, iidxtdj=""), ["-iidxnosub"])
        self.assertEqual(nosub("M39", one), ["-popnnosub"])
        self.assertEqual(nosub("KFC", one), [])  # spice2x has no KFC overlay in windowed mode.
        self.assertEqual(nosub("LDJ", one), [])
        for monitors in (two, {}):
            self.assertEqual(nosub("LDJ", monitors, iidxtdj=""), [])
            self.assertEqual(nosub("M39", monitors), [])
        # Someone who placed the subscreen window themselves keeps it.
        self.assertEqual(nosub("LDJ", one, iidxtdj="", iidxwsubpos="0,0"), [])
        self.assertEqual(nosub("M39", one, popnwsubtop=""), [])
        self.assertEqual(nosub("LDJ", one, iidxtdj="", iidxnosub=""), [])

    def test_one_monitor_puts_the_kfc_subscreen_beside_the_game(self):
        def args(monitors, **options):
            info = game.GameInfo("KFC", "G", "KFC", Path("/m"), options | {"w": ""}, "")
            with mock.patch.object(display, "fit_workarea", side_effect=lambda mon: mon):
                return " ".join(cli.build_spice_args([], info, monitors))

        one = {"A": display.Monitor(2560, 1440, 0, 0, 120.0)}
        self.assertIn("-windowsize 810,1440 -windowpos 875,0 "
                      "-sdvxwsubsize 875,492 -sdvxwsubpos 1685,948 -sdvxwsubborderless", args(one))
        portrait = {"A": display.Monitor(1080, 1920, 0, 0, 120.0)}
        for case in (args(portrait), args({}), args(one, sdvxnosub=""), args(one, sdvxlandscape="")):
            self.assertNotIn("wsub", case)
        self.assertNotIn("wsubsize", args(one, sdvxwsubpos="0,0"))

    def test_windows_are_placed_from_the_main_monitors_corner(self):
        right = {"B": display.Monitor(2560, 1440, 2560, 100, 120.0), "A": display.Monitor(1920, 1080, 0, 0, 60.0)}

        def args(profile, monitors=right, **options):
            info = game.GameInfo(profile, "G", profile, Path("/m"), options | {"w": ""}, "")
            with mock.patch.object(display, "fit_workarea", side_effect=lambda mon: mon):
                return " ".join(cli.build_spice_args([], info, monitors))

        self.assertIn("-windowpos 0,0 -iidxwsubsize 1920,1080 -iidxwsubpos -2560,-100", args("LDJ", iidxtdj=""))
        self.assertIn("-windowpos 875,0 -sdvxwsubsize 1920,1080 -sdvxwsubpos -2560,-100", args("KFC"))
        with mock.patch.object(display, "fit_workarea",  # A 40-pixel panel at the top.
                               side_effect=lambda mon: mon._replace(y=mon.y + 40, height=mon.height - 40)):
            info = game.GameInfo("KFC", "G", "KFC", Path("/m"), {"w": ""}, "")
            self.assertIn("-windowpos 886,40", " ".join(cli.build_spice_args([], info, right)))
        # The chosen monitor can be unplugged, or be the main one after an update or a change to the layout.
        info = game.GameInfo("LDJ", "G", "LDJ", Path("/m"), {"iidxtdj": "", "w": ""}, "")
        for panel in ("B", "gone"):
            self.assertEqual(cli.build_spice_args([], info, right, panel=panel), cli.build_spice_args([], info, right))
        alone = {"B": right["B"]}
        self.assertIn("-windowpos 875,0 -sdvxwsubsize 875,492 -sdvxwsubpos 1685,948", args("KFC", alone))

    def test_windows_go_to_their_monitors_unless_the_player_chose(self):
        two = {"A": display.Monitor(1920, 1080, 0, 0, 60.0), "B": display.Monitor(1920, 1080, 1920, 0, 60.0)}

        def pick(model="KFC", monitors=two, panel=None, args=(), generic=False, **options):
            profile = model if model in ("KFC", "LDJ") and not generic else None
            info = game.GameInfo(model, "G", profile, Path("/m"), options, "")
            return cli.window_monitors(info, monitors, panel, list(args))

        self.assertEqual(pick(), ("A", "B"))
        self.assertEqual(pick("MDX"), ("A", None))
        self.assertEqual(pick(sdvxnosub=""), ("A", None))
        self.assertEqual(pick(sdvxwsubpos="0,0"), ("A", display.IN_PLACE))
        self.assertEqual(pick(sdvxwsubpos="1920,100"), ("A", "B"))
        self.assertEqual(pick(sdvxwsubpos="nonsense"), ("A", display.IN_PLACE))
        self.assertEqual(pick(sdvxwsubborderless=""), ("A", "B"))
        self.assertEqual(pick(windowpos="0,0"), (None, "B"))
        for panel in ("A", "gone"):
            self.assertEqual(pick(panel=panel), ("A", "B"))
            self.assertEqual(pick(panel=panel, monitors={"A": two["A"]}), ("A", display.HIDDEN))
        self.assertEqual(pick(cfg=""), (None, None))
        self.assertEqual(pick(monitors={}), (None, None))
        one = {"A": two["A"]}
        self.assertEqual(pick(monitors=one), ("A", display.HIDDEN))
        self.assertEqual(pick(monitors=one, args=["-sdvxwsubpos", "0,0"]), ("A", display.IN_PLACE))
        self.assertEqual(pick(monitors=one, sdvxwsubsize="640,360"), ("A", display.IN_PLACE))
        self.assertEqual(pick(monitors=one, sdvxnosub=""), ("A", None))
        # Outside TDJ mode, LDJ still opens a second window when there are two monitors.
        self.assertEqual(pick("LDJ"), ("A", "B"))
        self.assertEqual(pick("LDJ", iidxwsubpos="0,0"), ("A", "B"))
        self.assertEqual(pick("LDJ", panel="A"), ("A", "B"))
        self.assertEqual(pick("LDJ", panel="unplugged"), ("A", "B"))
        three = two | {"C": display.Monitor(1920, 1080, 3840, 0, 60.0)}
        self.assertEqual(pick("LDJ", monitors=three, panel="C"), ("A", "C"))
        self.assertEqual(pick("LDJ", generic=True), ("A", None))
        self.assertEqual(pick("LDJ", monitors=one), ("A", None))
        self.assertEqual(pick("LDJ", iidxtdj=""), ("A", "B"))
        self.assertEqual(pick("LDJ", iidxtdj="", iidxnosub=""), ("A", None))
        self.assertEqual(pick("LDJ", iidxtdj="", iidxwsubpos="0,0"), ("A", display.IN_PLACE))

    def test_kfc_stays_landscape_when_rotation_was_dropped(self):
        info = game.GameInfo("KFC", "G", "KFC", Path("/m"), {"autoorientation": "0"}, "")
        given = ["-autoorientation", "0"]
        for size, rotated, landscape in (((2560, 1440), True, True), ((1440, 2560), True, False),
                                         ((2560, 1440), False, False)):
            monitors = {"A": display.Monitor(*size, 0, 0, 120.0)}
            args = cli.build_spice_args(given, info, monitors, host_rotated=rotated)
            self.assertEqual("-sdvxlandscape" in args, landscape)
            self.assertEqual("-autoorientation" in args, not rotated)

    def test_non_kde_120hz_monitor_detected_via_xrandr(self):
        lm = (
            "Monitors: 1\n"
            " 0: +*DP-1 1920/527x1080/296+0+0  DP-1\n"
        )
        query = (
            "DP-1 connected primary 1920x1080+0+0\n"
            "   1920x1080     60.00    119.98*+\n"
        )
        monitors = display.parse_xrandr_monitors(lm, query)
        self.assertIn("DP-1", monitors)
        self.assertAlmostEqual(monitors["DP-1"].refresh_hz, 119.98)
        with mock.patch("shutil.which", return_value=None):
            with display.temporary_refresh(monitors, request_switch=False) as synced:
                self.assertTrue(synced)
        self.assertEqual(display.dxvk_config(True), "d3d9.maxFrameLatency = 1")

    def test_failed_orientation_does_not_claim_host_rotated(self):
        monitors = {"DP-1": display.Monitor(1920, 1080, 0, 0, 120.0)}
        log = io.StringIO()
        with mock.patch("shutil.which", return_value=None):
            with display.temporary_orientation(monitors, "0", lambda: monitors, log) as (out, handled):
                self.assertFalse(handled)
                self.assertEqual(out, monitors)

    def test_wines_own_dll_comes_back_when_dxvk_is_gone(self):
        with tempfile.TemporaryDirectory() as tmp:
            system = Path(tmp) / "drive_c/windows/system32"
            system.mkdir(parents=True)
            for name in ("d3d11.dll", "dxgi.dll"):
                (system / name).symlink_to(Path(tmp) / "gone.dll")
            (system / "d3d11.dll.wine-orig").write_text("wine")
            (system / "d3d9.dll").write_text("theirs")
            for name in ("d3d9.dll", "d3d11.dll", "dxgi.dll", "missing.dll"):
                cli._restore_missing_dll(Path(tmp), name, "x64")
            self.assertEqual({path.name: path.read_text() for path in system.iterdir()},
                             {"d3d11.dll": "wine", "d3d9.dll": "theirs"})

    def test_runtime_dlls_symlinked_in_prefix_never_game_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "game"
            runtime = root / "runtime"
            prefix = root / "prefix"
            (game_dir).mkdir()
            (runtime / "dxvk").mkdir(parents=True)
            (prefix / "drive_c/windows/system32").mkdir(parents=True)
            dxvk = runtime / "dxvk/d3d9.dll"
            dxvk.write_bytes(b"DXVK")

            log = io.StringIO()
            linked = cli._link_prefix_dlls(prefix, {"d3d9": dxvk}, log)
            self.assertEqual(linked, ["d3d9"])
            self.assertFalse((game_dir / "d3d9.dll").exists())
            target = prefix / "drive_c/windows/system32/d3d9.dll"
            self.assertTrue(target.is_symlink())
            self.assertEqual(target.resolve(), dxvk.resolve())

    def test_respects_user_wineprefix_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            custom = Path(tmp) / "custom-pfx"
            with mock.patch.dict(os.environ, {"WINEPREFIX": str(custom)}):
                chosen, source = cli.choose_prefix({}, Path(tmp) / "state")
                self.assertEqual(chosen, custom.resolve())
                self.assertEqual(source, "WINEPREFIX")

    def test_buffer_pref_atomic_save_and_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            pref = config.BufferPref(Path(tmp) / "pw-quantum", "PipeWire", "32", None)
            self.assertEqual(pref.saved, "32")
            pref.save("128")
            self.assertEqual(pref.saved, "128")
            pref.save("32")
            self.assertFalse(pref.path.exists())
            self.assertEqual(pref.saved, "32")

    def test_pn533_conflict_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            sys_usb = Path(tmp)
            dev = sys_usb / "1-2"
            iface = dev / "1-2:1.0"
            driver_dir = sys_usb / "drivers/pn533_usb"
            iface.mkdir(parents=True)
            driver_dir.mkdir(parents=True)
            (dev / "idVendor").write_text("072f\n")
            (dev / "idProduct").write_text("2200\n")
            (iface / "driver").symlink_to(driver_dir)
            self.assertTrue(pcsc.has_pn533_usb_conflict(sys_usb))

            (iface / "driver").unlink()
            self.assertFalse(pcsc.has_pn533_usb_conflict(sys_usb))
            self.assertTrue(pcsc.has_acr122u(sys_usb))

            drivers = sys_usb / "pcsc_drivers"
            drivers.mkdir()
            self.assertFalse(pcsc.has_acsccid_driver((drivers,)))
            (drivers / "ifd-acsccid.bundle").mkdir()
            self.assertTrue(pcsc.has_acsccid_driver((drivers,)))

    def test_host_rotated_strips_orientation_flags_and_injects_wma_for_ldj(self):
        info = game.GameInfo("LDJ", "A", "LDJ", Path("/tmp/m"), {"iidxtdj": ""}, "")
        args = cli.build_spice_args(
            ["-iidxtdj", "-autoorientation", "1", "-scard"],
            info,
            {},
            asio_driver="Spice2x PipeWire",
            host_rotated=True,
            inject_wma_hook=True,
        )
        self.assertIn("-k", args)
        self.assertIn("SpiceWMA.dll", args)
        self.assertIn("-iidxasio", args)
        self.assertIn("Spice2x PipeWire", args)
        self.assertNotIn("-autoorientation", args)
        self.assertIn("-scard", args)
        self.assertIn("-runas", args)
        self.assertIn("user", args)

    def test_xif_gets_its_wine_fixes(self):
        def hooks(model, args=(), **kwargs):
            info = game.GameInfo(model, "A", None, Path("/tmp/m"), {arg[1:]: "" for arg in args}, "")
            built = cli.build_spice_args(list(args), info, {}, **kwargs)
            return [value for flag, value in zip(built, built[1:]) if flag == "-k"]

        self.assertEqual(hooks("XIF", inject_xif_fixes=True), ["SpiceXIF.dll"])
        self.assertEqual(hooks("XIF"), [])
        self.assertEqual(hooks("XIF", ["-cfg"], inject_xif_fixes=True), [])
        self.assertEqual(hooks("UJK", inject_xif_fixes=True), [])

    def test_iidx_without_tdj_gets_bridge_at_60_hz_and_no_subscreen(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertIsNone(game.detect_profile(root, root, "LDJ", "A", {}))
            (root / "libaio.dll").touch()
            monitors = {"A": display.Monitor(1920, 1080, 0, 0, 165.0), "B": display.Monitor(1280, 720, 1920, 0, 60.0)}
            for options, hz in (({}, 60), ({"iidxtdj": ""}, 120), ({"iidxtdjw": ""}, 120)):
                with self.subTest(options=options):
                    profile = game.detect_profile(root, root, "LDJ", "A", options)
                    info = game.GameInfo("LDJ", "A", profile, root, options | {"w": ""}, "")
                    self.assertEqual((profile, info.refresh_hz), ("LDJ", hz))
                    args = cli.build_spice_args([], info, monitors, asio_driver="Spice2x PipeWire")
                    self.assertIn("-iidxasio", args)
                    self.assertEqual("-iidxwsubsize" in args, hz == 120)
            self.assertIn("maxFrameRate = 60;", display.dxvk_config(False, 60))
            self.assertEqual(game.GameInfo("KFC", "G", "KFC", root, {}, "").refresh_hz, 120)

    def test_older_iidx_always_runs_at_60_hz(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "prop").mkdir()
            (root / "modules").mkdir()
            (root / "modules/bm2dx.dll").touch()
            xml = root / "spicetools.xml"

            def resolve(model, *args, spec="A", **kwargs):
                (root / "prop/ea3-config.xml").write_text(
                    f"<ea3><soft><model>{model}</model><spec>{spec}</spec></soft></ea3>")
                return game.resolve_game(root, root / "prefix", ["-cfgpath", str(xml), *args], **kwargs)

            forced = ("-graphics-force-refresh", "120")
            for model in ("JDZ", "KDZ", "LDJ"):
                for args in ((), ("-iidxtdj",), ("-iidxtdjw",)):
                    with self.subTest(model=model, args=args):
                        info = resolve(model, *args)
                        self.assertEqual((info.profile, info.refresh_hz, info.has_subscreen), (None, 60, False))
                        self.assertEqual(resolve(model, *args, use_profiles=False).refresh_hz, 60)
                        self.assertEqual(resolve(model, *args, *forced).refresh_hz, 120)
                        self.assertEqual(cli.main_refresh({"main-refresh": "120"}, info), 120)
                self.assertIsNone(game.detect_profile(root, root / "modules", model, "A", {}))

                # A rate set in spicecfg counts too. spice2x saves all three under one name.
                xml.write_text('<games><game name="Beatmania IIDX"><options>'
                               '<option name="graphics-force-refresh" value="75"/></options></game></games>')
                self.assertEqual(resolve(model).refresh_hz, 75)
                xml.unlink()

            # libaio.dll can be next to the game's DLL or in the game folder.
            for libaio in (root / "modules/libaio.dll", root / "libaio.dll"):
                libaio.touch()
                for spec in ("A", "D"):
                    for args, hz in (((), 60), (("-iidxtdj",), 120), (("-iidxtdjw",), 120)):
                        with self.subTest(libaio=libaio, spec=spec, args=args):
                            info = resolve("LDJ", *args, spec=spec)
                            self.assertEqual((info.profile, info.refresh_hz), ("LDJ", hz))
                            self.assertEqual(info.has_subscreen, hz == 120)
                            self.assertEqual(resolve("LDJ", *args, *forced, spec=spec).refresh_hz, 120)
                            # Turning profiles off still leaves a newer game's rate alone.
                            self.assertIsNone(resolve("LDJ", *args, spec=spec, use_profiles=False).refresh_hz)
                for model in ("JDZ", "KDZ"):
                    self.assertIsNone(game.detect_profile(root, root / "modules", model, "A", {}))
                libaio.unlink()

    def test_refresh_choices(self):
        def info(model="KFC", profile="KFC", **options):
            return game.GameInfo(model, "G", profile, Path("/m"), options, "")

        # Automatic follows the game, then spicecfg's own monitor rate. Unknown games are left alone.
        self.assertEqual(cli.main_refresh({}, info()), 120)
        self.assertEqual(cli.main_refresh({}, info(**{"graphics-force-refresh": "60"})), 60)
        for invalid in ("", "0", "-1", "fast"):
            self.assertEqual(cli.main_refresh({}, info(**{"graphics-force-refresh": invalid})), 120)
        self.assertIsNone(cli.main_refresh({}, info("KFC", None)))
        for model in ("MDX", "PAN", "REC"):
            self.assertEqual(cli.main_refresh({}, info(model, None)), 60)
        self.assertEqual(game.parse_spice_args(["-graphics-force-refresh", "60"]), {"graphics-force-refresh": "60"})
        # A choice always wins, because patches can change what the game expects.
        for choice in ("60", "120"):
            for target in (info(), info("LDJ", "LDJ", iidxtdj=""), info("LDJ", "LDJ"), info("J44", None)):
                self.assertEqual(cli.main_refresh({"main-refresh": choice}, target), int(choice))

        monitors = {name: display.Monitor(1920, 1080, x, 0, 144.0) for x, name in enumerate("ABC")}
        sub = {"sub-refresh": "60"}
        self.assertIsNone(cli.sub_refresh({}, info(), monitors))
        self.assertEqual(cli.sub_refresh(sub, info(), monitors), ("B", 60))
        self.assertEqual(cli.sub_refresh(sub | {"panel": "C"}, info(), monitors), ("C", 60))
        for panel in ("gone", "A"):  # Never the game's own screen.
            self.assertEqual(cli.sub_refresh(sub | {"panel": panel}, info(), monitors), ("B", 60))
            self.assertIsNone(cli.sub_refresh(sub | {"panel": panel}, info(), {"A": monitors["A"]}))
        self.assertIsNone(cli.sub_refresh(sub, info(), {"A": monitors["A"]}))
        self.assertIsNone(cli.sub_refresh(sub, info(), {}))
        for target in (info(sdvxnosub=""), info("LDJ", "LDJ"), info("LDJ", "LDJ", iidxtdj="", iidxnosub=""),
                       info("M39", "M39", popnnosub=""), info("J44", None)):
            self.assertIsNone(cli.sub_refresh(sub, target, monitors))

        self.assertEqual(cli.parse_cli(["--main-refresh=60", "--sub-refresh", "keep"])[0],
                         {"main-refresh": "60", "sub-refresh": "keep"})
        for flag in ("--main-refresh=75", "--sub-refresh=auto"):
            with self.assertRaises(ValueError):
                cli.parse_cli([flag])

    def test_mdx_and_l44_turn_off_audio_hooks_unless_the_player_uses_them(self):
        def args(model="MDX", **options):
            return cli.build_spice_args([], game.GameInfo(model, "A", None, Path("/m"), options, ""), {})

        for model in ("MDX", "L44"):
            self.assertIn("-audiohookdisable", args(model))
            for flag in ("audiohookdisable", "audiobackend", "asioconvert", "cfg"):
                self.assertNotIn("-audiohookdisable", args(model, **{flag: ""}))
        self.assertNotIn("-audiohookdisable", args("J44"))

    def test_rec_gets_shared_audio_and_its_plugin(self):
        def args(model="REC", plugin=True, **options):
            info = game.GameInfo(model, "A", None, Path("/m"), options, "")
            return " ".join(cli.build_spice_args([], info, {}, inject_rec_fixes=plugin))

        self.assertIn("-k SpiceREC.dll -wasapishared", args())
        for flag in ("wasapishared", "audiobackend", "asioconvert", "cfg"):
            self.assertNotIn("-wasapishared", args(**{flag: ""}))
        self.assertNotIn("SpiceREC.dll", args(plugin=False) + args(cfg="") + args("MDX"))
        self.assertNotIn("-wasapishared", args("MDX"))

    def test_xact_registration_failure_is_logged_and_does_not_stop_the_game(self):
        dll = Path("/runtime/directx/xactengine2_10.dll")
        for result, logged in ((mock.Mock(returncode=0), False), (mock.Mock(returncode=3), True), (OSError("gone"), True)):
            log = io.StringIO()
            with mock.patch("subprocess.run", side_effect=[result]) as run:
                directx.register_xact("wine", {"WINEPREFIX": "/p"}, dll, log)
            self.assertEqual(run.call_args.args[0], ["wine", "regsvr32", "/s", r"Z:\runtime\directx\xactengine2_10.dll"])
            self.assertEqual("couldn't register" in log.getvalue(), logged)

    def test_windowed_mdx_and_rec_fill_the_screen(self):
        monitors = {"A": display.Monitor(2560, 1440, 10, 20, 165.0)}

        def args(model="MDX", **options):
            info = game.GameInfo(model, "A", None, Path("/m"), options | {"w": ""}, "")
            return " ".join(cli.build_spice_args([], info, monitors))

        for model in ("MDX", "REC"):
            self.assertIn("-windowborder 1 -windowsize 2560,1440 -windowpos 0,0", args(model))
        for flag in ("ddrsd", "o"):
            self.assertIn("-windowborder 1", args(**{flag: ""}))
            self.assertNotIn("-windowsize", args(**{flag: ""}))
        self.assertNotIn("-window", args(cfg=""))

    def test_games_without_a_profile_never_ask_wine_to_rotate_the_screen(self):
        monitors = {"A": display.Monitor(1920, 1080, 0, 0, 60.0)}
        info = game.GameInfo("L44", "F", None, Path("/m"), {"autoorientation": "1"}, "")
        for rotates in (True, False):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "game").mkdir()
                (root / "game/spice.exe").touch()
                rotation = mock.MagicMock()
                rotation.return_value.__enter__.return_value = (monitors, rotates)
                with (
                    mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(root / "data"), "WAYLAND_DISPLAY": ""}),
                    mock.patch("shutil.which", return_value="/usr/bin/wine"),
                    mock.patch.object(cli.runtime_setup, "select_wine", return_value=("wine", "test")),
                    mock.patch.object(cli.game, "resolve_game", return_value=info),
                    mock.patch.object(display, "list_monitors", return_value=monitors),
                    mock.patch.object(display, "temporary_orientation", rotation),
                    mock.patch.object(cli, "prepare_prefix"),
                    mock.patch.object(cli, "emulate_display_modes"),
                    mock.patch.object(cli.sp, "Popen") as popen,
                ):
                    popen.return_value.wait.return_value = 0
                    args = {"game": str(root / "game"), "exe": "spice.exe"}
                    self.assertEqual(cli.run(args, ["-autoorientation", "1"]), 0)
                self.assertEqual(rotation.call_args.args[1], "1")
                self.assertNotIn("-autoorientation", popen.call_args.args[0])

    def test_computer_stays_awake_only_while_a_game_runs(self):
        for options, wait, awake in (
            ({}, 0, True), ({}, 3, True), ({}, OSError("gone"), True), ({}, SystemExit(143), True),
            ({"cfg": ""}, 0, False),
        ):
            with self.subTest(options=options, wait=wait), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "game").mkdir()
                (root / "game/spice.exe").touch()
                info = game.GameInfo("L44", "F", None, Path("/m"), options, "")
                events = []

                @contextlib.contextmanager
                def inhibit_idle(reason, log=None):
                    self.assertEqual(reason, f"Playing {info.display_name}")
                    self.assertFalse(log.closed)
                    events.append("awake")
                    try:
                        yield
                    finally:
                        events.append("released")

                def play():
                    events.append("game")
                    if isinstance(wait, BaseException):
                        raise wait
                    return wait

                with (
                    mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(root / "data"), "WAYLAND_DISPLAY": ""}),
                    mock.patch("shutil.which", return_value="/usr/bin/wine"),
                    mock.patch.object(cli.runtime_setup, "select_wine", return_value=("wine", "test")),
                    mock.patch.object(cli.game, "resolve_game", return_value=info),
                    mock.patch.object(display, "list_monitors", return_value={}),
                    mock.patch.object(cli, "prepare_prefix"),
                    mock.patch.object(cli, "emulate_display_modes"),
                    mock.patch.object(cli.diagnostics, "show_error_dialog"),
                    mock.patch.object(cli.inhibit, "inhibit_idle", inhibit_idle),
                    mock.patch.object(cli.sp, "Popen") as popen,
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    popen.return_value.wait.side_effect = play
                    popen.return_value.poll.return_value = 0
                    args = {"game": str(root / "game"), "exe": "spice.exe"}
                    if isinstance(wait, BaseException):
                        with self.assertRaises(type(wait)):
                            cli.run(args, [])
                    else:
                        self.assertEqual(cli.run(args, []), wait)
                self.assertEqual(events, ["awake", "game", "released"] if awake else ["game"])

    def test_only_the_startup_race_is_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "launcher.log"
            log.write_text("I:hooks::lang: initializing\n")
            self.assertTrue(cli.crashed_while_starting(5, log))
            for status in (0, 1, -15):
                self.assertFalse(cli.crashed_while_starting(status, log))
            log.write_text("I:hooks::lang: initializing\nI:signal: attached\n")
            self.assertFalse(cli.crashed_while_starting(5, log))
            log.write_text("I:launcher: started\n")
            self.assertFalse(cli.crashed_while_starting(5, log))

    def test_iidx_mode_is_watched_until_a_problem_or_exit(self):
        warned = threading.Event()
        with (mock.patch.object(cli.diagnostics, "iidx_mode_problem", side_effect=["", "Wrong mode", "Again"]) as problem,
              mock.patch.object(cli.diagnostics, "show_warning", side_effect=lambda _: warned.set()) as warn):
            with cli.watch_iidx_mode(Path("log"), interval=0.01):
                self.assertTrue(warned.wait(3))
            warn.assert_called_once_with("Wrong mode")
            self.assertEqual(problem.call_count, 2)
            problem.reset_mock()
            with cli.watch_iidx_mode(Path("log"), interval=60):
                pass
            problem.assert_not_called()

    def test_log_is_copied_until_the_game_closes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "launcher.log"
            read, write = os.pipe()
            with open(read, "rb") as shown, open(write, "wb", buffering=0) as out, path.open("wb", buffering=0) as log:
                log.write(b"starting\n")
                with cli.copy_log(path, out.fileno(), interval=0.01):
                    self.assertEqual(shown.readline(), b"starting\n")  # Shown while the game runs.
                    log.write(b"\xff closing")
                out.close()
                self.assertEqual(shown.read(), b"\xff closing")

    def test_paused_output_waits_unless_the_launcher_is_stopped(self):
        text = bytes(range(256)) * 2048  # More than a pipe holds.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "launcher.log"
            path.write_bytes(text)
            read, write = os.pipe()
            with open(read, "rb") as shown, open(write, "wb", buffering=0) as out:
                closed = threading.Event()

                def play():
                    with cli.copy_log(path, out.fileno(), interval=0.01):
                        pass
                    closed.set()

                threading.Thread(target=play, daemon=True).start()
                self.assertFalse(closed.wait(0.1))
                self.assertEqual(shown.read(len(text)), text)
                self.assertTrue(closed.wait(3))

                stopped = threading.Event()

                def stop():
                    with self.assertRaises(SystemExit), cli.copy_log(path, out.fileno(), interval=0.01):
                        raise SystemExit(143)
                    stopped.set()

                threading.Thread(target=stop, daemon=True).start()
                self.assertTrue(stopped.wait(3))
                shown.read(len(text))  # Let the copy finish before the pipe closes.

    def test_closed_output_does_not_stop_the_game(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "launcher.log"
            path.write_bytes(b"starting\n")
            read, write = os.pipe()
            os.close(read)
            with open(write, "wb", buffering=0) as out, cli.copy_log(path, out.fileno(), interval=0.01):
                pass

    def test_fullscreen_games_emulate_display_modes_once(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(cli.sp, "run") as run:
            prefix = Path(tmp)
            cli.emulate_display_modes("wine", {}, prefix, prefix, None)
            command = run.call_args.args[0]
            self.assertEqual(command[:4], ["wine", "reg", "add", r"HKCU\Software\Wine\X11 Driver"])
            self.assertIn("EmulateModeset", command)
            run.reset_mock()
            (prefix / "user.reg").write_text('"EmulateModeset"="N"\n')
            cli.emulate_display_modes("wine", {}, prefix, prefix, None)
            run.assert_not_called()

    def test_protons_own_links_are_kept_to_put_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            system = root / "prefix/drive_c/windows/system32"
            system.mkdir(parents=True)
            for name in ("proton.dll", "old/spice2tux/d3d9.dll", "new.dll"):
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).touch()
            link, backup = system / "d3d9.dll", system / "d3d9.dll.wine-orig"
            for before, kept in (("old/spice2tux/d3d9.dll", False), ("gone.dll", False), ("proton.dll", True)):
                link.unlink(missing_ok=True)
                link.symlink_to(root / before)
                cli._link_prefix_dlls(root / "prefix", {"d3d9": root / "new.dll"}, None)
                self.assertEqual(link.resolve(), (root / "new.dll").resolve())
                self.assertEqual(backup.is_symlink(), kept)
            self.assertEqual(backup.resolve(), (root / "proton.dll").resolve())

    def test_a_stuck_registration_falls_back(self):
        with mock.patch("subprocess.run", side_effect=cli.sp.TimeoutExpired("wine", 20)):
            self.assertFalse(cli.audio.register_asio_dll("wine", {}, Path("/a.dll"), io.StringIO()))

    def test_options_from_spicecfg_count_for_every_game(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "spicetools.xml"
            path.write_text('<games><game name="Jubeat"><options><option name="autoorientation" value="1"/></options></game>'
                            '<game name="Dance Dance Revolution"><options><option name="w" value="/ENABLED"/></options></game>'
                            "</games>")
            for model, options in (("L44", {"autoorientation": "1"}), ("K44", {"autoorientation": "1"}),
                                   ("MDX", {"w": "/ENABLED"}), ("XIF", {}), ("", {})):
                self.assertEqual(game.saved_options(path, model), options, model)

    def test_x86_dlls_are_linked_where_32_bit_games_look(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix, dll = Path(tmp) / "prefix", Path(tmp) / "d3d9.dll"
            dll.touch()
            windows = prefix / "drive_c/windows"
            (windows / "system32").mkdir(parents=True)
            # A 32-bit prefix has no syswow64.
            self.assertEqual(cli._link_prefix_dlls(prefix, {"d3d9": dll}, None, "x86"), ["d3d9"])
            self.assertTrue((windows / "system32/d3d9.dll").is_symlink())
            (windows / "system32/d3d9.dll").unlink()
            (windows / "syswow64").mkdir()
            self.assertEqual(cli._link_prefix_dlls(prefix, {"d3d9": dll}, None, "x86"), ["d3d9"])
            self.assertTrue((windows / "syswow64/d3d9.dll").is_symlink())
            self.assertFalse((windows / "system32/d3d9.dll").exists())
            cli._link_prefix_dlls(prefix, {"d3d9": dll}, None)
            self.assertTrue((windows / "system32/d3d9.dll").is_symlink())

    def test_chosen_rate_limits_frames_for_any_game(self):
        def dxvk(hz, synced=False, **options):
            env = cli.build_environment(
                {}, Path("/p"), Path("/l"), Path("/r"), game.GameInfo("J44", "A", None, Path("/m"), options, ""),
                linked_dlls=[], load_recorder_dll=False, synced_refresh=synced, refresh_hz=hz, host_rotated=False)
            return env.get("DXVK_CONFIG")

        with mock.patch.dict(os.environ):
            os.environ.pop("DXVK_CONFIG", None)
            self.assertIn("maxFrameRate = 60;", dxvk(60))
            self.assertNotIn("maxFrameRate", dxvk(60, synced=True))
            self.assertIsNone(dxvk(None))
            self.assertIsNone(dxvk(60, cfg=""))

    def test_respects_explicit_runas_flag(self):
        info = game.GameInfo("M39", "D", "M39", Path("/tmp/m"), {"runas": "admin"}, "")
        args = cli.build_spice_args(["-runas", "admin"], info, {})
        self.assertEqual(args.count("-runas"), 1)
        self.assertEqual(args[args.index("-runas") + 1], "admin")

    def test_gpu_profile_file_and_cli_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self.assertEqual(cli.resolve_gpu_profile({}, state), "auto")
            (state / "gpu-profile").write_text("standard\n")
            self.assertEqual(cli.resolve_gpu_profile({}, state), "standard")
            (state / "gpu-profile").write_text("peak\n")
            self.assertEqual(cli.resolve_gpu_profile({}, state), "peak")
            self.assertEqual(cli.resolve_gpu_profile({"gpu-profile": "auto"}, state), "auto")
            opts, rest = cli.parse_cli(["--gpu-profile", "peak", "-scard"])
            self.assertEqual(opts.get("gpu-profile"), "peak")
            self.assertEqual(rest, ["-scard"])

    def test_keep_refresh_cli_flag_parsed(self):
        opts, rest = cli.parse_cli(["--keep-refresh", "-scard"])
        self.assertTrue(opts.get("keep-refresh"))
        self.assertEqual(rest, ["-scard"])

    def test_version_cli_flag_parsed(self):
        opts, rest = cli.parse_cli(["--version"])
        self.assertTrue(opts.get("version"))
        self.assertEqual(rest, [])

    def test_wine_effects_forces_builtin_dsdmo_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            info = game.GameInfo("LDJ", "D", "LDJ", root / "m", {"iidxtdj": ""}, "")
            env_default = cli.build_environment(
                {}, root / "pfx", root / "logs", root / "rt", info,
                linked_dlls=["d3d9", "dsdmo"], load_recorder_dll=False,
                synced_refresh=True, refresh_hz=120, host_rotated=False,
            )
            self.assertIn("dsdmo=n,b", env_default["WINEDLLOVERRIDES"])
            env_builtin = cli.build_environment(
                {"wine-effects": True}, root / "pfx", root / "logs", root / "rt", info,
                linked_dlls=["d3d9"], load_recorder_dll=False,
                synced_refresh=True, refresh_hz=120, host_rotated=False,
            )
            self.assertIn("dsdmo=b", env_builtin["WINEDLLOVERRIDES"])

    def _launch_overrides(self, files, *, exe="spice.exe", spice_args=(), existing=""):
        """The DLL overrides a launch uses, for a game folder holding `files` (path: PE machine, or None for empty)."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir, prefix = root / "game", root / "pfx"
            (prefix / "drive_c/windows/system32").mkdir(parents=True)
            (prefix / "user.reg").write_text('"EmulateModeset"="Y"')
            for name, machine in {exe: None, **files}.items():
                path = game_dir / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"" if machine is None else
                                 b"MZ".ljust(0x3C, b"\0") + struct.pack("<I4sH", 0x40, b"PE\0\0", machine))
            before = {p: p.read_bytes() for p in game_dir.rglob("*") if p.is_file()}
            environ = {"HOME": tmp, "XDG_DATA_HOME": str(root / "data")}
            if existing:
                environ["WINEDLLOVERRIDES"] = existing
            opts = {"game": str(game_dir), "runtime": str(root / "rt"), "wine-prefix": str(prefix),
                    "wine": "wine", "exe": exe}
            with (
                mock.patch.dict(os.environ, environ, clear=True),
                mock.patch.object(config, "bundled_runtime_dir", return_value=root / "none"),
                mock.patch.object(directx, "prepare", return_value={}),
                mock.patch.object(display, "list_monitors", return_value={}),
                mock.patch("shutil.which", side_effect=lambda name: name),
                mock.patch("subprocess.Popen") as popen,
            ):
                popen.return_value.wait.return_value = 0
                self.assertEqual(cli.run(opts, list(spice_args)), 0)
            self.assertEqual({p: p.read_bytes() for p in game_dir.rglob("*") if p.is_file()}, before)
            return popen.call_args.kwargs["env"]["WINEDLLOVERRIDES"].split(";")

    def test_uses_the_d3dx9_24_a_game_ships(self):
        x86, x64 = 0x014C, 0x8664
        game_dll = {"modules/bm2dx.dll": x86}
        for path in ("modules/d3dx9_24.dll", "modules/D3DX9_24.DLL", "d3dx9_24.dll"):
            with self.subTest(path=path):
                overrides = self._launch_overrides(game_dll | {path: x86})
                self.assertEqual(overrides.count("d3dx9_24=n,b"), 1)

        # Files the game can't load don't count, and neither do other versions.
        for files in ({}, {"modules/d3dx9_24.dll": x64}, {"modules/d3dx9_24.dll": None},
                      {"modules/d3dx9d_24.dll": x86, "modules/d3dx9_41.dll": x86}):
            with self.subTest(files=files):
                self.assertNotIn("d3dx9_24", ";".join(self._launch_overrides(game_dll | files)))

    def test_64_bit_ldj_gets_no_d3dx9_24_override(self):
        overrides = self._launch_overrides({"modules/bm2dx.dll": 0x8664}, exe="spice64.exe")
        self.assertEqual(overrides, ["winemenubuilder.exe=d", "mscoree,mshtml="])

    def test_d3dx9_24_override_keeps_existing_overrides(self):
        overrides = self._launch_overrides({"modules/d3dx9_24.dll": 0x014C}, existing="foo=n;bar=b")
        self.assertIn("d3dx9_24=n,b", overrides)
        self.assertEqual(overrides[-2:], ["foo=n", "bar=b"])

    def test_d3dx9_24_is_found_in_a_custom_modules_folder(self):
        files = {"other/d3dx9_24.dll": 0x014C}
        self.assertIn("d3dx9_24=n,b", self._launch_overrides(files, spice_args=["-modules", "other"]))
        self.assertNotIn("d3dx9_24=n,b", self._launch_overrides(files))
        # The default folder isn't used when another is chosen.
        files = {"modules/d3dx9_24.dll": 0x014C, "other/bm2dx.dll": 0x014C}
        self.assertNotIn("d3dx9_24=n,b", self._launch_overrides(files, spice_args=["-modules", "other"]))

    def test_generic_ldj_still_gets_stubs_recorder_and_wma_hook(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rt = root / "rt"
            (rt / "stubs64").mkdir(parents=True)
            (rt / "plugins/record").mkdir(parents=True)
            (rt / "plugins/record/nvEncodeAPI64.dll").write_bytes(b"MZ")
            info = game.GameInfo("LDJ", "D", None, root / "m", {}, "")
            env = cli.build_environment(
                {}, root / "pfx", root / "logs", rt, info,
                linked_dlls=[], load_recorder_dll=True,
                synced_refresh=False, refresh_hz=120, host_rotated=False,
            )
            self.assertIn("stubs64", env["WINEPATH"])
            self.assertIn("record", env["WINEPATH"])
            self.assertEqual(env.get("SPICE_IIDX_RECORD"), "1")
            args = cli.build_spice_args([], info, {}, inject_wma_hook=True)
            self.assertIn("-k", args)
            self.assertIn("SpiceWMA.dll", args)
            cfg_info = game.GameInfo("LDJ", "D", None, root / "m", {"cfg": ""}, "")
            cfg_args = cli.build_spice_args(["-cfg"], cfg_info, {}, inject_wma_hook=True)
            self.assertNotIn("-k", cfg_args)

    def test_gpu_encoder_only_runs_with_the_recorder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            info = game.GameInfo("LDJ", "D", None, root / "m", {}, "")

            def env(on, frames):
                return cli.build_environment(
                    {}, root / "pfx", root / "logs", root / "rt", info, linked_dlls=[], load_recorder_dll=on,
                    synced_refresh=False, refresh_hz=120, host_rotated=False, record_frames=frames)

            with mock.patch.dict(os.environ, {"SPICE_RECORD_FRAMES": "stale"}):
                self.assertEqual(env(True, "Z:/run/frames")["SPICE_RECORD_FRAMES"], "Z:/run/frames")
                self.assertNotIn("SPICE_RECORD_FRAMES", env(True, None))
                self.assertNotIn("SPICE_RECORD_FRAMES", env(False, "Z:/run/frames"))

    def test_gpu_encoder_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": tmp}):
            root = Path(tmp)
            encoder = root / "bin/spice2tux-encoder"
            encoder.parent.mkdir()
            with (mock.patch.object(config, "bundled_runtime_dir", return_value=root / "none"),
                  mock.patch.object(config, "install_root", return_value=root / "none")):
                self.assertIsNone(recorder.find_encoder(root))
                encoder.write_text("#!/bin/sh\necho ready\nexec sleep 60\n")
                self.assertIsNone(recorder.find_encoder(root))
                encoder.chmod(0o755)
                self.assertEqual(recorder.find_encoder(root), encoder)
            with recorder.run_encoder(encoder, None) as path:
                self.assertTrue(path.startswith("Z:/"))
                self.assertTrue(Path(path[2:]).is_file())
            self.assertFalse(Path(path[2:]).parent.exists())
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": ""}), recorder.run_encoder(encoder, None):
                self.assertEqual(list(Path.cwd().glob("spice2x-video-*")), [])
            # Without libva, for example, the helper exits before it's ready.
            encoder.write_text("#!/bin/sh\nexit 127\n")
            with self.assertRaisesRegex(RuntimeError, "didn't start"), recorder.run_encoder(encoder, None):
                pass
            self.assertEqual(list(root.glob("spice2x-video-*")), [])

    def test_bundled_runtime_fallback_and_user_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user_rt = root / "user-runtime"
            bundled_rt = root / "sys/runtime"
            (bundled_rt / "bin").mkdir(parents=True)
            (bundled_rt / "plugins/record").mkdir(parents=True)
            (bundled_rt / "stubs64").mkdir()
            daemon = bundled_rt / "bin/spice2tux-pipewire"
            daemon.write_text("#!/bin/sh\n")
            daemon.chmod(0o755)
            alsa = bundled_rt / "alsa.conf"
            alsa.write_text("# alsa\n")
            pcsc_filter = bundled_rt / "lib/libspice2tux-pcsc-filter.so"
            pcsc_filter.parent.mkdir()
            pcsc_filter.touch()
            asio = bundled_rt / "plugins/SpicePipeWireASIO.dll"
            asio.write_bytes(b"MZ")
            dsdmo = bundled_rt / "plugins/dsdmo.dll"
            dsdmo.write_bytes(b"MZ")
            wma = bundled_rt / "plugins/SpiceWMA.dll"
            wma.write_bytes(b"MZ")
            rec = bundled_rt / "plugins/record/nvEncodeAPI64.dll"
            rec.write_bytes(b"MZ")

            with (mock.patch.object(config, "bundled_runtime_dir", return_value=bundled_rt),
                  mock.patch.dict(os.environ, {"SPICE2TUX_ALLOW_YUBIKEY": ""})):
                self.assertEqual(audio.find_pipewire_daemon(user_rt), daemon)
                self.assertEqual(audio.find_asio_dll(user_rt), asio)
                self.assertEqual(audio.find_alsa_conf(user_rt), alsa)
                self.assertEqual(config.runtime_file(user_rt, "plugins", "dsdmo.dll"), dsdmo)
                self.assertEqual(config.runtime_file(user_rt, "plugins", "SpiceWMA.dll"), wma)
                self.assertEqual(config.runtime_file(user_rt, "plugins", "record", "nvEncodeAPI64.dll"), rec)

                info = game.GameInfo("LDJ", "D", "LDJ", root / "m", {"iidxtdj": ""}, "")
                env = cli.build_environment(
                    {}, root / "pfx", root / "logs", user_rt, info,
                    linked_dlls=["dsdmo"], load_recorder_dll=True,
                    synced_refresh=False, refresh_hz=120, host_rotated=False,
                )
                self.assertEqual(env.get("SPICE_IIDX_RECORD"), "1")
                self.assertIn(cli._wine_path(bundled_rt / "plugins"), env["WINEPATH"])
                self.assertIn(cli._wine_path(bundled_rt / "plugins/record"), env["WINEPATH"])
                self.assertIn(cli._wine_path(bundled_rt / "stubs64"), env["WINEPATH"])
                self.assertEqual(env.get("ALSA_CONFIG_PATH"), str(alsa))
                self.assertEqual(env["LD_PRELOAD"].split(":")[0], str(pcsc_filter))

                # User runtime overrides take precedence over bundled runtime files.
                (user_rt / "plugins").mkdir(parents=True)
                user_wma = user_rt / "plugins/SpiceWMA.dll"
                user_wma.write_bytes(b"MZuser")
                self.assertEqual(config.runtime_file(user_rt, "plugins", "SpiceWMA.dll"), user_wma)
                self.assertEqual(config.runtime_plugin_dirs(user_rt), [user_rt / "plugins", bundled_rt / "plugins"])

    def test_camera_hook_options_injection_and_env(self):
        parsed = game.parse_spice_args(["-iidxcamhook", "-iidxcamhooktop", "vid_046d", "-iidxcamhookratio", "169"])
        self.assertIn("iidxtdjcamhook", parsed)
        self.assertEqual(parsed["iidxtdjcamhooktop"], "vid_046d")
        self.assertEqual(parsed["iidxtdjcamhookratio"], "169")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            on = game.GameInfo("LDJ", "D", "LDJ", root / "m", {"iidxtdjcamhook": ""}, "")
            off = game.GameInfo("LDJ", "D", "LDJ", root / "m", {}, "")
            cfg = game.GameInfo("LDJ", "D", "LDJ", root / "m", {"iidxtdjcamhook": "", "cfg": ""}, "")
            other = game.GameInfo("KFC", "G", "KFC", root / "m", {"iidxtdjcamhook": ""}, "")

            args_on = cli.build_spice_args([], on, {}, inject_camera_hook=True)
            self.assertIn("SpiceCamera.dll", args_on)
            self.assertNotIn("SpiceCamera.dll", cli.build_spice_args([], off, {}, inject_camera_hook=True))
            self.assertNotIn("SpiceCamera.dll", cli.build_spice_args(["-cfg"], cfg, {}, inject_camera_hook=True))
            self.assertNotIn("SpiceCamera.dll", cli.build_spice_args([], other, {}, inject_camera_hook=True))
            self.assertNotIn("SpiceCamera.dll", cli.build_spice_args([], on, {}, inject_camera_hook=False))

            with mock.patch.dict(os.environ, {"SPICE_CAMERA_SHM": "stale"}):
                env_on = cli.build_environment(
                    {}, root / "pfx", root / "logs", root / "rt", on,
                    linked_dlls=[], load_recorder_dll=False,
                    synced_refresh=False, refresh_hz=120, host_rotated=False,
                    camera_shm_path="Z:/run/cam-frames",
                )
                self.assertEqual(env_on["SPICE_CAMERA_SHM"], "Z:/run/cam-frames")
                env_off = cli.build_environment(
                    {}, root / "pfx", root / "logs", root / "rt", off,
                    linked_dlls=[], load_recorder_dll=False,
                    synced_refresh=False, refresh_hz=120, host_rotated=False,
                    camera_shm_path=None,
                )
                self.assertNotIn("SPICE_CAMERA_SHM", env_off)

    def test_camera_daemon_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": tmp}):
            root = Path(tmp)
            daemon = root / "bin/spice2tux-camera"
            daemon.parent.mkdir()
            with (mock.patch.object(config, "bundled_runtime_dir", return_value=root / "none"),
                  mock.patch.object(config, "install_root", return_value=root / "none")):
                self.assertIsNone(camera.find_camera_daemon(root))
                daemon.write_text("#!/bin/sh\necho ready\nexec sleep 60\n")
                self.assertIsNone(camera.find_camera_daemon(root))
                daemon.chmod(0o755)
                self.assertEqual(camera.find_camera_daemon(root), daemon)
            with camera.run_camera_daemon(daemon, None) as path:
                self.assertTrue(path.startswith("Z:/"))
                self.assertTrue(Path(path[2:]).is_file())
            self.assertFalse(Path(path[2:]).parent.exists())
            daemon.write_text("#!/bin/sh\nexit 1\n")
            with self.assertRaisesRegex(RuntimeError, "didn't start"), camera.run_camera_daemon(daemon, None):
                pass
            self.assertEqual(list(root.glob("spice2x-camera-*")), [])


class LaunchScriptTests(unittest.TestCase):
    """Runs real scripts around a stand-in for Wine. Each step adds a line to `trace`."""

    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.game = self.root / "game"
        self.game.mkdir()
        (self.game / "spice.exe").touch()
        self.trace = self.root / "trace"
        self.trace.touch()
        self.wine = self.script("wine", "echo game >> trace\n")
        self.pre = self.script("pre", 'echo "$SPICE2TUX_HOOK ${SPICE2TUX_EXIT_CODE-unset}" >> trace\n')
        self.post = self.script("post", 'echo "$SPICE2TUX_HOOK [$SPICE2TUX_EXIT_CODE] ${LC_ALL-unset} ${WINEPREFIX-unset}" >> trace\n')
        self.info = game.GameInfo("L44", "F", None, self.root, {"autoorientation": "1"}, "")
        self.monitors = {"A": display.Monitor(1920, 1080, 0, 0, 60.0)}

        @contextlib.contextmanager
        def rotate(monitors, *_):
            self.note(f"rotate {','.join(monitors)}")
            try:
                yield monitors, True
            finally:
                self.note("restore")

        env = {"XDG_DATA_HOME": str(self.root / "data"), "PATH": os.environ["PATH"], "HOME": str(self.root)}
        stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
        for target, name, options in (
            (cli.runtime_setup, "select_wine", {"return_value": (str(self.wine), "test")}),
            (cli.game, "resolve_game", {"side_effect": lambda *_, **__: self.info}),
            (display, "list_monitors", {"side_effect": lambda: self.monitors}),
            (display, "temporary_orientation", {"side_effect": rotate}),
            (cli, "finish_previous_wine", {}), (cli, "share_user_folder", {}),
            (cli, "set_controller_lights", {}), (cli, "emulate_display_modes", {}),
        ):
            stack.enter_context(mock.patch.object(target, name, **options))
        self.prepare = stack.enter_context(mock.patch.object(cli, "prepare_prefix"))
        self.dialog = stack.enter_context(mock.patch.object(cli.diagnostics, "show_error_dialog"))
        self.stderr = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        self.stdout = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

    def note(self, line):
        with self.trace.open("a") as trace:
            trace.write(line + "\n")

    def script(self, name, body):
        path = self.root / name
        path.write_text(f"#!/bin/sh\ncd '{self.root}'\n{body}")
        path.chmod(0o755)
        return path

    def launch(self, *args, pre=True, post=True):
        opts, spice_args = cli.parse_cli(["--game", str(self.game), "--exe", "spice.exe", *args])
        scripts = {"pre-launch": str(self.pre)} if pre else {}
        scripts |= {"post-exit": str(self.post)} if post else {}
        return cli.run(scripts | opts, spice_args)

    def steps(self):
        lines = self.trace.read_text().splitlines()
        self.trace.write_text("")
        return lines

    def handle_signals(self):
        for sig in cli._SIGNALS:
            self.addCleanup(signal.signal, sig, signal.signal(sig, cli._on_signal))

    def saved(self):
        return config.load_game_config(config.game_state_dir(self.game))

    def test_more_signals_do_not_interrupt_the_cleanup(self):
        self.handle_signals()
        self.script("wine", "echo game >> trace\nkill -TERM $PPID\nexec sleep 30\n")

        @contextlib.contextmanager
        def rotate(monitors, *_):
            try:
                yield monitors, True
            finally:
                for sig in cli._SIGNALS:
                    os.kill(os.getpid(), sig)
                self.note("restore")

        with mock.patch.object(display, "temporary_orientation", rotate), self.assertRaises(SystemExit):
            self.launch(pre=False, post=False)
        self.assertEqual(self.steps(), ["game", "restore"])

    def test_only_one_game_changes_the_display(self):
        lock = config.data_root() / "display.lock"
        lock.parent.mkdir(parents=True)
        with display.claim(lock) as first:
            self.assertTrue(first)
            self.assertEqual(self.launch(pre=False, post=False), 0)
        self.assertEqual(self.steps(), ["game"])
        self.assertEqual(self.launch(pre=False, post=False), 0)
        self.assertEqual(self.steps(), ["rotate A", "game", "restore"])

    def test_spice2x_leaves_a_screen_another_game_is_using(self):
        self.info = game.GameInfo("KFC", "F", "KFC", self.root, {"autoorientation": "1"}, "")
        lock = config.data_root() / "display.lock"
        lock.parent.mkdir(parents=True)
        with (display.claim(lock), mock.patch.object(cli, "build_spice_args", side_effect=RuntimeError) as build,
              self.assertRaises(RuntimeError)):
            self.launch("-autoorientation", "1", pre=False, post=False)
        self.assertTrue(build.call_args.kwargs["host_rotated"])

    def test_a_second_window_gets_the_plugin_and_window_rules(self):
        self.monitors |= {"B": display.Monitor(1920, 1080, 1920, 0, 60.0)}
        self.script("wine", 'echo "$SPICE_TOUCH_MONITORS" >> trace\n')
        plugin = self.root / "runtime/plugins/SpiceTouch.dll"
        plugin.parent.mkdir(parents=True)
        plugin.touch()
        both = "0,0,1920,1080;1920,0,1920,1080"
        # Touches only go through the plugin where the game shows its real subscreen.
        for options, arch, touches, loads, is_game in (
            ({}, "x64", "", True, True), ({}, "x86", "", False, True), ({"iidxtdj": ""}, "x64", both, True, True),
            ({"iidxtdj": "", "w": ""}, "x64", "", True, True), ({"cfg": ""}, "x64", "", False, False),
        ):
            with (self.subTest(options=options, arch=arch),
                  mock.patch.object(cli.game, "game_arch", return_value=arch),
                  mock.patch.object(cli, "build_spice_args", return_value=[]) as build,
                  mock.patch.object(display, "place_windows", return_value=contextlib.nullcontext()) as place):
                self.info = game.GameInfo("LDJ", "A", "LDJ", self.root, options, "")
                self.launch("--runtime", str(self.root / "runtime"), "--audio", "wasapi", "--keep-refresh",
                            pre=False, post=False)
                self.assertEqual(self.steps(), [touches])
                self.assertEqual(place.call_args.kwargs["game"], is_game)
                if is_game:
                    self.assertEqual(build.call_args.kwargs["inject_sub_touch"], loads)

    def test_frame_pacing_follows_vsync(self):
        plugin = self.root / "runtime/plugins/SpicePacing.dll"
        plugin.parent.mkdir(parents=True)
        plugin.touch()
        # Vsync is on if the screen runs at the game's rate and Wine doesn't scale the picture.
        for options, synced, size, expected in (
            ({"iidxtdj": "", "w": ""}, True, (2560, 1440), True), ({"iidxtdj": ""}, True, (2560, 1440), True),
            ({"iidxtdj": "", "w": ""}, False, (2560, 1440), False), ({"iidxtdj": ""}, True, (3440, 1440), False),
            ({}, True, (2560, 1440), False), ({"cfg": ""}, True, (2560, 1440), False),
        ):
            self.monitors = {"A": display.Monitor(*size, 0, 0, 120.0)}
            with (self.subTest(options=options, synced=synced, size=size),
                  mock.patch.object(cli.game, "game_arch", return_value="x64"),
                  mock.patch.object(cli, "build_spice_args", return_value=[]) as build,
                  mock.patch.object(display, "temporary_refresh", return_value=contextlib.nullcontext(synced))):
                self.info = game.GameInfo("LDJ", "A", "LDJ", self.root, options, "")
                self.launch("--runtime", str(self.root / "runtime"), "--audio", "wasapi", pre=False, post=False)
                self.assertEqual(build.call_args.kwargs["inject_frame_pacing"], expected)

    def test_screen_rate_follows_vsync(self):
        self.script("wine", 'echo "$SPICE_SCREEN_RATE" > rate\n')
        for options, synced, expected in (({"w": ""}, True, "120"), ({"w": ""}, False, ""), ({}, True, "")):
            with (self.subTest(options=options, synced=synced),
                  mock.patch.object(display, "temporary_refresh", return_value=contextlib.nullcontext(synced))):
                self.info = game.GameInfo("M39", "A", "M39", self.root, options, "")
                self.launch("--audio", "wasapi", pre=False, post=False)
                self.assertEqual((self.root / "rate").read_text().strip(), expected)

    def test_idle_wine_closes_after_the_screen_turned(self):
        @contextlib.contextmanager
        def turned(monitors, *_):
            yield {"A": display.Monitor(1080, 1920, 0, 0, 60.0)}, True

        with mock.patch.object(cli, "finish_idle_wine") as finish:
            self.launch(pre=False, post=False)
            self.launch(pre=False, post=False)
            finish.assert_not_called()  # The screen was already the right way up.
            with mock.patch.object(display, "temporary_orientation", turned):
                self.launch(pre=False, post=False)
            finish.assert_called_once()
            finish.reset_mock()
            self.launch(pre=False, post=False)
            finish.assert_called_once()  # A quick relaunch could still see the last game's layout.
            finish.reset_mock()
            os.utime(config.data_root() / "display-turned-back", (0, 0))
            self.launch(pre=False, post=False)
            finish.assert_not_called()

    def test_spice2x_never_rotates_a_wayland_screen(self):
        self.info = game.GameInfo("KFC", "F", "KFC", self.root, {"autoorientation": "0"}, "")

        @contextlib.contextmanager
        def failed(monitors, *_):
            yield monitors, False

        for env, dropped in (({"WAYLAND_DISPLAY": "wayland-0"}, True), ({}, False)):
            with (mock.patch.dict(os.environ, env), mock.patch.object(display, "temporary_orientation", failed),
                  mock.patch.object(cli, "build_spice_args", side_effect=RuntimeError) as build,
                  self.assertRaises(RuntimeError)):
                self.launch("-autoorientation", "0", pre=False, post=False)
            self.assertEqual(build.call_args.kwargs["host_rotated"], dropped)

    def test_a_folder_of_other_files_never_becomes_a_prefix(self):
        documents = self.root / "Documents"
        documents.mkdir()
        (documents / "letter.txt").touch()
        for folder in (documents, self.game):
            with self.assertRaisesRegex(RuntimeError, "wine-prefix|Wine prefix"):
                self.launch("--wine-prefix", str(folder), pre=False, post=False)
            with mock.patch.dict(os.environ, {"WINEPREFIX": str(folder)}), self.assertRaises(RuntimeError):
                self.launch(pre=False, post=False)
        self.prepare.assert_not_called()
        # One that's already in use keeps working wherever it is.
        (self.game / "drive_c").mkdir()
        self.assertEqual(self.launch("--wine-prefix", str(self.game), pre=False, post=False), 0)

    def test_scripts_run_around_everything_else(self):
        real = cli.hooks.run_script

        def run_script(path, **kwargs):
            status = real(path, **kwargs)
            self.monitors = {"B": display.Monitor(1920, 1080, 0, 0, 60.0)}  # The script switched monitors.
            return status

        with mock.patch.object(cli.hooks, "run_script", side_effect=run_script):
            self.assertEqual(self.launch(), 0)
        self.assertEqual(self.steps(), ["pre-launch unset", "rotate B", "game", "restore", "post-exit [0] unset unset"])
        log = (config.game_state_dir(self.game) / "logs/launcher.log").read_text()
        self.assertLess(log.index("Running pre-launch script"), log.index("Launching:"))
        self.assertLess(log.index("Launching:"), log.index("Running post-exit script"))
        self.dialog.assert_not_called()

    def test_each_script_works_alone(self):
        self.assertEqual(self.launch(post=False), 0)
        self.assertEqual(self.steps(), ["pre-launch unset", "rotate A", "game", "restore"])
        self.assertEqual(self.launch(pre=False), 0)
        self.assertEqual(self.steps(), ["rotate A", "game", "restore", "post-exit [0] unset unset"])

    def test_post_exit_runs_after_a_crash(self):
        self.script("wine", "exit 7\n")
        self.script("post", 'echo "[$SPICE2TUX_EXIT_CODE]" >> trace; exit 2\n')
        self.assertEqual(self.launch(), 7)
        self.assertEqual(self.steps()[-2:], ["restore", "[7]"])
        self.assertIn("spice2x exited with status 7", self.stderr.getvalue())
        self.dialog.assert_called_once()  # The game's own problem matters more.

    def test_post_exit_runs_when_setup_fails(self):
        self.prepare.side_effect = RuntimeError("no prefix")
        with self.assertRaisesRegex(RuntimeError, "no prefix"):
            self.launch()
        self.assertEqual(self.steps(), ["pre-launch unset", "post-exit [] unset unset"])
        self.post.write_text("no interpreter\n")
        with self.assertRaisesRegex(RuntimeError, "no prefix"):
            self.launch()
        self.assertIn("Exec format error", self.stderr.getvalue())

    def test_post_exit_runs_when_the_launcher_is_stopped(self):
        self.handle_signals()
        self.script("wine", "echo game >> trace\nsleep 0.2\nkill -TERM $PPID\nexec sleep 30\n")
        with self.assertRaises(SystemExit) as stopped:
            self.launch()
        self.assertEqual(stopped.exception.code, 143)
        self.assertEqual(self.steps(), ["pre-launch unset", "rotate A", "game", "restore", "post-exit [-15] unset unset"])

    def test_stopping_a_startup_retry_does_not_save_a_failed_log(self):
        self.handle_signals()
        self.script("wine", """
            if [ ! -f retried ]; then
                touch retried
                echo 'I:hooks::lang: initializing'
                exit 5
            fi
            kill -TERM $PPID
            exec sleep 30
        """)
        with self.assertRaises(SystemExit) as stopped:
            self.launch(pre=False, post=False)
        self.assertEqual(stopped.exception.code, 143)
        self.assertFalse((config.game_state_dir(self.game) / "logs/launcher.failed.log").exists())

    def test_failed_pre_launch_stops_everything(self):
        self.script("pre", "echo pre >> trace; exit 4\n")
        with self.assertRaisesRegex(RuntimeError, r"^Pre-launch script exited with status 4\.$"):
            self.launch()
        self.assertEqual(self.steps(), ["pre"])
        self.prepare.assert_not_called()

    def test_both_scripts_are_checked_before_either_runs(self):
        self.post.chmod(0o644)
        with self.assertRaisesRegex(RuntimeError, "chmod"):
            self.launch()
        self.assertEqual(self.steps(), [])

    def test_failed_post_exit_is_reported(self):
        for body, status, message in (("exit 5\n", 5, "status 5"), ("kill -KILL $$\n", 137, "status -9")):
            with self.subTest(status=status):
                self.script("post", body)
                self.assertEqual(self.launch(), status)
                self.assertIn("Post-exit script exited with " + message, self.stderr.getvalue())
                self.dialog.assert_called_once()
                self.dialog.reset_mock()
        self.post.write_text("no interpreter\n")
        self.assertEqual(self.launch(), 1)
        self.dialog.assert_called_once()
        self.assertIn("Exec format error", self.dialog.call_args.args[1])
        self.assertNotIn("exited with status 1", self.stderr.getvalue())
        self.assertIn("Exec format error", self.stderr.getvalue())
        self.assertIn("Exec format error", (config.game_state_dir(self.game) / "logs/launcher.log").read_text())
        self.script("post", "")
        self.assertEqual(self.launch(), 0)  # The game isn't left locked.

    def test_sessions_and_the_last_failure_are_kept(self):
        state = config.game_state_dir(self.game)
        play = state / "logs/launcher.log"
        self.script("wine", "echo broken; exit 7\n")
        self.assertEqual(self.launch(), 7)
        self.script("wine", "echo fine\n")
        self.assertEqual(self.launch(), 0)
        self.assertIn("fine", play.read_text())
        self.assertEqual([log.failed for log in cli.logs.saved_logs(state)], [False, True])  # Listed once each.
        for _ in range(cli.logs.KEEP):
            self.launch()
        failed = play.with_name("launcher.failed.log")
        self.assertEqual(cli.logs.last_failed(state), failed)
        self.assertIn("broken", failed.read_text())
        self.assertEqual(len(cli.logs.saved_logs(state)), cli.logs.KEEP + 1)

        before = play.read_text()
        self.info.options["cfg"] = ""
        self.launch()
        self.assertEqual(play.read_text(), before)
        self.assertIn("fine", play.with_name("configure.log").read_text())

    def test_setup_error_is_kept_but_stopping_is_not_a_failure(self):
        state = config.game_state_dir(self.game)
        self.prepare.side_effect = SystemExit(143)
        with self.assertRaises(SystemExit):
            self.launch()
        self.assertIsNone(cli.logs.last_failed(state))
        self.prepare.side_effect = RuntimeError("no prefix")
        with self.assertRaises(RuntimeError):
            self.launch()
        self.assertIn("spice2tux: no prefix", cli.logs.last_failed(state).read_text())

    def test_game_already_running_leaves_its_log_alone(self):
        state = config.game_state_dir(self.game)
        self.assertEqual(self.launch(), 0)
        with (state / "launch.lock").open("a") as lock:
            cli.fcntl.flock(lock, cli.fcntl.LOCK_EX)
            with self.assertRaisesRegex(RuntimeError, "already running"):
                self.launch()
        self.assertEqual([log.path.name for log in cli.logs.saved_logs(state)], ["launcher.log"])

    def test_spicecfg_never_runs_scripts(self):
        self.info.options["cfg"] = ""
        self.post.unlink()
        self.assertEqual(self.launch(), 0)
        self.assertEqual(self.steps(), ["game"])

    def test_opening_spicecfg_backs_up_the_setup_first(self):
        state = config.game_state_dir(self.game)
        config.save_game_config(state, config.GameConfig(fps=True))
        self.assertEqual(self.launch(), 0)
        self.assertEqual(cli.setups.backups(state), [])
        self.info.options["cfg"] = ""
        self.script("wine", "echo '{}' > " + str(state / "config.json") + "\n")  # Changed while it was open.
        self.assertEqual(self.launch(), 0)
        backup, = cli.setups.backups(state)
        self.assertIn(b'"fps": true', backup.files["config.json"])
        with mock.patch.object(cli.setups, "back_up", side_effect=OSError("disk full")):
            self.assertEqual(self.launch(), 0)  # It still opens.
        self.assertIn("disk full", (state / "logs/configure.log").read_text())

    def test_options_save_override_and_clear(self):
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.root)
        self.assertEqual(self.launch("--save-config", "--pre-launch", "pre", "--post-exit=./post", pre=False, post=False), 0)
        self.assertEqual((self.saved().pre_launch, self.saved().post_exit), (str(self.pre), str(self.post)))
        os.chdir("/")
        self.assertEqual(self.launch(pre=False, post=False), 0)
        self.assertEqual(self.steps()[0], "pre-launch unset")
        self.assertEqual(self.launch("--pre-launch", "none", pre=False, post=False), 0)
        self.assertEqual(self.steps()[0], "rotate A")
        self.assertEqual(self.saved().pre_launch, str(self.pre))
        with self.assertRaisesRegex(ValueError, "Can't find the pre-launch script"):
            self.launch("--save-config", "--pre-launch", "/nope", pre=False, post=False)
        self.assertEqual(self.saved().pre_launch, str(self.pre))
        # Saving an unrelated option still works even if a previously saved script was removed.
        self.pre.unlink()
        self.assertEqual(self.launch("--save-config", "--fps", pre=False, post=False), 0)
        self.assertTrue(self.saved().fps)
        self.assertEqual(self.saved().pre_launch, str(self.pre))
        self.launch("--save-config", "--pre-launch", "none", "--post-exit", "none", pre=False, post=False)
        self.assertEqual((self.saved().pre_launch, self.saved().post_exit), ("", ""))

    def test_scripts_receive_launch_arguments(self):
        self.script("pre", 'echo "pre:$#:$1:$2" >> trace\n')
        self.script("post", 'echo "post:$#:$1:$SPICE2TUX_EXIT_CODE" >> trace\n')
        self.assertEqual(self.launch(
            "--pre-launch", f"'{self.pre}' --mode 'high res'",
            "--post-exit", f"{self.post} restore",
            pre=False, post=False,
        ), 0)
        steps = self.steps()
        self.assertEqual(steps[0], "pre:2:--mode:high res")
        self.assertEqual(steps[-1], "post:1:restore:0")


if __name__ == "__main__":
    unittest.main()
