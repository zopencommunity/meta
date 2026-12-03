import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


PIPELINE = Path(__file__).resolve().parents[1] / "cicd" / "pr-build.groovy"
CHECKOUT, BUILD = re.findall(r"sh '''(.*?)'''", PIPELINE.read_text(), re.DOTALL)


class PrBuildTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "upstream"
        self.repo.mkdir()
        self.git = shutil.which("git")
        self.git_run("init", "--quiet")
        self.git_run("config", "user.name", "Pipeline Test")
        self.git_run("config", "user.email", "pipeline-test@example.invalid")
        (self.repo / "buildenv").write_text("# test fixture\n")
        self.git_run("add", "buildenv")
        self.git_run("commit", "--quiet", "-m", "fixture")
        self.sha = self.git_run("rev-parse", "HEAD").strip()
        self.git_run("update-ref", "refs/pull/42/head", self.sha)

        self.bin = self.root / "bin"
        self.bin.mkdir()
        wrapper = self.bin / "git"
        wrapper.write_text(
            '#!/usr/bin/env bash\n'
            'set -eu\n'
            'if [ "${1:-}" = remote ] && [ "${2:-}" = add ]; then\n'
            '  [ "$4" = "https://github.com/zopencommunity/${PORT_REPOSITORY}.git" ]\n'
            '  exec "$REAL_GIT" remote add "$3" "$FIXTURE_REPO"\n'
            'fi\n'
            'exec "$REAL_GIT" "$@"\n'
        )
        wrapper.chmod(0o755)
        self.env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "REAL_GIT": self.git,
            "FIXTURE_REPO": str(self.repo),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "PR_NUMBER": "42",
            "EXPECTED_SHA": self.sha,
        }

    def git_run(self, *args):
        return subprocess.check_output(
            [self.git, *args], cwd=self.repo, text=True
        )

    def run_script(self, script, workspace, repository):
        workspace.mkdir(exist_ok=True)
        return subprocess.run(
            ["bash", "-c", script],
            cwd=workspace,
            env={
                **self.env,
                "WORKSPACE": str(workspace),
                "PORT_REPOSITORY": repository,
            },
            capture_output=True,
            text=True,
        )

    def test_checks_out_exact_pr_commit_for_multiple_ports(self):
        for repository in ("opensslport", "bashport"):
            with self.subTest(repository=repository):
                workspace = self.root / repository
                result = self.run_script(CHECKOUT, workspace, repository)
                self.assertEqual(result.returncode, 0, result.stderr)
                actual = subprocess.check_output(
                    [self.git, "rev-parse", "HEAD"],
                    cwd=workspace / "source" / repository,
                    text=True,
                ).strip()
                self.assertEqual(actual, self.sha)

    def test_rejects_changed_pr_head(self):
        self.env["EXPECTED_SHA"] = "0" * 40
        result = self.run_script(CHECKOUT, self.root / "work", "bashport")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("PR head changed", result.stderr)
        self.assertFalse((self.root / "work/source/bashport/buildenv").exists())

    def test_rejects_non_port_checkout(self):
        self.git_run("rm", "--quiet", "buildenv")
        self.git_run("commit", "--quiet", "-m", "remove buildenv")
        self.env["EXPECTED_SHA"] = self.git_run("rev-parse", "HEAD").strip()
        self.git_run("update-ref", "refs/pull/42/head", self.env["EXPECTED_SHA"])
        result = self.run_script(CHECKOUT, self.root / "work", "bashport")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not contain a port buildenv", result.stderr)

    def test_propagates_build_failure_using_trusted_tooling(self):
        workspace = self.root / "work"
        checkout = self.run_script(CHECKOUT, workspace, "bashport")
        self.assertEqual(checkout.returncode, 0, checkout.stderr)
        tooling = workspace / "tooling/bin"
        tooling.mkdir(parents=True)
        builder = tooling / "zopen-build"
        builder.write_text(
            '#!/usr/bin/env bash\n'
            '[ "$PWD" = "$WORKSPACE/source/$PORT_REPOSITORY" ] || exit 98\n'
            '[ "$*" = "-v -b release -u --no-set-active" ] || exit 99\n'
            'exit 17\n'
        )
        builder.chmod(0o755)
        result = self.run_script(BUILD, workspace, "bashport")
        self.assertEqual(result.returncode, 17, result.stderr)


if __name__ == "__main__":
    unittest.main()
