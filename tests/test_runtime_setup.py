"""Offline tests for local runtime discovery, downloads and CLI wiring."""
from contextlib import redirect_stdout
import calendar
import contextlib
import hashlib
from http.client import RemoteDisconnected
import io
import json
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess as sp
import tarfile
import tempfile
import time
import unittest
from unittest import mock
import zipfile

from spice2tux import __main__ as cli
from spice2tux import config, directx, game, runtime_setup as setup

def setUpModule():
    # Don't depend on what's plugged into this computer, or keep its screen on.
    for patch in (mock.patch.object(cli.lights, "SYS_HIDRAW", Path("/nonexistent")),
                  mock.patch.object(cli.inhibit, "inhibit_idle", lambda *_, **__: contextlib.nullcontext())):
        patch.start()
        unittest.addModuleCleanup(patch.stop)



def pe(machine=0x8664):
    header = bytearray(128)
    header[:2] = b"MZ"
    struct.pack_into("<I", header, 0x3C, len(header))
    return bytes(header) + b"PE\0\0" + struct.pack("<H", machine)


def pe_importing(*names):
    """A minimal x64 DLL whose import table lists the given names."""
    data = bytearray(0x400)
    data[:2] = b"MZ"
    struct.pack_into("<I", data, 0x3C, 0x80)
    data[0x80:0x84] = b"PE\0\0"
    struct.pack_into("<HH", data, 0x84, 0x8664, 1)
    struct.pack_into("<H", data, 0x94, 240)
    struct.pack_into("<H", data, 0x98, 0x20B)
    struct.pack_into("<II", data, 0x98 + 112 + 8, 0x1000, 0x100)
    struct.pack_into("<IIII", data, 0x98 + 240 + 8, 0x200, 0x1000, 0x200, 0x200)
    text = 0x100
    for index, name in enumerate(names):
        struct.pack_into("<I", data, 0x200 + 20 * index + 12, 0x1000 + text)
        data[0x200 + text:0x200 + text + len(name)] = name.encode()
        text += len(name) + 1
    return bytes(data)


