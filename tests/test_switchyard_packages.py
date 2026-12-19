"""The layout of switchyard/: only the packages and the command line at the root, every package says what it owns, and the packages do not import each other in a circle."""
import ast
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

PACKAGE = os.path.join(os.path.dirname(__file__), "..", "switchyard")
ROOT_FILES = {"__init__.py", "__main__.py"}


def top_packages():
    return sorted(d for d in os.listdir(PACKAGE) if os.path.isfile(os.path.join(PACKAGE, d, "__init__.py")))


def imports_between_packages():
    """{package: the other top-level packages that its modules import from (relative imports; names that are not packages are skipped)}."""
    packages = set(top_packages())
    found = {name: set() for name in packages}
    for name in packages:
        for where, _, files in os.walk(os.path.join(PACKAGE, name)):
            depth = len(os.path.relpath(where, PACKAGE).split(os.sep))      # 1 for a module directly in the package, 2 one directory deeper
            for file in files:
                if not file.endswith(".py"):
                    continue
                with open(os.path.join(where, file)) as f:
                    tree = ast.parse(f.read())
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom) and node.level == depth + 1:       # `from .. import x` in a module of the package: up to switchyard/
                        targets = [node.module.split(".")[0]] if node.module else [a.name for a in node.names]
                        found[name].update(t for t in targets if t in packages and t != name)
    return found


class Layout(unittest.TestCase):
    def test_the_root_holds_the_command_line_and_packages_only(self):
        loose = sorted(f for f in os.listdir(PACKAGE) if f.endswith(".py") and f not in ROOT_FILES)
        self.assertEqual(loose, [], "a module belongs in the package that owns it (docs/designs/switchyard.md section 5)")

    def test_every_package_says_what_it_owns(self):
        for name in top_packages():
            with self.subTest(package=name):
                with open(os.path.join(PACKAGE, name, "__init__.py")) as f:
                    self.assertTrue(ast.get_docstring(ast.parse(f.read())), f"{name}/__init__.py has no docstring")

    def test_the_packages_do_not_import_each_other_in_a_circle(self):
        graph = imports_between_packages()

        def reachable(start):
            seen, todo = set(), [start]
            while todo:
                for nxt in graph[todo.pop()]:
                    if nxt not in seen:
                        seen.add(nxt)
                        todo.append(nxt)
            return seen
        for name in graph:
            with self.subTest(package=name):
                self.assertNotIn(name, reachable(name), f"{name} is imported back by what it imports")

    def test_the_graph_is_not_empty(self):
        graph = imports_between_packages()
        self.assertIn("core", graph["runs"])
        self.assertIn("runs", graph["web"])


if __name__ == "__main__":
    unittest.main()
