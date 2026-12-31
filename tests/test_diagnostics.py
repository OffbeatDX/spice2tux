"""Preflight checks and support tools without real desktop or root operations."""
import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import subprocess as sp
import tempfile
import unittest
from unittest import mock

from spice2tux import __main__ as cli
from spice2tux import config, diagnostics, directx, display, game, logs, pcsc

def setUpModule():
    # Don't depend on what's plugged into this computer, or keep its screen on.
    for patch in (mock.patch.object(cli.lights, "SYS_HIDRAW", Path("/nonexistent")),
                  mock.patch.object(cli.inhibit, "inhibit_idle", lambda *_, **__: contextlib.nullcontext())):
        patch.start()
        unittest.addModuleCleanup(patch.stop)



for _name in ("HYPRLAND_INSTANCE_SIGNATURE", "WAYLAND_DISPLAY"):  # Launches here must not reach a real desktop.
    os.environ.pop(_name, None)


class DistroTests(unittest.TestCase):
    def test_id_and_parent_families(self):
        cases = [
            ("arch", "debian", "arch"),
            ("cachyos", "arch", "arch"),
            ("ubuntu", "debian", "debian"),
            ("debian", "", "debian"),
            ("derivative", "other ubuntu debian", "debian"),
            ("fedora", "", "fedora"),
            ("derivative", "rhel fedora", "fedora"),
            ("opensuse-tumbleweed", "", "opensuse"),
            ("opensuse-leap", "suse", "opensuse"),
            ("void", "", "void"),
            ("other", "unrecognized", "unknown"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "os-release"
            for ident, parents, family in cases:
                with self.subTest(ident=ident, parents=parents):
                    path.write_text(f"# ignored\nID='{ident}'\nID_LIKE=\"{parents}\"\n"
                                    'PRETTY_NAME="My Linux #1" # ignored\n')
                    self.assertEqual(diagnostics.detect_distro(path), (family, "My Linux #1"))

    def test_missing_and_malformed_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "os-release"
            self.assertEqual(diagnostics.detect_distro(path).family, "unknown")
            path.write_text('ID="unterminated\nID_LIKE=arch\nPRETTY_NAME="Linux $HOME $(id)"\n')
            self.assertEqual(diagnostics.detect_distro(path), ("arch", "Linux $HOME $(id)"))

    def test_install_commands(self):
        cases = {
            "arch": ("sudo pacman -S --needed", "vulkan-icd-loader", "gst-libav", "pcsclite ccid acsccid", "acsccid"),
            "debian": ("sudo apt install", "libvulkan1", "gstreamer1.0-libav", "pcscd libccid libacsccid1", "libacsccid1"),
            "fedora": ("sudo dnf install", "vulkan-loader", "gstreamer1-plugin-openh264",
                       "pcsc-lite pcsc-lite-ccid pcsc-lite-acsccid", "pcsc-lite-acsccid"),
            "opensuse": ("sudo zypper install", "libvulkan1", "gstreamer-plugin-openh264",
                         "pcsc-lite pcsc-ccid pcsc-acsccid", "pcsc-acsccid"),
            "void": ("sudo xbps-install -S", "vulkan-loader", "gst-libav",
                     "pcsclite pcsc-ccid pcsc-acsccid", "pcsc-acsccid"),
        }
        for family, (cmd, vulkan, decoder, reader, acsccid) in cases.items():
            with self.subTest(family=family):
                for topic, packages in (("wine", "wine"), ("cabextract", "cabextract"),
                                        ("vulkan", vulkan), ("pcsc", reader), ("acsccid", acsccid)):
                    self.assertEqual(diagnostics.install_hint(family, topic), f"{cmd} {packages}")
                gst = diagnostics.install_hint(family, "gstreamer")
                self.assertTrue(gst.startswith(cmd + " "))
                for plugin in ("base", "good", "bad", decoder):
                    self.assertIn(plugin, gst)
                # WMA sound needs both of these.
                self.assertIn("ugly", gst)
                self.assertIn("libav", gst)
        for topic in ("wine", "vulkan", "gstreamer", "cabextract", "pcsc", "acsccid", "locale"):
            self.assertIn(topic, diagnostics.install_hint("unknown", topic).lower())
        # Its package is always there, so installing it again needs a different command.
        self.assertEqual(diagnostics.install_hint("arch", "locale"), "sudo pacman -S glibc")
        for family in cases:
            self.assertRegex(diagnostics.install_hint(family, "locale"), r"^sudo .*glibc|^sudo .*libc-bin$")


class ProbeTests(unittest.TestCase):
    def test_vulkan_driver_probe_only_trusts_clear_answers(self):
        for output, status in (("ok\n", "ok"), ("software\n", "software"), ("none\n", "none"),
                               ("", "unknown"), ("Traceback", "unknown")):
            with (self.subTest(output=output),
                  mock.patch("subprocess.run", return_value=sp.CompletedProcess([], 0, output)) as run):
                self.assertEqual(diagnostics.check_vulkan_driver(), status)
                self.assertGreater(run.call_args.kwargs["timeout"], 0)
        for err in (OSError("no python"), sp.TimeoutExpired("python", 10)):
            with self.subTest(err=err), mock.patch("subprocess.run", side_effect=err):
                self.assertEqual(diagnostics.check_vulkan_driver(), "unknown")

    def test_locale_probe_reads_what_programs_get(self):
        for output, found in (("UTF-8\n", True), ("ANSI_X3.4-1968\n", False)):
            with mock.patch("subprocess.run", return_value=sp.CompletedProcess([], 0, output)) as run:
                self.assertEqual(diagnostics.has_locale("C.UTF-8"), found)
                self.assertEqual(run.call_args.kwargs["env"]["LC_ALL"], "C.UTF-8")
        with mock.patch("subprocess.run", side_effect=FileNotFoundError):
            self.assertTrue(diagnostics.has_locale("C.UTF-8"))

    def test_vulkan_driver_package_matches_the_graphics_card(self):
        for vendors, topic in (((), None), (("0x1002",), "vulkan-amd"), (("0x8086",), "vulkan-intel"),
                               (("0x8086", "0x1002"), "vulkan-amd"), (("0x8086", "0x10de"), None)):
            with self.subTest(vendors=vendors), tempfile.TemporaryDirectory() as tmp:
                for i, vendor in enumerate(vendors):
                    device = Path(tmp) / f"card{i}/device"
                    device.mkdir(parents=True)
                    (device / "vendor").write_text(vendor + "\n")
                self.assertEqual(diagnostics.vulkan_driver_topic(Path(tmp)), topic)
        for family in ("arch", "debian", "fedora", "opensuse", "void"):
            for topic in ("vulkan-amd", "vulkan-intel", "xrandr", "wlr-randr"):
                self.assertTrue(diagnostics.install_hint(family, topic).startswith("sudo "))
        # Without a known package name there's no command to copy.
        self.assertNotIn("sudo", diagnostics.install_hint("debian", "kscreen-doctor"))
        checks = diagnostics.SetupChecklist("debian")
        checks.add("display", "Display control", "recommended", "", package="gdctl")
        self.assertNotIn("command", checks.items[0])

    def test_gstreamer_library_missing_or_init_failed(self):
        with mock.patch("subprocess.run", return_value=sp.CompletedProcess([], 2, "")) as run:
            self.assertEqual(diagnostics.check_gstreamer_h264(), (False, ["GStreamer (libgstreamer-1.0.so.0)"]))
            self.assertGreater(run.call_args.kwargs["timeout"], 0)
        with mock.patch("subprocess.run", return_value=sp.CompletedProcess([], 3, "")):
            self.assertEqual(diagnostics.check_gstreamer_h264(), (None, ["GStreamer check failed"]))

    def probe(self, elements, check=diagnostics.check_gstreamer_h264):
        def inspect(cmd, **kwargs):
            self.assertEqual(cmd[:3], [diagnostics.sys.executable, "-I", "-c"])
            self.assertGreater(kwargs["timeout"], 0)
            present = [name for name in cmd[4:] if name in elements]
            return sp.CompletedProcess(cmd, 0, "\n".join(present) + ("\n" if present else ""))

        with mock.patch("subprocess.run", side_effect=inspect):
            return check()

    def test_each_decoder_is_sufficient(self):
        for decoder in ("avdec_h264", "openh264dec", "vah264dec", "vaapih264dec", "nvh264dec"):
            with self.subTest(decoder=decoder):
                self.assertEqual(self.probe({"qtdemux", "h264parse", "uridecodebin", decoder}), (True, []))

    def test_core_elements_and_decoder_are_required(self):
        self.assertEqual(self.probe({"avdec_h264"}), (False, ["qtdemux", "h264parse", "uridecodebin"]))
        ok, missing = self.probe({"qtdemux", "h264parse", "uridecodebin"})
        self.assertFalse(ok)
        self.assertIn("H.264 decoder", missing[0])

    def test_wma_needs_a_demuxer_and_a_decoder(self):
        for pro, decoder, other, name in ((True, "avdec_wmapro", "avdec_wmav2", "WMA Pro"),
                                          (False, "avdec_wmav2", "avdec_wmapro", "WMA")):
            def probe(*elements):
                return self.probe(set(elements), lambda: diagnostics.check_gstreamer_wma(pro=pro))

            with self.subTest(name):
                self.assertEqual(probe("asfdemux", decoder), (True, []))
                self.assertEqual(probe(decoder), (False, ["asfdemux"]))
                self.assertEqual(probe("asfdemux", other), (False, [f"{name} decoder (e.g. {decoder})"]))

    def test_hung_gstreamer_probe_is_nonfatal(self):
        with mock.patch("subprocess.run", side_effect=sp.TimeoutExpired("python", 10)):
            self.assertEqual(diagnostics.check_gstreamer_h264(), (None, ["GStreamer check failed or timed out"]))


class ChecklistTests(unittest.TestCase):
    def test_summary_separates_required_steps_from_optional_improvements(self):
        checks = diagnostics.SetupChecklist("debian")
        checks.add("audio", "Audio", "ok", "Wine WASAPI")
        checks.add("card_reader", "Card reader", "optional", "For physical cards")
        self.assertEqual(checks.summary, "Ready to play")
        checks.add("dxvk", "DXVK", "recommended", "Install DXVK")
        self.assertEqual(checks.summary, "Ready to play · 1 improvement available")
        checks.add("directx", "DirectX", "recommended", "Install DirectX")
        self.assertEqual(checks.summary, "Ready to play · 2 improvements available")
        checks.add("spice_exe", "spice2x", "blocking", "Install spice2x")
        self.assertEqual(checks.summary, "You need spice2x to play.")
        checks.add("wine", "Wine", "blocking", "Install Wine")
        self.assertEqual(checks.summary, "2 steps left before you can play.")


class CardReaderTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(diagnostics, "_has_systemd", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    healthy = pcsc.PcscStatus(Path("/run/pcscd/pcscd.comm"), True, [], False)
    both = healthy._replace(pn533_conflict=True, socket_present=False)

    def test_checklist_only_offers_relevant_repairs(self):
        inactive = self.healthy._replace(socket_present=False)
        for sc, enabled, missing, status, action, package in (
            (self.healthy, True, False, "recommended", None, None),
            (self.healthy._replace(readers=["Reader"]), True, False, "ok", None, None),
            (inactive, True, True, "recommended", None, "pcsc"),
            (inactive, True, False, "recommended", "fix-card-reader", None),
            (self.both, False, False, "recommended", "fix-card-reader", None),
            (self.healthy._replace(acr122u_missing_acsccid=True), False, False, "recommended", None, "acsccid"),
        ):
            with self.subTest(sc=sc, enabled=enabled, missing=missing):
                checks = diagnostics.SetupChecklist("debian")
                checks.card_reader(sc, enabled, missing)
                item, = checks.items
                self.assertTrue(item["shared"])
                self.assertEqual(item["status"], status)
                self.assertEqual(item.get("action"), action)
                self.assertEqual(item.get("command"), diagnostics.install_hint("debian", package) if package else None)
                self.assertNotIn("-scard", item["detail"])
        # Without a reader turned on in spicecfg, or a driver conflict, there is nothing to show.
        checks = diagnostics.SetupChecklist("void")
        for sc, missing in ((inactive, True), (inactive, False), (self.healthy, False)):
            checks.card_reader(sc, False, missing)
        self.assertEqual(checks.items, [])
        with mock.patch.object(diagnostics, "_has_systemd", return_value=False):
            self.assertEqual(len(diagnostics.card_reader_fix_commands(self.both)), 2)  # Without systemctl.
            self.assertNotIn("systemctl", diagnostics.card_reader_admin(self.both)["undo"])
            conflict = diagnostics.SetupChecklist("void")
            conflict.card_reader(self.both, True, False)
            self.assertEqual(conflict.items[0]["action"], "fix-card-reader")
            checks.card_reader(inactive, True, False)
        self.assertIn("runit", checks.items[0]["detail"])
        self.assertNotIn("action", checks.items[0])

    def test_minimal_commands(self):
        self.assertEqual(diagnostics.card_reader_fix_commands(self.healthy), [])
        enable = diagnostics.card_reader_fix_commands(self.healthy._replace(socket_present=False))
        self.assertEqual(enable, ["systemctl enable --now pcscd.socket"])
        conflict = diagnostics.card_reader_fix_commands(self.healthy._replace(pn533_conflict=True))
        self.assertEqual(len(conflict), 2)
        self.assertIn("/etc/modprobe.d/blacklist-pn533.conf", conflict[0])
        for module in ("pn533", "pn533_usb", "nfc"):
            self.assertIn(f"blacklist {module}\\n", conflict[0])
        self.assertEqual(conflict[1], "modprobe -r pn533_usb pn533 nfc")
        self.assertEqual(diagnostics.card_reader_fix_commands(self.both), conflict + enable)

    @mock.patch.dict(os.environ, {"DISPLAY": ":0"}, clear=True)
    @mock.patch("shutil.which", return_value="/usr/bin/pkexec")
    @mock.patch("subprocess.run")
    def test_single_pkexec_and_no_op(self, run, which):
        self.assertEqual(diagnostics.apply_card_reader_fix(self.healthy),
                         (True, "PC/SC card reader setup already looks good."))
        run.assert_not_called()
        run.return_value.returncode = 0
        self.assertTrue(diagnostics.apply_card_reader_fix(self.both)[0])
        which.assert_called_once_with("pkexec")
        run.assert_called_once()
        script = "\n".join(diagnostics.card_reader_fix_commands(self.both))
        self.assertEqual(run.call_args.args[0], ["pkexec", "sh", "-eu", "-c", script])
        with mock.patch.object(diagnostics, "_has_systemd", return_value=False):
            run.reset_mock()
            ok, message = diagnostics.apply_card_reader_fix(self.healthy._replace(socket_present=False))
            self.assertFalse(ok)
            self.assertIn("pcscd", message)
            run.assert_not_called()
            ok, message = diagnostics.apply_card_reader_fix(self.both)
            self.assertTrue(ok)
            self.assertIn("pcscd", message)

    def test_pkexec_failure(self):
        with (
            mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0"}, clear=True),
            mock.patch("shutil.which", return_value="pkexec"),
            mock.patch("subprocess.run", return_value=sp.CompletedProcess([], 126, stderr="Cancelled")),
        ):
            ok, message = diagnostics.apply_card_reader_fix(self.both)
            self.assertFalse(ok)
            self.assertIn("Cancelled", message)

    def test_manual_commands_use_privileged_redirection(self):
        for env, pkexec in (({}, "pkexec"), ({"DISPLAY": ":0"}, None)):
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("shutil.which", return_value=pkexec),
                mock.patch("subprocess.run") as run,
            ):
                ok, message = diagnostics.apply_card_reader_fix(self.both)
                self.assertFalse(ok)
                run.assert_not_called()
                write, unload, enable = message.splitlines()[-3:]
                root_write = diagnostics.card_reader_fix_commands(self.both)[0]
                self.assertEqual(shlex.split(write), ["sudo", "sh", "-c", root_write])
                self.assertEqual(unload, "sudo modprobe -r pn533_usb pn533 nfc")
                self.assertEqual(enable, "sudo systemctl enable --now pcscd.socket")


class ReportingTests(unittest.TestCase):
    def test_support_report_sanitizes_check_and_log(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {
            "HOME": tmp, "XDG_CURRENT_DESKTOP": "KDE", "XDG_SESSION_TYPE": "wayland",
        }):
            path = Path(tmp) / "launcher.log"
            path.write_text(f"old line\n{tmp}/prefix\nlatest line\n")
            report = diagnostics.build_support_report(f"Game {tmp}/game", path,
                                                      diagnostics.DistroInfo("arch", "Arch Linux"))
            for text in ("Arch Linux", "KDE", "wayland", "Game ~/game", "~/launcher.log", "~/prefix\nlatest line"):
                self.assertIn(text, report)
            self.assertNotIn(tmp, report)
            self.assertIn("old line", report)

    def test_server_found_early_in_the_log_is_hidden_everywhere(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "launcher.log"
            path.write_text("services : http://play.example.test:8083/x\n" + "line\n" * 99 + "connect(play.example.test:80)\n")
            setup, saved = diagnostics.support_sections("Server play.example.test", path)
            self.assertNotIn("example", setup + saved)
            self.assertIn("connect([hidden]:80)", saved)

    def test_missing_and_huge_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "launcher.log"
            self.assertIn("check report", diagnostics.build_support_report("check report", path))
            path.write_bytes(b"options\n" + b"early\n" * 40 + b"halfway\n" + b"late\n" * 40 + b"last \xff")
            self.assertIn("halfway", diagnostics.build_support_report("check report", path))
            with mock.patch.object(logs, "FULL_SIZE", 200):
                report = diagnostics.build_support_report("check report", path)
            self.assertNotIn("halfway", report)
            self.assertIn("options\nearly\n", report)
            self.assertIn("early\n\n[The middle", report)
            self.assertIn("late\nlast", report)
            # The address is only complete in the part that's left out.
            path.write_bytes(b"early\n" * 40 + b"http://play.example.test/x\n" + b"late\n" * 40 + b"no play.example.test\n")
            with mock.patch.object(logs, "FULL_SIZE", 200):
                self.assertIn("no [hidden]", diagnostics.build_support_report("check report", path))
                path.write_bytes(b"x" * 300)
                self.assertEqual(logs.read_full(path).count("x"), 200)

    def test_advice_against_dxvk_is_left_out(self):
        start, end = "  game version: LDJ\n\n", "  unsure what to do next?\n    * update to the latest version\n"
        advice = "  dxvk detected\n      Vulkan-based renderer may cause issues\n      only use it if necessary\n"
        self.assertEqual(logs.without_dxvk_advice(start + advice + "\n" + end), start + end)
        self.assertEqual(logs.without_dxvk_advice(advice + "  another problem\n      try this\n"),
                         "  another problem\n      try this\n")
        other = "I:graphics::d3d9: DXVK detected\n" + start + end
        self.assertEqual(logs.without_dxvk_advice(other), other)

    def test_dialog_suppressed_on_tty_or_without_display(self):
        for env, tty in (({"DISPLAY": ":0"}, True), ({"WAYLAND_DISPLAY": "wayland-0"}, True), ({}, False)):
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("sys.stderr.isatty", return_value=tty),
                mock.patch("shutil.which", return_value="kdialog"),
                mock.patch("subprocess.run") as run,
            ):
                self.assertFalse(diagnostics.show_error_dialog("Title", "Failed"))
                run.assert_not_called()

    @mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0"}, clear=True)
    @mock.patch("sys.stderr.isatty", return_value=False)
    def test_desktop_dialog_backends(self, _tty):
        for backend in ("kdialog", "zenity", None):
            with (
                mock.patch("shutil.which", side_effect=lambda exe: exe if exe == backend else None),
                mock.patch("subprocess.run", return_value=sp.CompletedProcess([], 0)) as run,
            ):
                shown = diagnostics.show_error_dialog("Title", "Failed", Path("/example path/launcher.log"))
                self.assertEqual(shown, bool(backend))
                if backend:
                    cmd = run.call_args.args[0]
                    self.assertEqual(cmd[:2], [backend, "--error"])
                    self.assertIn("Title", cmd)
                    self.assertIn("Failed", " ".join(cmd))
                    self.assertIn("/example path/launcher.log", " ".join(cmd))
                else:
                    run.assert_not_called()


class IidxModeTests(unittest.TestCase):
    LDJ = "[2026/01/01 00:00:00] W:iidx: game is using LDJ I/O but spice TDJ mode is turned on! enable Force TDJ I/O patch\n"
    TDJ = "[2026/01/01 00:00:00] W:iidx: game is using TDJ I/O but spice TDJ mode is turned off! turn on -iidxtdj\n"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "launcher.log"

    def test_only_mismatches_are_reported(self):
        self.assertEqual(diagnostics.iidx_mode_problem(self.path), "")
        for text in ("", "Launching: spice64.exe -iidxtdj\n", "M:iidx: i/o mode validation passed\n"):
            self.path.write_text(text)
            self.assertEqual(diagnostics.iidx_mode_problem(self.path), "")
        for line, patch in ((self.LDJ, "Force TDJ Mode patch"), (self.TDJ, "Force LDJ Mode patch")):
            self.path.write_text("I:launcher: started\n" * 5000 + line + "later\n" * 500)
            self.assertIn(patch, diagnostics.iidx_mode_problem(self.path))

    def test_warning_goes_to_the_terminal_or_a_notification(self):
        for env, tty, notified in (({"DISPLAY": ":0"}, True, False), ({"DISPLAY": ":0"}, False, True), ({}, False, False)):
            with (
                self.subTest(env=env, tty=tty),
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("sys.stderr") as stderr,
                mock.patch("shutil.which", return_value="notify-send"),
                mock.patch("subprocess.run") as run,
            ):
                stderr.isatty.return_value = tty
                diagnostics.show_warning("Wrong mode")
                self.assertIn("Wrong mode", stderr.write.call_args_list[0].args[0])
                self.assertEqual(run.called, notified)


DIRECTX = {lib: Path(f"{lib}.dll") for lib in directx.LIBS}


class LauncherDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"HOME": tmp.name}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.root = Path(tmp.name)
        self.folder = self.root / "game"
        self.folder.mkdir()
        (self.folder / "spice64.exe").touch()
        self.info = game.GameInfo("LDJ", "A", "LDJ", self.folder, {"iidxtdj": ""}, "")
        self.reader = pcsc.PcscStatus(Path("/run/pcscd/pcscd.comm"), True, [], False)
        self.distro = diagnostics.DistroInfo("debian", "Debian")
        find_dxvk = mock.patch.object(cli.runtime_setup, "find_dxvk", return_value=(Path("d3d9.dll"), "runtime"))
        self.find_dxvk = find_dxvk.start()
        self.addCleanup(find_dxvk.stop)

    def check_setup(self, found, tools=(), video=None, vulkan=True, *, gui=False, opts=None,
                    driver="ok", monitors=None, pipewire=True, exe="spice64.exe", locale=True, wma=None):
        with (
            mock.patch.object(diagnostics, "detect_distro", return_value=self.distro),
            mock.patch.object(diagnostics, "check_gstreamer_h264", return_value=video or (True, [])),
            mock.patch.object(diagnostics, "check_gstreamer_wma", return_value=wma or (True, [])) as self.wma,
            mock.patch.object(directx, "available", return_value=found),
            mock.patch.object(pcsc, "inspect", return_value=self.reader),
            mock.patch.object(cli, "_has_lib", return_value=vulkan),
            mock.patch.object(diagnostics, "check_vulkan_driver", return_value=driver),
            mock.patch.object(diagnostics, "has_locale", return_value=locale),
            mock.patch.object(cli.audio, "pipewire_available", return_value=pipewire),
            mock.patch.object(cli, "_wine_version", return_value="wine-10.0"),
            mock.patch("shutil.which", side_effect=lambda exe: exe if exe in tools else None),
        ):
            check = cli.inspect_setup if gui else cli.check_setup
            return check(self.folder, exe, self.root / "runtime", self.root / "state",
                         self.info, "wine", self.root / "prefix", "test", monitors or {}, opts or {}, {})

    def test_video_games_block_setup_without_gstreamer(self):
        missing = (False, ["h264parse"])
        for model in cli.VIDEO_MODELS:
            with self.subTest(model=model):
                self.info = self.info._replace(model=model, profile=None, options={})
                _, ok, checks = self.check_setup(DIRECTX, tools=("wine",), gui=True, video=missing)
                self.assertFalse(ok)
                item = next(i for i in checks.items if i["id"] == "gstreamer")
                self.assertEqual(item["status"], "blocking")
                self.assertIn("crash", item["detail"])
                self.assertIn("Missing h264parse.", item["detail"])
        self.info = self.info._replace(model="KFC", profile=None, options={})
        for family in ("arch", "debian", "fedora", "opensuse", "void"):
            self.distro = diagnostics.DistroInfo(family, family)
            _, ok, checks = self.check_setup(DIRECTX, tools=("wine",), gui=True, video=missing)
            self.assertFalse(ok)
            item = next(i for i in checks.items if i["id"] == "gstreamer")
            self.assertEqual(item["status"], "blocking")
            self.assertEqual(item["command"], diagnostics.install_hint(family, "gstreamer"))
        report, ok = self.check_setup(DIRECTX, tools=("wine",), video=missing)
        self.assertFalse(ok)
        self.assertIn("Fix   Install GStreamer", report)
        # A check that didn't finish doesn't mean anything is missing, so it never keeps anyone from playing.
        report, ok, checks = self.check_setup(DIRECTX, tools=("wine",), gui=True,
                                              video=(None, ["GStreamer check failed or timed out"]))
        self.assertTrue(ok)
        self.assertIn("Video (H.264)     unknown (GStreamer check failed or timed out)", report)
        item = next(i for i in checks.items if i["id"] == "gstreamer")
        self.assertEqual(item["status"], "recommended")
        detail = item["detail"]
        self.assertIn("(GStreamer check failed or timed out.)", detail)
        self.assertNotIn("Missing", detail)
        # spicecfg, 32-bit games, and non-video games keep GStreamer optional.
        for model, options, exe in (
            ("KFC", {"cfg": ""}, "spice64.exe"),
            ("LDJ", {}, "spice.exe"),
            ("L44", {}, "spice.exe"),
            ("M39", {}, "spice64.exe"),
            ("PAN", {}, "spice64.exe"),
        ):
            with self.subTest(optional=(model, options, exe)):
                (self.folder / exe).touch()
                self.info = self.info._replace(model=model, profile=None, options=options)
                _, _, checks = self.check_setup(DIRECTX, tools=("wine",), gui=True, video=missing, exe=exe)
                self.assertEqual(next(i for i in checks.items if i["id"] == "gstreamer")["status"], "recommended")

    def test_games_with_wma_sound_need_its_plugins(self):
        missing = (False, ["asfdemux"])
        plugin = self.root / "runtime/plugins/SpiceWMA.dll"
        plugin.parent.mkdir(parents=True)
        plugin.touch()
        (self.folder / "spice.exe").touch()

        def check(model, options=None, opts=None, exe="spice64.exe", wma=missing):
            self.info = self.info._replace(model=model, profile=None, options=options or {})
            report, ok, checks = self.check_setup(DIRECTX, tools=("wine",), gui=True, wma=wma, opts=opts, exe=exe)
            return report, ok, next((item for item in checks.items if item["id"] == "wma"), None)

        for model in ("KFC", "REC"):
            with self.subTest(model=model):
                report, ok, item = check(model)
                self.assertFalse(ok)
                self.assertEqual(item["status"], "blocking")
                self.assertTrue(item["shared"])
                self.assertIn("silent", item["detail"])
                self.assertIn("Missing asfdemux.", item["detail"])
                self.assertEqual(item["command"], diagnostics.install_hint("debian", "gstreamer"))
                self.assertIn("Sound (WMA)       missing asfdemux", report)
                self.assertEqual(check(model, wma=(True, []))[2]["status"], "ok")
                self.wma.assert_called_once_with(pro=True)
        self.assertEqual(check("KFC", exe="spice.exe")[2]["status"], "recommended")
        _, ok, item = check("KFC", wma=(None, ["GStreamer check failed"]))
        self.assertTrue(ok)
        self.assertEqual(item["status"], "recommended")
        self.assertIn("(GStreamer check failed.)", item["detail"])
        # Their packages can't decode WMA Pro, so the command isn't enough and Play can't wait for it.
        for family, source in (("fedora", "RPM Fusion"), ("opensuse", "Packman")):
            self.distro = diagnostics.DistroInfo(family, family)
            _, ok, item = check("KFC")
            self.assertTrue(ok)
            self.assertEqual(item["status"], "recommended")
            self.assertIn(source, item["detail"])
            self.assertNotIn(source, check("LDJ", opts={"wine-keysounds": True})[2]["detail"])
        self.distro = diagnostics.DistroInfo("debian", "Debian")
        # Spice2Tux decodes these itself, unless that's turned off or missing.
        self.assertIsNone(check("LDJ")[2])
        self.assertEqual(check("LDJ", opts={"wine-keysounds": True})[2]["status"], "recommended")
        self.wma.assert_called_once_with(pro=False)
        self.assertEqual(check("LDJ", {"audiohookdisable": ""})[2]["status"], "recommended")
        self.assertIsNone(check("LDJ", opts={"wine-keysounds": True}, exe="spice.exe")[2])
        plugin.unlink()
        self.assertEqual(check("LDJ")[2]["status"], "recommended")
        self.assertIsNone(check("KFC", {"cfg": ""})[2])
        self.assertIsNone(check("M39")[2])

    def test_launch_scripts_are_only_listed_when_set(self):
        report, _, checks = self.check_setup({}, gui=True)
        self.assertNotIn("script", report)
        self.assertFalse({"pre_launch", "post_exit"} & {item["id"] for item in checks.items})
        script = self.root / "my script"
        script.touch()
        opts = {"pre-launch": str(script), "post-exit": str(self.root / "nope")}
        report, ok, checks = self.check_setup({}, gui=True, opts=opts)
        self.assertFalse(ok)
        self.assertIn(f"Pre-launch script {script}\n", report)
        self.assertIn(f"Post-exit script  {self.root / 'nope'}\n", report)
        items = {item["id"]: item for item in checks.items}
        self.assertEqual((items["pre_launch"]["label"], items["pre_launch"]["status"]), ("Pre-launch script", "blocking"))
        self.assertIn(f"chmod +x '{script}'", items["pre_launch"]["detail"])
        self.assertEqual((items["post_exit"]["label"], items["post_exit"]["status"]), ("Post-exit script", "blocking"))
        self.assertIn("Fix   Can't find the post-exit script", self.check_setup({}, opts=opts)[0])
        script.chmod(0o755)
        report, _, checks = self.check_setup({}, gui=True, opts={"pre-launch": str(script)})
        self.assertIn(f"Pre-launch script {script}\n", report)
        self.assertNotIn("pre_launch", {item["id"] for item in checks.items})

    def test_blocking_checks_take_priority_and_packages_are_copyable(self):
        (self.folder / "spice64.exe").unlink()
        report, ok, checks = self.check_setup({}, video=(False, ["h264parse"]), vulkan=False, gui=True)
        self.assertFalse(ok)
        self.assertEqual(checks.status, "blocking")
        self.assertNotRegex(report + checks.summary, r"--\w|-iidxtdj|-scard")
        items = {item["id"]: item for item in checks.items}
        self.assertEqual(len(items), len(checks.items))
        self.assertEqual({key for key, item in items.items() if item["status"] == "blocking"},
                         {"spice_exe", "wine", "vulkan", "gstreamer", "directx"})
        self.assertFalse(items["spice_exe"]["shared"])
        for text in ("DLL", "modules", "spice64.exe"):
            self.assertIn(text, items["spice_exe"]["detail"])
        self.assertNotIn("action", items["spice_exe"])
        for key, package in (("wine", "wine"), ("vulkan", "vulkan"), ("gstreamer", "gstreamer"),
                             ("directx", "cabextract")):
            self.assertTrue(items[key]["shared"])
            self.assertEqual(items[key]["command"], diagnostics.install_hint("debian", package))
            self.assertNotIn("action", items[key])
        self.assertEqual(items["gstreamer"]["status"], "blocking")
        self.assertEqual(items["audio"]["status"], "ok")
        for item in checks.items:
            self.assertTrue(item["label"] and item["detail"])
            self.assertNotRegex(item["detail"], r"--\w|-iidxtdj|-scard")

    def test_missing_locale_is_recommended(self):
        def check(locale):
            _, ok, checks = self.check_setup(DIRECTX, tools=("wine",), gui=True, locale=locale)
            return ok, next(item for item in checks.items if item["id"] == "locale")

        ok, item = check(True)
        self.assertEqual((ok, item["status"], item["shared"]), (True, "ok", True))
        self.assertNotIn("command", item)
        ok, item = check(False)
        self.assertEqual((ok, item["status"], item["command"]),
                         (True, "recommended", "sudo apt install --reinstall libc-bin"))

    def test_spice2x_install_only_for_missing_detected_executable(self):
        def spice_item():
            report, _, checks = self.check_setup(DIRECTX, tools=("wine",), gui=True)
            self.assertNotIn("--install-spice2x", report)
            self.assertNotIn("--exe", report)
            return next(item for item in checks.items if item["id"] == "spice_exe")

        ready = spice_item()
        self.assertEqual(ready["status"], "ok")
        self.assertEqual(ready["detail"], "spice64.exe is in the game folder.")
        self.assertNotIn("action", ready)
        data = game.DetectedGameData("bm2dx.dll", self.folder / "bm2dx.dll", self.folder,
                                     "x64", "spice64.exe", "beatmania IIDX")
        with mock.patch.object(game, "detect_game_data", return_value=data):
            ready = spice_item()
            self.assertEqual((ready["status"], ready["action"], ready["action_label"]),
                             ("ok", "install-spice2x", "Change version"))
        (self.folder / "spice64.exe").unlink()
        for arch, exe in (("x64", "spice64.exe"), ("x86", "spice.exe")):
            data = game.DetectedGameData("bm2dx.dll", self.folder / "bm2dx.dll", self.folder,
                                         arch, exe, "beatmania IIDX")
            with self.subTest(arch=arch), mock.patch.object(game, "detect_game_data", return_value=data):
                missing = spice_item()
                self.assertEqual(missing["status"], "blocking")
                self.assertFalse(missing["shared"])
                self.assertEqual(missing["action"], "install-spice2x")
                self.assertEqual(missing["action_label"], "Install spice2x")
                self.assertIn(f"beatmania IIDX ({arch})", missing["detail"])
                self.assertIn(exe, missing["detail"])
                if arch == "x86":
                    (self.folder / exe).touch()
                    mismatch = spice_item()
                    self.assertEqual(mismatch["status"], "blocking")
                    self.assertIn("spice.exe", mismatch["detail"])
                    self.assertIn("beatmania IIDX (x86)", mismatch["detail"])
                    self.assertNotIn("action", mismatch)

    def test_old_spice2x_blocks_play_only_with_a_card_reader(self):
        data = game.DetectedGameData("bm2dx.dll", self.folder / "bm2dx.dll", self.folder,
                                     "x64", "spice64.exe", "beatmania IIDX")

        def check():
            with mock.patch.object(game, "detect_game_data", return_value=data):
                _, ok, checks = self.check_setup(DIRECTX, tools=("wine",), gui=True)
            return ok, next(item for item in checks.items if item["id"] == "spice_exe")

        self.assertEqual(check()[1]["status"], "ok")
        self.info = self.info._replace(options={"scard": None})
        ok, item = check()
        self.assertFalse(ok)
        self.assertEqual((item["status"], item["action"], item["action_label"]),
                         ("blocking", "install-spice2x", "Update spice2x"))
        self.assertIn("26-12-21", item["label"])
        # Installing can't replace a renamed executable or one for unrecognized game data.
        for data in (None, data._replace(spice_exe="spice.exe")):
            ok, item = check()
            self.assertFalse(ok)
            self.assertNotIn("action", item)
            self.assertIn("Replace spice64.exe", item["detail"])
        (self.folder / "spice64.exe").write_bytes(b"MZ wine_get_version")
        self.assertEqual(check()[1]["status"], "ok")

    def test_newer_spice2x_is_recommended(self):
        data = game.DetectedGameData("bm2dx.dll", self.folder / "bm2dx.dll", self.folder,
                                     "x64", "spice64.exe", "beatmania IIDX")
        newer = cli.runtime_setup.Spice2xRelease("prerelease", "26-12-28", "", "")

        def check(gui=True):
            with (mock.patch.object(game, "detect_game_data", return_value=data),
                  mock.patch.object(cli.runtime_setup, "newer_spice2x", return_value=newer)):
                return self.check_setup(DIRECTX, tools=("wine",), gui=gui)

        _, ok, checks = check()
        item = next(item for item in checks.items if item["id"] == "spice_exe")
        self.assertTrue(ok)
        self.assertEqual((item["status"], item["action"], item["action_label"], item["update"]),
                         ("recommended", "install-spice2x", "Update spice2x", "prerelease"))
        self.assertIn("26-12-28 is out", item["detail"])
        self.assertIn("--spice2x-channel prerelease", check(gui=False)[0])
        # A version that can't run comes first, and a renamed one can't be updated.
        self.info = self.info._replace(options={"scard": None})
        item = next(item for item in check()[2].items if item["id"] == "spice_exe")
        self.assertEqual(item["status"], "blocking")
        self.assertNotIn("update", item)
        self.info = self.info._replace(options={})
        data = data._replace(spice_exe="spice.exe")
        self.assertEqual(next(item for item in check()[2].items if item["id"] == "spice_exe")["status"], "ok")

    def test_dxvk_can_be_updated_and_switched_back(self):
        def check(version, newest, previous=(False, ""), source="runtime", wine=(10, 1)):
            self.find_dxvk.return_value = (Path("d3d9.dll"), source)
            with (mock.patch.object(cli.runtime_setup, "dxvk_version", return_value=version),
                  mock.patch.object(cli.runtime_setup, "previous_dxvk", return_value=previous),
                  mock.patch.object(cli.updates, "dxvk_release", return_value=newest),
                  mock.patch.object(cli.runtime_setup, "parse_wine_version", return_value=wine)):
                item = {i["id"]: i for i in self.check_setup({}, ("wine",), gui=True)[2].items}["dxvk"]
            return item["status"], item.get("action"), item.get("action_label"), item["detail"]

        for source in ("runtime", "Proton/Lutris cache"):
            status, action, label, detail = check("3.2", "3.2.1", source=source)
            self.assertEqual((status, action, label), ("recommended", "install-dxvk", "Update DXVK"))
            self.assertIn("Version 3.2.1 is out, and you have 3.2.", detail)
        for args in (("3.2.1", "3.2.1"), ("3.2.1", ""), ("", "3.2.1"), ("3.2", "3.2.1", (False, ""), "game folder"),
                     ("3.2", "3.2.1", (False, ""), "Wine prefix"), ("2.7.1", "3.2.1", (False, ""), "runtime", (9, 0))):
            with self.subTest(args=args):
                self.assertEqual(check(*args)[:2], ("ok", None))
        self.assertEqual(check("3.2.1-11-gabc", "", source="Proton/Lutris cache")[3],
                         "Version 3.2.1. Provided by Proton or Lutris.")
        for version, previous, label in (("3.2.1", "3.1", "Go Back to 3.1"), ("3.1", "3.2.1", "Use 3.2.1 Again"),
                                         ("3.2.1", "", "Go Back"), ("3.2.1", "3.2.1-11-gabc", "Go Back")):
            with self.subTest(label=label):
                self.assertEqual(check(version, "3.2.1", (True, previous))[:3], ("ok", "switch-dxvk", label))
        self.assertIn("You went back from 3.2.1.", check("3.1", "3.2.1", (True, "3.2.1"))[3])
        self.assertEqual(check("3.1", "3.3", (True, "3.2.1"))[1], "install-dxvk")
        # A 32-bit game can still use Proton's, but the player already left this version.
        self.assertEqual(check("3.1", "3.2.1", (True, "3.2.1"), "Proton/Lutris cache")[:2], ("ok", None))
        self.assertEqual(check("3.1", "", (True, "3.0"), "game folder")[1], None)

    def test_missing_graphics_driver_blocks_games_that_use_dxvk(self):
        def check(driver, dxvk=None, topic="vulkan-amd"):
            with (mock.patch.object(cli.runtime_setup, "find_dxvk", return_value=(dxvk, "runtime")),
                  mock.patch.object(diagnostics, "vulkan_driver_topic", return_value=topic)):
                _, ok, checks = self.check_setup(DIRECTX, tools=("wine",), gui=True, driver=driver)
            return ok, next(item for item in checks.items if item["id"] == "vulkan")

        ok, item = check("none", Path("d3d9.dll"))
        self.assertEqual((ok, item["status"], item["command"]),
                         (False, "blocking", "sudo apt install mesa-vulkan-drivers"))
        self.assertNotIn("command", check("none", Path("d3d9.dll"), topic=None)[1])
        self.assertEqual(check("none")[1]["status"], "blocking")
        ok, item = check("software", Path("d3d9.dll"))
        self.assertEqual((ok, item["status"]), (True, "recommended"))
        # Other games can still use Wine's OpenGL renderer.
        with mock.patch.object(self, "info", self.info._replace(model="J44", profile=None)):
            ok, item = check("none")
            self.assertEqual((ok, item["status"]), (True, "recommended"))
        for driver in ("ok", "unknown"):
            ok, item = check(driver, Path("d3d9.dll"))
            self.assertEqual((ok, item["status"]), (True, "ok"))

    def test_dxvk_and_directx_are_required_only_where_games_need_them(self):
        self.find_dxvk.return_value = (None, "")

        def check(model, arch=None, exe="spice64.exe"):
            self.info = self.info._replace(model=model, profile=None, options={})
            data = arch and game.DetectedGameData("game.dll", self.folder / "game.dll", self.folder, arch, exe, "Game")
            with mock.patch.object(game, "detect_game_data", return_value=data):
                _, _, checks = self.check_setup({}, tools=("wine", "bsdtar"), gui=True, exe=exe)
                report, ok = self.check_setup({}, tools=("wine", "bsdtar"), exe=exe)
            items = {item["id"]: item for item in checks.items}
            self.assertEqual(items["dxvk"]["action"], "install-dxvk")
            fixes = " ".join(line for line in report.splitlines() if line.startswith("Fix "))
            for item, flag in (("dxvk", "--install-dxvk"), ("directx", "--install-directx")):
                self.assertEqual(flag in fixes, items.get(item, {}).get("status") == "blocking")
            return items["dxvk"]["status"], items.get("directx", {}).get("status")

        for arch in (None, "x64"):
            self.assertEqual(check("LDJ", arch), ("blocking", "blocking"))
            self.assertEqual(check("KFC", arch), ("blocking", "blocking"))
            self.assertEqual(check("M39", arch), ("blocking", None))
            self.assertEqual(check("PAN", arch), ("blocking", "blocking"))
            self.assertEqual(check("REC", arch), ("blocking", None))
            self.assertEqual(check("J44", arch), ("recommended", None))
        # Older 32-bit versions are not known to need them, so they stay optional.
        self.assertEqual(check("LDJ", "x86", "spice.exe"), ("recommended", "recommended"))

    def test_lav_filters_are_required_for_32_bit_iidx_only(self):
        def check(model, arch="x86", exe="spice.exe"):
            (self.folder / exe).touch()
            self.info = self.info._replace(model=model, profile=None, options={})
            data = game.DetectedGameData("game.dll", self.folder / "game.dll", self.folder, arch, exe, "Game")
            with mock.patch.object(game, "detect_game_data", return_value=data):
                _, ok, checks = self.check_setup(DIRECTX, tools=("wine", "bsdtar"), gui=True, exe=exe)
                report, cli_ok = self.check_setup(DIRECTX, tools=("wine", "bsdtar"), exe=exe)
            item = next((item for item in checks.items if item["id"] == "lavfilters"), {})
            return ok, cli_ok, item.get("status"), item.get("action"), "--install-lavfilters" in report

        for model in ("LDJ", "JDZ", "KDZ"):
            self.assertEqual(check(model), (False, False, "blocking", "install-lavfilters", True))
            with mock.patch.object(cli.lavfilters, "find", return_value=self.folder / "lavfilters"):
                self.assertEqual(check(model), (True, True, "ok", None, False))
        self.assertEqual(check("L44"), (True, True, None, None, False))
        self.assertEqual(check("LDJ", "x64", "spice64.exe"), (True, True, None, None, False))

    def test_ujk_needs_dxvk_and_the_dll_wine_lacks(self):
        self.info = game.GameInfo("UJK", "A", None, self.folder / "modules", {}, "")

        def check():
            _, ok, checks = self.check_setup({}, tools=("wine",), gui=True)
            items = {item["id"]: item["status"] for item in checks.items}
            return ok, items["dxvk"], items.get("d3d10warp")

        self.assertEqual(check(), (False, "ok", "blocking"))
        self.assertEqual(self.find_dxvk.call_args.args[2], "d3d11.dll")
        plugin = self.root / "runtime/plugins/d3d10warp.dll"
        plugin.parent.mkdir(parents=True)
        plugin.touch()
        self.assertEqual(check(), (True, "ok", None))
        self.find_dxvk.return_value = (None, "")
        self.assertEqual(check(), (False, "blocking", None))

    def test_xif_uses_direct3d_11_and_needs_its_plugin(self):
        self.info = game.GameInfo("XIF", "A", None, self.folder / "modules", {}, "")

        def check():
            _, ok, checks = self.check_setup({}, tools=("wine",), gui=True)
            items = {item["id"]: item["status"] for item in checks.items}
            return ok, items.get("xif"), items.get("d3d10warp")

        self.assertEqual(check(), (False, "blocking", None))
        self.assertEqual(self.find_dxvk.call_args.args[2], "d3d11.dll")
        plugin = self.root / "runtime/plugins/SpiceXIF.dll"
        plugin.parent.mkdir(parents=True)
        plugin.touch()
        self.assertEqual(check(), (True, None, None))

    def test_check_reports_matching_dsdmo_for_each_architecture(self):
        (self.folder / "spice.exe").touch()
        dsdmo64 = self.root / "runtime/plugins/dsdmo.dll"
        dsdmo64.parent.mkdir(parents=True)
        dsdmo64.touch()

        with mock.patch.object(cli.config, "bundled_runtime_dir", return_value=self.root / "bundled"):
            report, _ = self.check_setup(DIRECTX, tools=("wine",), exe="spice64.exe")
            self.assertIn(f"DirectSound FX    {dsdmo64} (prefix-linked)", report)

            report, _ = self.check_setup(DIRECTX, tools=("wine",), exe="spice.exe")
            self.assertIn("DirectSound FX    Wine built-in", report)

            dsdmo32 = self.root / "runtime/plugins/x32/dsdmo.dll"
            dsdmo32.parent.mkdir(parents=True)
            dsdmo32.touch()

            report, _ = self.check_setup(DIRECTX, tools=("wine",), exe="spice.exe")
            self.assertIn(f"DirectSound FX    {dsdmo32} (prefix-linked)", report)

            report, _ = self.check_setup(DIRECTX, tools=("wine",), exe="spice.exe", opts={"wine-effects": True})
            self.assertIn("DirectSound FX    Wine built-in", report)

            for model in ("JDZ", "KDZ"):
                with self.subTest(model=model), mock.patch.object(
                    self, "info", self.info._replace(model=model, profile=None, options={})
                ):
                    report, _ = self.check_setup({}, tools=("wine",), exe="spice.exe")
                    self.assertIn(f"DirectSound FX    {dsdmo32} (prefix-linked)", report)
                    self.assertNotIn("NVIDIA stubs", report)

                    report, _ = self.check_setup({}, tools=("wine",), exe="spice.exe", opts={"wine-effects": True})
                    self.assertIn("DirectSound FX    Wine built-in", report)

            with mock.patch.object(self, "info", self.info._replace(model="M39", profile="M39", options={})):
                report, _ = self.check_setup({}, tools=("wine",), exe="spice64.exe")
                self.assertNotIn("DirectSound FX", report)

    def test_64_bit_mdx_needs_a_sound_engine_it_can_load(self):
        def machine(value):
            return b"MZ".ljust(0x3C, b"\0") + (64).to_bytes(4, "little") + b"PE\0\0" + value.to_bytes(2, "little")

        x64, x86 = machine(0x8664), machine(0x014C)
        self.info = game.GameInfo("MDX", "A", None, self.folder / "modules", {}, "")
        com = self.folder / "com/xactengine2_10.dll"
        com.parent.mkdir()

        def check(found, tools=("wine",), exe="spice64.exe"):
            (self.folder / exe).touch()
            _, ok, checks = self.check_setup(found, tools=tools, gui=True, exe=exe)
            item = next((item for item in checks.items if item["id"] == "directx"), {})
            return ok, item.get("status"), item.get("action"), item.get("command")

        cab, dll = ({"xactengine2_10": Path(name)} for name in ("xact.cab", "xactengine2_10.dll"))
        for data in (None, x86):
            if data:
                com.write_bytes(data)
            with self.subTest(com=data):
                self.assertEqual(check({}), (False, "blocking", "install-directx", None))
                self.assertEqual(check(cab), (False, "blocking", None, "sudo apt install cabextract"))
                self.assertEqual(check(cab, ("wine", "bsdtar")), (True, "ok", None, None))
                self.assertEqual(check(dll), (True, "ok", None, None))
        self.assertIn("--install-directx", self.check_setup({}, tools=("wine",))[0])
        self.assertIsNone(check({}, exe="spice.exe")[1])
        with mock.patch.object(cli.runtime_setup, "native_dll", return_value=com):
            self.assertIsNone(check({})[1])
        com.write_bytes(x64)
        self.assertIsNone(check({})[1])

    def test_rec_needs_its_plugin(self):
        self.info = game.GameInfo("REC", "A", None, self.folder / "modules", {}, "")
        plugin = self.root / "runtime/plugins/SpiceREC.dll"
        for installed in (False, True):
            if installed:
                plugin.parent.mkdir(parents=True)
                plugin.touch()
            with mock.patch.object(cli.config, "install_root", return_value=self.root):
                _, ok, checks = self.check_setup({}, tools=("wine",), gui=True)
            self.assertEqual((ok, "rec" not in {item["id"] for item in checks.items}), (installed, installed))

    def test_dxvk_and_directx_already_in_the_wine_prefix_count(self):
        self.find_dxvk.return_value = (None, "")
        cabs = {lib: Path(cab) for lib, (cab, _, _) in directx.LIBS.items()}
        with mock.patch.object(cli.runtime_setup, "native_dll", side_effect=lambda prefix, name, *_, **__: prefix / name):
            for found in ({}, cabs):
                _, ok, checks = self.check_setup(found, tools=("wine",), gui=True)
                items = {item["id"]: item["status"] for item in checks.items}
                self.assertEqual((ok, items["dxvk"], items["directx"]), (True, "ok", "ok"))

    def test_audio_reports_missing_pipewire_instead_of_the_bridge(self):
        def check(running, opts=None):
            with (mock.patch.object(cli.audio, "find_pipewire_daemon", return_value=Path("daemon")),
                  mock.patch.object(cli.audio, "find_asio_dll", return_value=Path("asio.dll"))):
                _, ok, checks = self.check_setup(DIRECTX, tools=("wine",), gui=True, opts=opts, pipewire=running)
            self.assertTrue(ok)
            return next(item for item in checks.items if item["id"] == "audio")

        self.assertEqual((check(True)["status"], check(True)["detail"]), ("ok", "PipeWire ASIO bridge"))
        self.assertEqual(check(False)["status"], "recommended")
        self.assertIn("PipeWire isn’t running", check(False)["detail"])
        self.assertEqual(check(False, {"audio": "wasapi"})["status"], "ok")
        self.info = game.GameInfo("J44", "A", None, self.folder, {}, "")
        self.assertEqual((check(False)["status"], check(True)["detail"]), ("ok", "Wine WASAPI"))

    def test_display_tool_is_recommended_only_when_the_game_needs_it(self):
        def check(desktop, hz=165.0, opts=None, tools=("wine",), **options):
            self.info = self.info._replace(options={"iidxtdj": "", **options})
            monitors = {"DP-1": display.Monitor(1920, 1080, 0, 0, hz)}
            env = {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0", "XDG_CURRENT_DESKTOP": desktop}
            if desktop == "X11":
                del env["WAYLAND_DISPLAY"]
            with mock.patch.dict(os.environ, env):
                _, ok, checks = self.check_setup(DIRECTX, tools=tools, gui=True, opts=opts, monitors=monitors)
            self.assertTrue(ok)
            return next((item for item in checks.items if item["id"] == "display"), None)

        for desktop, tool, command in (("KDE", "kscreen-doctor", None), ("sway", "wlr-randr", "wlr-randr"),
                                       ("X11", "xrandr", "x11-xserver-utils")):
            with self.subTest(desktop=desktop):
                item = check(desktop)
                self.assertEqual(item["status"], "recommended")
                self.assertIn(tool, item["detail"])
                self.assertEqual(item.get("command"), command and "sudo apt install " + command)
                self.assertIsNone(check(desktop, tools=("wine", tool)))
                self.assertIsNone(check(desktop, hz=119.98))
                self.assertIsNone(check(desktop, opts={"keep-refresh": True}))
                self.assertIsNone(check(desktop, cfg=""))
                self.assertIsNotNone(check(desktop, opts={"keep-refresh": True}, autoorientation="1"))
        self.assertIsNone(check("ubuntu:GNOME"))  # No tool can change GNOME's rate for us.
        self.assertIn("gdctl", check("ubuntu:GNOME", autoorientation="1")["detail"])
        self.assertIsNone(check("Hyprland"))
        self.assertIsNone(check("KDE", opts={"keep-refresh": True}, autoorientation="7"))  # Invalid.

    def test_l44_needs_a_screen_tall_enough_for_its_buttons(self):
        def check(width, height, model="L44", **options):
            self.info = game.GameInfo(model, "F", None, self.folder / "modules", options, "")
            monitors = {"DP-1": display.Monitor(width, height, 0, 0, 60.0)}
            _, ok, checks = self.check_setup(DIRECTX, tools=("wine",), gui=True, monitors=monitors)
            return next((item["status"] for item in checks.items if item["id"] == "screen_size"), None)

        self.assertEqual(check(1920, 1080), "recommended")
        self.assertIsNone(check(2560, 1440))
        self.assertIsNone(check(1080, 1920))
        for turn, status in (("0", None), ("1", None), ("2", "recommended"), ("3", "recommended")):
            self.assertEqual(check(1920, 1080, autoorientation=turn), status)
        self.assertEqual(check(1080, 1920, autoorientation="2"), "recommended")
        self.assertIsNone(check(1920, 1080, "MDX"))
        self.assertIsNone(check(1920, 1080, cfg=""))

    def test_monitor_too_slow_for_the_game_suggests_the_60_hz_choice(self):
        def check(hz, fastest, opts=None, gui=True):
            self.info = self.info._replace(options={"iidxtdj": ""})
            monitors = {"DP-1": display.Monitor(1920, 1080, 0, 0, hz)}
            with mock.patch.object(display, "fastest_rate", return_value=fastest):
                report, ok, *checks = self.check_setup(DIRECTX, tools=("wine",), gui=gui, opts=opts, monitors=monitors)
            items = checks[0].items if checks else ()
            return report, ok, next((item for item in items if item["id"] == "refresh"), None)

        _, ok, item = check(60.0, 75.0)
        self.assertTrue(ok)
        self.assertEqual(item["status"], "recommended")
        self.assertIn("120 Hz", item["detail"])
        self.assertIsNone(check(60.0, 75.0, {"main-refresh": "60"})[2])
        self.assertIsNone(check(60.0, 119.88)[2])
        self.assertIsNone(check(60.0, None)[2])  # This desktop doesn't list its rates.
        self.assertIsNone(check(144.0, 144.0)[2])
        self.assertIn("--main-refresh 60", check(60.0, 75.0, gui=False)[0])

    def nvidia_check(self, needed, stubs):
        with (
            mock.patch.object(cli.runtime_setup, "missing_nvidia_dlls", return_value=needed),
            mock.patch.object(cli.runtime_setup, "find_nvidia_stubs", return_value=(stubs, [])),
        ):
            report, ok, checks = self.check_setup(DIRECTX, tools=("wine",), gui=True)
        self.assertNotIn("--install-nvidia-stubs", report)
        return ok, {item["id"]: item for item in checks.items}

    def test_nvidia_stubs_block_play_only_when_the_game_needs_them(self):
        path = Path("stubs64/nvcuda.dll")
        ok, items = self.nvidia_check(["nvcuda.dll"], {})
        self.assertFalse(ok)
        self.assertEqual(items["nvidia_stubs"]["status"], "blocking")
        self.assertEqual(items["nvidia_stubs"]["action"], "install-nvidia-stubs")
        ok, items = self.nvidia_check(["nvcuda.dll"], {"nvcuda.dll": path})
        self.assertTrue(ok)
        self.assertEqual(items["nvidia_stubs"]["status"], "ok")
        ok, items = self.nvidia_check([], {})
        self.assertTrue(ok)
        self.assertNotIn("nvidia_stubs", items)

    def test_recorder_supplies_its_own_encoder_dll(self):
        plugin = mock.patch.object(cli.config, "runtime_file", side_effect=lambda _, *parts: (
            Path(*parts) if "record" in parts else None))
        with plugin:
            self.assertTrue(self.nvidia_check(["nvEncodeAPI64.dll"], {})[0])
            # The same DLL supplies AAC even with video disabled.
            with mock.patch.object(self, "info", self.info._replace(options={"iidxnorec": None})):
                self.assertTrue(self.nvidia_check(["nvEncodeAPI64.dll"], {})[0])
        self.assertFalse(self.nvidia_check(["nvEncodeAPI64.dll"], {})[0])

    def test_old_wine_and_local_dxvk_conflict_have_no_install_action(self):
        (self.folder / "d3d9.dll").write_bytes(b"broken")
        self.find_dxvk.return_value = (None, "")
        self.info = self.info._replace(model="M39", profile=None)
        _, ok, checks = self.check_setup(DIRECTX, tools=("wine",), gui=True)
        self.assertFalse(ok)
        items = {item["id"]: item for item in checks.items}
        self.assertNotIn("directx", items)
        self.assertNotIn("nvidia_stubs", items)
        self.assertNotIn("iidx_tdj", items)
        self.assertIn("10.1", items["wine"]["detail"])
        self.assertIn("d3d9.dll", items["dxvk"]["detail"])
        for key in ("dxvk", "wine"):
            self.assertEqual(items[key]["status"], {"dxvk": "blocking", "wine": "recommended"}[key])
            self.assertNotIn("action", items[key])
            self.assertNotIn("command", items[key])

    def test_directx_for_generic_models_and_cabinet_prerequisites(self):
        cabs = {lib: Path(cab) for lib, (cab, _, _) in directx.LIBS.items()}
        for model, profile, options in (("LDJ", None, {"iidxtdjw": ""}), ("KFC", None, {}), ("", "LDJ", {})):
            self.info = self.info._replace(model=model, profile=profile, options=options)
            for found, tool, status, action, command in (
                ({}, "bsdtar", "recommended", "install-directx", None),
                (cabs, "", "recommended", None, "sudo apt install cabextract"),
                (cabs, "cabextract", "ok", None, None),
            ):
                with self.subTest(model=model, profile=profile, tool=tool):
                    _, _, checks = self.check_setup(found, tools=("wine", tool), gui=True)
                    items = {item["id"]: item for item in checks.items}
                    self.assertNotIn("iidx_tdj", items)
                    self.assertEqual(items["directx"]["status"],
                                     "blocking" if model and status == "recommended" else status)
                    self.assertEqual(items["directx"].get("action"), action)
                    self.assertEqual(items["directx"].get("command"), command)

    def test_unknown_distro_does_not_offer_prose_as_a_command(self):
        self.distro = diagnostics.DistroInfo("unknown", "Other Linux")
        _, _, checks = self.check_setup({}, gui=True)
        self.assertFalse(any("command" in item for item in checks.items))

    def test_preflight_hints_for_missing_dependencies(self):
        self.reader = self.reader._replace(socket_present=False, pn533_conflict=True, acr122u_missing_acsccid=True)
        report, ok = self.check_setup({}, video=(False, ["h264parse"]), vulkan=False)
        self.assertFalse(ok)
        for topic in ("wine", "vulkan", "gstreamer", "cabextract", "pcsc", "acsccid"):
            self.assertIn(diagnostics.install_hint("debian", topic), report)
        for text in ("Video (H.264)", "h264parse", "pn533_usb", "acsccid", "--fix-card-reader"):
            self.assertIn(text, report)

    def test_extraction_hint_only_when_needed(self):
        cabs = {lib: Path(cab) for lib, (cab, _, _) in directx.LIBS.items()}
        dlls = {lib: Path(f"{lib}.dll") for lib in directx.LIBS}
        for found, tool, expect, ready in ((cabs, "", True, False), (dlls, "", False, True),
                                           (cabs, "bsdtar", False, True), ({}, "cabextract", False, False)):
            with self.subTest(found=found, tool=tool):
                report, ok = self.check_setup(found, tools=("wine", tool))
                self.assertEqual(ok, ready)
                self.assertEqual("sudo apt install cabextract" in report, expect)

    def test_pcsc_check_shows_ignored_yubikey_separately(self):
        key = "Yubico YubiKey OTP+FIDO+CCID 00 00"
        self.reader = self.reader._replace(readers=["ACS ACR122U 00 00"], ignored_readers=(key,))
        report, ok = self.check_setup(DIRECTX, tools=("wine",))
        self.assertTrue(ok)
        self.assertIn(f"PC/SC readers     ACS ACR122U 00 00 (ignored: {key})", report)

        self.reader = self.reader._replace(readers=[])
        report, ok = self.check_setup(DIRECTX, tools=("wine",))
        self.assertTrue(ok)
        self.assertIn(f"no usable readers (ignored: {key})", report)

    def test_inactive_installed_pcscd_without_systemd(self):
        self.reader = self.reader._replace(socket_present=False)
        for family, name, advice in (("void", "Void Linux", "runit"), ("unknown", "Other", "start your system's pcscd")):
            self.distro = diagnostics.DistroInfo(family, name)
            with mock.patch.object(diagnostics, "_has_systemd", return_value=False):
                report, ok = self.check_setup(DIRECTX, tools=("wine", "pcscd", "cabextract"))
            self.assertTrue(ok)
            self.assertIn(advice, report)
            self.assertNotIn("--fix-card-reader", report)
        self.assertNotIn(diagnostics.install_hint("void", "pcsc"), report)

    def prop_check(self, key):
        """The detail of one checklist item, after confirming the CLI report agrees."""
        _, _, checks = self.check_setup(DIRECTX, tools=("wine",), gui=True)
        item = next((item for item in checks.items if item["id"] == key), None)
        report, ok = self.check_setup(DIRECTX, tools=("wine",))
        self.assertTrue(ok)
        if item is None:
            self.assertNotIn("prop/", report)
            return None
        self.assertEqual(item["status"], "recommended")
        self.assertIn("Note  " + item["detail"].replace("’", "'"), report)
        return item["detail"]

    def test_cabinet_paths_in_avs_config(self):
        path = self.folder / "prop/avs-config.xml"
        path.parent.mkdir()

        def check(fs, encoding="cp932", declared="Shift-JIS", junk=b""):
            data = (f'<?xml version="1.0" encoding="{declared}"?>\n<!-- 設定ファイル 表示 -->\n<config><fs>'
                    f'<root><device __type="str">.</device></root>{fs}</fs></config>').encode(encoding)
            data = data.replace("設定".encode(encoding), "設定".encode(encoding) + junk)
            path.write_bytes(data)
            detail = self.prop_check("avs_config")
            self.assertEqual(path.read_bytes(), data)
            return detail

        old = ('<nvram><device __type="str">{0}/nvram</device><!-- 保存先 <device __type="str">e:\\avs_conf</device> -->'
               '</nvram><raw><device __type="str">{0}/raw</device></raw>')
        new = '<mounttable><vfs name="boot" fstype="fs" src="{}" dst="/dev/raw" opt="vf=1,posix=1"/></mounttable>'
        cabinet = old.format("D:/JDZ-001/contents/dev")
        for name, options in {
            "Shift-JIS": {},
            "broken Shift-JIS": {"junk": b"\x81 \xff"},
            "dashes in a comment": {"junk": b" -- "},
            "UTF-8": {"encoding": "utf-8", "declared": "UTF-8"},
            "UTF-8 with a BOM": {"encoding": "utf-8-sig", "declared": "UTF-8"},
        }.items():
            with self.subTest(name):
                detail = check(cabinet, **options)
                self.assertIn(": D:/JDZ-001/contents/dev/nvram, D:/JDZ-001/contents/dev/raw. ", detail)
                self.assertNotIn("avs_conf", detail)
                self.assertIsNone(check(old.format("./dev"), **options))
        for src in ("D:/JDZ-001/raw", "E:\\conf\\raw", " f:/var "):
            with self.subTest(src):
                self.assertIn(src.strip(), check(new.format(src)))
        for src in ("./dev/raw", "dev/raw", ".\\dev\\raw", "/dev/nvram2", "E:\\", ""):
            with self.subTest(src):
                self.assertIsNone(check(new.format(src)))
        with self.subTest("invalid XML"):
            self.assertIsNone(check("<raw>"))

    def test_ea3_config_left_in_defaults(self):
        self.assertIsNone(self.prop_check("ea3_config"))  # No prop folder.
        prop = self.folder / "prop"
        (prop / "defaults").mkdir(parents=True)
        self.assertIsNone(self.prop_check("ea3_config"))
        for name in ("ea3-config.xml", "ea3-cfg.xml", "eamuse-config.xml"):
            with self.subTest(name):
                default = prop / "defaults" / name
                default.touch()
                self.assertIn(name, self.prop_check("ea3_config"))
                self.assertFalse((prop / name).exists())
                info = self.info
                self.info = info._replace(options={**info.options, "e": "prop/custom.xml"})
                self.assertIsNone(self.prop_check("ea3_config"))
                self.info = info
                # Any of the names will do.
                (prop / "ea3-cfg.xml").touch()
                self.assertIsNone(self.prop_check("ea3_config"))
                (prop / "ea3-cfg.xml").unlink()
                default.unlink()

    def test_optional_warnings_do_not_fail_setup(self):
        (self.folder / "spice.exe").touch()
        self.info = self.info._replace(profile=None, options={})
        with mock.patch.object(cli.lavfilters, "find", return_value=self.folder / "lavfilters"):
            report, ok = self.check_setup(DIRECTX, tools=("wine",), video=(False, ["h264parse"]), exe="spice.exe")
        self.assertTrue(ok)
        for text in ("Wine 10.1", "--wine PATH", "h264parse"):
            self.assertIn(text, report)
        self.assertNotIn("cabextract", report)
        self.assertNotIn("tdj", report.lower())  # Not every IIDX version has TDJ mode.

    def test_diagnostics_reports_even_failed_setup_and_preserves_forwarding(self):
        opts, args = cli.parse_cli(["--game", str(self.folder), "--wine", "/usr/bin/wine", "--diagnostics", "--", "--fix-card-reader"])
        self.assertEqual(args, ["--fix-card-reader"])
        state = self.root / "state"
        (state / "logs").mkdir(parents=True)
        (state / "logs/launcher.log").write_text("last launch")
        with (
            mock.patch.object(cli.config, "game_state_dir", return_value=state),
            mock.patch.object(cli.display, "list_monitors", return_value={}),
            mock.patch.object(cli, "check_setup", return_value=("Setup needs attention.", False)),
            mock.patch.object(diagnostics, "detect_distro", return_value=self.distro),
            mock.patch("sys.stdout", new_callable=io.StringIO) as out,
            mock.patch("subprocess.Popen") as popen,
        ):
            self.assertEqual(cli.run(opts, args), 0)
            for text in ("Setup needs attention.", "Debian", "last launch"):
                self.assertIn(text, out.getvalue())
            popen.assert_not_called()
        self.assertEqual(list(self.folder.iterdir()), [self.folder / "spice64.exe"])

    def test_fix_cli_returns_repair_status_without_game(self):
        for ok, expected in ((True, 0), (False, 1)):
            with (
                mock.patch.object(pcsc, "inspect", return_value=self.reader),
                mock.patch.object(diagnostics, "apply_card_reader_fix", return_value=(ok, "result")) as apply,
                mock.patch.object(game, "resolve_game") as resolve,
                mock.patch("sys.stdout", new_callable=io.StringIO) as out,
            ):
                self.assertEqual(cli.run(*cli.parse_cli(["--fix-card-reader"])), expected)
                self.assertEqual(out.getvalue(), "result\n")
                apply.assert_called_once_with(self.reader, [])
                resolve.assert_not_called()

    def test_report_adds_an_older_failure_once(self):
        latest, failed = self.root / "launcher.log", self.root / "launcher.failed.log"
        latest.write_text("latest session")
        failed.write_text("older failure")
        report = diagnostics.build_support_report("ok", latest, self.distro, failed_log=failed)
        self.assertIn("latest session", report)
        self.assertIn("older failure", report)
        failed.unlink()
        failed.hardlink_to(latest)
        report = diagnostics.build_support_report("ok", latest, self.distro, failed_log=failed)
        self.assertEqual(report.count("latest session"), 1)

    def test_nonzero_exit_reports_status_and_log_without_changing_exit_code(self):
        state = self.root / "state"
        with (
            mock.patch.object(cli.config, "game_state_dir", return_value=state),
            mock.patch.object(cli.display, "list_monitors", return_value={}),
            mock.patch.object(cli, "prepare_prefix"),
            mock.patch.object(cli, "emulate_display_modes"),
            mock.patch("shutil.which", return_value="/usr/bin/wine"),
            mock.patch("subprocess.Popen") as popen,
            mock.patch.object(diagnostics, "show_error_dialog") as dialog,
            mock.patch("sys.stderr", new_callable=io.StringIO) as err,
        ):
            popen.return_value.wait.side_effect = [0, -9]
            opts = {"game": str(self.folder), "wine": "/usr/bin/wine", "runtime": str(self.root / "runtime")}
            self.assertEqual(cli.run(opts, []), 0)
            dialog.assert_not_called()
            self.assertEqual(cli.run(opts, []), 137)
            dialog.assert_called_once()
            _, message, log = dialog.call_args.args
            self.assertIn("status -9", message)
            self.assertIn(message, err.getvalue())
            self.assertEqual(log, state / "logs/launcher.log")
            self.assertIn(str(log), err.getvalue())

    def test_sessions_record_the_audio_that_was_used(self):
        state = self.root / "state"
        info = game.GameInfo("KFC", "G", "KFC", self.folder, {}, "")
        with (
            mock.patch.object(cli.config, "game_state_dir", return_value=state),
            mock.patch.object(cli.game, "resolve_game", return_value=info),
            mock.patch.object(cli.display, "list_monitors", return_value={}),
            mock.patch.object(cli, "prepare_prefix"),
            mock.patch.object(cli, "emulate_display_modes"),
            mock.patch.object(cli, "crashed_while_starting", return_value=False),
            mock.patch.object(cli.audio, "find_pipewire_daemon", return_value=None),
            mock.patch("shutil.which", return_value="/usr/bin/wine"),
            mock.patch("subprocess.Popen") as popen,
        ):
            popen.return_value.wait.return_value = 0
            opts = {"game": str(self.folder), "wine": "/usr/bin/wine", "runtime": str(self.root / "runtime")}
            cli.run(opts, [])
            self.assertEqual(cli.audio_health.sessions(state), [])  # Too short to mean anything.
            with mock.patch.object(cli.audio_health, "MIN_SESSION", 0):
                cli.run(opts | {"audio-preset": "safe"}, [])
                cli.run(opts | {"audio": "wineasio"}, [])
                # A buffer chosen with Try Once applies to any launch that doesn't set its own.
                (state / "audio.json").write_text(json.dumps(
                    {"sessions": [], "next": {"preset": "balanced", "size": [64, 64], "from": [32, 64]}}))
                with (mock.patch.object(cli.audio, "find_pipewire_daemon", return_value=self.root),
                      mock.patch.object(cli.audio, "find_asio_dll", return_value=self.root),
                      mock.patch.object(cli.audio, "register_asio_dll", return_value=True),
                      mock.patch.object(cli.audio, "run_pipewire_daemon", side_effect=RuntimeError("no")) as bridge,
                      mock.patch.object(cli.game, "game_arch", return_value="x64")):
                    cli.run(opts, [])
                    self.assertEqual((bridge.call_args.kwargs["quantum"], bridge.call_args.kwargs["block"]), ("64", "64"))
                    cli.run(opts | {"audio-preset": "safe"}, [])
                    self.assertEqual(bridge.call_args.kwargs["block"], "128")
                explicit, tried = cli.audio_health.sessions(state)
                self.assertEqual(cli.audio_health.next_preset(state, "KFC", config.GameConfig()), "balanced")

                @contextlib.contextmanager
                def play(*_args, monitor, queues, **sizes):
                    used.append((sizes["quantum"], sizes["block"]))
                    given.append(queues)
                    monitor.first, monitor.last, monitor.events = heard
                    if len(used) in (4, 5):
                        monitor.card, monitor.queue, monitor.lengthened = 7, 1, True
                        monitor.gaps = [dropouts(300, 9)]
                    yield "Z:/ring"

                with (mock.patch.object(cli.audio, "find_pipewire_daemon", return_value=self.root),
                      mock.patch.object(cli.audio, "find_asio_dll", return_value=self.root),
                      mock.patch.object(cli.audio, "register_asio_dll", return_value=True),
                      mock.patch.object(cli.audio, "run_pipewire_daemon", play),
                      mock.patch.object(cli.game, "game_arch", return_value="x64")):
                    dropouts = cli.audio_health.Dropouts
                    used, given, heard = [], [], (None, 0, [])
                    cli.run(opts, [])
                    self.assertEqual(cli.audio_health.sessions(state)[0].backend, "Not PipeWire")
                    heard = (100, 700, [dropouts(110, 1, 0), dropouts(400, 2, 32)])
                    cli.run(opts | {"asio-buffer": "256"}, [])
                    cli.run(opts, [])  # The trial.
                    cli.run(opts, [])
                    self.assertEqual(used, [("64", "64"), ("32", "256"), ("64", "64"), ("32", "64")])
                    after, trial, *_ = cli.audio_health.sessions(state)
                    self.assertEqual((trial.trial, trial.size, trial.dropouts, trial.starting), ("balanced", (64, 64), 2, 1))
                    self.assertEqual(after.trial, "")
                    self.assertNotIn("ran dry too often", (state / "logs/launcher.log").read_text())
                    cli.run(opts, [])  # Again, so it's remembered.
                    self.assertRegex((state / "logs/launcher.log").read_text(),
                                     r"\nDropouts at \d\d:\d\d:\d\d \(1\), \d\d:\d\d:\d\d \(2\)\n"
                                     r"USB sound card gaps at \d\d:\d\d:\d\d \(9\)\nThe USB sound card ran dry too often")
                    cli.run(opts, [])
                    self.assertEqual(given, [{}, {}, {}, {}, {}, {7: 2}])  # It crackled with the longer one too.
                self.assertEqual((explicit.trial, tried.trial), ("safe", "balanced"))
                self.assertIn("didn’t start", tried.reason)
                (state / "audio.json").unlink()
                cli.run(opts | {"audio-preset": "safe"}, [])
                cli.run(opts | {"audio": "wineasio"}, [])
                info.options["wasapishared"] = ""
                cli.run(opts | {"audio": "wasapi"}, [])
        own, asio, wasapi = cli.audio_health.sessions(state)
        self.assertEqual(own.backend, "spice2x audio settings")
        self.assertEqual((asio.backend, asio.reason, asio.trial), ("WineASIO", "", ""))
        self.assertEqual((wasapi.backend, wasapi.trial), ("Wine WASAPI", "safe"))
        self.assertIn("bridge isn’t available", wasapi.reason)
        self.assertIn("Audio: WineASIO", (state / "logs/launcher.1.log").read_text())

    def test_log_is_shown_after_cleanup_only_when_asked(self):
        state = self.root / "state"
        copying = []

        @contextlib.contextmanager
        def copy_log(path, fd):
            copying.append(fd)
            yield
            with (state / "launch.lock").open("a") as lock:
                cli.fcntl.flock(lock, cli.fcntl.LOCK_EX | cli.fcntl.LOCK_NB)  # Already released.
            self.assertIn("Launching:", path.read_text())
            copying.append("done")

        with (
            mock.patch.object(cli.config, "game_state_dir", return_value=state),
            mock.patch.object(cli.display, "list_monitors", return_value={}),
            mock.patch.object(cli, "prepare_prefix"),
            mock.patch.object(cli, "emulate_display_modes"),
            mock.patch.object(cli, "copy_log", copy_log),
            mock.patch("shutil.which", return_value="/usr/bin/wine"),
            mock.patch("subprocess.Popen") as popen,
        ):
            popen.return_value.wait.return_value = 0
            opts = {"game": str(self.folder), "wine": "/usr/bin/wine", "runtime": str(self.root / "runtime")}
            with mock.patch("sys.stdout") as out:
                out.fileno.return_value = 7
                self.assertEqual(cli.run(opts, ["-url", "play.example.test", "-p", "MACHINE99"]), 0)
                self.assertEqual(copying, [])
                launching = (state / "logs/launcher.log").read_text()
                self.assertIn("-url ***** -p *****", launching)
                self.assertNotRegex(launching, "example|MACHINE")
                self.assertIn("play.example.test", popen.call_args.args[0])
                self.assertEqual(cli.run(opts, [], show_log=True), 0)
                self.assertEqual(copying, [7, "done"])
            with mock.patch("sys.stdout", None):
                self.assertEqual(cli.run(opts, [], show_log=True), 0)
            self.assertEqual(copying, [7, "done"])

    def test_entrypoint_shows_error_dialog_on_prelaunch_failure(self):
        empty = self.root / "empty"
        empty.mkdir()
        with (
            mock.patch.object(diagnostics, "show_error_dialog") as dialog,
            mock.patch("sys.stderr", new_callable=io.StringIO) as err,
        ):
            self.assertEqual(cli.entrypoint(["--game", str(empty)]), 1)
            dialog.assert_called_once()
            _, message = dialog.call_args.args
            self.assertIn("Missing spice64.exe", message)
            self.assertIn("Missing spice64.exe", err.getvalue())

        with (
            mock.patch.object(diagnostics, "show_error_dialog") as dialog,
            mock.patch("sys.stderr", new_callable=io.StringIO),
        ):
            self.assertEqual(cli.entrypoint(["--audio", "invalid"]), 1)
            dialog.assert_called_once()
            _, message = dialog.call_args.args
            self.assertTrue(message.startswith("spice2tux: "))
            self.assertIn("--audio expects", message)


if __name__ == "__main__":
    unittest.main()
