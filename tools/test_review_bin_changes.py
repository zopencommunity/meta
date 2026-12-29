#!/usr/bin/env python3
"""Offline tests for tools/review_bin_changes.py."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import review_bin_changes as review


class ReviewBinChangesTests(unittest.TestCase):
    def test_build_diff_filters_bin_and_reports_omissions(self) -> None:
        files = [
            {"filename": "bin/zopen-clean", "status": "modified", "patch": "@@ -1 +1 @@\n-old\n+new"},
            {"filename": "include/common.sh", "status": "modified", "patch": "@@ -1 +1 @@\n-a\n+b"},
        ]
        text, reviewed, omitted, notes = review.build_diff(files)
        self.assertEqual(reviewed, ["bin/zopen-clean"])
        self.assertEqual(omitted, [])
        self.assertNotIn("include/common.sh", text)
        self.assertFalse(notes)

        many = [
            {"filename": f"bin/f{i}", "status": "modified", "patch": "@@ -1 +1 @@\n-a\n+b"}
            for i in range(review.MAX_FILES + 1)
        ]
        _, reviewed, omitted, notes = review.build_diff(many)
        self.assertEqual(len(reviewed), review.MAX_FILES)
        self.assertEqual(len(omitted), 1)
        self.assertTrue(any("omitted" in note for note in notes))

    def test_validate_review_rejects_invalid_payloads(self) -> None:
        for payload in ({}, {"findings": "invalid"}, {"findings": [None]}, {"findings": [{"path": "bin/x"}]}):
            with self.assertRaises(ValueError):
                review.validate_review(payload, {"bin/x"})

        summary, findings = review.validate_review(
            {
                "summary": "one issue",
                "findings": [
                    {"path": "bin/x", "line": 3, "severity": "high", "comment": "quote the path"},
                    {"path": "include/common.sh", "line": 1, "severity": "low", "comment": "ignored"},
                ],
            },
            {"bin/x"},
        )
        self.assertEqual(summary, "one issue")
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["path"], "bin/x")

    def test_render_report_skipped_is_not_clean(self) -> None:
        report = review.render_report(
            [], [], "", ["No reviewable text diff found in changed bin/ files."], skipped=True
        )
        self.assertIn("Review skipped", report)
        self.assertNotIn("No issues found", report)

    def test_offline_end_to_end_with_mock_copilot(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            files_json = tmp_path / "files.json"
            files_json.write_text(
                json.dumps(
                    [
                        {
                            "filename": "bin/zopen-clean",
                            "status": "modified",
                            "additions": 1,
                            "deletions": 1,
                            "patch": "@@ -1 +1 @@\n-old\n+new",
                        }
                    ]
                ),
                encoding="utf-8",
            )
            fake_copilot = tmp_path / "copilot"
            fake_copilot.write_text(
                "#!/bin/sh\n"
                "cat >/dev/null\n"
                "cat <<'JSON'\n"
                '{"summary":"Mock review","findings":[{"path":"bin/zopen-clean","line":1,'
                '"severity":"medium","comment":"Mock finding"}]}\n'
                "JSON\n",
                encoding="utf-8",
            )
            fake_copilot.chmod(fake_copilot.stat().st_mode | stat.S_IXUSR)
            report = tmp_path / "report.md"
            github_output = tmp_path / "github_output"
            env = os.environ.copy()
            env.update(
                {
                    "COPILOT_BIN": str(fake_copilot),
                    "COPILOT_GITHUB_TOKEN": "dummy",
                    "COPILOT_TIMEOUT": "30",
                }
            )
            env.pop("GITHUB_TOKEN", None)
            result = subprocess.run(
                [
                    sys.executable,
                    str(repo_root / "tools" / "review_bin_changes.py"),
                    "--repo",
                    "zopencommunity/meta",
                    "--pr",
                    "1",
                    "--files-json",
                    str(files_json),
                    "--output",
                    str(report),
                    "--github-output",
                    str(github_output),
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            report_text = report.read_text(encoding="utf-8")
            self.assertIn("Mock finding", report_text)
            self.assertIn("Changes recommended", report_text)
            outputs = github_output.read_text(encoding="utf-8")
            self.assertIn("has_bin_changes=true", outputs)
            self.assertIn("files_reviewed=1", outputs)


if __name__ == "__main__":
    unittest.main()
