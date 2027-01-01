import tempfile
import unittest

import review_bin_changes as r

PATCH = "@@ -1,3 +1,4 @@\n a\n-b\n+b2\n+b3\n c\n\\ No newline at end of file\n@@ -10,2 +11,2 @@\n x\n+y"


class ReviewBinChangesTest(unittest.TestCase):
    def test_diff_right_lines(self):
        self.assertEqual(r.diff_right_lines(PATCH), {1, 2, 3, 4, 11, 12})

    def test_diff_right_lines_ignores_trailing_empty_and_markers(self):
        self.assertEqual(r.diff_right_lines("@@ -1 +1 @@\n-old\n+new\n"), {1})
        self.assertEqual(r.diff_right_lines("@@ -1 +1 @@\n-old\n+new\n\\ No newline at end of file\n"), {1})

    def test_detect_model(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(r.detect_model(d), "")
            with open(d + "/a.log", "w") as fh:
                fh.write('x\n{"model": "gpt-x.1"}\nUsing model: gpt-x.1\n')
            self.assertEqual(r.detect_model(d), "gpt-x.1")

    def test_get_head_sha(self):
        sha = "a" * 40
        orig = r.api_get
        try:
            r.api_get = lambda path, token: {"head": {"sha": sha}}
            self.assertEqual(r.get_head_sha("o/r", 1, "t"), sha)
            r.api_get = lambda path, token: {"head": {}}
            with self.assertRaises(RuntimeError):
                r.get_head_sha("o/r", 1, "t")
        finally:
            r.api_get = orig

    def test_split_findings(self):
        files = [{"filename": "bin/a", "patch": PATCH}]

        def f(line, path="bin/a"):
            return {"path": path, "line": line, "severity": "low", "comment": "c"}

        inline, body = r.split_findings([f(2), f(7), f(None), f(2, "bin/zz")], files)
        self.assertEqual(len(inline), 1)
        self.assertEqual(len(body), 3)
        self.assertEqual(r.inline_comment(inline[0])["side"], "RIGHT")

    def test_no_anchoring_without_comments_output(self):
        files = [{"filename": "bin/a", "patch": PATCH}]
        finding = {"path": "bin/a", "line": 2, "severity": "low", "comment": "c"}
        inline, body = r.split_findings([finding], files, anchor=False)
        self.assertEqual((inline, body), ([], [finding]))
        out = r.render_report(["bin/a"], body, "", [], inline_count=len(inline))
        self.assertIn("bin/a:2", out)
        self.assertNotIn("inline comments", out)

    def test_render_counts_inline(self):
        out = r.render_report(["bin/a"], [], "s", [], inline_count=2)
        self.assertIn("Changes recommended", out)
        self.assertIn("2 finding(s)", out)


if __name__ == "__main__":
    unittest.main()
