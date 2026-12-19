"""The page's modules (switchyard/static/js): every import resolves to a name the other module exports, the imports have no cycle,
and every module is used. A change that breaks one of these breaks the page in the browser, where nothing in the Python suite would see it."""
import os
import re
import unittest

JS = os.path.join(os.path.dirname(__file__), "..", "switchyard", "static", "js")
JS_TESTS = os.path.join(os.path.dirname(__file__), "js")
TEST_IMPORT = re.compile(r'^import \{([^}]*)\} from "\.\./\.\./switchyard/static/js/([a-z0-9]+)\.js";$', re.M)
IMPORT = re.compile(r'^import \{([^}]*)\} from "\./([a-z0-9]+)\.js";$', re.M)
EXPORT = re.compile(r"^export (?:async function |function |const |let |class )(\w+)", re.M)


def modules():
    out = {}
    for name in sorted(os.listdir(JS)):
        if name.endswith(".js"):
            with open(os.path.join(JS, name), encoding="utf-8") as f:
                out[name[:-3]] = f.read()
    return out


class PageModules(unittest.TestCase):
    def setUp(self):
        self.sources = modules()
        self.exports = {m: set(EXPORT.findall(s)) for m, s in self.sources.items()}
        self.imports = {m: [(src, [n.strip() for n in names.split(",") if n.strip()]) for names, src in IMPORT.findall(s)]
                        for m, s in self.sources.items()}

    def test_every_import_line_is_understood(self):
        for m, s in self.sources.items():
            with self.subTest(module=m):
                self.assertEqual(len(IMPORT.findall(s)), len(re.findall(r"^import ", s, re.M)))

    def test_every_import_names_an_export_of_an_existing_module(self):
        for m, imports in self.imports.items():
            for src, names in imports:
                with self.subTest(module=m, source=src):
                    self.assertIn(src, self.sources)
                    self.assertEqual(sorted(set(names) - self.exports[src]), [])

    def test_imports_have_no_cycle(self):
        graph = {m: [src for src, _ in imports] for m, imports in self.imports.items()}
        done, path = set(), []

        def visit(m):
            self.assertNotIn(m, path, "import cycle: " + " > ".join(path[path.index(m):] + [m]) if m in path else "")
            if m in done:
                return
            path.append(m)
            for src in graph[m]:
                visit(src)
            path.pop()
            done.add(m)
        for m in graph:
            visit(m)

    def test_every_module_but_main_is_imported_and_every_export_used(self):
        used = {src: set() for src in self.sources}
        for imports in self.imports.values():
            for src, names in imports:
                used[src].update(names)
        for name in sorted(os.listdir(JS_TESTS)):          # what the node tests import counts as used
            with open(os.path.join(JS_TESTS, name), encoding="utf-8") as f:
                for names, src in TEST_IMPORT.findall(f.read()):
                    used[src].update(n.strip() for n in names.split(",") if n.strip())
        for m in self.sources:
            with self.subTest(module=m):
                if m != "main":
                    self.assertTrue(used[m], "no module imports it")
                self.assertEqual(sorted(self.exports[m] - used[m]), [], "exported and never imported")

    def test_main_is_what_the_page_loads(self):
        with open(os.path.join(JS, "..", "index.html"), encoding="utf-8") as f:
            self.assertIn('<script type="module" src="/js/main.js"></script>', f.read())


if __name__ == "__main__":
    unittest.main()
