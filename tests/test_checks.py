import os
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from checks import run_done


def python_command(script: str) -> str:
    args = [sys.executable, "-u", script]
    if os.name == "nt":
        return "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in args)
    return shlex.join(args)


class CheckTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="checks-")
        self.addCleanup(temp.cleanup)
        self.cwd = Path(temp.name)

    def test_pass_and_fail_exit_codes(self):
        for code in (0, 7):
            with self.subTest(code=code):
                result = run_done(f"exit {code}", self.cwd)
                self.assertEqual(result.passed, code == 0)
                self.assertEqual(result.exit_code, code)
                self.assertFalse(result.timed_out)
                self.assertGreaterEqual(result.seconds, 0)

    def test_output_tail_is_last_chars(self):
        (self.cwd / "output.py").write_text(
            "import sys\n"
            "sys.stdout.write('discard-first:')\n"
            "sys.stderr.write('keep-last')\n",
            encoding="utf-8",
        )
        command = python_command("output.py")
        result = run_done(command, self.cwd, tail_chars=12)
        self.assertTrue(result.passed, result.output_tail)
        self.assertEqual(result.output_tail, "st:keep-last")
        self.assertEqual(run_done(command, self.cwd, tail_chars=0).output_tail, "")

    def test_timeout_kills_tree(self):
        (self.cwd / "spawn.py").write_text(
            "from pathlib import Path\n"
            "import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'],\n"
            "                         creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))\n"
            "Path('grandchild.pid').write_text(str(child.pid), encoding='ascii')\n"
            "print('grandchild started', flush=True)\n"
            "time.sleep(20)\n",
            encoding="utf-8",
        )
        result = run_done(python_command("spawn.py"), self.cwd, timeout_seconds=3)
        self.assertTrue(result.timed_out)
        self.assertFalse(result.passed)
        self.assertIsNone(result.exit_code)
        self.assertLess(result.seconds, 15)
        self.assertIn("grandchild started", result.output_tail)
        pid = int((self.cwd / "grandchild.pid").read_text(encoding="ascii"))
        if os.name == "nt":
            import _winapi

            try:
                handle = _winapi.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
            except OSError as exc:
                self.assertEqual(exc.winerror, 87)  # PID no longer exists
            else:
                try:
                    self.assertEqual(_winapi.WaitForSingleObject(handle, 0), 0)
                finally:
                    _winapi.CloseHandle(handle)
        else:
            status = subprocess.run(
                ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
            )
            # An exited child may still have a PID until it is reaped.
            self.assertTrue(status.returncode == 1 or status.stdout.lstrip().startswith("Z"))

    def test_done_runs_in_non_ascii_cwd(self):
        cwd = self.cwd / "Çelikışık işi"
        cwd.mkdir()
        (cwd / "çıktı dosyası.py").write_text(
            "import os\n"
            "from pathlib import Path\n"
            "Path('bitti').write_text(os.environ['CHECK_VALUE'], encoding='utf-8')\n",
            encoding="utf-8",
        )
        result = run_done(
            python_command("çıktı dosyası.py"),
            cwd,
            env={**os.environ, "CHECK_VALUE": "çalıştı"},
        )
        self.assertTrue(result.passed, result.output_tail)
        self.assertEqual((cwd / "bitti").read_text(encoding="utf-8"), "çalıştı")