def write(path, data=b""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


for _name in ("HYPRLAND_INSTANCE_SIGNATURE", "WAYLAND_DISPLAY"):  # Launches here must not reach a real desktop.
    os.environ.pop(_name, None)


class RuntimeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.game = self.home / "game"
        self.runtime = self.home / "runtime"
        self.steam = self.home / ".local/share/Steam"
        self.lutris = self.home / ".local/share/lutris"
        self.game.mkdir()
        network = mock.patch("urllib.request.urlopen", side_effect=AssertionError("unexpected download"))
        self.urlopen = network.start()
        self.addCleanup(network.stop)


class NvidiaDllTests(RuntimeTest):
    def setUp(self):
        super().setUp()
        self.prefix = self.home / "prefix"
        self.sys32 = self.prefix / "drive_c/windows/system32"
        self.sys32.mkdir(parents=True)
        self.dll = write(self.game / "modules/soundvoltex.dll",
                         pe_importing("KERNEL32.dll", "nvcuda.dll", "NVCUVID.dll"))
        self.info = game.GameInfo("KFC", "", None, self.dll.parent, {}, "")

    def missing(self):
        return setup.missing_nvidia_dlls(self.info, self.game, self.prefix)

    def test_reads_import_table_and_tolerates_bad_files(self):
        self.assertEqual(game.imported_dlls(self.dll), {"kernel32.dll", "nvcuda.dll", "nvcuvid.dll"})
        good = self.dll.read_bytes()
        for data in (b"", b"MZ", pe(), pe(0x014C), good[:0x90], good[:0x210]):
            self.assertEqual(game.imported_dlls(write(self.home / "bad.dll", data)), set())
        self.assertEqual(game.imported_dlls(self.home / "absent.dll"), set())

    def test_only_games_that_import_them_need_them(self):
        self.assertEqual(self.missing(), ["nvcuda.dll", "nvcuvid.dll"])
        write(self.dll, pe_importing("KERNEL32.dll"))
        self.assertEqual(self.missing(), [])
        self.info = self.info._replace(model="")
        self.assertEqual(self.missing(), [])

    def test_real_dlls_in_prefix_or_game_are_left_alone(self):
        write(self.sys32 / "nvcuda.dll", b"real")
        self.assertEqual(self.missing(), ["nvcuvid.dll"])
        write(self.game / "NvCuVid.dll", b"user copy")
        self.assertEqual(self.missing(), [])

    def test_disabled_proton_dll_and_our_own_link_do_not_count(self):
        write(self.sys32 / "nvcuda.dll", b"Wine builtin DLL")
        registry = self.prefix / "user.reg"
        for value, missing in (("disabled", True), ("", True), ("native,builtin", False)):
            registry.write_text(f'[Software\\\\Wine\\\\DllOverrides] 1\n#time=1\n"nvcuda"="{value}"\n\n'
                                '[Software\\\\Other]\n"nvcuvid"="disabled"\n')
            self.assertEqual("nvcuda.dll" in self.missing(), missing)
        stub = write(self.runtime / "stubs64/nvcuda.dll", pe())
        self.assertEqual(cli._link_prefix_dlls(self.prefix, {"nvcuda": stub}, io.StringIO()), ["nvcuda"])
        self.assertEqual((self.sys32 / "nvcuda.dll.wine-orig").read_bytes(), b"Wine builtin DLL")
        self.assertIn("nvcuda.dll", self.missing())

    def test_play_links_a_stub_only_where_wine_would_hide_it(self):
        write(self.game / "spice64.exe")
        write(self.game / "prop/ea3-config.xml", b"<ea3><soft><model>KFC</model></soft></ea3>")
        for name in setup.NVIDIA_STUB_DLLS:
            write(self.runtime / "stubs64" / name, pe())
        with (
            mock.patch.dict(os.environ, {"HOME": str(self.home), "WINEPREFIX": str(self.prefix)}, clear=True),
            mock.patch.object(setup, "select_wine", return_value=("wine", "system PATH")),
            mock.patch.object(cli, "prepare_prefix"),
            mock.patch.object(cli, "emulate_display_modes"),
            mock.patch.object(cli.display, "list_monitors", return_value={}),
            mock.patch.object(directx, "prepare", return_value={}),
            mock.patch("shutil.which", return_value="/usr/bin/wine"),
            mock.patch.object(sp, "Popen") as popen,
        ):
            popen.return_value.wait.return_value = 0
            run = {"game": str(self.game), "runtime": str(self.runtime)}
            self.assertEqual(cli.run(run, []), 0)
            self.assertNotIn("nvcuda", popen.call_args.kwargs["env"]["WINEDLLOVERRIDES"])
            self.assertIn("stubs64", popen.call_args.kwargs["env"]["WINEPATH"])
            self.assertEqual(list(self.sys32.glob("nv*")), [])
            write(self.sys32 / "nvcuda.dll", b"Wine builtin DLL")
            (self.prefix / "user.reg").write_text('[Software\\\\Wine\\\\DllOverrides] 1\n"nvcuda"="disabled"\n')
            self.assertEqual(cli.run(run, []), 0)
            self.assertIn("nvcuda=n,b", popen.call_args.kwargs["env"]["WINEDLLOVERRIDES"])
            self.assertEqual((self.sys32 / "nvcuda.dll").resolve(), (self.runtime / "stubs64/nvcuda.dll").resolve())
            self.assertFalse((self.sys32 / "nvcuvid.dll").exists())

    def test_play_keeps_aac_with_video_disabled(self):
        write(self.game / "spice64.exe", pe())
        write(self.game / "prop/ea3-config.xml", b"<ea3><soft><model>LDJ</model></soft></ea3>")
        write(self.game / "modules/bm2dx.dll", pe_importing("nvEncodeAPI64.dll"))
        stub = write(self.runtime / "stubs64/nvEncodeAPI64.dll", pe())
        record = write(self.runtime / "plugins/record/nvEncodeAPI64.dll", pe())
        registry = self.prefix / "user.reg"

        def launch(*args):
            self.assertEqual(cli.run({"game": str(self.game), "runtime": str(self.runtime)}, list(args)), 0)

        def dlls():
            return [path.name for path in self.sys32.glob("*.dll")]

        with (
            mock.patch.dict(os.environ, {"HOME": str(self.home), "WINEPREFIX": str(self.prefix)}, clear=True),
            mock.patch.object(setup, "select_wine", return_value=("wine", "system PATH")),
            mock.patch.object(cli, "prepare_prefix"),
            mock.patch.object(cli, "emulate_display_modes"),
            mock.patch.object(cli.display, "list_monitors", return_value={}),
            mock.patch.object(cli.audio, "find_pipewire_daemon", return_value=None),
            mock.patch.object(cli.recorder, "find_encoder", return_value=None),
            mock.patch.object(directx, "prepare", return_value={}),
            mock.patch("shutil.which", return_value="/usr/bin/wine"),
            mock.patch.object(sp, "Popen") as popen,
        ):
            popen.return_value.wait.return_value = 0
            for name in ("nvencodeapi64.dll", "nvEncodeAPI64.dll"):
                with self.subTest(name=name):
                    link = write(self.sys32 / name, b"Wine builtin DLL")
                    registry.write_text('[Software\\\\Wine\\\\DllOverrides] 1\n"nvencodeapi64"="disabled"\n')
                    launch()
                    self.assertEqual(link.resolve(), record.resolve())
                    self.assertEqual((self.sys32 / f"{name}.wine-orig").read_bytes(), b"Wine builtin DLL")
                    # Our own links are replaced even if Wine doesn't turn the DLL off.
                    registry.unlink()
                    cli.recorder.find_encoder.reset_mock()
                    launch("-iidxnorec")
                    self.assertEqual(link.resolve(), record.resolve())
                    env = popen.call_args.kwargs["env"]
                    self.assertEqual(env["SPICE_IIDX_RECORD"], "aac")
                    self.assertNotIn("SPICE_RECORD_FRAMES", env)
                    cli.recorder.find_encoder.assert_not_called()
                    launch("-cfg")
                    self.assertEqual(link.resolve(), stub.resolve())
                    launch()
                    self.assertEqual(link.resolve(), record.resolve())
                    self.assertEqual(dlls(), [name])
                    link.unlink()
            self.assertEqual(popen.call_args.kwargs["env"].get("SPICE_IIDX_RECORD"), "1")
            write(self.game / "modules/bm2dx.dll", pe_importing("d3d9.dll"))
            cli.recorder.find_encoder.reset_mock()
            launch()
            self.assertNotIn("SPICE_IIDX_RECORD", popen.call_args.kwargs["env"])
            cli.recorder.find_encoder.assert_not_called()
            write(self.game / "modules/bm2dx.dll", pe_importing("nvEncodeAPI64.dll"))
            real = write(self.sys32 / "nvEncodeAPI64.dll", b"real")
            for args in ((), ("-iidxnorec",)):
                launch(*args)
                self.assertFalse(real.is_symlink())
                self.assertEqual(real.read_bytes(), b"real")
                self.assertEqual(dlls(), [real.name])


class GameDataTests(RuntimeTest):
    def test_single_dll_priority_matches_spice2x(self):
        names = """bm2dx soundvoltex jubeat jubeat2019 reflecbeat launch arkkdm beatstream jgt museca
                   popn22 popn21 popn20 popn19 arkmdxbio2 arkmdxp3 arkmdxp4 mdxja_945 mdxja_hm65 ddr
                   gdxg nostalgia bsch popn client arkklp arkkgg arkmmd scotto arko26 superstep
                   weac12_bootstrap_release arknck arkkep arkndd arkjc9""".split()
        paths = [write(self.game / f"{name}.dll", pe()) for name in names]
        for path in paths:
            with self.subTest(dll=path.name):
                detected = game.detect_game_data(self.game)
                self.assertEqual(detected.dll_name, path.name)
                self.assertEqual(detected.dll_path, path)
                self.assertTrue(detected.title)
                path.unlink()
        self.assertIsNone(game.detect_game_data(self.game))

    def test_root_before_modules_and_case_insensitive_lookup(self):
        nested = write(self.game / "MODULES/BM2DX.DLL", pe(0x014C))
        root = write(self.game / "SoundVoltex.DLL", pe())
        self.assertEqual(game.detect_game_data(self.game), game.DetectedGameData(
            "soundvoltex.dll", root, self.game, "x64", "spice64.exe", "SOUND VOLTEX"))
        exact = write(self.game / "soundvoltex.dll", pe(0x014C))
        self.assertEqual(game.detect_game_data(self.game).dll_path, exact)
        exact.unlink()
        root.write_bytes(b"invalid")
        self.assertEqual(game.detect_game_data(self.game), game.DetectedGameData(
            "bm2dx.dll", nested, nested.parent, "x86", "spice.exe", "beatmania IIDX"))

    def test_modules_override_changes_search_base(self):
        write(self.game / "bm2dx.dll", pe())
        custom = self.home / "custom"
        nested = write(custom / "modules/DDR.dll", pe())
        self.assertEqual(game.detect_game_data(self.game, modules_override=custom).dll_path, nested)
        top = write(custom / "jubeat.dll", pe())
        self.assertEqual(game.detect_game_data(self.game, modules_override=custom).dll_path, top)
        relative = write(self.game / "alt/nostalgia.dll", pe())
        self.assertEqual(game.detect_game_data(self.game, modules_override=Path("alt")).dll_path, relative)

    def test_case_folding_scans_once_per_folder_and_keeps_dll_priority(self):
        first = write(self.game / "modules/ARKNDD.DLL", pe())
        write(self.game / "modules/arkjc9.dll", pe())
        with mock.patch.object(Path, "iterdir", autospec=True, side_effect=Path.iterdir) as scan:
            self.assertEqual(game.detect_game_data(self.game).dll_path, first)
            self.assertEqual(scan.call_args_list, [mock.call(self.game), mock.call(first.parent)])

    def test_non_game_and_invalid_pe_headers(self):
        self.assertIsNone(game.detect_game_data(self.home / "missing"))
        self.assertIsNone(game.detect_game_data(self.game))
        write(self.game / "spice64.exe", pe())
        write(self.game / "unrelated.dll", pe())
        for bad in (b"", b"MZ", pe(0xAA64), pe()[:-1], pe().replace(b"PE", b"XX"),
                    pe().replace(b"MZ", b"XX"), pe()[:60] + bytes(4) + pe()[64:]):
            with self.subTest(bad=bad):
                write(self.game / "bm2dx.dll", bad)
                self.assertIsNone(game.detect_game_data(self.game))

    def test_system_requires_valid_marker_in_same_directory(self):
        for marker in ("shogi_engine.dll", "allinone.dll"):
            with self.subTest(marker=marker):
                root = self.game / marker
                path = write(root / "modules" / marker, pe())
                write(root / "system.dll", pe())
                self.assertIsNone(game.detect_game_data(root))
                system = write(root / "modules/SYSTEM.DLL", b"bad")
                self.assertIsNone(game.detect_game_data(root))
                system.write_bytes(pe())
                path.write_bytes(b"bad")
                self.assertIsNone(game.detect_game_data(root))
                path.write_bytes(pe())
                write(root / "modules/arkmmd.dll", pe())
                detected = game.detect_game_data(root)
                self.assertEqual((detected.dll_name, detected.dll_path), ("system.dll", system))
                write(root / "modules/launch.dll", pe())
                expected = "system.dll" if marker == "shogi_engine.dll" else "launch.dll"
                self.assertEqual(game.detect_game_data(root).dll_name, expected)

    def test_system_with_mfc_ini_relative_to_game_dir(self):
        system = write(self.game / "modules/system.dll", pe(0x014C))
        write(self.game / "modules/data/mfc.ini")
        self.assertIsNone(game.detect_game_data(self.game))
        write(self.game / "DATA/MFC.INI")
        self.assertEqual(game.detect_game_data(self.game), game.DetectedGameData(
            "system.dll", system, system.parent, "x86", "spice.exe", "Mahjong Fight Club"))

    def test_kamunity_requires_matching_file_or_directory(self):
        dll = write(self.game / "modules/KAMUNITY.DLL", pe())
        self.assertIsNone(game.detect_game_data(self.game))
        for name in ("chaseproject.exe", "uks.exe", "MFGClient_Data", "svm.exe",
                     "dancearound_Data", "tcs.exe", "bsac_app.exe"):
            with self.subTest(name=name):
                marker = self.game / "Game" / name.upper()
                for is_file in (True, False):
                    if is_file:
                        write(marker)
                    else:
                        marker.mkdir()
                    detected = game.detect_game_data(self.game)
                    if is_file == name.endswith(".exe"):
                        self.assertEqual(detected.dll_path, dll)
                        self.assertTrue(detected.title)
                    else:
                        self.assertIsNone(detected)
                    if is_file:
                        marker.unlink()
                    else:
                        marker.rmdir()


class WineTests(RuntimeTest):
    def test_parse_version(self):
        for text, version in (("wine-10.1", (10, 1)), ("wine-10.15 (Staging)", (10, 15)),
                              ("wine-9.0.2", (9, 0)), ("wine-11.0-rc1", (11, 0)),
                              ("wine-9", None), ("", None), ("unknown", None)):
            with self.subTest(text=text):
                self.assertEqual(setup.parse_wine_version(text), version)

    def test_discovery_sources_deduplication_and_timeout(self):
        library = self.home / "Steam library"
        write(self.steam / "steamapps/libraryfolders.vdf", f'"path"  "{library}"'.encode())
        opt = self.home / "opt"
        expected = {
            self.runtime / "wine/bin/wine": "spice2tux runtime",
            self.runtime / "wine/custom/bin/wine": "spice2tux runtime",
            self.home / "bin/wine": "system PATH",
            opt / "wine-devel/bin/wine": "WineHQ",
            opt / "wine-cachyos/bin/wine": str(opt),
            self.steam / "steamapps/common/Proton 10/files/bin/wine": "Steam Proton",
            library / "steamapps/common/Proton 9/dist/bin/wine": "Steam Proton",
            self.home / ".steam/steam/compatibilitytools.d/GE/files/bin/wine": "Steam compatibility tool",
            self.home / "system/proton-slr/files/bin/wine": "Steam compatibility tool",
            self.home / "extra/Nix GE/files/bin/wine": "Steam compatibility tool",
            self.lutris / "runners/wine/ge/bin/wine": "Lutris",
            self.home / ".var/app/net.lutris.Lutris/data/lutris/runners/wine/ge/bin/wine": "Lutris",
            self.home / ".config/heroic/tools/wine/latest/bin/wine": "Heroic",
            self.home / ".config/heroic/tools/proton/GE-Proton/files/bin/wine": "Heroic",
            self.home / ".local/share/bottles/runners/soda/bin/wine": "Bottles",
            self.home / ".var/app/com.usebottles.bottles/data/bottles/runners/caffe/bin/wine": "Bottles",
        }
        for path in expected:
            write(path).chmod(0o700)
        write(self.runtime / "wine/not-executable/bin/wine")
        for alias in (self.runtime / "wine/system/bin/wine", self.lutris / "runners/wine/alias/bin/wine"):
            alias.parent.mkdir(parents=True)
            alias.symlink_to(self.home / "bin/wine")

        def probe(cmd, **kwargs):
            self.assertEqual(cmd[1:], ["--version"])
            self.assertEqual(kwargs["timeout"], 3)
            if cmd[0] == str(self.runtime / "wine/bin/wine"):
                raise sp.TimeoutExpired(cmd, 3)
            return sp.CompletedProcess(cmd, 0, "wine-10.15 (Staging)\n")

        with (mock.patch.object(setup, "_OPT_ROOT", opt),
              mock.patch.object(setup, "_COMPAT_ROOTS", (self.home / "system",)),
              mock.patch.dict(os.environ, {"STEAM_EXTRA_COMPAT_TOOLS_PATHS": f"{self.home / 'extra'}:relative:"}),
              mock.patch("subprocess.run", side_effect=probe) as run):
            runners = setup.discover_wine_runners(self.runtime, home=self.home, path_env=str(self.home / "bin"))
        self.assertEqual(run.call_count, len(expected))
        self.assertEqual({r.path: r.source for r in runners}, expected)
        self.assertIsNone(runners[0].version)
        self.assertEqual([r for r in runners if not r.runs], runners[:1])
        names = [r.name for r in runners]
        for name in ("System Wine", "wine-cachyos", "Proton 10", "Proton 9", "GE", "proton-slr", "Nix GE", "soda"):
            self.assertIn(name, names)
        self.assertEqual(runners[1].version, (10, 15))
        self.assertEqual(runners[1].version_text, "wine-10.15 (Staging)")

    def test_select_wine(self):
        def runner(name, version, source):
            return setup.WineRunner(self.home / name, "", version, source)

        old = runner("system", (9, 0), "system PATH")
        modern = runner("system", (10, 1), "system PATH")
        proton = runner("proton", (10, 15), "Steam Proton")
        lutris = runner("lutris", (11, 0), "Lutris")
        with mock.patch.object(setup, "discover_wine_runners") as discover:
            for runners, expected in (([proton, modern, lutris], modern), ([old, proton], proton),
                                      ([old, proton, lutris], lutris), ([proton, lutris], lutris)):
                discover.return_value = runners
                self.assertEqual(setup.select_wine(None, self.runtime), (str(expected.path), expected.source))
            for runners in ([], [old]):
                discover.return_value = runners
                self.assertEqual(setup.select_wine(None, self.runtime), ("wine", "system PATH"))
            discover.return_value = [runner("legacy", (8, 0), "Heroic")]
            self.assertEqual(setup.select_wine(None, self.runtime), (str(self.home / "legacy"), "Heroic"))

    def test_wine_names(self):
        path = self.home / "GE-Proton10-4/files/bin/wine"
        with (mock.patch.object(setup, "discover_wine_runners",
                                return_value=[setup.WineRunner(path, "wine-10.0", (10, 0), "Heroic")]) as discover,
              mock.patch("shutil.which", side_effect=lambda exe: exe if exe == "wine64" else None)):
            self.assertEqual(setup.resolve_wine_name("ge-proton10-4", self.runtime), str(path))
            self.assertEqual(setup.resolve_wine_name("GE-Proton9", self.runtime), "GE-Proton9")
            discover.reset_mock()
            for choice in ("wine64", "/opt/wine", "~/wine", "./wine"):
                self.assertEqual(setup.resolve_wine_name(choice, self.runtime), choice)
            discover.assert_not_called()

    def test_list_and_save_wine_on_the_command_line(self):
        path = self.home / "GE-Proton10-4/files/bin/wine"
        runners = [setup.WineRunner(path, "wine-10.4", (10, 4), "Heroic"),
                   setup.WineRunner(self.home / "broken/bin/wine", "", None, "Lutris")]

        def run(*args):
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.run(*cli.parse_cli(["--runtime", str(self.runtime), *args])), 0)
            return output.getvalue()

        def saved():
            return config.load_game_config(config.game_state_dir(self.game)).wine

        with (mock.patch.dict(os.environ, {"HOME": str(self.home), "XDG_DATA_HOME": str(self.home / "data")}, clear=True),
              mock.patch.object(setup, "discover_wine_runners", return_value=runners)):
            self.assertEqual(run("--list-wine"), f"GE-Proton10-4\twine-10.4\tHeroic\t{path}\t(automatic)\n")
            save = ("--game", str(self.game), "--save-config", "--wine")
            run(*save, "GE-Proton10-4")
            self.assertEqual(saved(), str(path))
            with self.assertRaisesRegex(RuntimeError, "--list-wine"):
                run(*save, "GE-Protno10-4")
            self.assertEqual(saved(), str(path))
            run(*save, "auto")
            self.assertEqual(saved(), "")

    def test_switching_wine_waits_for_the_old_one(self):
        prefix = self.home / "prefix"
        first, second = (str(write(self.home / name / "bin/wine")) for name in ("a", "b"))
        for wine in (first, second):
            write(Path(wine).with_name("wineserver")).chmod(0o700)

        def finish(wine):
            cli.finish_previous_wine(wine, {}, prefix, io.StringIO())

        with mock.patch.object(sp, "run") as run:
            finish(first)
            finish(first)
            run.assert_not_called()
            finish(second)
            self.assertEqual(run.call_args.args[0], [str(Path(second).with_name("wineserver")), "-w"])
            run.side_effect = sp.TimeoutExpired("wineserver", 30)
            for _ in range(2):  # A failed switch isn't remembered as done.
                with self.assertRaisesRegex(RuntimeError, "different Wine version"):
                    finish(first)

    def test_proton_shares_the_settings_folder(self):
        log = io.StringIO()
        with mock.patch.object(cli.pwd, "getpwuid") as user:
            user.return_value.pw_name = "me"
            for made_by, other in (("me", "steamuser"), ("steamuser", "me")):
                with self.subTest(made_by=made_by):
                    prefix = self.home / made_by
                    users = prefix / "drive_c/users"
                    write(users / made_by / "settings", b"keys")
                    for _ in range(2):
                        cli.share_user_folder(prefix, log)
                    self.assertEqual((users / other / "settings").read_bytes(), b"keys")
                    self.assertFalse((users / made_by).is_symlink())
            cli.share_user_folder(self.home / "new", log)
            self.assertTrue((self.home / "new/drive_c/users/steamuser").samefile(self.home / "new/drive_c/users/me"))
            self.assertEqual(log.getvalue(), "")
            both = self.home / "both/drive_c/users"
            for name in ("me", "steamuser"):
                write(both / name / "settings", name.encode())
            cli.share_user_folder(self.home / "both", log)
            self.assertEqual((both / "steamuser/settings").read_bytes(), b"steamuser")
            self.assertIn("separate settings", log.getvalue())

    def test_explicit_wine_skips_discovery(self):
        with mock.patch.object(setup, "discover_wine_runners") as discover:
            self.assertEqual(setup.select_wine("~/wine", self.runtime), (str(Path.home() / "wine"), "explicit"))
            discover.assert_not_called()


