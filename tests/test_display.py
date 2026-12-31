"""Display command fixtures. No test touches a real display server."""
import io
import json
import os
import subprocess
import unittest
from unittest import mock

from spice2tux import display


LANDSCAPE = {"DP-1": display.Monitor(1920, 1080, 0, 0, 59.94)}
PORTRAIT = {"DP-1": display.Monitor(1080, 1920, 0, 0, 59.94)}


def hypr(hz=59.94, transform=0, target=119.88):
    return json.dumps([{
        "name": "DP-1", "focused": True, "disabled": False,
        "width": 1920, "height": 1080, "refreshRate": hz,
        "x": 0, "y": 0, "scale": 1.0, "transform": transform,
        "availableModes": ["1280x720@120.00Hz", "1920x1080@59.94Hz", f"1920x1080@{target}Hz"],
    }])


def wlr(hz=59.94, transform="normal", target=119.88):
    return json.dumps([{
        "name": "DP-1", "enabled": True, "position": {"x": 0, "y": 0},
        "scale": 1.0, "transform": transform,
        "modes": [
            {"width": 1280, "height": 720, "refresh": 120, "current": False, "preferred": True},
            {"width": 1920, "height": 1080, "refresh": hz, "current": True},
            {"width": 1920, "height": 1080, "refresh": target, "current": False},
        ],
    }])


def xrandr(hz=59.94, transform="normal", target=119.88):
    size = "1080x1920" if transform in ("left", "right") else "1920x1080"
    rotation = "" if transform == "normal" else transform + " "
    return (f"DP-1 connected primary {size}+0+0 {rotation}(normal left inverted right x axis y axis)\n"
            "   1280x720    120.00+\n"
            f"   1920x1080    {hz:.2f}*   {target:.2f}\n"
            "HDMI-1 disconnected (normal left inverted right x axis y axis)\n")


def kde(hz=59.94, rotation=1, target=119.88):
    size = {"width": 1920, "height": 1080}
    return json.dumps({"outputs": [{
        "name": "DP-1", "enabled": True, "priority": 1, "scale": 1.0,
        "size": size if rotation == 1 else {"width": 1080, "height": 1920},
        "pos": {"x": 0, "y": 0}, "rotation": rotation,
        "currentModeId": "1" if hz == 59.94 else "2",
        "modes": [{"id": "1", "refreshRate": 59.94, "size": size},
                  {"id": "2", "refreshRate": target, "size": size}],
    }]})


def gnome(transform="normal"):
    return f"""Monitors:
└──Monitor DP-1 (Acme)
   ├──Current mode
   │   └──1920x1080@59.940+vrr
   └──Properties: (2)
       ├──color-mode ⇒  default
       └──rgb-range ⇒  auto

Logical monitors:
└──Logical monitor #1
   ├──Position: (0, 0)
   ├──Scale: 1.0
   ├──Transform: {transform}
   ├──Primary: yes
   └──Monitors: (1)
       └──DP-1 (Acme)
"""


class ParserTests(unittest.TestCase):
    def test_hyprland_scaled_rotated_and_disabled(self):
        main = dict(json.loads(hypr(transform=3))[0], scale=1.5, x=-720, y=12)
        outputs = [dict(main, focused=False), {"disabled": True}, dict(main, name="DP-2", focused=True)]
        monitors = display.parse_hyprland_monitors(json.dumps(outputs))
        self.assertEqual(list(monitors), ["DP-1", "DP-2"])
        # XWayland puts them side by side, so games never see Hyprland's own positions.
        self.assertEqual(list(monitors.values()), [display.Monitor(720, 1280, 0, 0, 59.94),
                                                   display.Monitor(720, 1280, 720, 0, 59.94)])
        unscaled = display.parse_hyprland_monitors(json.dumps(outputs), unscaled=True)
        self.assertEqual(unscaled["DP-2"], display.Monitor(1080, 1920, 1080, 0, 59.94))

    def test_wlr_current_mode_position_and_primary(self):
        main = dict(json.loads(wlr(transform="90"))[0], position={"x": 12, "y": -800}, primary=True)
        outputs = [dict(main, name="DP-2", primary=False), {"enabled": False}, main]
        monitors = display.parse_wlr_randr_monitors(json.dumps(outputs))
        self.assertEqual(list(monitors), ["DP-1", "DP-2"])
        self.assertEqual(monitors["DP-1"], display.Monitor(1080, 1920, 12, -800, 59.94))
        outputs[0]["position"] = {"x": 0, "y": 0}
        self.assertEqual(next(iter(display.parse_wlr_randr_monitors(json.dumps(outputs)))), "DP-1")
        outputs[0]["position"] = main["position"]
        for output in outputs[::2]:
            del output["primary"]
        self.assertEqual(next(iter(display.parse_wlr_randr_monitors(json.dumps(outputs)))), "DP-2")
        main["position"] = {"x": 0, "y": 0}
        self.assertEqual(next(iter(display.parse_wlr_randr_monitors(json.dumps(outputs)))), "DP-1")

    def test_xrandr_starred_mode_for_selected_output_only(self):
        raw = ("DP-2 connected 800x600-800+0\n   800x600    120.00*+\n"
               "DP-1 connected primary 1080x1920+0+0 left (normal left inverted right)\n"
               "   1280x720   120.00+\n   1920x1080   60.00    59.94*+   119.88\n"
               "DP-3 connected (normal left inverted right)\n   800x600    120.00+\n")
        self.assertEqual(display.parse_xrandr_modes_for_output(raw, "DP-1"),
                         ("1920x1080", 59.94, [60, 59.94, 119.88]))
        self.assertIsNone(display.parse_xrandr_modes_for_output(raw, "DP-3"))
        self.assertIsNone(display.parse_xrandr_modes_for_output(raw, "DP-4"))


