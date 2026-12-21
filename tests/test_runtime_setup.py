"""Offline tests for local runtime discovery, downloads and CLI wiring."""
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import subprocess as sp
import tarfile
import tempfile
import unittest
from unittest import mock

from spice2tux import __main__ as cli
from spice2tux import directx, game, runtime_setup as setup


def pe(machine=0x8664):
    header = bytearray(128)
    header[:2] = b"MZ"
    struct.pack_into("<I", header, 0x3C, len(header))
    return bytes(header) + b"PE\0\0" + struct.pack("<H", machine)


def write(path, data=b""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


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
            self.steam / "steamapps/common/Proton 10/files/bin/wine": "Steam Proton",
            library / "steamapps/common/Proton 9/dist/bin/wine": "Steam Proton",
            self.home / ".steam/steam/compatibilitytools.d/GE/files/bin/wine": "Steam compatibility tool",
            self.lutris / "runners/wine/ge/bin/wine": "Lutris",
            self.home / ".config/heroic/tools/wine/latest/bin/wine": "Heroic",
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

        with mock.patch.object(setup, "_WINEHQ_ROOT", opt), mock.patch("subprocess.run", side_effect=probe) as run:
            runners = setup.discover_wine_runners(self.runtime, home=self.home, path_env=str(self.home / "bin"))
        self.assertEqual(run.call_count, len(expected))
        self.assertEqual({r.path: r.source for r in runners}, expected)
        self.assertIsNone(runners[0].version)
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
            return setup.find_dxvk_d3d9(self.game, self.runtime, home=self.home)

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

    def test_flatpak_steam_library(self):
        steam = self.home / ".var/app/com.valvesoftware.Steam/.local/share/Steam"
        library = self.home / "secondary"
        write(steam / "steamapps/libraryfolders.vdf", f'"path"\t"{library}"'.encode())
        dll = write(library / "compatibilitytools.d/GE-Proton10/files/lib64/wine/dxvk/d3d9.dll", pe())
        self.assertEqual(setup.find_dxvk_d3d9(self.game, self.runtime, home=self.home), (dll, "Proton/Lutris cache"))


class DxvkInstallTests(RuntimeTest):
    url = "https://github.com/doitsujin/dxvk/releases/download/v2.5/dxvk-2.5.tar.gz"
    member = "dxvk-2.5/x64/d3d9.dll"

    def release(self, url, digest="sha256:" + "0" * 64):
        return io.BytesIO(json.dumps({"tag_name": "v2.5", "assets": [
            {"name": "checksums.txt", "browser_download_url": "https://github.com/checksums"},
            {"name": "dxvk-native-2.5.tar.gz", "browser_download_url": "https://github.com/native"},
            {"name": "dxvk-2.5.tar.gz", "browser_download_url": url, "digest": digest},
        ]}).encode())

    def downloads(self, archive):
        """The release with this archive's checksum, then the archive."""
        return [self.release(self.url, "sha256:" + hashlib.sha256(archive.getvalue()).hexdigest()), archive]

    def archive(self, name, data, kind=tarfile.REGTYPE):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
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


class DirectxInstallTests(RuntimeTest):
    def test_missing_extractor_skips_download(self):
        with mock.patch("shutil.which", return_value=None), self.assertRaisesRegex(RuntimeError, "cabextract or bsdtar"):
            setup.install_directx(self.runtime)
        self.urlopen.assert_not_called()

    def test_extract_and_verify_both_cabinets_with_each_tool(self):
        # Exercise the real directx.prepare checks with hashes of our synthetic CAB and DLL data.
        libs = {lib: (name, hashlib.sha256(name.encode()).hexdigest(), hashlib.sha256(pe()).hexdigest())
                for lib, (name, _, _) in directx.LIBS.items()}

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
                mock.patch.object(directx, "LIBS", libs),
            ):
                result = setup.install_directx(runtime)
                self.assertEqual(unpack.call_count, len(libs))
                self.assertEqual(result, {lib: runtime / "directx" / f"{lib}.dll" for lib in libs})
                for path in result.values():
                    self.assertEqual(path.read_bytes(), pe())

    def test_invalid_cabinets_fail_verification(self):
        self.urlopen.side_effect = [io.BytesIO(b"redist")]
        with mock.patch("shutil.which", return_value="cabextract"), mock.patch("subprocess.run"):
            with self.assertRaisesRegex(RuntimeError, "Failed to install"):
                setup.install_directx(self.runtime)
        self.assertFalse(self.runtime.exists())


class CliTests(RuntimeTest):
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
        for runtime in (self.game, self.game / "runtime", self.runtime):
            with self.subTest(runtime=runtime), self.assertRaisesRegex(RuntimeError, "outside the game"):
                cli.run({"game": str(self.game), "runtime": str(runtime), "install-dxvk": True}, [])
        self.urlopen.assert_not_called()
        self.assertEqual(list(self.game.iterdir()), [])

    def test_check_suggests_install_commands(self):
        info = game.GameInfo("KFC", "G", "KFC", self.game, {}, "")
        with (
            mock.patch.dict(os.environ, {"HOME": str(self.home)}),
            mock.patch.object(cli.pcsc, "inspect"),
            mock.patch.object(cli, "_has_lib", return_value=True),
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
        write(prefix / "user.reg")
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


if __name__ == "__main__":
    unittest.main()