class DxvkDiscoveryTests(RuntimeTest):
    def test_pe64_header_and_path(self):
        valid = pe()
        self.assertTrue(setup.is_pe64_dll(valid))
        self.assertTrue(setup.is_pe64_dll(write(self.home / "dll", valid)))
        self.assertFalse(setup.is_pe64_dll(self.home / "missing"))
        for bad in (pe(0x014C), b"", b"MZ", b"garbage", valid[:-1], valid[2:],
                    valid.replace(b"PE", b"XX"), valid[:60] + b"\xff" * 4 + valid[64:]):
            with self.subTest(data=bad):
                self.assertFalse(setup.is_pe64_dll(bad))

    def test_precedence_and_architecture(self):
        def find():
            return setup.find_dxvk(self.game, self.runtime, home=self.home)

        self.assertEqual(find(), (None, ""))
        lutris = write(self.lutris / "runtime/dxvk/2.5/x64/d3d9.dll", pe())
        self.assertEqual(find(), (lutris, "Proton/Lutris cache"))
        proton = self.steam / "steamapps/common"
        older = write(proton / "Proton 9/files/lib64/wine/dxvk/d3d9.dll", pe())
        newer = write(proton / "Proton 10/files/lib/wine/dxvk/x86_64-windows/d3d9.dll", pe(0x014C))
        self.assertEqual(find(), (older, "Proton/Lutris cache"))
        newer.write_bytes(pe())
        self.assertEqual(find(), (newer, "Proton/Lutris cache"))
        cached = write(self.runtime / "dxvk/d3d9.dll", pe(0x014C))
        self.assertEqual(find(), (newer, "Proton/Lutris cache"))
        cached.write_bytes(pe())
        self.assertEqual(find(), (cached, "runtime"))
        local = write(self.game / "d3d9.dll", pe())
        self.assertEqual(find(), (local, "game folder"))
        local.write_bytes(pe(0x014C))
        self.assertEqual(find(), (None, ""))

    def test_x86_games_only_get_x86_dxvk(self):
        def find():
            return setup.find_dxvk(self.game, self.runtime, arch="x86", home=self.home)

        write(self.runtime / "dxvk/d3d9.dll", pe())
        write(self.lutris / "runtime/dxvk/2.5/x64/d3d9.dll", pe())
        proton = self.steam / "steamapps/common/Proton 10/files/lib/wine/dxvk"
        write(proton / "x86_64-windows/d3d9.dll", pe())
        self.assertEqual(find(), (None, ""))
        lutris = write(self.lutris / "runtime/dxvk/2.5/x32/d3d9.dll", pe(0x014C))
        self.assertEqual(find(), (lutris, "Proton/Lutris cache"))
        newer = write(proton / "i386-windows/d3d9.dll", pe(0x014C))
        self.assertEqual(find(), (newer, "Proton/Lutris cache"))
        cached = write(self.runtime / "dxvk/x32/d3d9.dll", pe(0x014C))
        self.assertEqual(find(), (cached, "runtime"))
        local = write(self.game / "d3d9.dll", pe())
        self.assertEqual(find(), (None, ""))
        local.write_bytes(pe(0x014C))
        self.assertEqual(find(), (local, "game folder"))

    def test_flatpak_steam_library(self):
        steam = self.home / ".var/app/com.valvesoftware.Steam/.local/share/Steam"
        library = self.home / "secondary"
        write(steam / "steamapps/libraryfolders.vdf", f'"path"\t"{library}"'.encode())
        dll = write(library / "compatibilitytools.d/GE-Proton10/files/lib64/wine/dxvk/d3d9.dll", pe())
        self.assertEqual(setup.find_dxvk(self.game, self.runtime, home=self.home), (dll, "Proton/Lutris cache"))


