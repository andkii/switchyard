"""The transcript Markdown renderer (switchyard/static/md.js), run under Node with a minimal DOM stub that
serializes what it builds. Skipped when `node` is not on PATH: the dashboard itself needs no Node."""
import json
import re
import os
import shutil
import subprocess
import unittest

MD_JS = os.path.join(os.path.dirname(__file__), "..", "switchyard", "static", "md.js")

# A DOM stub with the calls md.js makes, serialized as HTML with text escaped, so an assertion sees exactly
# which elements were built and that text stayed text.
HARNESS = r"""
const esc = s => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
class Text { constructor(t) { this.t = t; } html() { return esc(this.t); } }
class El {
  constructor(tag) { this.tagName = tag.toUpperCase(); this.childNodes = []; this.className = ""; this.dataset = {}; this.attrs = {}; }
  append(...kids) { for (const k of kids) this.childNodes.push(typeof k === "string" ? new Text(k) : k); }
  set href(v) { this.attrs.href = v; } set target(v) { this.attrs.target = v; } set rel(v) { this.attrs.rel = v; }
  set start(v) { this.attrs.start = v; }
  html() {
    const a = Object.entries(this.attrs).map(([k, v]) => ` ${k}="${esc(String(v))}"`).join("") +
      (this.className ? ` class="${this.className}"` : "") +
      Object.entries(this.dataset).map(([k, v]) => ` data-${k}="${esc(v)}"`).join("");
    const t = this.tagName.toLowerCase();
    return `<${t}${a}>` + this.childNodes.map(c => c.html()).join("") + `</${t}>`;
  }
}
globalThis.document = {createElement: t => new El(t), createTextNode: t => new Text(t)};
const src = require("fs").readFileSync(process.argv[1], "utf8");
const markdown = new Function(src + "\nreturn markdown;")();
const cases = JSON.parse(require("fs").readFileSync(0, "utf8"));
process.stdout.write(JSON.stringify(cases.map(c => markdown(c).map(n => n.html()).join(""))));
"""


@unittest.skipUnless(shutil.which("node"), "node is not on PATH")
class Markdown(unittest.TestCase):
    def render(self, *texts):
        out = subprocess.run(["node", "-e", HARNESS, MD_JS], input=json.dumps(texts), capture_output=True,
                             text=True, check=True, timeout=30)
        return json.loads(out.stdout)

    def check(self, text, html):
        self.assertEqual(self.render(text)[0], html)

    def test_no_markup_from_text(self):
        with open(MD_JS) as f:
            self.assertIsNone(re.search(r"\.(inner|outer)HTML|insertAdjacentHTML|document\.write", f.read()))
        self.check("<script>alert(1)</script> and <b>x</b>",
                   "<p>&lt;script&gt;alert(1)&lt;/script&gt; and &lt;b&gt;x&lt;/b&gt;</p>")

    def test_links(self):
        self.check("[PR](https://github.com/a/b/pull/6) and [x](javascript:alert(1))",
                   '<p><a href="https://github.com/a/b/pull/6" target="_blank" rel="noopener noreferrer">PR</a>'
                   " and [x](javascript:alert(1))</p>")

    def test_inline(self):
        self.check("**Bold** and *it* and `a*b*c` and ~~old~~ and snake_case_name",
                   "<p><strong>Bold</strong> and <em>it</em> and <code>a*b*c</code> and <del>old</del>"
                   " and snake_case_name</p>")

    def test_blocks(self):
        self.check("## Title\n\nText\nmore.\n\n---\n> quoted **x**",
                   '<h2 class="md-h">Title</h2><p>Text\nmore.</p><hr></hr><blockquote><p>quoted <strong>x</strong></p></blockquote>')

    def test_fence(self):
        self.check("```python\nif a < b:\n    **x**\n```\nafter",
                   '<pre class="md-code"><code data-lang="python">if a &lt; b:\n    **x**</code></pre><p>after</p>')

    def test_lists(self):
        self.check("- one\n- two:\n  - nested `c`\n- three\n\n3. third\n4. fourth",
                   "<ul><li>one</li><li>two:<ul><li>nested <code>c</code></li></ul></li><li>three</li></ul>"
                   '<ol start="3"><li>third</li><li>fourth</li></ol>')

    def test_table(self):
        self.check("| a | b |\n|---|--:|\n| `x` | 1 |\n| y \\| z | 2 |",
                   '<div class="md-table"><table><thead><tr><th>a</th><th class="al-right">b</th></tr></thead>'
                   '<tbody><tr><td><code>x</code></td><td class="al-right">1</td></tr>'
                   '<tr><td>y | z</td><td class="al-right">2</td></tr></tbody></table></div>')


    def test_review_cases(self):
        """Inputs from the PR #7 review that rendered wrongly."""
        self.check("```bash ls``` then text\nnext line", "<p><code>bash ls</code> then text\nnext line</p>")
        self.check("cost a | b\n---", "<p>cost a | b</p><hr></hr>")
        self.check("We did it in\n2024. And shipped.", "<p>We did it in\n2024. And shipped.</p>")
        self.check("src/**/*.py and lib/**/*.ts", "<p>src/**/*.py and lib/**/*.ts</p>")
        self.check("Then\n1. first", "<p>Then</p><ol><li>first</li></ol>")

    def test_bare_urls(self):
        a = '<a href="{0}" target="_blank" rel="noopener noreferrer">{0}</a>'
        self.check("Open http://127.0.0.1:8790/. Or (https://x.org/a?b=1), not `http://in.code/`.",
                   "<p>Open " + a.format("http://127.0.0.1:8790/") + ". Or (" + a.format("https://x.org/a?b=1") +
                   "), not <code>http://in.code/</code>.</p>")
        self.check("ftp://x.org and javascript:alert(1)", "<p>ftp://x.org and javascript:alert(1)</p>")
        self.check("See https://en.wikipedia.org/wiki/Foo_(bar).",
                   "<p>See " + a.format("https://en.wikipedia.org/wiki/Foo_(bar)") + ".</p>")
        link = '<a href="https://b.org" target="_blank" rel="noopener noreferrer">see https://a.org</a>'
        self.check("[see https://a.org](https://b.org)", "<p>" + link + "</p>")       # links do not nest

    def test_linear(self):
        """Unmatched markers stay fast: 120k characters took 2.34 s before the fix (review of PR #7)."""
        texts = ["*a " * 40000, "`a " * 40000, "[a " * 40000, "_a " * 40000, "x `y` " * 8000 + "*",
                 "http://a " * 15000]
        out = subprocess.run(["node", "-e", HARNESS.replace(
            "process.stdout.write(JSON.stringify(cases.map(c => markdown(c).map(n => n.html()).join(\"\"))));",
            "const t = Date.now(); cases.forEach(c => markdown(c)); process.stdout.write(String(Date.now() - t));"),
            MD_JS], input=json.dumps(texts), capture_output=True, text=True, check=True, timeout=60)
        self.assertLess(int(out.stdout), 1000)

if __name__ == "__main__":
    unittest.main()
