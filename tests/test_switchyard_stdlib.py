"""P1 AC5, amended by docs/designs/settings.md S1: every absolute import under switchyard/ is the standard library, switchyard itself,
or a package named in pyproject.toml `dependencies`, and every declared dependency has an upper bound.
Run: python3 -m unittest discover -s tests -v
"""
import ast
import os
import re
import sys
import tomllib
import unittest

PACKAGE = os.path.join(os.path.dirname(__file__), "..", "switchyard")
PYPROJECT = os.path.join(os.path.dirname(__file__), "..", "pyproject.toml")


def declared():
    """The dependencies in pyproject.toml: {import name: requirement}. A distribution's import name is its name with - as _ (true of pydantic)."""
    with open(PYPROJECT, "rb") as f:
        requirements = tomllib.load(f)["project"]["dependencies"]
    return {re.match(r"[A-Za-z0-9._-]+", r).group().lower().replace("-", "_"): r for r in requirements}


def absolute_imports(path):
    with open(path) as f:
        tree = ast.parse(f.read(), path)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            yield node.module.split(".")[0]


class StdlibOnly(unittest.TestCase):
    def test_every_declared_dependency_has_an_upper_bound(self):
        for name, requirement in declared().items():
            with self.subTest(requirement=requirement):
                self.assertRegex(requirement, r"<\s*\d", "a dependency needs a range with an upper bound")

    def test_no_undeclared_third_party_imports(self):
        allowed = set(declared())
        files = [os.path.join(d, f) for d, _, names in os.walk(PACKAGE) for f in names if f.endswith(".py")]
        self.assertGreater(len(files), 5)
        for path in files:
            for name in absolute_imports(path):
                with self.subTest(file=os.path.relpath(path, PACKAGE), module=name):
                    self.assertTrue(name in sys.stdlib_module_names or name == "switchyard" or name in allowed)


class NoTrackerStateNames(unittest.TestCase):
    """P2k AC6: a tracker's state names live in its adapter and in switchyard.toml, never in Switchyard's own code."""

    def test_no_plane_state_name_outside_the_adapters(self):
        files = [os.path.join(d, f) for d, _, names in os.walk(PACKAGE) for f in names
                 if f.endswith((".py", ".js", ".html", ".css")) and os.sep + "adapters" not in d[len(PACKAGE):] + os.sep]
        self.assertGreater(len(files), 10)
        for path in files:
            with open(path) as f:
                text = f.read()
            for name in ("In Progress", "Blocked/In Review"):
                with self.subTest(file=os.path.relpath(path, PACKAGE), name=name):
                    self.assertNotIn(name, text)


if __name__ == "__main__":
    unittest.main()