class DxvkInstallTests(RuntimeTest):
    url = "https://github.com/doitsujin/dxvk/releases/download/v2.5/dxvk-2.5.tar.gz"
    member = "dxvk-2.5/x64/d3d9.dll"

    def setUp(self):
        super().setUp()
        home = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        home.start()
        self.addCleanup(home.stop)

    def release(self, url, digest="sha256:" + "0" * 64):
        return io.BytesIO(json.dumps({"tag_name": "v2.5", "assets": [
            {"name": "checksums.txt", "browser_download_url": "https://github.com/checksums"},
            {"name": "dxvk-native-2.5.tar.gz", "browser_download_url": "https://github.com/native"},
            {"name": "dxvk-2.5.tar.gz", "browser_download_url": url, "digest": digest},
        ]}).encode())

    def downloads(self, archive):
        """The release with this archive's checksum, then the archive."""
        return [self.release(self.url, "sha256:" + hashlib.sha256(archive.getvalue()).hexdigest()), archive]

    def test_install_includes_direct3d_11(self):
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as tar:
            for name in ("d3d9.dll", "d3d11.dll", "dxgi.dll", "d3d8.dll"):
                info = tarfile.TarInfo(f"dxvk-2.5/x64/{name}")
                info.size = len(pe())
                tar.addfile(info, io.BytesIO(pe()))
        archive.seek(0)
        self.urlopen.side_effect = self.downloads(archive)
        setup.install_dxvk(self.runtime)
        self.assertEqual({path.name for path in (self.runtime / "dxvk").iterdir()}, {"d3d9.dll", "d3d11.dll", "dxgi.dll"})
        for name in ("d3d11.dll", "dxgi.dll"):
            self.assertEqual(setup.find_dxvk(self.game, self.runtime, name, home=self.home),
                             (self.runtime / "dxvk" / name, "runtime"))

    def archive(self, name, data, kind=tarfile.REGTYPE, **more):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, data in ((name, data), *((f"dxvk-2.5/{arch}/d3d9.dll", dll) for arch, dll in more.items())):
                info = tarfile.TarInfo(name)
                info.type = kind
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        buf.seek(0)
        return buf

    def test_install_dxvk(self):
        self.urlopen.side_effect = self.downloads(self.archive(self.member, pe()))
        path, tag = setup.install_dxvk(self.runtime, timeout=7)
        self.assertEqual((path, tag), (self.runtime / "dxvk/d3d9.dll", "v2.5"))
        self.assertEqual(path.read_bytes(), pe())
        self.assertEqual(self.urlopen.call_args.args[0].full_url, self.url)
        for call in self.urlopen.call_args_list:
            self.assertEqual(call.args[0].get_header("User-agent"), "spice2tux")
            self.assertEqual(call.kwargs["timeout"], 7)

    def test_install_dxvk_for_both_architectures(self):
        self.urlopen.side_effect = self.downloads(self.archive(self.member, pe(), x32=pe(0x014C)))
        self.assertEqual(setup.install_dxvk(self.runtime)[0].read_bytes(), pe())
        x86 = self.runtime / "dxvk/x32/d3d9.dll"
        self.assertEqual(x86.read_bytes(), pe(0x014C))
        self.urlopen.side_effect = self.downloads(self.archive(self.member, pe() + b"new", x32=pe()))
        with self.assertRaisesRegex(RuntimeError, "valid x86"):
            setup.install_dxvk(self.runtime)
        self.assertEqual((self.runtime / "dxvk/d3d9.dll").read_bytes(), pe())  # Neither file changes.

    @staticmethod
    def dll(version, machine=0x8664):
        return pe(machine) + b"DXVK: \0" + version.encode() + b"\x0016.2.0\0"

    def test_version_is_read_from_the_dll(self):
        path = self.home / "d3d9.dll"
        for text, full, numbers in (("v3.2", "3.2", (3, 2)), ("3.2.1", "3.2.1", (3, 2, 1)),
                                    ("v3.2.1-11-g104cf5c", "3.2.1-11-g104cf5c", (3, 2, 1))):
            path.write_bytes(self.dll(text))
            self.assertEqual(setup.dxvk_version(path), full)
            self.assertEqual(setup.dxvk_numbers(full), numbers)
        for data in (pe(), pe() + b"DXVK\x0014.0.0\0", pe() + b"DXVK: "):
            path.write_bytes(data)
            self.assertEqual(setup.dxvk_version(path), "")
        self.assertEqual(setup.dxvk_version(self.home / "missing"), "")
        self.assertEqual(setup.dxvk_numbers(""), ())

    def test_only_offers_versions_the_player_has_not_had(self):
        for version, previous, newest, offered in (
                ("3.2", "", "3.2.1", True), ("3.2.1", "", "3.2.1", False), ("3.2.1-11-gabc", "", "3.2.1", False),
                ("3.10", "", "3.9", False), ("3.2-5-gabc", "", "3.10", True), ("3.2", "", "", False),
                ("", "", "3.2", False),  # Someone's own build.
                ("3.1", "3.2.1", "3.2.1", False), ("3.1", "3.2.1", "3.3", True)):  # Went back from 3.2.1.
            with self.subTest(version=version, previous=previous, newest=newest):
                self.assertEqual(setup.newer_dxvk(version, previous, newest), offered)

    def update(self, x64, **more):
        self.urlopen.side_effect = self.downloads(self.archive(self.member, x64, **more))
        setup.install_dxvk(self.runtime)

    def saved(self):
        root = self.runtime / "dxvk"
        return {str(path.relative_to(root)): setup.dxvk_version(path) for path in root.rglob("*") if path.is_file()}

    def test_update_keeps_the_previous_version_to_go_back_to(self):
        with self.assertRaisesRegex(RuntimeError, "no other DXVK"):
            setup.switch_dxvk(self.runtime)
        for path, machine in (("d3d9.dll", 0x8664), ("d3d11.dll", 0x8664), ("x32/d3d9.dll", 0x014C)):
            write(self.runtime / "dxvk" / path, self.dll("v2.4", machine))
        old = {"d3d9.dll": "2.4", "d3d11.dll": "2.4", "x32/d3d9.dll": "2.4"}
        self.update(self.dll("v2.5"), x32=self.dll("v2.5", 0x014C))
        # Versions never mix, even if a release has fewer files.
        new = {"d3d9.dll": "2.5", "x32/d3d9.dll": "2.5"}
        updated = new | {"previous/" + name: version for name, version in old.items()}
        self.assertEqual(self.saved(), updated)
        self.assertEqual(setup.previous_dxvk(self.runtime), (True, "2.4"))
        self.update(self.dll("v2.5"), x32=self.dll("v2.5", 0x014C))  # A repair.
        self.assertEqual(self.saved(), updated)
        self.assertEqual(setup.switch_dxvk(self.runtime), "2.4")
        self.assertEqual(self.saved(), old | {"previous/" + name: version for name, version in new.items()})
        self.assertEqual(setup.switch_dxvk(self.runtime), "2.5")
        self.assertEqual(self.saved(), updated)

    def test_update_keeps_a_copy_of_protons_version(self):
        files = self.steam / "steamapps/common/Proton 10/files/lib/wine/dxvk"
        write(files / "x86_64-windows/d3d9.dll", self.dll("v2.4-3-gabc"))
        write(files / "i386-windows/d3d9.dll", self.dll("v2.4-3-gabc", 0x014C))
        write(self.lutris / "runtime/dxvk/2.0/x64/d3d11.dll", self.dll("v2.0"))  # Doesn't go with the others.
        self.update(self.dll("v2.5"), x32=self.dll("v2.5", 0x014C))
        self.assertEqual(self.saved(), {"d3d9.dll": "2.5", "x32/d3d9.dll": "2.5", "previous/d3d9.dll": "2.4-3-gabc",
                                        "previous/x32/d3d9.dll": "2.4-3-gabc"})
        shutil.rmtree(files)
        self.assertEqual(setup.switch_dxvk(self.runtime), "2.4")
        self.assertEqual(setup.find_dxvk(self.game, self.runtime, arch="x86", home=self.home),
                         (self.runtime / "dxvk/x32/d3d9.dll", "runtime"))

    def test_failed_switch_puts_every_file_back(self):
        root = self.runtime / "dxvk"
        for folder, version in (("", "v2.5"), ("previous/", "v2.4")):
            write(root / folder / "d3d9.dll", self.dll(version))
            write(root / folder / "x32/d3d9.dll", self.dll(version, 0x014C))
        write(root / "previous/d3d11.dll", self.dll("v2.4"))
        before, replace = self.saved(), Path.replace
        for fails in range(5):
            done = []

            def fail(source, target):
                if source.parent.name == "new":
                    done.append(target)
                    if len(done) > fails:
                        raise OSError("read-only")
                return replace(source, target)

            with self.subTest(fails), mock.patch.object(Path, "replace", fail), self.assertRaises(OSError):
                setup.switch_dxvk(self.runtime)
            self.assertEqual(self.saved(), before)

    def test_failed_update_changes_nothing(self):
        write(self.runtime / "dxvk/d3d9.dll", self.dll("v2.4"))
        with mock.patch.object(Path, "write_bytes", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.update(self.dll("v2.5"))
        self.assertEqual(self.saved(), {"d3d9.dll": "2.4"})
        self.assertFalse(setup.previous_dxvk(self.runtime)[0])
        replace = Path.replace

        def interrupted(source, target):
            if source.parent.name == "new" and source.name.startswith("False"):
                raise OSError("interrupted")
            return replace(source, target)

        with mock.patch.object(Path, "replace", interrupted), self.assertRaises(OSError):
            self.update(self.dll("v2.5"))
        self.assertEqual(self.saved(), {"d3d9.dll": "2.4"})

    def test_reject_unsafe_or_invalid_dll_without_replacing_existing_copy(self):
        dest = write(self.runtime / "dxvk/d3d9.dll", b"existing")
        for archive in (self.archive(self.member, pe(0x014C)), self.archive(self.member, b"garbage"),
                        self.archive("../../x64/d3d9.dll", pe()), self.archive("/tmp/x64/d3d9.dll", pe()),
                        self.archive(self.member, b"", tarfile.SYMTYPE),
                        self.archive(self.member, b"", tarfile.LNKTYPE),
                        self.archive(self.member, pe(), tarfile.CONTTYPE),
                        self.archive("dxvk-2.5/x32/d3d9.dll", pe()), io.BytesIO(b"bad tarball")):
            with self.subTest(archive=archive):
                self.urlopen.side_effect = self.downloads(archive)
                with self.assertRaises(RuntimeError):
                    setup.install_dxvk(self.runtime)
                self.assertEqual(dest.read_bytes(), b"existing")

    def test_download_must_match_published_checksum(self):
        dest = write(self.runtime / "dxvk/d3d9.dll", b"existing")
        self.urlopen.side_effect = [self.release(self.url), self.archive(self.member, pe())]
        with self.assertRaisesRegex(RuntimeError, "DXVK v2.5.*SHA-256.*Nothing was installed"):
            setup.install_dxvk(self.runtime)
        for digest in (None, "sha256:abc"):
            with self.subTest(digest=digest), self.assertRaisesRegex(RuntimeError, "no SHA-256 checksum for DXVK v2.5"):
                self.urlopen.side_effect = [self.release(self.url, digest)]
                setup.install_dxvk(self.runtime)
        self.assertEqual(dest.read_bytes(), b"existing")

    def test_a_dropped_connection_is_a_normal_error(self):
        with (mock.patch("urllib.request.urlopen", side_effect=RemoteDisconnected),
              self.assertRaisesRegex(OSError, "interrupted")):
            setup._download("https://example.test", io.BytesIO(), 10, 1)

    def test_reject_untrusted_urls_before_download(self):
        for url in ("http://github.com/bad", "https://github.com.evil.example/a", "https://github.com@evil.example/a"):
            with self.subTest(url=url):
                self.urlopen.side_effect = [self.release(url)]
                with self.assertRaisesRegex(RuntimeError, "HTTPS"):
                    setup.install_dxvk(self.runtime)

    def test_size_limits_on_download_and_decompressed_member(self):
        with mock.patch.object(setup, "_MIB", 512):
            self.urlopen.side_effect = self.downloads(io.BytesIO(b"x" * (64 * 512 + 1)))
            with self.assertRaisesRegex(RuntimeError, "limit"):
                setup.install_dxvk(self.runtime)
            self.urlopen.side_effect = self.downloads(self.archive(self.member, pe() + bytes(32 * 512)))
            with self.assertRaisesRegex(RuntimeError, "Unsafe"):
                setup.install_dxvk(self.runtime)
        self.assertFalse(self.runtime.exists())


class Spice2xInstallTests(RuntimeTest):
    url = "https://github.com/spice2x/spice2x.github.io/releases/download/26-12-21/spice2x-26-12-21.zip"
    stubs = {f"stubs/64/{name}": pe() + name.encode() for name in setup.NVIDIA_STUB_DLLS}
    files = {
        "extras/winxp/spice.exe": b"not the stock build",
        "spice64.exe": pe() + b"launcher",
        "spice.exe": pe(0x014C) + b"launcher",
        "spicecfg.exe": pe(0x014C) + b"config",
        **stubs,
    }

    def release(self, url=url, name="spice2x-26-12-21.zip", digest="sha256:" + "0" * 64):
        return io.BytesIO(json.dumps([{"tag_name": "26-12-21", "prerelease": True, "assets": [
            {"name": "spice2x-26-12-21-full.zip", "browser_download_url": "https://github.com/full"},
            {"name": name, "browser_download_url": url, "digest": digest},
        ]}]).encode())

    def downloads(self, archive):
        """The release list with this archive's checksum, then the archive."""
        return [self.release(digest="sha256:" + hashlib.sha256(archive.getvalue()).hexdigest()), archive]

    def archive(self, files):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, data in files.items():
                archive.writestr(name, data)
        buf.seek(0)
        return buf

    def published(self, *releases):
        self.urlopen.side_effect = [io.BytesIO(json.dumps([
            {"tag_name": tag, "prerelease": pre, "draft": draft, "assets": [
                {"name": f"spice2x-{tag}.zip", "browser_download_url": f"https://github.com/{tag}",
                 "digest": "sha256:" + "a" * 64}]}
            for tag, pre, draft in releases]).encode())]

    def test_release_must_support_wine_and_prefers_stable(self):
        def pick(*releases, channel=None):
            self.published(*releases)
            return setup._spice2x_release(channel, setup._SPICE2X_API, 10).tag

        old = ("26-12-07", False, False)  # GitHub's "latest" while 26-12-21 was a pre-release.
        first = ("26-12-21", True, False)
        self.assertEqual(pick(old, first), "26-12-21")
        self.assertEqual(pick(first, ("26-12-28", True, False), ("27-02-01", True, True), old), "26-12-28")
        self.assertEqual(pick(("27-01-09", True, False), ("27-01-02", False, False), first), "27-01-02")
        for releases in ((old,), (), (("nightly", False, False),)):
            with self.assertRaisesRegex(RuntimeError, "26-12-21 or later|No spice2x release"):
                pick(*releases)
        # An explicit choice wins, even for a stable release without Wine support.
        self.assertEqual(pick(old, first, channel="stable"), "26-12-07")
        self.assertEqual(pick(("27-01-09", True, False), ("27-01-02", False, False), channel="prerelease"), "27-01-09")
        with self.assertRaisesRegex(RuntimeError, "newer than stable spice2x 27-01-02"):
            pick(first, ("27-01-02", False, False), channel="prerelease")
        with self.assertRaisesRegex(RuntimeError, "No stable"):
            pick(first, channel="stable")

    def test_release_without_a_usable_download_is_skipped(self):
        def release(tag, pre=False, assets=True, digest=True):
            name = f"spice2x-{tag}.zip"
            return {"tag_name": tag, "prerelease": pre, "draft": False, "assets": assets and [{
                "name": name, "browser_download_url": "https://github.com/spice2x/" + name,
                "digest": "sha256:" + "a" * 64 if digest else None}] or []}

        def tags(*releases):
            with mock.patch.object(setup, "_download", side_effect=lambda url, dest, *_: dest.write(
                    json.dumps(releases).encode())):
                return [(r.channel, r.tag) for r in setup.spice2x_releases()]

        stable, old = release("27-01-02"), release("26-12-21")
        self.assertEqual(tags(release("27-01-09", pre=True, assets=False), stable), [("stable", "27-01-02")])
        self.assertEqual(tags(release("27-01-09", digest=False), old), [("stable", "26-12-21")])
        with self.assertRaisesRegex(RuntimeError, "SHA-256"):
            tags(release("27-01-09", digest=False))

    def test_native_dll_ignores_wine_and_disabled_files(self):
        system = self.game.parent / "prefix/drive_c/windows/system32"
        system.mkdir(parents=True)
        dll = system / "d3d9.dll"

        def find(marker=b"DXVK"):
            return setup.native_dll(self.game.parent / "prefix", "d3d9.dll", marker)

        self.assertIsNone(find())
        dll.write_bytes(pe() + b"DXVK")
        self.assertEqual(find(), dll)
        self.assertIsNone(find(b"other"))
        builtin = bytearray(dll.read_bytes())
        builtin[0x40:0x50] = b"Wine builtin DLL"
        dll.write_bytes(builtin)
        self.assertIsNone(find())
        dll.write_bytes(pe(0x014C) + b"DXVK")
        self.assertIsNone(find())
        dll.write_bytes(pe() + b"DXVK")
        (self.game.parent / "prefix/user.reg").write_text('[Software\\\\Wine\\\\DllOverrides]\n"d3d9"=""\n')
        self.assertIsNone(find())

    @staticmethod
    def built(day):
        """A program compiled just before midnight on this day, in UTC."""
        seconds = calendar.timegm(time.strptime(day + " 23:59", "%y-%m-%d %H:%M"))
        return pe() + struct.pack("<HI", 0, seconds)

    def test_newer_spice2x_is_offered_by_compile_date(self):
        exe = self.game / "spice64.exe"

        def offer(day, *releases):
            write(exe, self.built(day))
            found = setup.newer_spice2x(exe, [setup.Spice2xRelease(channel, tag, "", "") for channel, tag in releases])
            return found and (found.channel, found.tag)

        old, pre = ("stable", "26-12-07"), ("prerelease", "26-12-28")
        self.assertEqual(offer("26-12-27", pre, old), pre)  # No stable release supports Wine yet.
        self.assertEqual(offer("26-10-30", pre, old), pre)
        for day in ("26-12-28", "26-12-29", "27-01-05"):
            self.assertIsNone(offer(day, pre, old))
        self.assertIsNone(offer("26-10-30", old))
        stable, pre = ("stable", "27-01-02"), ("prerelease", "27-01-09")
        self.assertEqual(offer("26-12-28", stable, pre), stable)
        for day in ("27-01-02", "27-01-03"):  # This stable release, compiled the day after its tag at the latest.
            self.assertIsNone(offer(day, stable, pre))
        self.assertEqual(offer("27-01-05", stable, pre), pre)
        self.assertIsNone(offer("27-01-09", stable, pre))
        self.assertIsNone(offer("27-01-05", stable))
        self.assertIsNone(offer("26-12-28"))
        self.assertEqual(offer("00-01-01", stable, pre), stable)
        write(exe, pe() + struct.pack("<HI", 0, 0xFFFFFFFF))  # The year 2106.
        self.assertIsNone(setup.newer_spice2x(exe, [setup.Spice2xRelease(*stable, "", "")]))
        for data in (b"", b"MZ", pe(), pe() + bytes(6)):
            write(exe, data)
            self.assertIsNone(setup.newer_spice2x(exe, [setup.Spice2xRelease(*stable, "", "")]))
        exe.unlink()
        self.assertIsNone(setup.newer_spice2x(exe, [setup.Spice2xRelease(*stable, "", "")]))

    def test_update_chooses_the_release_again(self):
        write(self.game / "bm2dx.dll", pe())
        exe = write(self.game / "spice64.exe", self.built("26-12-21"))
        # The offered pre-release has become the stable one.
        self.published(("26-12-28", False, False))
        with mock.patch.object(setup, "_install_spice2x_files", return_value="26-12-28") as install:
            setup.install_spice2x(self.game, self.runtime, channel="update")
            self.assertEqual(install.call_args.args[1][:2], ("stable", "26-12-28"))
            install.reset_mock()
            write(exe, self.built("26-12-28"))
            self.published(("26-12-28", False, False))
            with self.assertRaisesRegex(RuntimeError, "already have the newest"):
                setup.install_spice2x(self.game, self.runtime, channel="update")
            install.assert_not_called()

    def test_update_asks_for_the_releases_once(self):
        write(self.game / "bm2dx.dll", pe())
        exe = write(self.game / "spice64.exe", self.built("26-12-15"))
        self.urlopen.side_effect = self.downloads(self.archive(self.files))
        self.assertEqual(setup.install_spice2x(self.game, self.runtime, channel="update").tag, "26-12-21")
        self.assertEqual(exe.read_bytes(), self.files["spice64.exe"])
        self.assertEqual(self.urlopen.call_count, 2)  # The list, then the archive.

    def test_versions_list_default_first_and_skip_superseded_prereleases(self):
        def versions(*releases):
            self.published(*releases)
            return [(r.channel, r.tag, r.supports_wine) for r in setup.spice2x_releases()]

        old, first = ("26-12-07", False, False), ("26-12-21", True, False)
        self.assertEqual(versions(old, first), [("prerelease", "26-12-21", True), ("stable", "26-12-07", False)])
        self.assertEqual(versions(("27-01-09", True, False), ("27-01-02", False, False), first, old),
                         [("stable", "27-01-02", True), ("prerelease", "27-01-09", True)])
        self.assertEqual(versions(first, ("27-01-02", False, False)), [("stable", "27-01-02", True)])

    def test_download_must_match_published_checksum(self):
        dll = write(self.game / "bm2dx.dll", pe())
        existing = write(self.game / "spice64.exe", b"previous")
        self.urlopen.side_effect = [self.release(), self.archive(self.files)]
        with self.assertRaisesRegex(RuntimeError, "SHA-256.*Nothing was installed"):
            setup.install_spice2x(self.game, self.runtime, include_nvidia_stubs=True)
        for digest in (None, "", "sha256:abc", "md5:" + "0" * 64):
            with self.subTest(digest=digest), self.assertRaisesRegex(RuntimeError, "no SHA-256"):
                self.urlopen.side_effect = [self.release(digest=digest)]
                setup.install_spice2x(self.game, self.runtime)
        self.assertEqual(existing.read_bytes(), b"previous")
        self.assertEqual(set(self.game.iterdir()), {existing, dll})
        self.assertFalse(self.runtime.exists())

    def test_supports_wine(self):
        exe = write(self.game / "spice64.exe", pe())
        self.assertFalse(setup.supports_wine(exe))
        write(exe, pe() + b"\0wine_get_version\0")
        self.assertTrue(setup.supports_wine(exe))
        self.assertTrue(setup.supports_wine(self.game / "absent.exe"))

    def test_release_filters_names_and_hosts(self):
        for url in ("http://github.com/a", "https://github.com.evil.example/a",
                    "https://github.com@evil.example/a", "https://evil.example@github.com/a"):
            with self.subTest(url=url), self.assertRaisesRegex(RuntimeError, "HTTPS"):
                self.urlopen.side_effect = [self.release(url)]
                setup.install_nvidia_stubs(self.runtime)
        for name in ("spice2x-26-12-21-full.zip", "other.zip", "spice2x-bad/path.zip", "spice2x-x.zip.txt"):
            with self.subTest(name=name), self.assertRaisesRegex(RuntimeError, "HTTPS"):
                self.urlopen.side_effect = [self.release(name=name)]
                setup.install_nvidia_stubs(self.runtime)
        url = "https://objects.githubusercontent.com/asset"
        self.urlopen.side_effect = [self.release(url)]
        release = setup._spice2x_release(None, setup._SPICE2X_API, 10)
        self.assertEqual((release.url, release.tag), (url, "26-12-21"))
        self.assertFalse(self.runtime.exists())

    def test_invalid_game_fails_before_download_or_writes(self):
        for folder in (self.game, self.game / "missing"):
            with self.subTest(folder=folder), self.assertRaisesRegex(ValueError, "no supported game DLL"):
                setup.install_spice2x(folder, self.runtime, include_nvidia_stubs=True)
        self.urlopen.assert_not_called()
        self.assertFalse(self.runtime.exists())
        self.assertEqual(list(self.game.iterdir()), [])

    def test_combined_install_one_archive_and_no_stubs_in_game(self):
        write(self.game / "modules/SOUNDVOLTEX.DLL", pe())
        old = write(self.game / "spice64.exe", b"existing launcher")
        backup = self.home / "backup"
        backup.hardlink_to(old)
        self.urlopen.side_effect = self.downloads(self.archive(self.files))
        result = setup.install_spice2x(self.game, self.runtime, include_nvidia_stubs=True, timeout=7)
        self.assertEqual(result.tag, "26-12-21")
        self.assertEqual(result.detected, game.detect_game_data(self.game))
        self.assertEqual(result.spice_exe_path, old)
        self.assertEqual(result.spicecfg_path, self.game / "spicecfg.exe")
        self.assertEqual(backup.read_bytes(), b"existing launcher")
        self.assertEqual(set(self.game.iterdir()), {old, self.game / "modules", result.spicecfg_path})
        for path in (old, result.spicecfg_path):
            self.assertEqual(path.read_bytes(), self.files[path.name])
        dest = self.runtime / "stubs64"
        self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o700)
        self.assertEqual(result.stubs_installed, {name: dest / name for name in setup.NVIDIA_STUB_DLLS})
        for name, path in result.stubs_installed.items():
            self.assertEqual(path.read_bytes(), self.stubs[f"stubs/64/{name}"])
        self.assertEqual([call.args[0].full_url for call in self.urlopen.call_args_list],
                         [setup._SPICE2X_API, self.url])
        self.assertEqual([call.kwargs["timeout"] for call in self.urlopen.call_args_list], [7, 7])

    def test_x86_installs_only_root_launcher_and_configurator(self):
        dll = write(self.game / "popn19.dll", pe(0x014C))
        files = {**self.files, "spicecfg.exe": pe()}
        self.urlopen.side_effect = self.downloads(self.archive(files))
        result = setup.install_spice2x(self.game, self.runtime)
        self.assertEqual(result.spice_exe_path, self.game / "spice.exe")
        self.assertEqual(set(self.game.iterdir()), {dll, result.spice_exe_path, result.spicecfg_path})
        self.assertEqual(result.spice_exe_path.read_bytes(), files["spice.exe"])
        self.assertEqual(result.spicecfg_path.read_bytes(), files["spicecfg.exe"])
        self.assertFalse(result.stubs_installed)
        self.assertFalse(self.runtime.exists())

    def test_standalone_stubs_and_verified_bundled_fallback(self):
        self.urlopen.side_effect = self.downloads(self.archive(self.stubs))
        paths, tag = setup.install_nvidia_stubs(self.runtime)
        self.assertEqual(tag, "26-12-21")
        self.assertEqual(paths, {name: self.runtime / "stubs64" / name for name in setup.NVIDIA_STUB_DLLS})
        self.assertEqual(set((self.runtime / "stubs64").iterdir()), set(paths.values()))
        self.assertEqual(list(self.game.iterdir()), [])
        bundled = self.home / "bundled"
        with mock.patch.object(setup.config, "bundled_runtime_dir", return_value=bundled):
            self.assertEqual(setup.find_nvidia_stubs(self.runtime), (paths, []))
            write(bundled / "stubs64/nvcuda.dll", pe())
            fallback = write(bundled / "stubs64/nvcuvid.dll", pe())
            paths["nvcuvid.dll"].write_bytes(pe(0x014C))
            paths["nvEncodeAPI64.dll"].unlink()
            write(bundled / "stubs64/nvEncodeAPI64.dll", b"invalid")
            self.assertEqual(setup.find_nvidia_stubs(self.runtime),
                             ({"nvcuda.dll": paths["nvcuda.dll"], "nvcuvid.dll": fallback}, ["nvEncodeAPI64.dll"]))

    def test_reject_unsafe_zip_members_and_download_limits(self):
        link = zipfile.ZipInfo("unrelated/link")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        with mock.patch.object(setup, "_MIB", 1024):
            for name in ("/tmp/file", "../file", "dir/../file", "dir\\file", "C:/file", link, "large"):
                with self.subTest(name=name), self.assertRaisesRegex(RuntimeError, "Unsafe"):
                    data = bytes(32 * 1024 + 1) if name == "large" else b"file"
                    self.urlopen.side_effect = self.downloads(self.archive({**self.stubs, name: data}))
                    setup.install_nvidia_stubs(self.runtime)
            self.urlopen.side_effect = self.downloads(io.BytesIO(bytes(64 * 1024 + 1)))
            with self.assertRaisesRegex(RuntimeError, "limit"):
                setup.install_nvidia_stubs(self.runtime)
        self.assertFalse(self.runtime.exists())

    def test_invalid_archive_or_binary_preserves_all_existing_files(self):
        dll = write(self.game / "bm2dx.dll", pe())
        existing = write(self.game / "spice64.exe", b"previous")
        for name, data in (("spice64.exe", pe(0x014C)), ("spice.exe", pe()), ("spicecfg.exe", b"invalid"),
                           ("stubs/64/nvcuda.dll", pe(0x014C)), ("stubs/64/nvcuvid.dll", b"bad"),
                           ("stubs/64/nvEncodeAPI64.dll", pe(0x014C))):
            with self.subTest(name=name):
                dll.write_bytes(pe(0x014C) if name == "spice.exe" else pe())
                self.urlopen.side_effect = self.downloads(self.archive({**self.files, name: data}))
                with self.assertRaisesRegex(RuntimeError, name):
                    setup.install_spice2x(self.game, self.runtime, include_nvidia_stubs=True)
        for archive in (io.BytesIO(b"bad zip"), self.archive({"spice64.exe": pe()})):
            self.urlopen.side_effect = self.downloads(archive)
            with self.assertRaises(RuntimeError):
                setup.install_spice2x(self.game, self.runtime)
        self.assertEqual(existing.read_bytes(), b"previous")
        self.assertEqual(set(self.game.iterdir()), {existing, dll})
        self.assertFalse(self.runtime.exists())

    def test_reject_escaping_destinations_before_network_or_writes(self):
        dll = write(self.game / "bm2dx.dll", pe())
        outside = write(self.home / "outside", b"preserve")
        for name in ("spice64.exe", "spicecfg.exe"):
            link = self.game / name
            link.symlink_to(outside)
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "symlink"):
                setup.install_spice2x(self.game, self.runtime)
            link.unlink()
        self.runtime.mkdir()
        (self.runtime / "stubs64").symlink_to(self.game)
        for runtime in (self.game, self.game / "runtime", self.runtime):
            with self.subTest(runtime=runtime):
                with self.assertRaisesRegex(ValueError, "outside the game"):
                    setup.install_spice2x(self.game, runtime, include_nvidia_stubs=True)
                with self.assertRaises(ValueError):
                    setup.install_nvidia_stubs(runtime)
        self.urlopen.assert_not_called()
        self.assertEqual(outside.read_bytes(), b"preserve")
        self.assertEqual(list(self.game.iterdir()), [dll])

    def test_reject_runtime_redirected_to_game_during_download(self):
        dll = write(self.game / "bm2dx.dll", pe())

        def responses():
            release, archive = self.downloads(self.archive(self.files))
            yield release
            self.runtime.symlink_to(self.game)
            yield archive

        self.urlopen.side_effect = responses()
        with self.assertRaisesRegex(ValueError, "changed during download"):
            setup.install_spice2x(self.game, self.runtime, include_nvidia_stubs=True)
        self.assertEqual(list(self.game.iterdir()), [dll])