REFRESH = {
    "hyprctl": (hypr, ["hyprctl", "keyword", "monitor", "DP-1,1920x1080@119.88,0x0,1.0,transform,0"],
                ["hyprctl", "keyword", "monitor", "DP-1,1920x1080@59.94,0x0,1.0,transform,0"]),
    "wlr-randr": (wlr, ["wlr-randr", "--output", "DP-1", "--mode", "1920x1080@119.88"],
                  ["wlr-randr", "--output", "DP-1", "--mode", "1920x1080@59.94"]),
    "xrandr": (xrandr, ["xrandr", "--output", "DP-1", "--mode", "1920x1080", "--rate", "119.88"],
               ["xrandr", "--output", "DP-1", "--mode", "1920x1080", "--rate", "59.94"]),
    "kscreen-doctor": (kde, ["kscreen-doctor", "output.DP-1.mode.2"], ["kscreen-doctor", "output.DP-1.mode.1"]),
}


def gdctl_set(transform):
    return ["gdctl", "set", "--logical-monitor", "--primary", "--scale", "1.0",
            "--transform", transform, "--monitor", "DP-1", "--mode", "1920x1080@59.940+vrr",
            "--color-mode", "default", "--rgb-range", "auto"]


ROTATE = {
    "hyprctl": (hypr(), hypr(transform=1),
                ["hyprctl", "keyword", "monitor", "DP-1,1920x1080@59.94,0x0,1.0,transform,1"],
                ["hyprctl", "keyword", "monitor", "DP-1,1920x1080@59.94,0x0,1.0,transform,0"]),
    "wlr-randr": (wlr(), wlr(transform="90"), ["wlr-randr", "--output", "DP-1", "--transform", "90"],
                  ["wlr-randr", "--output", "DP-1", "--transform", "normal"]),
    "xrandr": (xrandr(), xrandr(transform="left"), ["xrandr", "--output", "DP-1", "--rotate", "left"],
               ["xrandr", "--output", "DP-1", "--rotate", "normal"]),
    "kscreen-doctor": (kde(), kde(rotation=2), ["kscreen-doctor", "output.DP-1.rotation.left"],
                       ["kscreen-doctor", "output.DP-1.rotation.none"]),
    "gdctl": (gnome(), gnome("90"), gdctl_set("90"), gdctl_set("normal")),
}


