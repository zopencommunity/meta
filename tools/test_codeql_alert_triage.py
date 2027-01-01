import json
from pathlib import Path
import tempfile
import unittest

from tools.codeql_alert_triage import (
    extract_code_snippet,
    find_declarations,
    normalize_alert_path,
    normalize_repo_name,
    parse_repo_name,
    parse_slash_command_args,
    window_bounds,
    write_alerts_json,
)
from tools.codeql_alert_actions import (
    build_report,
    build_suggestions,
    clean_suggestion,
    suggestion_diff,
    validate_verdicts,
)
from tools.codeql_alert_fix import (
    apply_replacements,
    branch_name,
    commit_message,
    build_pr_body,
)


class CodeQLAlertTriageTests(unittest.TestCase):
    def test_parse_repo_name(self):
        self.assertEqual(parse_repo_name("curlport"), ("zopencommunity", "curlport"))
        self.assertEqual(parse_repo_name("zopencommunity/curlport"), ("zopencommunity", "curlport"))
        self.assertEqual(parse_repo_name("otherorg/testport"), ("otherorg", "testport"))

    def test_repo_name_normalization_in_main_logic(self):
        for raw, expected_owner, expected_name in [
            ("curl", "zopencommunity", "curlport"),
            ("zopencommunity/curl", "zopencommunity", "curlport"),
            ("curlport", "zopencommunity", "curlport"),
            ("zopencommunity/curlport", "zopencommunity", "curlport"),
            ("meta", "zopencommunity", "meta"),
            ("CurlPort", "zopencommunity", "CurlPort"),
            ("Meta", "zopencommunity", "Meta"),
        ]:
            owner, repo_name = parse_repo_name(raw)
            repo_name = normalize_repo_name(repo_name)
            self.assertEqual((owner, repo_name), (expected_owner, expected_name))

    def test_normalize_alert_path(self):
        self.assertEqual(normalize_alert_path("curlport/src/tool_operate.c", "curlport"), "src/tool_operate.c")
        self.assertEqual(normalize_alert_path("./curlport/src/tool_operate.c", "curlport"), "src/tool_operate.c")
        self.assertEqual(normalize_alert_path("src/tool_operate.c", "curlport"), "src/tool_operate.c")
        self.assertEqual(normalize_alert_path("lib/easy.c", "curlport"), "lib/easy.c")
        # Dot-prefixed paths must keep their leading dot
        self.assertEqual(normalize_alert_path(".github/workflows/ci.yml", "curlport"), ".github/workflows/ci.yml")
        self.assertEqual(normalize_alert_path("./.github/workflows/ci.yml", "curlport"), ".github/workflows/ci.yml")
        self.assertEqual(normalize_alert_path("./.gitignore", "curlport"), ".gitignore")
        # Repo-name prefix is matched case-insensitively
        self.assertEqual(normalize_alert_path("CurlPort/src/tool_operate.c", "curlport"), "src/tool_operate.c")
        self.assertEqual(normalize_alert_path("curlport/src/tool_operate.c", "CurlPort"), "src/tool_operate.c")

    def test_parse_slash_command_args(self):
        # Basic repo
        self.assertEqual(parse_slash_command_args("/codeql curlport"), ("curlport", None, None))
        self.assertEqual(parse_slash_command_args("/analyze-codeql zopencommunity/curlport"), ("zopencommunity/curlport", None, None))

        # Alert number
        self.assertEqual(parse_slash_command_args("/codeql curlport 42"), ("curlport", 42, None))
        self.assertEqual(parse_slash_command_args("/codeql curlport alert:15"), ("curlport", 15, None))
        self.assertEqual(parse_slash_command_args("/codeql alert:15"), (None, 15, None))
        self.assertEqual(parse_slash_command_args("/codeql #15"), (None, 15, None))
        self.assertEqual(parse_slash_command_args("/codeql curlport --alert 23"), ("curlport", 23, None))
        self.assertEqual(parse_slash_command_args("/codeql curlport --alert=23"), ("curlport", 23, None))

        # PR number
        self.assertEqual(parse_slash_command_args("/codeql curlport pr:42"), ("curlport", None, 42))
        self.assertEqual(parse_slash_command_args("/codeql curlport pr#42"), ("curlport", None, 42))
        self.assertEqual(parse_slash_command_args("/codeql curlport --pr 42"), ("curlport", None, 42))
        self.assertEqual(parse_slash_command_args("/codeql curlport --pr=42"), ("curlport", None, 42))

        # A dangling option is never taken as the repository name
        self.assertEqual(parse_slash_command_args("/codeql --pr"), (None, None, None))
        self.assertEqual(parse_slash_command_args("/codeql curlport --pr abc"), ("curlport", None, None))

        # Combined repo, alert, PR
        self.assertEqual(parse_slash_command_args("/codeql curlport --alert 15 --pr 42"), ("curlport", 15, 42))

    def test_find_declarations(self):
        # Declarations must be outside the 100-line snippet window to be captured
        prefix_lines = ["#define BUFFER_SIZE 256", "char buffer[BUFFER_SIZE];"]
        filler = [f"int pad_{i} = {i};" for i in range(120)]
        target_lines = [
            "void process(const char *input) {",
            "    int i = 0;",
            "    buffer[i] = input[i];",
            "}",
        ]
        c_code = "\n".join(prefix_lines + filler + target_lines)
        # Target line (buffer[i] = input[i]) is at index 2 + 120 + 3 = line 125
        flagged_line = 125
        decls = find_declarations(c_code, flagged_line, flagged_line)
        found_idents = [d[0] for d in decls]
        self.assertIn("buffer", found_idents)
        self.assertIn("BUFFER_SIZE", found_idents)

    def test_window_bounds_and_extract_snippet(self):
        c_code = "\n".join(f"line {i}" for i in range(1, 250))
        first, last = window_bounds(249, 120, 120)
        self.assertEqual(first, 20)
        self.assertEqual(last, 220)

        snippet = extract_code_snippet(c_code, 120, 120)
        self.assertIn("👉   120 | line 120", snippet)
        self.assertIn("      20 | line 20", snippet)

    def test_write_alerts_json_and_validate_verdicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            json_path = Path(tmp) / "alerts.json"
            raw_alerts = [{
                "number": 1,
                "html_url": "https://github.com/zopencommunity/curlport/security/code-scanning/1",
                "rule": {
                    "id": "cpp/buffer-overflow",
                    "description": "Buffer overflow",
                    "severity": "high",
                },
                "most_recent_instance": {
                    "location": {
                        "path": "curlport/src/tool_operate.c",
                        "start_line": 10,
                        "end_line": 10,
                    }
                },
                "_origin": "new",
            }]
            write_alerts_json(str(json_path), "zopencommunity", "curlport", 5, ["note 1"], raw_alerts, 0)

            data = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(data["owner"], "zopencommunity")
            self.assertEqual(data["repo"], "curlport")
            self.assertEqual(data["alerts"][0]["path"], "src/tool_operate.c")

            # Validate Copilot verdict parsing
            raw_model_reply = {
                "alerts": [{
                    "number": 1,
                    "verdict": "true_positive",
                    "confidence": "high",
                    "rationale": "Unbounded copy into static buffer",
                    "fix": "Use strlcpy or bounded length check",
                }]
            }
            verdicts = validate_verdicts(raw_model_reply, data["alerts"])
            self.assertEqual(verdicts[1]["verdict"], "true_positive")
            self.assertEqual(verdicts[1]["confidence"], "high")

            # Build report
            report = build_report("zopencommunity", "curlport", data["alerts"], verdicts, pr=5)
            self.assertIn("🟡 Changes recommended", report)
            self.assertIn("`src/tool_operate.c:10`", report)
            # The report is just the linked title and location: no fix text or rationale
            self.assertNotIn("Use strlcpy", report)
            self.assertNotIn("Unbounded copy", report)

    def test_report_shows_high_and_medium_in_full_and_collapses_low(self):
        severities = ["high", "medium", "low", "low", "note"]
        alerts = [{"number": n, "path": "a.c", "start_line": n, "end_line": n, "rule_id": "r", "title": f"T{n}",
                   "html_url": "u", "severity": sev, "flagged_text": "import os"}
                  for n, sev in enumerate(severities, 1)]
        raw = {"alerts": [{"number": n, "verdict": "true_positive", "confidence": "high", "rationale": "why",
                           "fix": f"Fix {n}.", "suggestion": ""} for n in range(1, 6)]}
        verdicts = validate_verdicts(raw, alerts)
        report = build_report("zopencommunity", "meta", alerts, verdicts)
        head, _, collapsed = report.partition("<details>")
        self.assertIn("2 issue(s) must be fixed", head)
        # High and medium are expanded, with the one-line fix as a diff
        self.assertIn("[T1](u)", head)
        self.assertIn("[T2](u)", head)
        self.assertIn("```diff\n  - import os\n  ```", head)
        # Low severity (low and note) is collapsed to one line each, with no fix text
        self.assertNotIn("[T3]", head)
        self.assertIn("3 low severity issue(s)", collapsed)
        for n in (3, 4, 5):
            self.assertIn(f"[T{n}](u)", collapsed)
        self.assertNotIn("Fix ", report)
        self.assertNotIn("```diff\n  - import os\n  ```", collapsed)

    def test_report_has_no_explanations_and_diff_needs_flagged_text(self):
        alerts = [{"number": 1, "path": "a.c", "start_line": 1, "end_line": 1, "rule_id": "r", "title": "T",
                   "html_url": "u", "severity": "high"}]
        raw = {"alerts": [{"number": 1, "verdict": "true_positive", "confidence": "medium", "rationale": "why",
                           "fix": "Do it.", "suggestion": "x"}]}
        report = build_report("zopencommunity", "meta", alerts, validate_verdicts(raw, alerts))
        self.assertIn("[T](u) · `a.c:1`", report)
        for text in ("Do it.", "why", "confidence", "```diff", "<details>"):
            self.assertNotIn(text, report)
        self.assertEqual(suggestion_diff("import os", ""), ["- import os"])  # empty suggestion deletes the line
        self.assertEqual(suggestion_diff("```", "x"), [])  # never break out of the code fence
        self.assertEqual(suggestion_diff(None, "x"), [])

    def test_clean_suggestion(self):
        flagged = "    strcpy(buf, src);"
        self.assertEqual(clean_suggestion("    strlcpy(buf, src, sizeof buf);\n", flagged), "    strlcpy(buf, src, sizeof buf);")
        # "" means delete the flagged lines (e.g. an unused import)
        self.assertEqual(clean_suggestion("", flagged), "")
        # Unusable replacements are dropped (None), so the alert keeps its text-only fix
        for bad in (None, 5, "   \n", flagged, "```c\nx\n```", "a\r\nb\rc", "x" * 2000, "\n".join(["x"] * 6)):
            self.assertIsNone(clean_suggestion(bad, flagged), repr(bad)[:30])
        # No flagged text known (file not fetched, or alert spans too many lines): never suggest
        self.assertIsNone(clean_suggestion("x = 1", None))
        self.assertIsNone(clean_suggestion("x = 1", "  "))
        self.assertIsNone(clean_suggestion("", None))

    def test_suggestions_only_for_true_positives_with_valid_replacement(self):
        alerts = [
            {"number": n, "path": "a.c", "start_line": 3, "end_line": 3, "rule_id": "r", "title": "T",
             "html_url": "u", "flagged_text": "  old();"} for n in (1, 2, 3)
        ]
        raw = {"alerts": [
            {"number": 1, "verdict": "true_positive", "confidence": "high", "rationale": "r", "fix": "f",
             "suggestion": "  new();"},
            {"number": 2, "verdict": "false_positive", "confidence": "high", "rationale": "r", "fix": None,
             "suggestion": "  new();"},
            {"number": 3, "verdict": "true_positive", "confidence": "high", "rationale": "r", "fix": "f",
             "suggestion": "  old();"},
        ]}
        verdicts = validate_verdicts(raw, alerts)
        self.assertEqual([s["number"] for s in build_suggestions(alerts, verdicts)], [1])
        self.assertEqual(build_suggestions(alerts, validate_verdicts({}, alerts)), [])

    def test_apply_replacements(self):
        content = "a\nb\nc\nd\ne"

        def item(num, start, end, original, suggestion):
            return {"number": num, "start_line": start, "end_line": end, "original": original, "suggestion": suggestion}

        # Two edits in one file, one growing the file, applied without shifting each other
        new, applied, skipped = apply_replacements(
            content, [item(1, 2, 2, "b", "b1\nb2"), item(2, 4, 4, "d", "D")])
        self.assertEqual((new, applied, skipped), ("a\nb1\nb2\nc\nD\ne", [1, 2], []))
        # File changed since the scan, out-of-range lines and overlapping edits are skipped
        new, applied, skipped = apply_replacements(
            content, [item(1, 2, 2, "STALE", "x"), item(2, 9, 9, "z", "x"),
                      item(3, 3, 4, "c\nd", "cd"), item(4, 4, 4, "d", "x")])
        self.assertEqual((new, applied, skipped), ("a\nb\nc\nx\ne", [4], [1, 2, 3]))
        # An empty suggestion deletes the line
        self.assertEqual(apply_replacements(content, [item(1, 2, 2, "b", "")]), ("a\nc\nd\ne", [1], []))

    def test_fix_pr_branch_and_body(self):
        self.assertEqual(branch_name([7, 3]), "codeql-fix/alert-3-7")
        self.assertLessEqual(len(branch_name(list(range(1, 500)))), 80)
        body = build_pr_body([{
            "number": 3, "title": "Bad <b>[x]", "html_url": "https://x/3", "path": "a.c", "start_line": 1,
            "fix": "Use @team strlcpy", "rationale": "because", "confidence": "high"}], [9])
        self.assertIn("Review every change", body)
        self.assertEqual(commit_message({"title": "Unused import", "path": "a.c", "start_line": 4, "number": 3,
                                         "html_url": "https://x/3"}),
                         "fix(codeql): Unused import (a.c:4)\n\nCodeQL alert #3: https://x/3")
        self.assertIn("#9", body)
        self.assertNotIn("<b>", body)
        self.assertNotIn("@team", body)


if __name__ == "__main__":
    unittest.main()