class DirectxInstallTests(RuntimeTest):
    def test_missing_extractor_skips_download(self):
        with mock.patch("shutil.which", return_value=None), self.assertRaisesRegex(RuntimeError, "cabextract or bsdtar"):
            setup.install_directx(self.runtime)
        self.urlopen.assert_not_called()

    def test_extract_and_verify_both_cabinets_with_each_tool(self):
        # Exercise the real directx.prepare checks with hashes of our synthetic CAB and DLL data.
        libs, libs_x86, xact = (
            {lib: (name, hashlib.sha256(name.encode()).hexdigest(), hashlib.sha256(pe()).hexdigest())
             for lib, (name, _, _) in table.items()} for table in (directx.LIBS, directx.LIBS_X86, directx.XACT))

        def extract(cmd, *, stdout, check, timeout):
            self.assertEqual(cmd[0], tool)
            self.assertTrue(check)
            self.assertEqual(timeout, 60)
            redist, name = cmd[-2:] if tool == "bsdtar" else reversed(cmd[-2:])
            self.assertEqual(Path(redist).read_bytes(), b"redist")
            stdout.write(name.encode())

        for tool in ("cabextract", "bsdtar"):
            runtime = self.runtime / tool
            self.urlopen.side_effect = [io.BytesIO(b"redist")]
            with (
                self.subTest(tool=tool),
                mock.patch("shutil.which", side_effect=lambda name: tool if name == tool else None),
                mock.patch("subprocess.run", side_effect=extract),
                mock.patch("subprocess.check_output", return_value=pe()) as unpack,
                mock.patch.object(directx, "LIBS", libs), mock.patch.object(directx, "LIBS_X86", libs_x86),
                mock.patch.object(directx, "XACT", xact),
            ):
                result = setup.install_directx(runtime)
                self.assertEqual(unpack.call_count, len(libs) + len(libs_x86) + len(xact))
                self.assertEqual({path.stem for path in (runtime / "directx/x86").iterdir()}, set(libs_x86))
                self.assertEqual(result, {lib: runtime / "directx" / f"{lib}.dll" for lib in (*libs, *xact)})
                for path in result.values():
                    self.assertEqual(path.read_bytes(), pe())

    def test_invalid_cabinets_fail_verification(self):
        self.urlopen.side_effect = [io.BytesIO(b"redist")]
        with mock.patch("shutil.which", return_value="cabextract"), mock.patch("subprocess.run"):
            with self.assertRaisesRegex(RuntimeError, "Failed to install"):
                setup.install_directx(self.runtime)
        self.assertFalse(self.runtime.exists())


