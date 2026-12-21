"""Preflight checks and support tools without real desktop or root operations."""
import io
import os
from pathlib import Path
import shlex
import subprocess as sp
import tempfile
import unittest
from unittest import mock

from spice2tux import __main__ as cli
from spice2tux import diagnostics, directx, game, pcsc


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
        for topic in ("wine", "vulkan", "gstreamer", "cabextract", "pcsc", "acsccid"):
            self.assertIn(topic, diagnostics.install_hint("unknown", topic).lower())


class ProbeTests(unittest.TestCase):
    def test_gstreamer_tool_missing(self):
        with mock.patch("shutil.which", return_value=None), mock.patch("subprocess.run") as run:
            self.assertEqual(diagnostics.check_gstreamer_h264(), (False, ["gst-inspect-1.0 (GStreamer)"]))
            run.assert_not_called()

    def probe(self, elements):
        def inspect(cmd, **kwargs):
            self.assertEqual(cmd[0], "/bin/gst-inspect-1.0")
            self.assertGreater(kwargs["timeout"], 0)
            return sp.CompletedProcess(cmd, 0 if cmd[1] in elements else 1)

        with (
            mock.patch("shutil.which", return_value="/bin/gst-inspect-1.0"),
            mock.patch("subprocess.run", side_effect=inspect),
        ):
            return diagnostics.check_gstreamer_h264()

    def test_each_decoder_is_sufficient(self):
        for decoder in ("avdec_h264", "openh264dec", "vah264dec", "vaapih264dec", "nvh264dec"):
            with self.subTest(decoder=decoder):
                self.assertEqual(self.probe({"qtdemux", "h264parse", "uridecodebin", decoder}), (True, []))

    def test_core_elements_and_decoder_are_required(self):
        self.assertEqual(self.probe({"avdec_h264"}), (False, ["qtdemux", "h264parse", "uridecodebin"]))
        ok, missing = self.probe({"qtdemux", "h264parse", "uridecodebin"})
        self.assertFalse(ok)
        self.assertIn("H.264 decoder", missing[0])

    def test_hung_inspector_is_nonfatal(self):
        with (
            mock.patch("shutil.which", return_value="gst-inspect-1.0"),
            mock.patch("subprocess.run", side_effect=sp.TimeoutExpired("gst-inspect-1.0", 5)),
        ):
            self.assertFalse(diagnostics.check_gstreamer_h264()[0])

    def test_iidx_generic_profile_hint(self):
        info = game.GameInfo("LDJ", "A", None, Path("modules"), {}, "")
        hint = diagnostics.profile_hint(info)
        for text in ("beatmania IIDX", "-iidxtdj", "spicecfg", "PipeWire ASIO", "WMA keysounds", "120 Hz"):
            self.assertIn(text, hint)
        for change in ({"model": "KFC"}, {"profile": "LDJ"},
                       {"options": {"iidxtdj": ""}}, {"options": {"iidxtdjw": ""}}):
            self.assertIsNone(diagnostics.profile_hint(info._replace(**change)))


