import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


PIPELINE = Path(__file__).resolve().parents[1] / "cicd" / "pr-build.groovy"
VERIFY, TOOLING, BUILD = re.findall(r"sh '''(.*?)'''", PIPELINE.read_text(), re.DOTALL)


class PrBuildTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "source" / "opensslport"
        self.repo.mkdir(parents=True)
        self.git("init", "--quiet")
        self.git("config", "user.name", "Pipeline Test")
        self.git("config", "user.email", "pipeline-test@example.invalid")
        (self.repo / "buildenv").write_text("# test fixture\n")
        self.git("add", "buildenv")
        self.git("commit", "--quiet", "-m", "fixture")
        self.sha = self.git("rev-parse", "HEAD").strip()
        self.env = {
            **os.environ,
            "WORKSPACE": str(self.root),
            "PORT_REPOSITORY": "opensslport",
            "EXPECTED_SHA": self.sha,
        }

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True)

    def run_script(self, script, cwd):
        return subprocess.run(
            ["bash", "-c", script],
            cwd=cwd,
            env=self.env,
            capture_output=True,
            text=True,
        )

    def test_verifies_selected_commit_and_buildenv(self):
        result = self.run_script(VERIFY, self.repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.env["EXPECTED_SHA"] = "0" * 40
        result = self.run_script(VERIFY, self.repo)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not match", result.stderr)

    def test_rejects_non_port_checkout(self):
        (self.repo / "buildenv").unlink()
        result = self.run_script(VERIFY, self.repo)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not contain a port buildenv", result.stderr)

    def test_tooling_checkout_pins_requested_revision(self):
        gitconfig = self.root / "gitconfig"
        subprocess.check_call([
            "git", "config", "--file", str(gitconfig),
            f"url.{self.repo.as_uri()}.insteadOf", "https://github.com/zopencommunity/meta.git",
        ])
        self.env["GIT_CONFIG_GLOBAL"] = str(gitconfig)
        self.env["TOOLING_SHA"] = self.sha
        tooling = self.root / "tooling"
        tooling.mkdir()
        result = self.run_script(TOOLING, tooling)
        self.assertEqual(result.returncode, 0, result.stderr)
        actual = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=tooling, text=True
        ).strip()
        self.assertEqual(actual, self.sha)

    def test_build_uses_trusted_tooling_and_propagates_failure(self):
        tooling = self.root / "tooling" / "bin"
        tooling.mkdir(parents=True)
        builder = tooling / "zopen-build"
        builder.write_text(
            '#!/usr/bin/env bash\n'
            '[ "$PWD" = "$WORKSPACE/source/$PORT_REPOSITORY" ] || exit 98\n'
            '[ "$*" = "-v -b release -u --no-set-active" ] || exit 99\n'
            'exit 17\n'
        )
        builder.chmod(0o755)
        result = self.run_script(BUILD, self.root)
        self.assertEqual(result.returncode, 17, result.stderr)


if __name__ == "__main__":
    unittest.main()