class CliTests(RuntimeTest):
    def test_tdj_fullscreen_syncs_only_at_desktop_resolution_and_refresh(self):
        write(self.game / "spice64.exe", pe())
        write(self.game / "prop/ea3-config.xml", b"<ea3><soft><model>LDJ</model></soft></ea3>")
        write(self.game / "modules/bm2dx.dll", pe_importing("d3d9.dll"))
        write(self.game / "modules/libaio.dll", pe())
        opts = {"game": str(self.game), "runtime": str(self.runtime), "keep-refresh": True}
        monitors = {"DP": cli.display.Monitor(3456, 1944, 0, 0, 119.95),
                    "HDMI": cli.display.Monitor(1920, 1080, 786, 1944, 59.96)}
        with (
            mock.patch.dict(os.environ, {"HOME": str(self.home), "WINEPREFIX": str(self.home / "prefix")}, clear=True),
            mock.patch.object(setup, "select_wine", return_value=("wine", "system PATH")),
            mock.patch.object(cli, "prepare_prefix"),
            mock.patch.object(cli, "emulate_display_modes"),
            mock.patch.object(cli.display, "list_monitors", return_value=monitors),
            mock.patch.object(cli.audio, "find_pipewire_daemon", return_value=None),
            mock.patch.object(directx, "prepare", return_value={}),
            mock.patch("shutil.which", return_value="/usr/bin/wine"),
            mock.patch.object(sp, "Popen") as popen,
        ):
            popen.return_value.wait.return_value = 0

            def launch(*args):
                self.assertEqual(cli.run(opts, ["-iidxtdj", *args]), 0)
                return popen.call_args.args[0], popen.call_args.kwargs["env"]["DXVK_CONFIG"]

            args, dxvk = launch("-iidxnorec")
            self.assertNotIn("-w", args)
            self.assertEqual(args[args.index("-forceres") + 1], "3456,1944")
            self.assertNotIn("-forceressub", args)
            self.assertEqual(dxvk, "d3d9.maxFrameLatency = 1")
            args, dxvk = launch("-forceres", "1920,1080")
            self.assertEqual(args.count("-forceres"), 1)
            self.assertIn("d3d9.presentInterval = 0", dxvk)
            args, dxvk = launch("-w")
            self.assertNotIn("-forceres", args)
            self.assertEqual(dxvk, "d3d9.maxFrameLatency = 1")
            monitors["DP"] = monitors["DP"]._replace(refresh_hz=165)
            args, dxvk = launch()
            self.assertNotIn("-forceres", args)
            self.assertIn("d3d9.maxFrameRate = 120", dxvk)

    def test_spice2x_and_stubs_flags_separately_and_together(self):
        write(self.game / "bm2dx.dll", pe(0x014C))
        stubs = {name: self.runtime / "stubs64" / name for name in setup.NVIDIA_STUB_DLLS}
        for install, include in ((True, False), (False, True), (True, True)):
            flags = (["--install-spice2x"] if install else []) + (["--install-nvidia-stubs"] if include else [])
            opts, args = cli.parse_cli(["--game", str(self.game), "--runtime", str(self.runtime),
                                        *flags, "--", "--install-spice2x", "--install-nvidia-stubs"])
            self.assertEqual(args, ["--install-spice2x", "--install-nvidia-stubs"])
            result = setup.Spice2xInstallResult("v1", self.game / "spice.exe", self.game / "spicecfg.exe",
                                                stubs if include else {}, game.detect_game_data(self.game))
            with (
                self.subTest(flags=flags),
                mock.patch.object(setup, "install_spice2x", return_value=result) as spice,
                mock.patch.object(setup, "install_nvidia_stubs", return_value=(stubs, "v1")) as standalone,
                mock.patch.object(setup, "select_wine") as wine,
                mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
            ):
                self.assertEqual(cli.run(opts, args), 0)
                wine.assert_not_called()
                if install:
                    spice.assert_called_once_with(self.game, self.runtime, include_nvidia_stubs=include, channel=None)
                    standalone.assert_not_called()
                    self.assertNotIn("--exe", stdout.getvalue())
                else:
                    standalone.assert_called_once_with(self.runtime)
                    spice.assert_not_called()
                self.assertEqual("stubs64" in stdout.getvalue(), include)
                self.assertIn("v1", stdout.getvalue())

    def test_spice2x_channel(self):
        opts, args = cli.parse_cli(["--game", str(self.game), "--install-spice2x", "--spice2x-channel=stable"])
        result = setup.Spice2xInstallResult("26-12-07", self.game / "spice64.exe", self.game / "spicecfg.exe", {},
                                            mock.Mock(title="beatmania IIDX"))
        with (
            mock.patch.object(setup, "install_spice2x", return_value=result) as install,
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            self.assertEqual(cli.run(opts, args), 0)
        self.assertEqual(install.call_args.kwargs["channel"], "stable")
        self.assertIn("Warning: versions before 26-12-21 can crash", stdout.getvalue())
        with self.assertRaisesRegex(ValueError, "stable or prerelease"):
            cli.parse_cli(["--spice2x-channel", "nightly"])
        with self.assertRaisesRegex(ValueError, "needs --install-spice2x"):
            cli.run({"game": str(self.game), "spice2x-channel": "stable"}, [])

    def test_check_reports_required_stubs_and_missing_launcher(self):
        write(self.game / "bm2dx.dll", pe(0x014C))

        def check(model):
            info = game.GameInfo(model, "", None, self.game, {}, "")
            report, ok = cli.check_setup(self.game, "spice64.exe", self.runtime, self.home / "state",
                                         info, "wine", self.home / "prefix", "test", {}, {}, {})
            self.assertFalse(ok)
            return report

        with (
            mock.patch.dict(os.environ, {"HOME": str(self.home)}),
            mock.patch.object(cli.pcsc, "inspect"),
            mock.patch.object(cli, "_has_lib", return_value=True),
            mock.patch.object(cli.diagnostics, "check_vulkan_driver", return_value="ok"),
            mock.patch("shutil.which", return_value=None),
            mock.patch.object(cli.config, "bundled_runtime_dir", return_value=self.home / "bundled"),
            mock.patch.object(setup, "missing_nvidia_dlls", return_value=["nvcuda.dll"]) as needed,
        ):
            report = check("LDJ")
            self.assertIn(f"Missing spice64.exe in {self.game}", report)
            self.assertIn("--install-spice2x", report)
            self.assertIn("--exe spice.exe", report)
            self.assertIn("Fix   beatmania IIDX can't start without nvcuda.dll", report)
            self.assertIn("--install-nvidia-stubs", report)
            needed.return_value = []
            self.assertNotIn("--install-nvidia-stubs", check("KFC"))
            needed.return_value = ["nvcuda.dll"]
            for name in setup.NVIDIA_STUB_DLLS:
                write(self.runtime / "stubs64" / name, pe())
            report = check("KFC")
            self.assertIn(f"NVIDIA stubs      nvcuda.dll ({self.runtime / 'stubs64'})", report)
            self.assertNotIn("--install-nvidia-stubs", report)

    def test_installs_can_run_together_without_game_executable_or_wine(self):
        opts, args = cli.parse_cli(["--game", str(self.game), "--runtime", str(self.runtime),
                                    "--install-dxvk", "--install-directx", "--", "--install-dxvk"])
        self.assertEqual(args, ["--install-dxvk"])
        with (
            mock.patch.object(setup, "install_dxvk", return_value=(self.runtime / "dxvk/d3d9.dll", "v2.5")) as dxvk,
            mock.patch.object(setup, "install_directx", return_value={"lib": self.runtime / "lib.dll"}) as dx,
            mock.patch.object(setup, "select_wine") as wine,
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            self.assertEqual(cli.run(opts, args), 0)
        dxvk.assert_called_once_with(self.runtime)
        dx.assert_called_once_with(self.runtime)
        wine.assert_not_called()
        self.assertIn("v2.5", stdout.getvalue())
        self.assertIn("lib.dll", stdout.getvalue())
        self.assertEqual(list(self.game.iterdir()), [])

    def test_reject_install_inside_game_including_symlink(self):
        self.runtime.mkdir()
        (self.runtime / "dxvk").symlink_to(self.game)
        (self.runtime / "stubs64").symlink_to(self.game)
        for runtime in (self.game, self.game / "runtime", self.runtime):
            for flag in ("install-dxvk", "install-nvidia-stubs"):
                with self.subTest(runtime=runtime, flag=flag), self.assertRaisesRegex(RuntimeError, "outside the game"):
                    cli.run({"game": str(self.game), "runtime": str(runtime), flag: True}, [])
        self.urlopen.assert_not_called()
        self.assertEqual(list(self.game.iterdir()), [])

    def test_check_suggests_install_commands(self):
        info = game.GameInfo("KFC", "G", "KFC", self.game, {}, "")
        with (
            mock.patch.dict(os.environ, {"HOME": str(self.home)}),
            mock.patch.object(cli.pcsc, "inspect"),
            mock.patch.object(cli, "_has_lib", return_value=True),
            mock.patch.object(cli.diagnostics, "check_vulkan_driver", return_value="ok"),
            mock.patch("shutil.which", return_value=None),
        ):
            report, _ = cli.check_setup(self.game, "spice64.exe", self.runtime, self.home / "state",
                                        info, "wine", self.home / "prefix", "test", {}, {}, {})
        self.assertIn("--install-dxvk", report)
        self.assertIn("--install-directx", report)

    def test_launch_honors_wine_overrides_and_only_links_external_dxvk(self):
        prefix = self.home / "prefix"
        target = prefix / "drive_c/windows/system32/d3d9.dll"
        target.parent.mkdir(parents=True)
        write(prefix / "user.reg", b'"EmulateModeset"="Y"')
        write(self.game / "spice64.exe")
        cache = write(self.lutris / "runtime/dxvk/2.5/x64/d3d9.dll", pe())
        opts = {"game": str(self.game), "runtime": str(self.runtime), "wine-prefix": str(prefix)}
        env = {"HOME": str(self.home), "XDG_DATA_HOME": str(self.home / "data"), "SPICE2X_WINE": "~/env-wine"}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(cli.display, "list_monitors", return_value={}),
            mock.patch("shutil.which", side_effect=lambda exe: exe),
            mock.patch("subprocess.Popen") as popen,
        ):
            popen.return_value.wait.return_value = 0
            self.assertEqual(cli.run(opts, []), 0)
            self.assertEqual(popen.call_args.args[0][0], str(self.home / "env-wine"))
            self.assertTrue(target.is_symlink())
            self.assertEqual(target.resolve(), cache)
            self.assertIn("d3d9=n,b", popen.call_args.kwargs["env"]["WINEDLLOVERRIDES"])
            self.assertFalse((self.game / "d3d9.dll").exists())

            target.unlink()
            local = write(self.game / "d3d9.dll", pe() + b"game")
            self.assertEqual(cli.run({**opts, "wine": "~/cli-wine"}, []), 0)
            self.assertEqual(popen.call_args.args[0][0], str(self.home / "cli-wine"))
            self.assertNotIn("d3d9=n,b", popen.call_args.kwargs["env"]["WINEDLLOVERRIDES"])
            self.assertFalse(target.is_symlink())
            self.assertEqual(local.read_bytes(), pe() + b"game")

    def test_ujk_gets_direct3d_11_and_the_dll_wine_lacks(self):
        prefix = self.home / "prefix"
        system32 = prefix / "drive_c/windows/system32"
        system32.mkdir(parents=True)
        write(prefix / "user.reg", b'"EmulateModeset"="Y"')
        write(self.game / "spice64.exe")
        for name in ("d3d9.dll", "d3d11.dll", "dxgi.dll"):
            write(self.runtime / "dxvk" / name, pe())
        write(self.runtime / "plugins/d3d10warp.dll", pe())
        info = game.GameInfo("UJK", "A", None, self.game / "modules", {}, "")
        opts = {"game": str(self.game), "runtime": str(self.runtime), "wine-prefix": str(prefix), "wine": "wine"}
        with (
            mock.patch.dict(os.environ, {"HOME": str(self.home), "XDG_DATA_HOME": str(self.home / "data")}, clear=True),
            mock.patch.object(cli.game, "resolve_game", return_value=info),
            mock.patch.object(cli.display, "list_monitors", return_value={}),
            mock.patch("shutil.which", side_effect=lambda exe: exe),
            mock.patch("subprocess.Popen") as popen,
        ):
            popen.return_value.wait.return_value = 0
            self.assertEqual(cli.run(opts, []), 0)
        overrides = popen.call_args.kwargs["env"]["WINEDLLOVERRIDES"].split(";")
        for name in ("d3d11", "dxgi", "d3d10warp"):
            self.assertIn(f"{name}=n,b", overrides)
            self.assertTrue((system32 / f"{name}.dll").is_symlink())
        self.assertNotIn("d3d9=n,b", overrides)
        self.assertEqual({path.name for path in self.game.iterdir()}, {"spice64.exe"})

    def test_launching_a_32_bit_game_only_uses_32_bit_files(self):
        prefix = self.home / "prefix"
        windows = prefix / "drive_c/windows"
        for folder in ("system32", "syswow64"):
            (windows / folder).mkdir(parents=True)
        write(prefix / "user.reg", b'"EmulateModeset"="Y"')
        write(self.game / "spice.exe")
        write(self.game / "bm2dx.dll", pe(0x014C))
        for name in ("SpiceWMA.dll", "dsdmo.dll"):
            write(self.runtime / "plugins" / name, pe())
        dsdmo = write(self.runtime / "plugins/x32/dsdmo.dll", pe(0x014C))
        write(self.runtime / "dxvk/d3d9.dll", pe())
        dxvk = write(self.runtime / "dxvk/x32/d3d9.dll", pe(0x014C))
        info = game.GameInfo("LDJ", "A", None, self.game, {}, "")
        opts = {"game": str(self.game), "runtime": str(self.runtime), "wine-prefix": str(prefix), "wine": "wine"}
        with (
            mock.patch.dict(os.environ, {"HOME": str(self.home), "XDG_DATA_HOME": str(self.home / "data")}, clear=True),
            mock.patch.object(cli.game, "resolve_game", return_value=info),
            mock.patch.object(cli.directx, "prepare", return_value={}) as directx_files,
            mock.patch.object(cli, "replace_japanese_fonts"),
            mock.patch.object(cli.display, "list_monitors", return_value={}),
            mock.patch("shutil.which", side_effect=lambda exe: exe),
            mock.patch("subprocess.Popen") as popen,
        ):
            popen.return_value.wait.return_value = 0
            self.assertEqual(cli.run(opts, []), 0)
        self.assertEqual(directx_files.call_args.args[-1], "x86")
        self.assertEqual(popen.call_args.args[0][1], "spice.exe")
        self.assertNotIn("SpiceWMA.dll", popen.call_args.args[0])
        self.assertEqual(list((windows / "system32").iterdir()), [])
        self.assertEqual({link.name: link.resolve() for link in (windows / "syswow64").iterdir()},
                         {"d3d9.dll": dxvk, "dsdmo.dll": dsdmo})
        self.assertIn("dsdmo=n,b", popen.call_args.kwargs["env"]["WINEDLLOVERRIDES"].split(";"))

    def test_32_bit_game_uses_wine_dsdmo_when_32_bit_plugin_is_missing_or_disabled(self):
        prefix = self.home / "prefix"
        windows = prefix / "drive_c/windows"
        for folder in ("system32", "syswow64"):
            (windows / folder).mkdir(parents=True)
        write(prefix / "user.reg", b'"EmulateModeset"="Y"')
        write(self.game / "spice.exe")
        write(self.game / "bm2dx.dll", pe(0x014C))
        write(self.runtime / "plugins/dsdmo.dll", pe())
        info = game.GameInfo("LDJ", "A", None, self.game, {}, "")
        base_opts = {"game": str(self.game), "runtime": str(self.runtime), "wine-prefix": str(prefix), "wine": "wine"}

        def launch(extra_opts=None):
            with (
                mock.patch.dict(os.environ, {"HOME": str(self.home), "XDG_DATA_HOME": str(self.home / "data")},
                                clear=True),
                mock.patch.object(cli.config, "bundled_runtime_dir", return_value=self.home / "bundled"),
                mock.patch.object(cli.game, "resolve_game", return_value=info),
                mock.patch.object(cli.directx, "prepare", return_value={}),
                mock.patch.object(cli, "replace_japanese_fonts"),
                mock.patch.object(cli.display, "list_monitors", return_value={}),
                mock.patch("shutil.which", side_effect=lambda exe: exe),
                mock.patch("subprocess.Popen") as popen,
            ):
                popen.return_value.wait.return_value = 0
                self.assertEqual(cli.run(base_opts | (extra_opts or {}), []), 0)
            return popen.call_args.kwargs["env"]["WINEDLLOVERRIDES"].split(";")

        # Without plugins/x32/dsdmo.dll, never link the 64-bit dsdmo.dll into syswow64.
        overrides = launch()
        self.assertEqual(list((windows / "system32").iterdir()), [])
        self.assertEqual(list((windows / "syswow64").iterdir()), [])
        self.assertNotIn("dsdmo=n,b", overrides)

        # With plugins/x32/dsdmo.dll present, --wine-effects still forces Wine's built-in DLL.
        write(self.runtime / "plugins/x32/dsdmo.dll", pe(0x014C))
        overrides = launch({"wine-effects": True})
        self.assertEqual(list((windows / "syswow64").iterdir()), [])
        self.assertIn("dsdmo=b", overrides)
        self.assertNotIn("dsdmo=n,b", overrides)

    def test_launching_pan_uses_microsoft_shader_dlls(self):
        prefix = self.home / "prefix"
        system32 = prefix / "drive_c/windows/system32"
        system32.mkdir(parents=True)
        write(prefix / "user.reg", b'"EmulateModeset"="Y"')
        write(self.game / "spice64.exe")
        dlls = {name: write(self.runtime / f"directx/{name}.dll", pe()) for name in directx.LIBS}
        opts = {"game": str(self.game), "runtime": str(self.runtime), "wine-prefix": str(prefix), "wine": "wine"}
        with (
            mock.patch.dict(os.environ, {"HOME": str(self.home), "XDG_DATA_HOME": str(self.home / "data")}, clear=True),
            mock.patch.object(cli.game, "resolve_game",
                              return_value=game.GameInfo("PAN", "A", None, self.game, {}, "")),
            mock.patch.object(cli.directx, "prepare", return_value=dlls),
            mock.patch.object(cli.display, "list_monitors", return_value={}),
            mock.patch("shutil.which", side_effect=lambda exe: exe),
            mock.patch("subprocess.Popen") as popen,
        ):
            popen.return_value.wait.return_value = 0
            self.assertEqual(cli.run(opts, []), 0)
        self.assertEqual({link.name: link.resolve() for link in system32.iterdir()},
                         {f"{name}.dll": dll for name, dll in dlls.items()})
        self.assertIn("maxFrameRate = 60;", popen.call_args.kwargs["env"]["DXVK_CONFIG"])

    def test_architecture_follows_the_executable_then_the_game(self):
        self.assertEqual(game.game_arch(self.game, "spice.exe"), "x86")
        self.assertEqual(game.game_arch(self.game, "spice64.exe"), "x64")
        self.assertEqual(game.game_arch(self.game, "custom.exe"), "x64")
        write(self.game / "modules/arkmdxp3.dll", pe(0x014C))
        self.assertEqual(game.game_arch(self.game, "custom.exe"), "x86")


if __name__ == "__main__":
    unittest.main()
