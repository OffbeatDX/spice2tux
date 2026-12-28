"""Scripts that run before a game starts and after it exits."""
import shlex
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from spice2tux import hooks


class HookTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        env = mock.patch.dict(os.environ, {"HOME": str(self.root)})
        env.start()
        self.addCleanup(env.stop)

    def script(self, name, body, mode=0o755):
        path = self.root / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(mode)
        return path

    def run_script(self, path, phase="pre-launch", **kwargs):
        """Returns the exit status and what was logged."""
        with (self.root / "log").open("w") as log:
            status = hooks.run_script(path, phase=phase, game_dir=self.root, game_name="My Cab", model="KFC", log=log, **kwargs)
        return status, (self.root / "log").read_text()

    def test_validate_script(self):
        script = self.script("my script.sh", "", 0o644)
        for value, label, message in (
            (str(self.root / "nope"), "Pre-launch script", f"Can't find the pre-launch script {self.root}/nope."),
            (str(self.root), "Script", f"{self.root} is a folder, not a script."),
            (str(script), "Script", f"{script} isn't executable. Run: chmod +x '{script}'"),
        ):
            with self.subTest(value=value), self.assertRaises(ValueError) as error:
                hooks.validate_script(value, label)
            self.assertEqual(str(error.exception), message)
        script.chmod(0o755)
        self.assertEqual(hooks.validate_script("~/my script.sh"), script)
        self.assertEqual(hooks.validate_script(os.path.relpath(script)), script)

    def test_validate_command_and_arguments(self):
        script = self.script("my script.sh", 'printf "%s|" "$#"; printf "%s|" "$@"; echo\n')
        self.assertEqual(hooks.validate_command("~/my script.sh"), (script, []))
        self.assertEqual(hooks.validate_command(f"'{script}' --mode 'high res' 120"),
                         (script, ["--mode", "high res", "120"]))
        long_arg = "x" * 300
        self.assertEqual(hooks.validate_command(f"'{script}' {long_arg}"), (script, [long_arg]))
        self.assertEqual(hooks.format_command(script, []), str(script))
        self.assertEqual(hooks.format_command(script, ["--mode", "high res"]), f"'{script}' --mode 'high res'")
        self.assertEqual(hooks.script_path(f"'{script}' --mode 1"), script)
        odd = self.script("it's mine.sh", "")
        self.assertEqual(hooks.validate_command(hooks.format_command(odd)), (odd, []))
        self.assertEqual(shlex.split(hooks.format_command(odd)), [str(odd)])  # The launcher's page needs this.
        with self.assertRaisesRegex(ValueError, "home folder"):
            hooks.validate_command("~nobody-by-this-name/hook.sh")
        self.assertIsNone(hooks.script_path("'unclosed"))
        with self.assertRaisesRegex(ValueError, "quotes and backslashes"):
            hooks.validate_command(f"'{script}' 'unclosed", "Pre-launch script")
        with self.assertRaisesRegex(ValueError, "Can't find the pre-launch script"):
            hooks.validate_command(f"{self.root}/nope --flag", "Pre-launch script")
        status, log = self.run_script(script, args=["--mode", "a $HOME; b", "120"])
        self.assertEqual(status, 0)
        self.assertIn("3|--mode|a $HOME; b|120|\n", log)

    def test_environment_is_the_players_own(self):
        with mock.patch.dict(os.environ, {"LC_ALL": "es_ES.UTF-8", "SPICE2TUX_EXIT_CODE": "9"}):
            original = dict(os.environ)
            env = hooks.hook_env(Path("/game"), "My Cab", "KFC", "pre-launch")
            names = {"SPICE2TUX_GAME_DIR": "/game", "SPICE2TUX_GAME_NAME": "My Cab", "SPICE2TUX_GAME_MODEL": "KFC"}
            del original["SPICE2TUX_EXIT_CODE"]
            self.assertEqual(env, original | names | {"SPICE2TUX_HOOK": "pre-launch"})
            for code, text in ((None, ""), (0, "0"), (-15, "-15")):
                env = hooks.hook_env(Path("/game"), "My Cab", "KFC", "post-exit", exit_code=code)
                self.assertEqual(env, original | names | {"SPICE2TUX_HOOK": "post-exit", "SPICE2TUX_EXIT_CODE": text})

    def test_run_script_logs_output_and_status(self):
        # A shell would split or expand this name.
        script = self.script("a $HOME; b.sh", 'echo "$# $PWD $SPICE2TUX_GAME_NAME"; cat; echo oops >&2\n')
        self.assertEqual(self.run_script(script), (
            0, f"Running pre-launch script: {script}\n0 {self.root} My Cab\noops\n"))
        script = self.script("fail.sh", 'exit "$SPICE2TUX_EXIT_CODE"\n')
        status, log = self.run_script(script, "post-exit", exit_code=3)
        self.assertEqual(status, 3)
        self.assertTrue(log.endswith("post-exit script exited with status 3\n"))

    def test_run_script_cannot_start(self):
        script = self.root / "no-interpreter"
        script.write_text("echo hi\n")
        script.chmod(0o755)
        with self.assertRaises(OSError):
            self.run_script(script)

    def test_interrupted_script_is_stopped(self):
        proc = mock.Mock()
        proc.poll.return_value = None
        proc.wait.side_effect = [SystemExit(143), hooks.sp.TimeoutExpired("script", 6), 0]
        with mock.patch.object(hooks.sp, "Popen", return_value=proc), self.assertRaises(SystemExit):
            hooks.run_script(Path("/s"), phase="pre-launch", game_dir=self.root, game_name="", model="", log=io.StringIO())
        proc.terminate.assert_called_once_with()
        proc.kill.assert_called_once_with()
        self.assertEqual(proc.wait.call_args_list, [mock.call(), mock.call(timeout=6), mock.call()])


if __name__ == "__main__":
    unittest.main()