class CardReaderTests(unittest.TestCase):
    healthy = pcsc.PcscStatus(Path("/run/pcscd/pcscd.comm"), True, [], False)
    both = healthy._replace(pn533_conflict=True, socket_present=False)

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
    def test_support_report_sanitizes_check_and_log_tail(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {
            "HOME": tmp, "XDG_CURRENT_DESKTOP": "KDE", "XDG_SESSION_TYPE": "wayland",
        }):
            path = Path(tmp) / "launcher.log"
            path.write_text(f"old line\n{tmp}/prefix\nlatest line\n")
            report = diagnostics.build_support_report(f"Game {tmp}/game", path,
                                                      diagnostics.DistroInfo("arch", "Arch Linux"), max_log_lines=2)
            for text in ("Arch Linux", "KDE", "wayland", "Game ~/game", "~/launcher.log", "~/prefix\nlatest line"):
                self.assertIn(text, report)
            self.assertNotIn(tmp, report)
            self.assertNotIn("old line", report)
            self.assertNotIn("latest line", diagnostics.build_support_report("check", path, max_log_lines=0))
            self.assertEqual(diagnostics.sanitize_text("/home/user/test", Path("/home/user")), "~/test")

    def test_missing_log_and_default_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "launcher.log"
            self.assertIn("check report", diagnostics.build_support_report("check report", path))
            path.write_bytes(b"discarded\n" + b"kept\n" * 59 + b"last \xff")
            report = diagnostics.build_support_report("check report", path)
            self.assertNotIn("discarded", report)
            self.assertEqual(report.count("kept"), 59)
            self.assertIn("last", report)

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

    def check_setup(self, found, tools=(), video=None, vulkan=True):
        with (
            mock.patch.object(diagnostics, "detect_distro", return_value=self.distro),
            mock.patch.object(diagnostics, "check_gstreamer_h264", return_value=video or (True, [])),
            mock.patch.object(directx, "available", return_value=found),
            mock.patch.object(pcsc, "inspect", return_value=self.reader),
            mock.patch.object(cli, "_has_lib", return_value=vulkan),
            mock.patch.object(cli, "_wine_version", return_value="wine-10.0"),
            mock.patch("shutil.which", side_effect=lambda exe: exe if exe in tools else None),
        ):
            return cli.check_setup(self.folder, "spice64.exe", self.root / "runtime", self.root / "state",
                                   self.info, "wine", self.root / "prefix", "test", {}, {}, {})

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
        for found, tool, expect in ((cabs, "", True), (dlls, "", False), (cabs, "bsdtar", False),
                                    ({}, "cabextract", False)):
            with self.subTest(found=found, tool=tool):
                report, ok = self.check_setup(found, tools=("wine", tool))
                self.assertTrue(ok)
                self.assertEqual("sudo apt install cabextract" in report, expect)

    def test_pcsc_check_shows_ignored_yubikey_separately(self):
        key = "Yubico YubiKey OTP+FIDO+CCID 00 00"
        self.reader = self.reader._replace(readers=["ACS ACR122U 00 00"], ignored_readers=(key,))
        report, ok = self.check_setup({}, tools=("wine",))
        self.assertTrue(ok)
        self.assertIn(f"PC/SC readers     ACS ACR122U 00 00 (ignored: {key})", report)

        self.reader = self.reader._replace(readers=[])
        report, ok = self.check_setup({}, tools=("wine",))
        self.assertTrue(ok)
        self.assertIn(f"no usable readers (ignored: {key})", report)

    def test_inactive_installed_pcscd_on_void(self):
        self.reader = self.reader._replace(socket_present=False)
        self.distro = diagnostics.DistroInfo("void", "Void Linux")
        report, ok = self.check_setup({}, tools=("wine", "pcscd", "cabextract"))
        self.assertTrue(ok)
        self.assertIn("runit", report)
        self.assertNotIn("--fix-card-reader", report)
        self.assertNotIn(diagnostics.install_hint("void", "pcsc"), report)

    def test_optional_warnings_do_not_fail_setup(self):
        self.info = self.info._replace(profile=None, options={})
        report, ok = self.check_setup({}, tools=("wine",), video=(False, ["h264parse"]))
        self.assertTrue(ok)
        for text in ("-iidxtdj", "Wine 10.1", "--wine PATH", "h264parse"):
            self.assertIn(text, report)
        self.assertNotIn("cabextract", report)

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
                apply.assert_called_once_with(self.reader)
                resolve.assert_not_called()

    def test_nonzero_exit_reports_status_and_log_without_changing_exit_code(self):
        state = self.root / "state"
        with (
            mock.patch.object(cli.config, "game_state_dir", return_value=state),
            mock.patch.object(cli.display, "list_monitors", return_value={}),
            mock.patch.object(cli, "prepare_prefix"),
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
