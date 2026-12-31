"""Japanese font replacements for older games."""
import contextlib
import io
import os
from pathlib import Path
import subprocess as sp
import tempfile
import unittest
from unittest import mock

from spice2tux import __main__ as cli
from spice2tux import display, fonts, game

GOTHIC, DFP, DFG = "ＭＳ ゴシック", "ＤＦＰ中丸ゴシック体", "ＤＦＧ中丸ゴシック体"
GOTHIC_1252 = "\u201al\u201ar \u0192S\u0192V\u0192b\u0192N"
DFP_1252 = "\u201ac\u201ae\u201ao\u2019\u2020\u0160\xdb\u0192S\u0192V\u0192b\u0192N\u2018\xcc"
DFG_1252 = "\u201ac\u201ae\u201af\u2019\u2020\u0160\xdb\u0192S\u0192V\u0192b\u0192N\u2018\xcc"
MONO, SANS = "Noto Sans Mono CJK JP", "Noto Sans CJK JP"
ALL = {"MS Gothic": MONO, GOTHIC: MONO, GOTHIC_1252: MONO, DFP: SANS, DFP_1252: SANS, DFG: SANS, DFG_1252: SANS}
FC_LIST = f"""Noto Sans CJK KR
Noto Sans CJK JP,Noto Sans CJK JP Black
Noto Sans Mono CJK KR
{MONO}
WenQuanYi Zen Hei,文泉驛正黑,文泉驿正黑
"""
# Copied from a user.reg that Wine 11 wrote.
USER_REG = r'''WINE REGISTRY Version 2

[Software\\Wine\\Drivers] 1798371108
"Graphics"="x11"

[Software\\Wine\\Fonts\\Replacements] 1798371108
#time=1dd95f5dc445024
"MS Gothic"="Noto Sans Mono CJK JP"
"\x201ac\x201ae\x201af\x2019\x2020\x160\xdb\x192S\x192V\x0192b\x192N\x2018\xcc"="Noto Sans CJK JP"
"\x201ac\x201ae\x201ao\x2019\x2020\x160\xdb\x192S\x192V\x0192b\x192N\x2018\xcc"="Noto Sans CJK JP"
"\x201al\x201ar \x192S\x192V\x0192b\x192N"="Noto Sans Mono CJK JP"
"\xff24\xff26\xff27\x4e2d\x4e38\x30b4\x30b7\x30c3\x30af\x4f53"="Noto Sans CJK JP"
"\xff24\xff26\xff30\x4e2d\x4e38\x30b4\x30b7\x30c3\x30af\x4f53"="Noto Sans CJK JP"
"\xff2d\xff33 \x30b4\x30b7\x30c3\x30af"="Noto Sans Mono CJK JP"

[Software\\Wine\\X11 Driver] 1798371108
"EmulateModeset"="Y"
'''


for _name in ("HYPRLAND_INSTANCE_SIGNATURE", "WAYLAND_DISPLAY"):  # Launches here must not reach a real desktop.
    os.environ.pop(_name, None)


class FontTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.prefix = Path(folder.name)
        (self.prefix / "drive_c").mkdir()

    def replace(self, listed=FC_LIST):
        """Set up the fonts, and return the .reg text for each time Wine ran."""
        imported = []
        self.commands = []

        def run(command, **kwargs):
            self.commands.append(command[0])
            if command[0] == "fc-list":
                if isinstance(listed, Exception):
                    raise listed
                return sp.CompletedProcess(command, 0, listed.encode())
            self.assertEqual(command[:3], ["wine", "reg", "import"])
            self.assertEqual(kwargs["cwd"], self.prefix / "drive_c")
            imported.append((kwargs["cwd"] / command[3]).read_bytes())
            return sp.CompletedProcess(command, 0)

        self.log = io.StringIO()
        with mock.patch.object(sp, "run", side_effect=run):
            cli.replace_japanese_fonts("wine", {}, self.prefix, self.log)
        self.assertEqual(list((self.prefix / "drive_c").iterdir()), [])
        return imported

    def test_names_are_misread_the_way_windows_does(self):
        self.assertEqual(fonts.misread_name("MS Gothic"), "MS Gothic")
        self.assertEqual(fonts.misread_name(GOTHIC), GOTHIC_1252)
        self.assertEqual(fonts.misread_name(DFP), DFP_1252)
        self.assertEqual(fonts.misread_name(DFG), DFG_1252)
        # CP1252 has no character for the bytes 81, 8D, 8F, 90 and 9D.
        self.assertEqual(fonts.misread_name("　構十績昔"), "\x81@\x8d\\\x8f\\\x90\xd1\x90\xcc")

    def test_japanese_fonts_are_preferred_over_korean_and_chinese_ones(self):
        with mock.patch.object(sp, "run", return_value=sp.CompletedProcess([], 0, FC_LIST.encode())):
            families = fonts.installed_families()
        self.assertIn("Noto Sans CJK KR", families)
        self.assertIn("文泉驛正黑", families)
        self.assertNotIn("", families)
        self.assertEqual(fonts.choose(families), ALL)

    def test_other_fonts_are_used_when_noto_is_missing(self):
        chosen = fonts.choose({"IPAPGothic", "IPAGothic", "Noto Sans CJK KR"})
        self.assertEqual((chosen[GOTHIC], chosen[DFP_1252]), ("IPAGothic", "IPAPGothic"))
        self.assertEqual(set(fonts.choose({MONO}).values()), {MONO})
        self.assertEqual(set(fonts.choose({"Zen Font", "Another Font", "Another Font Black"}).values()), {"Another Font"})

    def test_a_real_ms_gothic_is_used_and_not_replaced(self):
        chosen = fonts.choose({"MS Gothic", GOTHIC, MONO, SANS})
        self.assertNotIn("MS Gothic", chosen)
        self.assertEqual((chosen[GOTHIC_1252], chosen[DFP]), ("MS Gothic", SANS))

    def test_nothing_happens_without_a_japanese_font(self):
        for listed in ("", "\n", FileNotFoundError("fc-list"), sp.TimeoutExpired("fc-list", 10),
                       sp.CalledProcessError(1, "fc-list")):
            with self.subTest(listed=listed):
                self.assertEqual(self.replace(listed), [])
                self.assertEqual(self.commands, ["fc-list"])

    def test_a_new_prefix_gets_every_name_from_one_wine_command(self):
        data, = self.replace()
        self.assertEqual(self.commands, ["fc-list", "wine"])
        self.assertTrue(data.startswith(b"\xff\xfe"))
        lines = data.decode("utf-16").split("\r\n")
        self.assertEqual(lines[:3], ["Windows Registry Editor Version 5.00", "",
                                     r"[HKEY_CURRENT_USER\Software\Wine\Fonts\Replacements]"])
        self.assertEqual(sorted(lines[3:-1]), sorted(f'"{name}"="{font}"' for name, font in ALL.items()))
        self.assertEqual(lines[-1], "")

    def test_quotes_and_backslashes_are_escaped(self):
        text = fonts.registry_file({'a"b': "c\\d"}).decode("utf-16")
        self.assertIn(r'"a\"b"="c\\d"', text)

    def test_wines_escaped_names_are_read_back(self):
        self.assertEqual(fonts.existing_replacements(self.prefix), set())
        (self.prefix / "user.reg").write_text(USER_REG)
        self.assertEqual(fonts.existing_replacements(self.prefix), {name.casefold() for name in ALL})

    def test_later_launches_run_nothing(self):
        (self.prefix / "user.reg").write_text(USER_REG)
        self.assertEqual(self.replace(), [])
        self.assertEqual(self.commands, [])

    def test_the_players_own_replacements_stay(self):
        (self.prefix / "user.reg").write_text(
            '[Software\\\\Wine\\\\Fonts\\\\Replacements] 1\n"ms gothic"="My Font"\n'
            r'"\x201al\x201ar \x192S\x192V\x0192b\x192N"="My Font"' "\n\n"
            f'[Software\\\\Other] 1\n"{DFP}"="Not a replacement"\n', encoding="utf-8")
        data, = self.replace()
        text = data.decode("utf-16")
        self.assertNotIn("MS Gothic", text)
        self.assertNotIn(GOTHIC_1252, text)
        for name in (GOTHIC, DFP, DFP_1252, DFG, DFG_1252):
            self.assertIn(f'"{name}"="{ALL[name]}"', text)

    def test_a_failed_import_does_not_stop_the_game(self):
        (self.prefix / "drive_c").rmdir()
        with mock.patch.object(fonts, "installed_families", return_value={MONO, SANS}):
            log = io.StringIO()
            cli.replace_japanese_fonts("wine", {}, self.prefix, log)
        self.assertIn("Could not set up Japanese fonts", log.getvalue())

    def test_only_32_bit_games_get_replacements(self):
        info = game.GameInfo("LDJ", "A", None, Path("/m"), {}, "")
        for exe, expected in (("spice.exe", 1), ("spice64.exe", 0)):
            with self.subTest(exe=exe), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "game").mkdir()
                (root / "game" / exe).touch()
                with (
                    mock.patch.dict(os.environ, {"HOME": tmp, "XDG_DATA_HOME": str(root / "data")}),
                    mock.patch("shutil.which", return_value="/usr/bin/wine"),
                    mock.patch.object(cli.runtime_setup, "select_wine", return_value=("wine", "test")),
                    mock.patch.object(cli.game, "resolve_game", return_value=info),
                    mock.patch.object(cli.directx, "prepare", return_value={}),
                    mock.patch.object(cli.lights, "SYS_HIDRAW", root / "none"),
                    mock.patch.object(cli.inhibit, "inhibit_idle", lambda *_, **__: contextlib.nullcontext()),
                    mock.patch.object(display, "list_monitors", return_value={}),
                    mock.patch.object(cli, "prepare_prefix"),
                    mock.patch.object(cli, "emulate_display_modes"),
                    mock.patch.object(cli, "replace_japanese_fonts") as replace,
                    mock.patch.object(sp, "Popen") as popen,
                ):
                    popen.return_value.wait.return_value = 0
                    self.assertEqual(cli.run({"game": str(root / "game"), "exe": exe}, []), 0)
                self.assertEqual(replace.call_count, expected)


if __name__ == "__main__":
    unittest.main()
