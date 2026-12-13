"""Regression checks for generated zopen-config (no z/OS installation needed)."""

import errno
import os
import pty
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]


class ZopenConfigTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / "zopen-config"
        self.profile = self.root / "etc" / "profiled"
        self.profile.mkdir(parents=True)
        self.env = {
            "PATH": os.defpath,
            "HOME": str(self.root),
            "TMPDIR": str(self.root),
            "INCDIR": str(REPO / "include"),
            "ZOPEN_DONT_PROCESS_CONFIG": "1",
        }
        subprocess.run(
            [
                "sh", "-c", '. "$INCDIR/common.sh"; writeConfigFile "$@"',
                "generate", str(self.config), str(self.root),
                "usr/local/zopen", "etc/cacert.pem", "false",
            ],
            env=self.env,
            check=True,
            timeout=10,
        )

    def make_dotenv(self):
        marker = self.profile / "dotenv"
        marker.write_text('printf "SOURCED\\n"\n', encoding="utf-8")
        return marker

    def fail_find(self, *, partial=False):
        bin_dir = self.root / "fixture-bin"
        bin_dir.mkdir()
        find = bin_dir / "find"
        script = "#!/bin/sh\n"
        if partial:
            self.make_dotenv()
            script += """printf '%s/dotenv\\n' "$1"\n"""
        script += "printf 'find: No space left on device\\n' >&2\nexit 1\n"
        find.write_text(script, encoding="utf-8")
        find.chmod(0o755)
        self.env["PATH"] = f"{bin_dir}:{self.env['PATH']}"

    def run_config(self, *, terminal=False):
        args = ["sh", "-c", '. "$CONFIG"']
        env = {**self.env, "CONFIG": str(self.config)}
        if not terminal:
            proc = subprocess.run(args, env=env, capture_output=True, text=True, timeout=10)
            return proc.returncode, proc.stdout, proc.stderr

        # The generated configuration only prints DONE when stdout is a terminal.
        reader, writer = pty.openpty()
        try:
            try:
                proc = subprocess.run(
                    args, env=env, stdout=writer, stderr=subprocess.PIPE, text=True, timeout=10
                )
            finally:
                os.close(writer)
            output = bytearray()
            while True:
                try:
                    chunk = os.read(reader, 4096)
                except OSError as error:
                    if error.errno == errno.EIO:  # Linux returns EIO at PTY EOF.
                        break
                    raise
                if not chunk:
                    break
                output.extend(chunk)
            return proc.returncode, output.decode(), proc.stderr
        finally:
            os.close(reader)

    def test_success_loads_package_configuration(self):
        self.make_dotenv()
        status, out, err = self.run_config(terminal=True)
        self.assertEqual(status, 0, err)
        self.assertIn("SOURCED", out)
        self.assertIn("DONE", out)

    def test_empty_profile_directory_is_successful(self):
        status, out, err = self.run_config(terminal=True)
        self.assertEqual(status, 0, err)
        self.assertIn("DONE", out)

    def test_find_failure_does_not_source_partial_results_or_say_done(self):
        self.fail_find(partial=True)
        status, out, err = self.run_config(terminal=True)
        self.assertNotIn("DONE", out)
        self.assertNotIn("SOURCED", out)
        self.assertEqual(status, 4)
        self.assertIn("No space left on device", err)
        self.assertIn(str(self.profile), err)

    def test_noninteractive_find_failure_still_reports_error(self):
        self.fail_find()
        status, out, err = self.run_config()
        self.assertEqual(status, 4)
        self.assertEqual(out, "")
        self.assertIn("No space left on device", err)
        self.assertIn(str(self.profile), err)

    def test_quick_load_skips_profile_discovery(self):
        self.fail_find()
        self.env["ZOPEN_QUICK_LOAD"] = "1"
        self.assertEqual(self.run_config(), (0, "", ""))

    def test_missing_profile_directory_skips_discovery(self):
        shutil.rmtree(self.profile)
        self.fail_find()
        self.assertEqual(self.run_config(), (0, "", ""))


if __name__ == "__main__":
    unittest.main()
