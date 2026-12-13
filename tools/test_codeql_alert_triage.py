import json
from pathlib import Path
import tempfile
import unittest

from tools.codeql_alert_triage import (
    extract_code_snippet,
    find_declarations,
    normalize_alert_path,
    parse_repo_name,
    parse_slash_command_args,
    window_bounds,
    write_alerts_json,
)
from tools.codeql_alert_actions import (
    build_report,
    validate_verdicts,
)


class CodeQLAlertTriageTests(unittest.TestCase):
    def test_parse_repo_name(self):
        self.assertEqual(parse_repo_name("curlport"), ("zopencommunity", "curlport"))
        self.assertEqual(parse_repo_name("zopencommunity/curlport"), ("zopencommunity", "curlport"))
        self.assertEqual(parse_repo_name("otherorg/testport"), ("otherorg", "testport"))

    def test_repo_name_normalization_in_main_logic(self):
        # Test how repo name with or without org should be normalized if 'port' suffix is missing
        for raw, expected_owner, expected_name in [
            ("curl", "zopencommunity", "curlport"),
            ("zopencommunity/curl", "zopencommunity", "curlport"),
            ("curlport", "zopencommunity", "curlport"),
            ("zopencommunity/curlport", "zopencommunity", "curlport"),
            ("meta", "zopencommunity", "meta"),
        ]:
            owner, repo_name = parse_repo_name(raw)
            if not repo_name.endswith("port") and repo_name != "meta":
                repo_name = f"{repo_name}port"
            self.assertEqual((owner, repo_name), (expected_owner, expected_name))

    def test_normalize_alert_path(self):
        self.assertEqual(normalize_alert_path("curlport/src/tool_operate.c", "curlport"), "src/tool_operate.c")
        self.assertEqual(normalize_alert_path("./curlport/src/tool_operate.c", "curlport"), "src/tool_operate.c")
        self.assertEqual(normalize_alert_path("src/tool_operate.c", "curlport"), "src/tool_operate.c")
        self.assertEqual(normalize_alert_path("lib/easy.c", "curlport"), "lib/easy.c")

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
            self.assertIn("Use strlcpy or bounded length check", report)


if __name__ == "__main__":
    unittest.main()
