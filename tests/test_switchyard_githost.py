"""Tests for the git host calls (switchyard/integrations/githost.py): the guard that keeps a pull request's body from closing
an issue (docs/designs/github-tracker.md section 3).
Run: python3 -m unittest discover -s tests -v
"""
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from switchyard.integrations import githost  # noqa: E402

Z = "\u200b"
FAKE_GH = """#!{python}
import json, os, sys
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "argv.json"), "w") as f:
    json.dump(sys.argv[1:], f)
print("https://github.com/octo/demo/pull/1")
"""


class ClosingKeywords(unittest.TestCase):
    def created_body(self, body):
        with tempfile.TemporaryDirectory() as tmp:
            gh = os.path.join(tmp, "gh")
            with open(gh, "w") as f:
                f.write(FAKE_GH.format(python=sys.executable))
            os.chmod(gh, 0o755)
            githost.create_pr(tmp, "agent/x", "main", "title", body, command=gh)
            with open(os.path.join(tmp, "argv.json")) as f:
                argv = json.load(f)
        return argv[argv.index("--body") + 1]

    def test_no_keyword_reaches_the_reference_after_it(self):
        for keyword in ("close", "closes", "closed", "fix", "fixes", "fixed", "resolve", "resolves", "resolved", "Fixes", "CLOSES"):
            with self.subTest(keyword=keyword):
                self.assertEqual(self.created_body(f"This {keyword} #12."), f"This {keyword} {Z}#12.")
        for body, sent in (("Fixes: #12", f"Fixes: {Z}#12"), ("fixes\n#12", f"fixes\n{Z}#12"), ("**Fixes** #12", f"**Fixes** {Z}#12"),
                           ("closes GH-12", f"closes {Z}GH-12"), ("resolves octo/demo#12", f"resolves {Z}octo/demo#12"),
                           ("fix https://github.com/octo/demo/issues/12", f"fix {Z}https://github.com/octo/demo/issues/12"),
                           ("fixes #1, closes #2", f"fixes {Z}#1, closes {Z}#2")):
            with self.subTest(body=body):
                self.assertEqual(self.created_body(body), sent)

    def test_other_text_is_left_as_it_is(self):
        for body in ("See #12.", "prefix #12", "fixture #12", "This fixes the bug in #12.", "Closes [GH] nothing", "fixes 12",
                     "Delegation record"):
            with self.subTest(body=body):
                self.assertEqual(self.created_body(body), body)

    def test_a_long_body_does_not_stall(self):
        body = "fix" + "_" * 60000
        self.assertEqual(githost.not_closing(body), body)


if __name__ == "__main__":
    unittest.main()
