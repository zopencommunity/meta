import unittest

import review_bin_changes as r

PATCH = "@@ -1,3 +1,4 @@\n a\n-b\n+b2\n+b3\n c\n\\ No newline at end of file\n@@ -10,2 +11,2 @@\n x\n+y"


class ReviewBinChangesTest(unittest.TestCase):
    def test_diff_right_lines(self):
        self.assertEqual(r.diff_right_lines(PATCH), {1, 2, 3, 4, 11, 12})

    def test_split_findings(self):
        files = [{"filename": "bin/a", "patch": PATCH}]

        def f(line, path="bin/a"):
            return {"path": path, "line": line, "severity": "low", "comment": "c"}

        inline, body = r.split_findings([f(2), f(7), f(None), f(2, "bin/zz")], files)
        self.assertEqual(len(inline), 1)
        self.assertEqual(len(body), 3)
        self.assertEqual(r.inline_comment(inline[0])["side"], "RIGHT")

    def test_render_counts_inline(self):
        out = r.render_report(["bin/a"], [], "s", [], inline_count=2)
        self.assertIn("Changes recommended", out)
        self.assertIn("2 finding(s)", out)


if __name__ == "__main__":
    unittest.main()
