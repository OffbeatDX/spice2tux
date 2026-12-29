"""Hiding private details. Every address, card and name here is invented."""
from pathlib import Path
import time
import unittest

from spice2tux import game, privacy

HOME = Path("/home/user")


def hide(text, *private):
    return privacy.hide(text, private, HOME)


class HideTests(unittest.TestCase):
    def test_private_values_are_hidden(self):
        for text, expected in {
            "id: E004010012345678": "id: [hidden]",
            "id: 0000000012345678ABCD": "id: [hidden]",
            "id: e004-0100-1234-5678.": "id: [hidden].",
            "uid 01 2E 4D 11 22 33 44 55": "uid [hidden]",
            'hardid : "01201000001234ABCDEF"': 'hardid : "[hidden]"',
            "services http://play.example.test:8083/a?b=1": "services http://[hidden]",
            r'{"url":"https:\/\/files.example.test\/a?X-Signature=ab"}': r'{"url":"https:\/\/[hidden]"}',
            "http://me:word@127.0.0.1/": "http://[hidden]",
            "connect(203.0.113.20:80)": "connect([hidden]:80)",
            "stat: 203.0.113.9+80": "stat: [hidden]+80",
            "ip=fe80::1c2d:3e4f, mac=02:a:3:4b:5e:cf": "ip=[hidden], mac=[hidden]",
            "mail me@example.test now": "mail [hidden] now",
            "Launching: wine spice64.exe -w -url example.test:80 -p ABC -card0 'a b' -ea":
                "Launching: wine spice64.exe -w -url [hidden] -p [hidden] -card0 [hidden] -ea",
            "Running pre-launch script: /x.sh --api-token abc123 --password=hunter2":
                "Running pre-launch script: /x.sh [hidden]",
            "Running post-exit script: '/a b/x.sh' --password -Secret123": "Running post-exit script: '/a b/x.sh' [hidden]",
            "Pre-launch script /x.sh '--password=a b c'\nPost-exit script  /y.sh": "Pre-launch script /x.sh [hidden]\nPost-exit script  /y.sh",
            "Launching: wine spice64.exe -apipass='my' secret pass -w -obspass \"a\" b": "Launching: wine spice64.exe -apipass=[hidden] -w -obspass [hidden]",
            "Launching: wine spice64.exe -apipass=\"my\"secret pass -obspass=''secret pass -p \"a\"b c -w":
                "Launching: wine spice64.exe -apipass=[hidden] -obspass=[hidden] -p [hidden] -w",
            "Pre-launch script '/x.sh a secret": "Pre-launch script [hidden]",
            "Launching: wine spice64.exe -apipass -my secret words -w -p A B": "Launching: wine spice64.exe -apipass [hidden] -w -p [hidden]",
            '{"access_token": "abc.def", "n": 1}': '{"access_token": "[hidden]", "n": 1}',
            "Authorization: Bearer abc.def": "Authorization: [hidden]",
            "query:?X-Amz-Credential=abc%2F1&X-Amz-Signature=12ab&n=1": "query:?X-Amz-Credential=[hidden]",
            "peer 2001:db8::1: connected": "peer [hidden]: connected",
            "host:2001:db8::1 node:fe80::1c2d:3e4f%eth0": "host:[hidden] node:[hidden]",
            "to 2001:db8:1:2:3:4:5:6:8083, [2001:db8::1]:80": "to [hidden]:8083, [[hidden]]:80",
            "peer 2001:db8::1:203.0.113.9": "peer [hidden]",
            '{"password": "my secret pass", "pin": 1234}': '{"password": "[hidden]", "pin": [hidden]}',
            r'{"password": "a\"b c"}': '{"password": "[hidden]"}',
            r'{\"token\":\"a b\"}': r'{\"token\":\"[hidden]\"}',
            'password="cut off': 'password="[hidden]',
            "(password: hunter2)": "(password: [hidden])",
            "password=abc*def;ghi,jkl&mno": "password=[hidden]",
            "card_pin=1234 user_pass=hunter2 authpass=1234 passcode=5678 apipass=secret1":
                "card_pin=[hidden] user_pass=[hidden] authpass=[hidden] passcode=[hidden] apipass=[hidden]",
            "x.exe -apipass -mysecret -obspass *mysecret*": "x.exe -apipass [hidden] -obspass [hidden]",
            '<card><pass __type="str">1234</pass></card>': '<card><pass __type="str">[hidden]</pass></card>',
            "connect(http://play.example.test)\nping play.example.test.":
                "connect(http://[hidden])\nping [hidden].",
            "http://example.test/core\nconnect(sub.example.test:80)": "http://[hidden]\nconnect([hidden]:80)",
            r'"https:\\/\\/files.example.test\\/a"': r'"https:\\/\\/[hidden]"',
            "to=https%3A%2F%2Fplay.example.test%2Fcore": "to=https%3A%2F%2F[hidden]",
            "pcbid: 0120-1000-0012-3456-789A": "pcbid: [hidden]",
            "card: E004 0100 1234 5678, E004:0100:1234:5678": "card: [hidden], [hidden]",
            "uid: 04:A1:B2:C3:D4:E5:F6": "uid: [hidden]",
            "pcbid: 01:20:10:00:00:12:34:56:78:9A": "pcbid: [hidden]",
            "route 203.0.113.0/24": "route [hidden]/24",
            "http://play.example.test/a\nmail a.b@play.example.test": "http://[hidden]\nmail [hidden]",
            "I:ea3: 203.0.113.9": "I:ea3: [hidden]",
            "I:avs-ea3: 203.0.113.9": "I:avs-ea3: [hidden]",
            "M:avs2-core: 203.0.113.9": "M:avs2-core: [hidden]",
            "<user_pass>5678</user_pass><card_pin>1234</card_pin>":
                "<user_pass>[hidden]</user_pass><card_pin>[hidden]</card_pin>",
            'curl -H "Authorization: Token tok456"': 'curl -H "Authorization: [hidden]"',
            "mac:02:1a:3b:4c:5d:6e uid:04:A1:B2:C3:D4:E5:F6 02:1a:3b:4c:5d:6e: up":
                "mac:[hidden] uid:[hidden] [hidden]: up",
            "server version 203.0.113.9:8083": "server version [hidden]:8083",
            "[/home/name] <p>/home/name</p>": "[/home/[hidden]] <p>/home/[hidden]</p>",
            "http://desktop:8083/core\nDesktop: KDE": "http://[hidden]\nDesktop: KDE",
            "/home/user/games": "~/games",
            r"Z:\home\user\games": r"Z:\home\[hidden]\games",
            r"C:\users\user\AppData": r"C:\users\[hidden]\AppData",
            "/run/media/user/disk": "/run/media/[hidden]/disk",
            "/home/user-b/x": "/home/[hidden]/x",
        }.items():
            with self.subTest(text):
                self.assertEqual(hide(text), expected)
                self.assertEqual(hide(expected), expected)

    def test_useful_details_stay(self):
        for text in (
            "soft ID LDJ:J:D:A:2015000000", "[2015/01/02 17:48:59] M:iidx: ready", "version string: 2.17.0.4", "core 2.17.0.0",
            "wine-10.1, DXVK v2.7.1, 2015.01.02.1", "rip=00007ff612345678 at 0x1400123456789abc", "md5 " + "ab" * 16,
            "~/.local/share/spice2tux/games/4b19c97cabcdef12/logs/launcher.log", "    -url *****", "    -p *****",
            "http://127.0.0.1:8083/core", "http://localhost/", "listen 0.0.0.0", "mask 255.255.255.0",
            "graphics::d3d9: ready", r"C:\users\Public\x", r"C:\users\steamuser\x", "cardmng.authpass request",
            "sudo modprobe -r pn533_usb\nACR122U is bound to pn533_usb.", "/x.sh -p /mnt/games/a", "xrandr -r 120",
            "wine spice64.exe -url http://127.0.0.1:8083/core", "Launching: wine x.exe -url localhost:8083 -w",
            "avs2-core.dll (2.17.0.4) FileVersion: 2.17.0.4 Wine 11.1.0.2", "peer ::ffff:127.0.0.1 or ::1",
            "using d3d9::fade and ea3::cafe and ac::1", "systemctl status pcscd@1.service",
            "sizes 1920 1080 2560 1440", "rax=ffffffffc0000005", "tests passed: 3, pinned=1, spinning: 4",
            "id 01234567-89ab-cdef-0123-456789abcdef", "/mnt/games/Arcade/LDJ", '{"password": "*****", "pin": ""}', "<bypass>1</bypass>", "file:///mnt/games/x",
        ):
            with self.subTest(text):
                self.assertEqual(hide(text), text)

    def test_values_found_elsewhere_are_hidden_on_their_own(self):
        private = privacy.find_private("Launching: wine x.exe -url play.example.test:80 -p MACHINE99 -pinmacro0 1234 -apipass *****")
        self.assertEqual(private, {"play.example.test", "MACHINE99"})
        self.assertEqual(hide("ping PLAY.example.test, id MACHINE99, 1234", *private), "ping [hidden], id [hidden], 1234")

    def test_values_in_settings_are_found(self):
        args = ["-url", '"other.example.test:80"', "-apipass", "invented1234", "-network", "203.0.113.0", "-w\n",
                "-p", "MACHINE1234", "-pinmacro0", "1234", "-exec", "game5678.exe"]
        info = game.GameInfo("", "", None, HOME, game.parse_spice_args(args), "http://play.example.test/x")
        self.assertEqual(privacy.configured(info), {
            "other.example.test", "invented1234", "203.0.113.0", "MACHINE1234", "play.example.test"})
        self.assertEqual(privacy.configured(info._replace(options={}, ea3_service_url="")), set())
        self.assertLessEqual(privacy.PRIVATE_OPTIONS, game.VALUE_OPTIONS)

    def test_logged_arguments_are_masked(self):
        self.assertEqual(
            privacy.mask_args(["wine", "spice64.exe", "-url", "example.test", "-sp2x-card0", "-odd value", "-w", "-p"]),
            ["wine", "spice64.exe", "-url", "*****", "-sp2x-card0", "*****", "-w", "-p"])
        # A value that looks like an option is still a value.
        self.assertEqual(privacy.mask_args(["-e", "-p", "-url", "example.test"]), ["-e", "-p", "-url", "*****"])

    def test_long_lines_stay_fast(self):
        started = time.monotonic()
        for piece in ("a", "a:", "a.", "-a", "ab ", "1.", "token", "/home/", "@a.", "::", "1:", "pass=", "\\", "<pass ", "a-", "http://", "]"):
            hide(piece * 20000)
        hide('pass=\\"secret' + "\\" * 40000)
        self.assertLess(time.monotonic() - started, 5)


if __name__ == "__main__":
    unittest.main()
