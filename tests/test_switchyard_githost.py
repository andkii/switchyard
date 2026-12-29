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
        return self.created(body)["--body"]

    def created(self, body, title="title"):
        """{flag: value} of the title and body `gh pr create` was run with."""
        with tempfile.TemporaryDirectory() as tmp:
            gh = os.path.join(tmp, "gh")
            with open(gh, "w") as f:
                f.write(FAKE_GH.format(python=sys.executable))
            os.chmod(gh, 0o755)
            githost.create_pr(tmp, "agent/x", "main", title, body, command=gh)
            with open(os.path.join(tmp, "argv.json")) as f:
                argv = json.load(f)
        return {flag: argv[argv.index(flag) + 1] for flag in ("--title", "--body")}

    def test_the_title_is_guarded_as_the_body_is(self):
        for title, sent in (("fix #12 crash [GH-3]", f"fix {Z}#12 crash [GH-3]"), ("fix: #12 crash", f"fix: {Z}#12 crash"),
                            ("feat: a thing that fixes #12", f"feat: a thing that fixes {Z}#12"),
                            ("fix(x): y [GH-3]", "fix(x): y [GH-3]")):
            with self.subTest(title=title):
                self.assertEqual(self.created("body", title)["--title"], sent)

    def test_an_html_tag_between_the_keyword_and_the_reference_is_covered(self):
        for body, sent in (("<em>Fixes</em> #12", f"<em>Fixes</em> {Z}#12"), ("fixes <b>#12</b>", f"fixes <b>{Z}#12</b>"),
                           ('<a href="x">closes</a>\n<br/> GH-12', f'<a href="x">closes</a>\n<br/> {Z}GH-12'),
                           ("fix <https://github.com/octo/demo/issues/12>", f"fix <{Z}https://github.com/octo/demo/issues/12>")):
            with self.subTest(body=body):
                self.assertEqual(self.created_body(body), sent)

    def test_an_html_comment_or_a_character_reference_between_is_covered(self):
        for body, sent in (("fixes <!-- x --> #12", f"fixes <!-- x --> {Z}#12"),
                           ("closes<!--\na > b\n-->#12", f"closes<!--\na > b\n-->{Z}#12"),
                           ("fixes <!----> GH-12", f"fixes <!----> {Z}GH-12"), ("fixes <!--> #12", f"fixes <!--> {Z}#12"),
                           ("fixes&nbsp;#12", f"fixes&nbsp;{Z}#12"), ("fixes&#32;#12", f"fixes&#32;{Z}#12"),
                           ("fixes&#x20;octo/demo#12", f"fixes&#x20;{Z}octo/demo#12"), ("closes &#35;12", f"closes {Z}&#35;12"),
                           ("closes &#x23;12", f"closes {Z}&#x23;12"), ("closes &num;12", f"closes {Z}&num;12"),
                           ("fixes <!-- a <!-- b --> #12", f"fixes <!-- a <!-- b --> {Z}#12"),
                           ("<!--x--> fixes <!-- <!-- <!-- --> #1, closes #2",
                            f"<!--x--> fixes <!-- <!-- <!-- --> {Z}#1, closes {Z}#2")):
            with self.subTest(body=body):
                self.assertEqual(self.created_body(body), sent)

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

    def test_the_destination_of_a_link_after_a_keyword_is_covered(self):
        url = "https://github.com/o/r/issues/12"
        for body, sent in ((f"closes [text]({url})", f"closes [text]({Z}{url})"),
                           (f"Fixes: **[a [b] c](<{url}> \"t\")**", f"Fixes: **[a [b] c](<{Z}{url}> \"t\")**"),
                           (f"closes [#12]({url})", f"closes [{Z}#12]({Z}{url})"),
                           ("closes [t](../issues/12)", f"closes [t]({Z}../issues/12)"),
                           (f'fixes <a href="{url}">this</a>', f'fixes <a href="{Z}{url}">this</a>'),
                           (f"closes [text][1]\n\n[1]: {url}", f"closes [text][1]\n\n[1]: {Z}{url}"),
                           (f"closes [Text]\n\n[text]: <{url}>", f"closes [Text]\n\n[text]: <{Z}{url}>"),
                           # brackets to any depth, or in code or a tag, do not end the link's text
                           (f"closes [a [b [c]]]({url})", f"closes [a [b [c]]]({Z}{url})"),
                           (f"closes [the `a]` fix]({url})", f"closes [the `a]` fix]({Z}{url})"),
                           (f'closes [<i title="]">x</i>]({url})', f'closes [<i title="]">x</i>]({Z}{url})'),
                           (f"closes [see [x] here][1]\n\n[1]: {url}", f"closes [see [x] here][1]\n\n[1]: {Z}{url}"),
                           (f"closes [a [b]][1]\n\n[1]: {url}", f"closes [a [b]][1]\n\n[1]: {Z}{url}"),
                           (f"closes [x]\n\n1. [x]: {url}", f"closes [x]\n\n1. [x]: {Z}{url}"),
                           (f"closes [x]\n\n> 2) [x]: {url}", f"closes [x]\n\n> 2) [x]: {Z}{url}")):
            with self.subTest(body=body):
                self.assertEqual(self.created_body(body), sent)
        for body in (f"see [text]({url})", "fixes [the docs](https://a.test/issues/12)", f"see [text][1]\n\n[1]: {url}",
                     "fixes [the file](docs/readme.md)", f"fixes [the file](docs/readme.md), see [text]({url})",
                     f"fixes [a\n\nb]({url})"):
            with self.subTest(body=body):
                self.assertEqual(self.created_body(body), body)

    def test_other_text_is_left_as_it_is(self):
        for body in ("See #12.", "prefix #12", "fixture #12", "This fixes the bug in #12.", "Closes [GH] nothing", "fixes 12",
                     "Delegation record"):
            with self.subTest(body=body):
                self.assertEqual(self.created_body(body), body)

    def test_a_long_body_does_not_stall(self):
        for body in ("fix" + "_" * 60000, "fix" + "<a>" * 20000, "fix<a " * 10000, "fix<!--" * 10000, "fix" + "<!---->" * 10000,
                     "fix" + "&amp;" * 20000, "fix<!--" * 10000 + "-->", "fix[" * 15000, "fix [](" * 8000, "fix<a href=" * 5000,
                     "[a\n" * 20000, "fix[" * 10000 + "]" * 10000, "fix [`" * 10000, 'fix [<a "' * 6000, "- " * 30000 + "x"):
            with self.subTest(body=body[:12]):
                self.assertEqual(githost.not_closing(body), body)


if __name__ == "__main__":
    unittest.main()
