import os
from pathlib import Path
import re
import subprocess as sp
import tempfile
import unittest
from unittest import mock

from spice2tux import __main__ as cli
from spice2tux import commands, config, diagnostics, lights, pcsc, web_gui

# From a real IIDX controller: the lights and the buttons are on separate interfaces.
LIGHTS = bytes.fromhex("05010905a10195087508150026ff00050a190129089102190129018103c0")
BUTTONS = bytes.fromhex("05010904a1018506050919012920150025017501952081020501a100093009310933093416008026ff7f7510950481"
                        "02c0c005010906a1018508050719e029e7150025017501950881020508190129059105c0")
KEYBOARD = bytes.fromhex("05010906a101050719e029e715002501750195088102050819012905950575019102950175039101c0")
HEADSET = bytes.fromhex("050b0905a1018501050809091500250175019501910295079103c0")
RUMBLE_PAD = bytes.fromhex("05010905a10105091901290a750195 0a8102050f0997150025647508950191020600ff0921950891 02c0".replace(" ", ""))
LED_BOARD = bytes.fromhex("0508094ba10175019508050819012908 9102c0".replace(" ", ""))
# From a real SDVX controller: the lights are in a collection with usage 0, next to a keypad and a mouse.
UNDEFINED_LIGHTS = bytes.fromhex("05010900a1018502950a7508150026ff00050a890499101901290d9102950175088103c0")
KEYPAD_MOUSE = bytes.fromhex(
    "05010907a101850375019508050719e029e7150025018102750195f8150025010507190029f78102c005010902a10185040901a100050919"
    "012905150025019505750181029501750381010501093009311581257f95027508810609381581257f950175088106050c0a38021581257f"
    "950175088106c0c0")
# The same controller in its joystick modes.
JOYSTICK = bytes.fromhex("05010904a1018501050919012909150025019509750181029501750781030501150026ff0009300931950275088102c0")
WINEBUS = r"[System\\ControlSet001\\Services\\winebus] 1798130496"


class LightsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.sys, self.dev, self.prefix = (self.root / name for name in ("sys", "dev", "prefix"))
        for path in (self.sys, self.dev, self.prefix):
            path.mkdir()
        self.settings = self.root / "spicetools.xml"
        for name, value in (("SYS_HIDRAW", self.sys), ("DEV", self.dev), ("UDEV_RULE", self.root / "lights.rules")):
            patch = mock.patch.object(lights, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def plug_in(self, *descriptors, vid=0x1CCF, pid=0x1018, name="YuanCon YuanCon", blocked=False):
        for descriptor in descriptors:
            node = self.dev / f"hidraw{len(list(self.dev.iterdir()))}"
            node.touch(0o400 if blocked else 0o600)
            device = self.sys / node.name / "device"
            device.mkdir(parents=True)
            (device / "uevent").write_text(f"DRIVER=hid-generic\nHID_ID=0003:{vid:08X}:{pid:08X}\nHID_NAME={name}\n")
            (device / "report_descriptor").write_bytes(descriptor)

    def bind(self, vid="1CCF", pid="1018"):
        self.settings.write_text(rf'<button devid="\\?\HID#VID_{vid}&amp;PID_{pid}&amp;IG_00#3&amp;0"/>')

    def enable(self, *ids):
        value = re.sub(r"\\0(?=\d)", r"\\000", "".join(i + "\\0" for i in ids))  # as Wine writes it
        (self.prefix / "system.reg").write_text(
            '[Other]\n"EnableHidraw"=str(7):"AAAA:AAAA\\0"\n\n' + WINEBUS + "\n#time=1\n" + '"EnableHidraw"=str(7):"'
            + value + '"\n\n' + WINEBUS.replace("]", r"\\Devices]") + "\n")

    def wanted(self, *asked):
        return lights.wanted_ids(lights.find(), set(asked), self.prefix, self.settings)

    def test_finds_only_controllers_with_lights(self):
        self.plug_in(KEYBOARD, vid=1, pid=1)
        self.plug_in(HEADSET, vid=2, pid=2)
        self.plug_in(RUMBLE_PAD, vid=3, pid=3)
        self.plug_in(BUTTONS, vid=4, pid=4)
        self.plug_in(b"", b"\xfe", b"\x27\x01", vid=5, pid=5)
        self.assertEqual(lights.find(), [])
        self.plug_in(LIGHTS, BUTTONS, KEYBOARD)
        self.plug_in(LED_BOARD, vid=6, pid=6, name="Maker Light Board")
        self.plug_in(b"", vid=0xD209, pid=0x1501, name="")
        yuancon, board, pacdrive = lights.find()
        # The buttons move to hidraw too, so they need access as well. The keyboard doesn't.
        self.assertEqual([node.name for node in yuancon.nodes], ["hidraw7", "hidraw8"])
        self.assertEqual((yuancon.id, yuancon.name, yuancon.needs_hidraw), ("1CCF:1018", "YuanCon", True))
        self.assertEqual((board.name, board.needs_hidraw), ("Maker Light Board", False))
        self.assertEqual((pacdrive.id, pacdrive.name, pacdrive.needs_hidraw), ("D209:1501", "controller", False))

    def test_finds_lights_in_a_part_without_a_type(self):
        self.plug_in(KEYPAD_MOUSE, vid=1, pid=1)
        # A vendor's own data in such a part isn't lights, and neither are media keys.
        self.plug_in(UNDEFINED_LIGHTS.replace(b"\x05\x0a", b"\x06\x00\xff"), vid=2, pid=2)
        self.plug_in(UNDEFINED_LIGHTS.replace(b"\x05\x0a", b"\x05\x0c"), vid=2, pid=3)
        self.assertEqual(lights.find(), [])
        self.plug_in(UNDEFINED_LIGHTS + KEYPAD_MOUSE, pid=0x101C, name="Maker Controller")
        controller, = lights.find()
        self.assertEqual((controller.id, controller.needs_hidraw, controller.accessible), ("1CCF:101C", False, True))
        with mock.patch("os.access", return_value=False):
            self.assertTrue(lights.access_commands([controller]))

    def test_wine_goes_by_what_the_part_with_the_lights_starts_with(self):
        self.plug_in(JOYSTICK + UNDEFINED_LIGHTS, vid=1, pid=1)
        self.plug_in(KEYPAD_MOUSE[41:] + UNDEFINED_LIGHTS, vid=1, pid=2)  # Only the mouse
        self.plug_in(KEYBOARD + UNDEFINED_LIGHTS, vid=1, pid=3)
        self.plug_in(UNDEFINED_LIGHTS + JOYSTICK, vid=1, pid=4)
        self.plug_in(JOYSTICK, UNDEFINED_LIGHTS, vid=1, pid=5)  # The buttons can stay as they are.
        found = lights.find()
        self.assertEqual([c.needs_hidraw for c in found], [True, True, True, False, False])
        self.assertEqual([node.name for node in found[-1].nodes], ["hidraw5"])

    def test_old_prefix_with_controls_still_gets_the_fix(self):
        (self.prefix / "system.reg").write_text(WINEBUS + "\n#time=1\n")
        self.plug_in(LIGHTS, BUTTONS)
        for bound in (False, True):
            with self.subTest(bound=bound), mock.patch("os.access", return_value=False):
                if bound:
                    self.bind()
                checks = diagnostics.SetupChecklist("arch")
                checks.controller_lights(lights.find(), set(), self.prefix, self.settings)
                item, = checks.items
                self.assertEqual((item["status"], item["action"]), ("recommended", "fix-lights"))
                self.assertEqual("set up its controls again" in item["detail"], bound)

    def test_reads_wine_setting(self):
        self.assertEqual(lights.enabled_ids(self.prefix), [])
        self.enable("1ccf:1018", "054C:0268")
        self.assertEqual(lights.enabled_ids(self.prefix), ["1CCF:1018", "054C:0268"])

    def test_lights_turn_on_by_themselves_only_if_no_controls_are_lost(self):
        self.plug_in(LIGHTS, BUTTONS)
        self.assertEqual(self.wanted(), ["1CCF:1018"])
        self.bind(pid="101C")
        self.assertEqual(self.wanted(), ["1CCF:1018"])
        self.bind()
        self.assertEqual(self.wanted(), [])
        self.assertEqual(self.wanted("1CCF:1018"), ["1CCF:1018"])
        # Once it's on, the controls belong to the new name.
        self.enable("054C:0268", "1CCF:1018")
        self.assertEqual(self.wanted(), ["054C:0268", "1CCF:1018"])

    def test_controls_from_before_the_lights_turn_them_off_again(self):
        self.enable("1CCF:1018", "054C:0268")
        lights.follow_controls(self.root, self.prefix, {"054C:0268"})
        off = lights.turned_off(self.root)
        self.assertEqual((lights.requested(self.root), off), (set(), {"1CCF:1018"}))
        self.assertEqual(lights.planned_ids(self.root, self.prefix), {"054C:0268"})
        wanted = lambda: lights.wanted_ids(lights.find(), set(), self.prefix, self.settings, off)
        self.assertIn("1CCF:1018", wanted())  # No controls depend on it.
        self.bind()
        self.assertEqual(wanted(), ["054C:0268"])  # Also while it's unplugged.
        self.plug_in(LIGHTS, BUTTONS)
        self.assertEqual(wanted(), ["054C:0268"])
        self.assertTrue(lights.loses_controls(lights.find()[0], self.prefix, self.settings, off))
        for status, left in ((1, off), (0, set())):
            with mock.patch("subprocess.run", return_value=mock.Mock(returncode=status)) as run, open(os.devnull, "w") as log:
                cli.set_controller_lights("wine", {}, self.prefix, self.settings, self.root, self.root, log)
            self.assertIn("054C:0268", run.call_args_list[0].args[0])
            self.assertEqual(lights.turned_off(self.root), left)

    def test_fixing_lights_wins_over_turning_them_off(self):
        folder = self.root / "game"
        folder.mkdir()
        self.plug_in(LIGHTS, BUTTONS)
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(self.root / "data")}):
            state = config.game_state_dir(folder)
            lights.request(state, set(), {"1CCF:1018", "054C:0268"})
            with (mock.patch.object(lights, "enabled_ids", return_value=["1CCF:1018"]),
                  mock.patch.object(lights, "is_bound", return_value=True)):
                web_gui.turn_on_lights(folder)
            self.assertEqual((lights.requested(state), lights.turned_off(state)), ({"1CCF:1018"}, {"054C:0268"}))
            self.assertEqual(lights.new_setups(state), {"1CCF:1018"})
            # Copied controls that were set up with the lights on don't need a new setup.
            for new in (set(), {"1CCF:1018"}):
                lights.request(state, {"1CCF:1018"}, new=new)
                with mock.patch.object(lights, "is_bound", return_value=True):
                    message = web_gui.turn_on_lights(folder)[1]
                self.assertEqual((lights.new_setups(state), "again" in message), (new, bool(new)))

    def test_a_request_that_was_already_met_is_forgotten(self):
        self.enable("1CCF:1018")
        self.plug_in(LIGHTS, BUTTONS)
        self.bind()
        lights.request(self.root, {"1CCF:1018", "054C:0268"}, new={"1CCF:1018", "054C:0268"})
        with open(os.devnull, "w") as log:
            cli.set_controller_lights("wine", {}, self.prefix, self.settings, self.root, self.root, log)
        # The other one isn't plugged in, so it still waits.
        self.assertEqual(lights.requested(self.root), {"054C:0268"})
        self.assertEqual(lights.new_setups(self.root), {"054C:0268"})

    @unittest.skipIf(os.geteuid() == 0, "root can open everything")
    def test_blocked_controller_never_uses_hidraw(self):
        self.plug_in(LIGHTS)
        self.plug_in(BUTTONS, blocked=True)
        self.enable("1CCF:1018")
        self.assertEqual(self.wanted("1CCF:1018"), [])

    def test_unplugged_controller_stays_enabled(self):
        self.enable("1CCF:1018")
        self.assertEqual(self.wanted(), ["1CCF:1018"])

    @unittest.skipIf(os.geteuid() == 0, "root can open everything")
    def test_access_rule_keeps_earlier_controllers(self):
        self.plug_in(LIGHTS)
        self.assertEqual(lights.access_commands(lights.find()), [])
        self.plug_in(LIGHTS, vid=0x0ABC, pid=1, name="'; reboot #", blocked=True)
        for _ in range(2):
            write, *reload = lights.access_commands(lights.find())
            sp.run(["sh", "-eu", "-c", write], check=True)
        self.assertTrue(all(command.startswith("udevadm ") for command in reload))
        lights.UDEV_RULE.write_text(lights.UDEV_RULE.read_text().replace("0ABC:0001", "1CCF:8048"))
        sp.run(["sh", "-eu", "-c", lights.access_commands(lights.find())[0]], check=True)
        self.assertEqual(lights.UDEV_RULE.read_text().splitlines()[1:], [
            'KERNEL=="hidraw*", KERNELS=="*:0ABC:0001.*", TAG+="uaccess"',
            'KERNEL=="hidraw*", KERNELS=="*:1CCF:8048.*", TAG+="uaccess"',
        ])

    def test_launch_updates_wine_only_when_needed(self):
        self.plug_in(LIGHTS, BUTTONS)
        self.enable("054C:0268")

        def launch(status=0):
            with mock.patch("subprocess.run", return_value=mock.Mock(returncode=status)) as run, open(os.devnull, "w") as log:
                cli.set_controller_lights("/opt/wine/bin/wine", {}, self.prefix, self.settings, self.root, self.root, log)
            return [call.args[0] for call in run.call_args_list]

        add, wait = launch()
        self.assertEqual(add[1:3], ["reg", "add"])
        self.assertIn(r"054C:0268\0" + "1CCF:1018", add)
        self.assertEqual(wait, ["/opt/wine/bin/wineserver", "-w"])
        # Controls from before the lights stay until someone asks, and then it only happens once.
        self.bind()
        self.assertEqual(launch(), [])
        lights.request(self.root, {"1CCF:1018"})
        for status, left in ((1, {"1CCF:1018"}), (0, set())):
            self.assertEqual(launch(status)[0][1:3], ["reg", "add"])
            self.assertEqual(lights.requested(self.root), left)
        self.enable("1CCF:1018")
        self.assertEqual(launch(), [])
        with mock.patch("os.access", return_value=False):
            self.assertEqual(launch()[0][1:3], ["reg", "delete"])

    def test_checklist(self):
        def items(*asked):
            checks = diagnostics.SetupChecklist("arch")
            checks.controller_lights(lights.find(), set(asked), self.prefix, self.settings)
            return [(item["status"], item.get("action"), "again" in item["detail"]) for item in checks.items]

        self.assertEqual(items(), [])
        self.plug_in(LIGHTS, BUTTONS)
        self.assertEqual(items(), [("ok", None, False)])
        self.bind()
        self.assertEqual(items(), [("recommended", "fix-lights", True)])
        self.assertEqual(items("1CCF:1018"), [("ok", None, False)])
        with mock.patch("os.access", return_value=False):
            self.assertEqual(items("1CCF:1018"), [("recommended", "fix-lights", False)])

    def test_only_runs_what_was_shown_as_root(self):
        self.plug_in(LIGHTS, BUTTONS)
        controllers = lights.find()
        self.assertIsNone(diagnostics.lights_admin(controllers))
        reader = pcsc.PcscStatus(Path("/run/pcscd/pcscd.comm"), False, [], True)
        with (mock.patch("os.access", return_value=False),
              mock.patch.object(diagnostics, "_run_as_root", return_value="") as run):
            for request, apply in (
                (diagnostics.lights_admin(controllers), lambda ok: diagnostics.apply_lights_fix(controllers, ok)),
                (diagnostics.card_reader_admin(reader), lambda ok: diagnostics.apply_card_reader_fix(reader, ok)),
            ):
                self.assertEqual([step["command"] for step in request["steps"]], request["commands"])
                self.assertTrue(all(step["text"] for step in request["steps"]))
                for other in ([], request["commands"][:1], "text"):
                    self.assertFalse(apply(other)[0])
                run.assert_not_called()
                apply(request["commands"])
                self.assertEqual(run.call_args.args[0], request["commands"])
                run.reset_mock()

    def test_terminal_shows_commands_and_can_decline(self):
        self.plug_in(LIGHTS)
        with mock.patch("os.access", return_value=False), mock.patch("builtins.print") as out:
            request = diagnostics.lights_admin(lights.find())
            with (mock.patch("sys.stdin") as stdin, mock.patch("sys.stdout") as stdout,
                  mock.patch.object(commands, "confirm", side_effect=[False, True]) as confirm):
                for seen in ((True, False), (False, True)):
                    stdin.isatty.return_value, stdout.isatty.return_value = seen
                    self.assertIsNone(commands._approve(request))
                confirm.assert_not_called()
                stdin.isatty.return_value = stdout.isatty.return_value = True
                self.assertIsNone(commands._approve(request))
                self.assertEqual(commands._approve(request), request["commands"])
        text = "\n".join(str(call.args[0]) for call in out.call_args_list)
        for expected in (*request["commands"], request["undo"], "YuanCon (1CCF:1018)"):
            self.assertIn(expected, text)

    def test_turning_on_lights(self):
        folder = self.root / "game"
        folder.mkdir()
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(self.root / "data")}):
            state = config.game_state_dir(folder)
            self.assertFalse(web_gui.turn_on_lights(folder)[0])
            self.plug_in(LIGHTS, BUTTONS)
            with mock.patch("os.access", return_value=False), mock.patch.object(
                    diagnostics, "_run_as_root", side_effect=["Cancelled", ""]):
                self.assertEqual(web_gui.turn_on_lights(folder), (False, "Cancelled", None))
                self.assertIn("plug it back in", web_gui.turn_on_lights(folder)[1])
            ok, message, _ = web_gui.turn_on_lights(folder)
            self.assertTrue(ok)
            self.assertNotIn("again", message)
            self.assertEqual(lights.requested(state), set())
            with mock.patch.object(lights, "loses_controls", return_value=True):
                self.assertIn("again", web_gui.turn_on_lights(folder)[1])
            self.assertEqual(lights.requested(state), {"1CCF:1018"})

    def test_fingerprint_tracks_wine_light_settings(self):
        folder = self.root / "game"
        folder.mkdir()
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(self.root / "data"), "WINEPREFIX": str(self.prefix)}):
            config.register_game(folder, "", "", None)
            before = web_gui._fingerprint(folder)
            self.enable("1CCF:1018")
            enabled = web_gui._fingerprint(folder)
            self.assertNotEqual(enabled, before)
            self.enable("1CCF:1018", "1CCF:8048")
            self.assertNotEqual(web_gui._fingerprint(folder), enabled)


if __name__ == "__main__":
    unittest.main()