class DisplayTests(unittest.TestCase):
    def setUp(self):
        for patcher in (mock.patch.dict(os.environ, {}, clear=True), mock.patch("time.sleep")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.which = self.patch("shutil.which")
        self.query = self.patch("subprocess.check_output")
        self.run = self.patch("subprocess.run")
        self.log = io.StringIO()

    def patch(self, name):
        patcher = mock.patch(name)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def desktop(self, tool, before, *responses):
        """Read the current state repeatedly, advancing once per write."""
        os.environ.clear()
        if tool == "xrandr":
            os.environ["DISPLAY"] = ":0"
        else:
            os.environ["WAYLAND_DISPLAY"] = "wayland-0"
        if tool == "hyprctl":
            os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = "test"
        self.which.side_effect = lambda name: name if name == tool else None
        self.query.reset_mock(side_effect=True)
        self.run.reset_mock(side_effect=True)
        self.query.return_value = before
        pending = iter(responses)

        def apply(args, **kwargs):
            self.assertTrue(kwargs["check"] or args[1] == "eval")
            self.query.return_value = next(pending, before)
            return subprocess.CompletedProcess(args, 0, stdout="ok\n")

        self.run.side_effect = apply

    def writes(self, nudges=False):
        """The commands sent, without the extra step that wakes XWayland up on Hyprland."""
        commands = [call.args[0] for call in self.run.call_args_list]
        return [cmd for cmd in commands if nudges or "59.941" not in str(cmd)]

    def rotate(self, monitors=LANDSCAPE, code="0", refresh=lambda: PORTRAIT):
        return display.temporary_orientation(monitors, code, refresh, self.log)

    def test_native_fallback_without_xrandr(self):
        for tool, cmd in (("hyprctl", ["hyprctl", "monitors", "-j"]),
                          ("wlr-randr", ["wlr-randr", "--json"]),
                          ("kscreen-doctor", ["kscreen-doctor", "-j"]),
                          ("gdctl", ["gdctl", "show", "--properties"])):
            with self.subTest(tool=tool):
                self.desktop(tool, ROTATE[tool][0])
                self.assertEqual(display.list_monitors(), LANDSCAPE)
                self.assertIn(cmd, [call.args[0] for call in self.query.call_args_list])

    def test_xrandr_preferred_then_empty_falls_back_to_native(self):
        self.desktop("hyprctl", hypr())
        os.environ["DISPLAY"] = ":0"
        self.which.side_effect = lambda tool: tool
        lm = "Monitors: 1\n 0: +*DP-1 1080/300x1920/500+0+0  DP-1\n"
        self.run.side_effect = [subprocess.CompletedProcess([], 0, stdout=text)
                                for text in (lm, xrandr(transform="left"), "Monitors: 0\n", "")]
        self.assertEqual(display.list_monitors(), PORTRAIT)
        self.query.assert_not_called()
        self.assertEqual(display.list_monitors(), LANDSCAPE)

    def test_invalid_queries_fall_through(self):
        self.desktop("hyprctl", "")
        self.which.side_effect = lambda tool: tool
        self.query.side_effect = ["invalid", subprocess.TimeoutExpired("wlr-randr", 5), kde()]
        self.assertEqual(display.list_monitors(), LANDSCAPE)
        self.query.side_effect = OSError("no display")
        self.assertEqual(display.list_monitors(), {})

    def test_refresh_switch_and_restore(self):
        for tool, (state, switch, restore) in REFRESH.items():
            with self.subTest(tool=tool):
                self.desktop(tool, state(), state(119.88))
                with display.temporary_refresh(LANDSCAPE, True, self.log) as synced:
                    self.assertTrue(synced)
                    self.assertEqual(self.writes(), [switch])
                self.assertEqual(self.writes(), [switch, restore])

    def test_refresh_already_synced_or_missing_at_current_resolution(self):
        for tool, (state, _, _) in REFRESH.items():
            for raw, expected in ((state(119.88), True), (state(target=119.50), False)):
                with self.subTest(tool=tool, expected=expected):
                    self.desktop(tool, raw)
                    with display.temporary_refresh(LANDSCAPE, True, self.log) as synced:
                        self.assertEqual(synced, expected)
                    self.run.assert_not_called()

    def test_refresh_of_a_chosen_monitor_leaves_the_primary_alone(self):
        def two(hz=59.94):
            outputs = json.loads(kde())["outputs"] + json.loads(kde(hz))["outputs"]
            outputs[1]["name"] = "HDMI-1"
            return json.dumps({"outputs": outputs})

        monitors = LANDSCAPE | {"HDMI-1": LANDSCAPE["DP-1"]}
        self.desktop("kscreen-doctor", two(), two(119.88))
        with display.temporary_refresh(monitors, True, self.log, 120, "HDMI-1") as synced:
            self.assertTrue(synced)
            self.assertEqual(self.writes(), [["kscreen-doctor", "output.HDMI-1.mode.2"]])
        self.assertEqual(self.writes()[1:], [["kscreen-doctor", "output.HDMI-1.mode.1"]])

    def test_fastest_rate_at_the_current_resolution(self):
        for tool, (state, _, _) in REFRESH.items():
            with self.subTest(tool=tool):
                self.desktop(tool, state(target=74.97))  # 1280x720 also has 120 Hz.
                self.assertEqual(display.fastest_rate("DP-1"), 74.97)
                self.assertIsNone(display.fastest_rate("HDMI-9"))
        self.desktop("gdctl", gnome())
        self.assertIsNone(display.fastest_rate("DP-1"))
        # XWayland lists only the current mode, so it can't answer.
        self.desktop("xrandr", xrandr())
        os.environ["WAYLAND_DISPLAY"] = "wayland-0"
        self.assertIsNone(display.fastest_rate("DP-1"))

    def test_refresh_prefers_the_closest_rate(self):
        size = {"width": 1920, "height": 1080}
        rates = (144.0, 59.94, 60.0)
        kscreen = json.loads(kde())
        kscreen["outputs"][0]["modes"] = [{"id": str(i), "refreshRate": hz, "size": size} for i, hz in enumerate(rates)]
        kscreen["outputs"][0]["currentModeId"] = "0"
        wlroots = json.loads(wlr())
        wlroots[0]["modes"] = [size | {"refresh": hz, "current": hz == 144.0} for hz in rates]
        for tool, state, expected in (("kscreen-doctor", kscreen, "2"), ("wlr-randr", wlroots, 60.0)):
            with self.subTest(tool=tool):
                self.desktop(tool, json.dumps(state))
                after = display._change_for(LANDSCAPE, None, 60).after
                self.assertEqual(getattr(after, "hz", after), expected)

    def test_refresh_no_request_or_already_synced_does_not_write(self):
        self.desktop("wlr-randr", wlr())
        with display.temporary_refresh(LANDSCAPE, False, self.log) as synced:
            self.assertFalse(synced)
        with display.temporary_refresh({"DP-1": LANDSCAPE["DP-1"]._replace(refresh_hz=120)}, True) as synced:
            self.assertTrue(synced)
        self.run.assert_not_called()

    def test_refresh_failed_or_ignored(self):
        for tool, (state, _, _) in REFRESH.items():
            for failure in (False, True):
                with self.subTest(tool=tool, failure=failure):
                    self.desktop(tool, state())
                    if failure:
                        self.run.side_effect = subprocess.CalledProcessError(1, tool)
                    with display.temporary_refresh(LANDSCAPE, True, self.log) as synced:
                        self.assertFalse(synced)
                    self.assertIn("120 Hz", self.log.getvalue())

    def test_refresh_external_change_preserved(self):
        for tool, (state, switch, _) in REFRESH.items():
            with self.subTest(tool=tool):
                self.desktop(tool, state(), state(119.88))
                with display.temporary_refresh(LANDSCAPE, True, self.log) as synced:
                    self.assertTrue(synced)
                    self.query.return_value = state(144) if tool != "kscreen-doctor" else kde()
                self.assertEqual(self.writes(), [switch])

    def test_rotation_and_restore_on_game_exception(self):
        for tool, (before, after, switch, restore) in ROTATE.items():
            with self.subTest(tool=tool):
                self.desktop(tool, before, after)
                with self.assertRaisesRegex(RuntimeError, "game failed"):
                    with self.rotate() as result:
                        self.assertEqual(result, (PORTRAIT, True))
                        self.assertEqual(self.writes(), [switch])
                        raise RuntimeError("game failed")
                self.assertEqual(self.writes(), [switch, restore])

    def test_already_rotated(self):
        for tool, (_, after, _, _) in ROTATE.items():
            with self.subTest(tool=tool):
                self.desktop(tool, after)
                with self.rotate(PORTRAIT) as result:
                    self.assertEqual(result, (PORTRAIT, True))
                self.run.assert_not_called()

    def test_unverified_or_failed_rotation_does_not_claim_success(self):
        for tool, (before, _, _, _) in ROTATE.items():
            for failure in (False, True):
                with self.subTest(tool=tool, failure=failure):
                    self.desktop(tool, before)
                    if failure:
                        self.run.side_effect = subprocess.CalledProcessError(1, tool)
                    with self.rotate() as result:
                        self.assertEqual(result, (LANDSCAPE, False))

    def test_stale_geometry_rolls_back_before_yield(self):
        for tool, (before, after, switch, restore) in ROTATE.items():
            with self.subTest(tool=tool):
                self.desktop(tool, before, after)
                with self.rotate(refresh=lambda: LANDSCAPE) as result:
                    self.assertEqual(result, (LANDSCAPE, False))
                    self.assertEqual(self.writes(), [switch, restore])

    def test_same_geometry_wrong_rotation_is_not_success(self):
        self.desktop("xrandr", xrandr(transform="right"))
        with self.rotate(PORTRAIT) as result:
            self.assertEqual(result, (PORTRAIT, False))

    def test_x11_multi_monitor_declines_even_if_second_output_just_connected(self):
        extra = "HDMI-2 connected 800x600+1920+0 (normal left inverted right)\n"
        for raw, monitors in ((xrandr() + extra, LANDSCAPE), (xrandr(), {**LANDSCAPE, "HDMI-2": LANDSCAPE["DP-1"]})):
            self.desktop("xrandr", raw)
            with self.rotate(monitors) as result:
                self.assertEqual(result, (monitors, False))
            self.run.assert_not_called()
            self.assertIn("multi-monitor X11", self.log.getvalue())

    def test_xwayland_is_never_used_for_writes(self):
        self.desktop("xrandr", xrandr())
        os.environ["WAYLAND_DISPLAY"] = "wayland-0"
        with self.rotate() as result:
            self.assertEqual(result, (LANDSCAPE, False))
        with display.temporary_refresh(LANDSCAPE, True, self.log) as synced:
            self.assertFalse(synced)
        self.run.assert_not_called()

    def test_kde_precedes_other_tools_and_unavailable_kde_falls_through(self):
        self.desktop("hyprctl", kde(rotation=2))
        self.which.side_effect = lambda tool: tool
        with self.rotate(PORTRAIT) as result:
            self.assertEqual(result, (PORTRAIT, True))
        self.assertEqual(self.query.call_args.args[0], ["kscreen-doctor", "-j"])
        self.query.side_effect = [OSError(), hypr(transform=1)]
        with self.rotate(PORTRAIT) as result:
            self.assertEqual(result, (PORTRAIT, True))
        self.assertEqual(self.query.call_args.args[0], ["hyprctl", "monitors", "-j"])

    def test_nested_refresh_and_rotation_restore_in_reverse(self):
        self.desktop("hyprctl", hypr(), hypr(transform=1), hypr(119.883, 1), hypr(transform=1))
        with self.rotate() as (monitors, handled):
            self.assertTrue(handled)
            with display.temporary_refresh(monitors, True, self.log) as synced:
                self.assertTrue(synced)
        self.assertEqual([args[-1] for args in self.writes()], [
            "DP-1,1920x1080@59.94,0x0,1.0,transform,1",
            "DP-1,1920x1080@119.88,0x0,1.0,transform,1",
            "DP-1,1920x1080@59.94,0x0,1.0,transform,1",
            "DP-1,1920x1080@59.94,0x0,1.0,transform,0",
        ])

    def test_external_transform_change_preserved(self):
        self.desktop("wlr-randr", wlr(), wlr(transform="90"))
        with self.rotate() as result:
            self.assertEqual(result, (PORTRAIT, True))
            self.query.return_value = wlr(transform="270")
        self.assertEqual(len(self.writes()), 1)

    def test_gnome_declines_ambiguous_layout(self):
        self.desktop("gdctl", gnome().replace("Monitors: (1)", "Monitors: (2)"))
        with self.rotate() as result:
            self.assertEqual(result, (LANDSCAPE, False))
        self.run.assert_not_called()

    def test_gnome_uses_real_connector_for_single_xwayland_monitor(self):
        self.desktop("gdctl", gnome(), gnome("90"))
        os.environ["DISPLAY"] = ":0"
        initial = {"XWAYLAND0": LANDSCAPE["DP-1"]}
        rotated = {"XWAYLAND0": PORTRAIT["DP-1"]}
        with self.rotate(initial, refresh=lambda: rotated) as result:
            self.assertEqual(result, (rotated, True))
        self.assertEqual(self.writes(), [gdctl_set("90"), gdctl_set("normal")])

    def test_restore_rechecks_layout_after_query_timeout(self):
        self.desktop("gdctl", gnome(), gnome("90"))
        with self.rotate() as result:
            self.assertEqual(result, (PORTRAIT, True))
            self.query.side_effect = [subprocess.TimeoutExpired("gdctl", 5), gnome("270")]
        self.assertEqual(self.writes(), [gdctl_set("90")])

    def test_refresh_callback_exception_rolls_back_before_yield(self):
        self.desktop("wlr-randr", wlr(), wlr(transform="90"))
        refresh = mock.Mock(side_effect=Exception("monitor API unavailable"))
        with self.rotate(refresh=refresh) as result:
            self.assertEqual(result, (LANDSCAPE, False))
            self.assertEqual(self.writes(), list(ROTATE["wlr-randr"][2:]))

    def test_hotplug_does_not_restore_single_monitor_layout(self):
        for tool in ("gdctl", "xrandr"):
            with self.subTest(tool=tool):
                before, after, switch, _ = ROTATE[tool]
                self.desktop(tool, before, after)
                with self.rotate() as result:
                    self.assertEqual(result, (PORTRAIT, True))
                    if tool == "gdctl":
                        self.query.return_value = after.replace("Monitors: (1)", "Monitors: (2)")
                    else:
                        self.query.return_value = after + "HDMI-1 connected 800x600+1080+0\n"
                self.assertEqual(self.writes(), [switch])

    def test_timeout_after_write_rolls_back_before_yield(self):
        for tool, (before, after, switch, restore) in ROTATE.items():
            with self.subTest(tool=tool):
                self.desktop(tool, before, after)
                apply = self.run.side_effect

                def timeout(args, **kwargs):
                    apply(args, **kwargs)
                    if args == switch:
                        raise subprocess.TimeoutExpired(tool, 8)

                self.run.side_effect = timeout
                with self.rotate() as result:
                    self.assertEqual(result, (LANDSCAPE, False))
                    self.assertEqual(self.writes(), [switch, restore])

    def test_bad_orientation_or_missing_monitor_never_writes(self):
        self.desktop("hyprctl", hypr())
        for monitors, code in (({}, "0"), (LANDSCAPE, "4"), ({"DP-2": LANDSCAPE["DP-1"]}, "0")):
            with self.rotate(monitors, code) as result:
                self.assertEqual(result, (monitors, False))
        self.run.assert_not_called()

    def test_wayland_transform_mappings_and_non_normal_restore(self):
        for code, number, transform in (("0", 1, "90"), ("1", 3, "270"), ("2", 0, "normal"), ("3", 2, "180")):
            initial = PORTRAIT if number % 2 == 0 else LANDSCAPE
            expected = LANDSCAPE if number % 2 == 0 else PORTRAIT
            old_number, old_transform = (3, "270") if initial is PORTRAIT else (2, "180")
            for tool, before, after, new, old in (
                ("hyprctl", hypr(transform=old_number), hypr(transform=number),
                 f"transform,{number}", f"transform,{old_number}"),
                ("wlr-randr", wlr(transform=old_transform), wlr(transform=transform), transform, old_transform),
            ):
                with self.subTest(tool=tool, code=code):
                    self.desktop(tool, before, after)
                    with self.rotate(initial, code, lambda: expected) as result:
                        self.assertEqual(result, (expected, True))
                    switch, restore = self.writes()
                    self.assertTrue(switch[-1].endswith(new))
                    self.assertTrue(restore[-1].endswith(old))

    def test_hyprland_refresh_preserves_position_scale_and_transform(self):
        def custom(hz):
            output = json.loads(hypr(hz, transform=3))[0]
            return json.dumps([dict(output, x=-720, y=12, scale=1.5)])

        self.desktop("hyprctl", custom(59.94), custom(119.88))
        with display.temporary_refresh(PORTRAIT, True, self.log) as synced:
            self.assertTrue(synced)
        self.assertEqual([cmd[-1] for cmd in self.writes()], [
            "DP-1,1920x1080@119.88,-720x12,1.5,transform,3",
            "DP-1,1920x1080@59.94,-720x12,1.5,transform,3",
        ])

    def test_hyprland_with_a_lua_config_rotates_and_restores(self):
        self.desktop("hyprctl", hypr())
        states = iter((hypr(transform=1), hypr(), hypr()))

        def lua(args, **_):
            if args[1] == "keyword":
                return subprocess.CompletedProcess(args, 0, stdout="unknown request\n")
            self.query.return_value = next(states)
            return subprocess.CompletedProcess(args, 0, stdout="ok\n")

        self.run.side_effect = lua
        with self.rotate() as result:
            self.assertEqual(result, (PORTRAIT, True))
        command = 'hl.monitor({output="DP-1", mode="1920x1080@59.94", position="0x0", scale=1.0, transform=%d})'
        self.assertEqual([cmd[2] for cmd in self.writes() if cmd[1] == "eval"], [command % 1, command % 0])
        self.assertIn("Restored previous display settings.", self.log.getvalue())

    def two_hyprland_monitors(self, transform=0, lower_y=1080):
        main = dict(json.loads(hypr(transform=transform))[0])
        return json.dumps([main, dict(main, name="DP-2", x=300, y=lower_y, scale=1.333333, transform=0, focused=False)])

    def test_hyprland_moves_the_monitor_below_out_of_the_way(self):
        flat, turned = self.two_hyprland_monitors(), self.two_hyprland_monitors(1, 1920)
        both = LANDSCAPE | {"DP-2": display.Monitor(1440, 810, 1920, 0, 59.94)}
        rotated = PORTRAIT | {"DP-2": display.Monitor(1440, 810, 1080, 0, 59.94)}
        for answer in ("ok\n\nok\n", "unknown request\n\nunknown request\n"):
            self.desktop("hyprctl", flat)
            lua = "unknown" in answer
            states = iter((turned, flat, flat))

            def apply(args, **_):
                if lua and args[1] != "eval":
                    return subprocess.CompletedProcess(args, 0, stdout=answer)
                self.query.return_value = next(states)
                return subprocess.CompletedProcess(args, 0, stdout=answer if args[1] == "--batch" else "ok\n")

            self.run.side_effect = apply
            with self.rotate(both, "0", lambda: rotated) as result:
                self.assertEqual(result, (rotated, True))
            turn, nudge, back = [cmd[-1] for cmd in self.writes(nudges=True)
                                 if (cmd[1] == "eval") == lua]
            self.assertIn("300x1920", turn)
            self.assertIn("300x1080", nudge)
            self.assertIn("1920x1080@59.941", nudge)
            self.assertIn("1920x1080@59.94", back)
            self.assertNotIn("DP-2", back)
            self.assertIn("Restored previous display settings.", self.log.getvalue())

    def test_hyprland_puts_neighbours_back_even_if_the_nudge_fails(self):
        flat, turned = self.two_hyprland_monitors(), self.two_hyprland_monitors(1, 1920)
        both = LANDSCAPE | {"DP-2": display.Monitor(1440, 810, 1920, 0, 59.94)}
        rotated = PORTRAIT | {"DP-2": display.Monitor(1440, 810, 1080, 0, 59.94)}
        self.desktop("hyprctl", flat)
        steps = iter((turned, None, flat))

        def apply(args, **_):
            state = next(steps)
            if state is None:
                return subprocess.CompletedProcess(args, 0, stdout="invalid mode\n")
            self.query.return_value = state
            return subprocess.CompletedProcess(args, 0, stdout="ok\n")

        self.run.side_effect = apply
        with self.rotate(both, "0", lambda: rotated):
            pass
        self.assertIn("DP-2,1920x1080@59.94,300x1080", self.writes()[-1][-1])
        self.assertIn("Restored previous display settings.", self.log.getvalue())

    def test_hyprland_scaling_is_off_while_a_game_runs(self):
        small, full = LANDSCAPE, {"DP-1": display.Monitor(2560, 1440, 0, 0, 59.94)}
        for lua in (False, True):
            self.desktop("hyprctl", "")
            state = {"unscaled": False, "seen": False}

            def query(args, **_):
                if args[1] == "getoption":
                    return json.dumps({"option": args[2], "bool": state["unscaled"]})
                return json.dumps([dict(json.loads(hypr())[0], width=2560, height=1440, scale=1.333333)])

            def apply(args, **_):
                if lua and args[1] != "eval":
                    return subprocess.CompletedProcess(args, 0, stdout="unknown request\n")
                if "force_zero_scaling" in str(args):
                    state["unscaled"] = "true" in str(args)
                else:  # XWayland only looks at the option when a monitor changes.
                    state["seen"] = state["unscaled"]
                return subprocess.CompletedProcess(args, 0, stdout="ok\n")

            self.query.side_effect, self.run.side_effect = query, apply
            self.assertTrue(display.scaled_xwayland())
            self.assertEqual(display.list_monitors()["DP-1"].width, 1921)
            with display.unscaled_xwayland(small, lambda: full if state["seen"] else small, self.log) as monitors:
                self.assertEqual(monitors, full)
                self.assertFalse(display.scaled_xwayland())
                self.assertEqual(display.list_monitors(), full)
            self.assertEqual(state, {"unscaled": False, "seen": False})
            self.assertIn("2560x1440@59.94,0x0,1.333333" if not lua else 'mode="2560x1440@59.94"', self.writes()[-1][-1])

    def kde_screens(self, *screens):
        """A KDE desktop with (name, scale, x, y, width, height) screens, that applies what it's told."""
        self.desktop("kscreen-doctor", "")
        os.environ["XDG_CURRENT_DESKTOP"] = "KDE"
        outputs = {name: {"name": name, "enabled": True, "scale": scale, "rotation": 1,
                          "pos": {"x": x, "y": y}, "size": {"width": w, "height": h}}
                   for name, scale, x, y, w, h in screens}

        def apply(args, **_):
            for change in args[1:]:
                _, name, key, value = change.split(".", 3)
                if key == "scale":
                    outputs[name]["scale"] = float(value)
                else:
                    self.assertEqual(key, "position")
                    outputs[name]["pos"] = dict(zip("xy", map(int, value.split(","))))
            return subprocess.CompletedProcess(args, 0)

        self.query.side_effect = lambda args, **_: json.dumps({"outputs": list(outputs.values())})
        self.run.side_effect = apply
        return outputs

    def test_kde_monitors_are_at_100_percent_while_a_game_runs(self):
        # The second screen is right of the scaled one, and the third is below it.
        outputs = self.kde_screens(("DP-1", 1.35, 0, 0, 1920, 1080), ("DP-2", 1, 1422, 0, 1080, 1920),
                                   ("DP-3", 1.5, 100, 800, 1920, 1080))
        before = json.dumps(outputs)
        self.assertTrue(display.scaled_xwayland())
        with display.unscaled_xwayland(display.list_monitors(), display.list_monitors, self.log) as monitors:
            self.assertFalse(display.scaled_xwayland())
            self.assertEqual({name: mon[:4] for name, mon in monitors.items()}, {
                "DP-1": (1920, 1080, 0, 0), "DP-2": (1080, 1920, 2020, 0), "DP-3": (1920, 1080, 100, 1080)})
            self.assertEqual(len(self.writes()), 1)
        self.assertEqual(json.dumps(outputs), before)

    def test_kde_monitors_that_touch_still_touch_at_100_percent(self):
        def layout(*screens):
            return {name: display.KScreenLayout(1, x, y, w, h, 1) for name, x, y, w, h in screens}

        for before, sizes, expected in (
            # B is off A's corner, and C is 1500 px right of A.
            ((("A", 0, 0, 1000, 1000), ("B", 1000, 1000, 500, 500), ("C", 2500, 0, 500, 500)),
             {"A": (2000, 2000)}, {"A": (0, 0), "B": (1000, 2000), "C": (3500, 0)}),
            # Growing B under the two others doesn't separate them, and growing R doesn't separate L and B.
            ((("L", 0, 0, 1920, 1080), ("R", 1920, 0, 1920, 1080), ("B", 0, 1080, 1920, 1080)),
             {"B": (3840, 2160)}, {"L": (0, 0), "R": (1920, 0), "B": (0, 1080)}),
            ((("L", 0, 0, 1920, 1080), ("R", 1920, 0, 1920, 1080), ("B", 0, 1080, 1920, 1080)),
             {"R": (3840, 2160)}, {"L": (0, 0), "R": (1920, 0), "B": (0, 1080)}),
        ):
            screens = layout(*before)
            full = {name: screen._replace(**dict(zip(("width", "height"), sizes.get(name, screen[3:5]))))
                    for name, screen in screens.items()}
            after = display._unscaled_layout(screens, full)
            self.assertEqual({name: (screen.x, screen.y) for name, screen in after.items()}, expected)

    def test_kde_undoes_a_change_made_only_in_part(self):
        outputs = self.kde_screens(("DP-1", 1.5, 0, 0, 1920, 1080), ("DP-2", 1, 1280, 0, 1920, 1080))
        monitors, before, apply = display.list_monitors(), json.dumps(outputs), self.run.side_effect

        def partly(args, **_):
            self.run.side_effect = apply
            outputs["DP-1"]["scale"], outputs["DP-1"]["pos"] = 1.0, {"x": 40, "y": 0}

        self.run.side_effect = partly
        with display.unscaled_xwayland(monitors, display.list_monitors, self.log) as current:
            self.assertEqual(current, monitors)
            self.assertEqual(json.dumps(outputs), before)

    def test_kde_waits_until_games_see_the_new_positions(self):
        self.kde_screens(("DP-1", 1.5, 0, 0, 1920, 1080), ("DP-2", 1.5, 100, 720, 1920, 1080))
        full = {"DP-1": display.Monitor(1920, 1080, 0, 0), "DP-2": display.Monitor(1920, 1080, 100, 1080)}
        # XWayland already has the full sizes, since it scales everything up.
        stale = full | {"DP-2": display.Monitor(1920, 1080, 150, 1080)}
        seen = iter([{}, stale, stale, full])
        with display.unscaled_xwayland(stale, lambda: next(seen), self.log) as current:
            self.assertEqual(current, full)

    def test_kde_keeps_scaling_it_cannot_change(self):
        self.kde_screens(("DP-1", 1.5, 0, 0, 1920, 1080))
        monitors = display.list_monitors()
        self.run.side_effect = subprocess.CalledProcessError(1, "kscreen-doctor")
        with display.unscaled_xwayland(monitors, display.list_monitors, self.log) as current:
            self.assertEqual(current, monitors)
        self.assertIn("Could not turn off display scaling", self.log.getvalue())
        self.kde_screens(("DP-1", 1, 0, 0, 1920, 1080))
        self.assertFalse(display.scaled_xwayland())
        self.kde_screens(("DP-1", 1.5, 0, 0, 1920, 1080))
        del os.environ["WAYLAND_DISPLAY"]  # Scaling doesn't change what games see on X11.
        self.assertFalse(display.scaled_xwayland())

    def test_hyprland_keeps_scaling_it_cannot_change(self):
        self.desktop("hyprctl", "")
        self.query.side_effect = lambda args, **_: (json.dumps({"bool": False}) if args[1] == "getoption" else
                                                    json.dumps([dict(json.loads(hypr())[0], scale=1.5)]))
        self.run.side_effect = lambda args, **_: subprocess.CompletedProcess(args, 0, stdout="unknown request\n")
        with display.unscaled_xwayland(LANDSCAPE, lambda: LANDSCAPE, self.log) as monitors:
            self.assertEqual(monitors, LANDSCAPE)
        self.assertIn("Could not turn off display scaling", self.log.getvalue())
        self.assertNotIn("Could not restore", self.log.getvalue())
        self.desktop("hyprctl", hypr())
        self.assertFalse(display.scaled_xwayland())  # Nothing is scaled.

    def test_hyprland_window_rules_last_as_long_as_the_game(self):
        self.desktop("hyprctl", hypr())
        with display.place_windows("Spice64.exe", "DP-1", "DP-2"):
            [(tool, command, lua)] = self.writes()
            self.assertEqual((tool, command), ("hyprctl", "eval"))
            look, main, sub = lua.split(" hl.window_rule")
            self.assertIn(r'match={class="spice64\\.exe"}, rounding=0, border_size=0, no_shadow=true, enabled=true', look)
            self.assertIn(r'''match={class="spice64\\.exe", title="negative:.*[Ss]ub( [Ss]creen)?"}, monitor="DP-1", enabled=true''', main)
            self.assertIn('title=".*[Ss]ub( [Ss]creen)?"}, monitor="DP-2", float=true', sub)
        self.assertEqual(self.writes()[1][2], lua.replace("enabled=true", "enabled=false"))
        self.run.reset_mock()
        for where, effect in ((display.HIDDEN, '}, workspace="special:spice2tux silent", float'),
                              (display.IN_PLACE, '}, float')):
            with display.place_windows("spice64.exe", "DP-1", where):
                self.assertIn(effect, self.writes()[-1][2])
        self.run.reset_mock()
        with display.place_windows("spice64.exe", None, None, game=False):
            pass
        self.run.assert_not_called()
        with display.place_windows("spice64.exe", None, None):
            self.assertIn("rounding=0", self.writes()[-1][2])
        for shown, workspace in (({"id": 5, "name": "5"}, "5"), ({"id": -1337, "name": "音ゲー"}, "name:音ゲー")):
            # The monitor rule would take the focus and the cursor to the subscreen.
            self.desktop("hyprctl", json.dumps([dict(json.loads(hypr())[0], name="DP-2", activeWorkspace=shown)]))
            with display.place_windows("spice64.exe", "DP-1", "DP-2"):
                self.assertIn(f'"}}, workspace="{workspace} silent", float=true', self.writes()[-1][2])
        self.run.reset_mock()
        self.desktop("xrandr", xrandr())
        self.query.reset_mock()
        with display.place_windows("spice64.exe", "DP-1", "DP-2"):
            pass
        self.run.assert_not_called()
        self.query.assert_not_called()

    def test_hyprland_refusing_both_commands_is_a_failure(self):
        self.desktop("hyprctl", hypr())
        self.run.side_effect = lambda args, **_: subprocess.CompletedProcess(args, 0, stdout="unknown request\n")
        with self.rotate() as result:
            self.assertEqual(result, (LANDSCAPE, False))
        self.assertIn("unknown request", self.log.getvalue())
        self.assertEqual([cmd[1] for cmd in self.writes()[:2]], ["keyword", "eval"])

    def test_hyprland_reports_why_a_known_command_failed(self):
        self.desktop("hyprctl", hypr())
        self.run.side_effect = lambda args, **_: subprocess.CompletedProcess(args, 0, stdout="invalid mode\n")
        with self.rotate() as result:
            self.assertEqual(result, (LANDSCAPE, False))
        self.assertIn("invalid mode", self.log.getvalue())
        self.assertNotIn("eval", [cmd[1] for cmd in self.writes()])

    def test_without_an_x11_primary_the_corner_monitor_is_the_main_one(self):
        def names(*positions):
            lines = [f" {i}: +DP-{i} 1920/1x1080/1{pos}  DP-{i}" for i, pos in enumerate(positions)]
            return list(display.parse_xrandr_monitors("\n".join(["Monitors: 2", *lines])))

        self.assertEqual(names("+1920+0", "+0+0"), ["DP-1", "DP-0"])
        self.assertEqual(names("+1920+0", "+0+300"), ["DP-0", "DP-1"])
        primary = "Monitors: 2\n 0: +DP-0 1920/1x1080/1+0+0  DP-0\n 1: +*DP-1 1920/1x1080/1+1920+0  DP-1"
        self.assertEqual(list(display.parse_xrandr_monitors(primary)), ["DP-1", "DP-0"])

    def test_x11_rotated_refresh_uses_unrotated_mode(self):
        self.desktop("xrandr", xrandr(transform="left"), xrandr(119.88, "left"))
        with self.assertRaisesRegex(ValueError, "game failed"):
            with display.temporary_refresh(PORTRAIT, True, self.log) as synced:
                self.assertTrue(synced)
                raise ValueError("game failed")
        self.assertEqual(self.writes(), list(REFRESH["xrandr"][1:]))


if __name__ == "__main__":
    unittest.main()
