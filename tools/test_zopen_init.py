"""Check certificate update status propagation through the zopen-init CLI."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]


class ZopenInitTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.tools = self.work / "tools"
        self.root = self.work / "zopen"
        self.bin = self.tools / "bin"
        self.bin.mkdir(parents=True)
        (self.tools / "include").mkdir()
        cert_dir = self.root / "etc/pki/tls/certs"
        cert_dir.mkdir(parents=True)
        (cert_dir / "cacert.pem").write_text("fixture certificate\n", encoding="utf-8")
        shutil.copy2(REPO / "bin/zopen-init", self.bin / "zopen-init")
        shutil.copy2(REPO / "include/common.sh", self.tools / "include/common.sh")

        # Keep the fixture offline; analytics is disabled for every run.
        (self.tools / "include/analytics.sh").write_text(
            "isAnalyticsOn() { return 2; }\nisIBMHostname() { return 1; }\n",
            encoding="utf-8",
        )
        self.calls = self.work / "calls"
        self.write_helper(
            "zopen-update-cacert",
            """printf '%s\\n' update-certificate >> "$CALLS"
if [ "$CERT_STATUS" -ne 0 ]; then
  printf '%s\\n' 'fixture: certificate update failed' >&2
fi
exit "$CERT_STATUS"
""",
        )
        self.write_helper(
            "zopen-install",
            """printf '%s\\n' install-packages >> "$CALLS"\nexit 0\n""",
        )

    def write_helper(self, name, script):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + script, encoding="utf-8")
        path.chmod(0o755)

    def init(self, *, cert_status, mode="--bootstrap"):
        result = subprocess.run(
            [
                str(self.bin / "zopen-init"),
                "--refresh",
                mode,
                "--noenable-stats",
                "--bypass-prereq-checks",
                str(self.root),
            ],
            cwd=self.work,
            env={
                "PATH": os.defpath,
                "LC_ALL": "C",
                "HOME": str(self.work),
                "TMPDIR": str(self.work),
                "CALLS": str(self.calls),
                "CERT_STATUS": str(cert_status),
            },
            capture_output=True,
            text=True,
            timeout=15,
        )
        calls = self.calls.read_text().splitlines() if self.calls.exists() else []
        return result, calls

    def test_failed_certificate_update_does_not_report_success(self):
        result, calls = self.init(cert_status=37)
        self.assertEqual(calls, ["update-certificate"])
        self.assertIn("fixture: certificate update failed", result.stderr)
        self.assertNotIn("Initialization successfully completed", result.stdout)
        self.assertEqual(result.returncode, 37)
        self.assertIn("initialization did not complete", result.stderr)

    def test_successful_certificate_update_continues_bootstrap(self):
        result, calls = self.init(cert_status=0)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, ["update-certificate", "install-packages"])
        self.assertIn("Initialization successfully completed", result.stdout)

    def test_minimal_init_does_not_update_certificates(self):
        result, calls = self.init(cert_status=37, mode="--minimal")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [])
        self.assertIn("Initialization successfully completed", result.stdout)


if __name__ == "__main__":
    unittest.main()
