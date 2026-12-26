"""tests/timing_run.py: what it runs (one process per test class), the order of its output and its timing report (the CI job summary)."""
import ast
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))

import timing_run  # noqa: E402


class Report(unittest.TestCase):
    TIMES = {"test_a.One.test_x": 3.0, "test_a.One.test_y": 1.0, "test_b.Two.test_z": 6.0}

    def test_files_are_ordered_by_time_with_their_share(self):
        text = timing_run.report(self.TIMES, 12.0)
        self.assertIn("3 tests, 12 s wall, 10 s in tests", text)
        self.assertLess(text.index("| test_b | 6.0 | 60% |"), text.index("| test_a | 4.0 | 40% |"))

    def test_the_slowest_tests_come_first_and_are_capped(self):
        text = timing_run.report(self.TIMES, 12.0)
        self.assertLess(text.index("Two.test_z | 6.0"), text.index("One.test_x | 3.0"))
        many = {f"test_m.C.test_{n}": float(n) for n in range(40)}
        slowest = timing_run.report(many, 1.0).split("slowest")[1]
        self.assertEqual(slowest.count("test_m.") + slowest.count("C.test_"), timing_run.SLOWEST)

    def test_an_empty_run_does_not_divide_by_zero(self):
        self.assertIn("0 tests", timing_run.report({}, 0.0))


class FakeFiles(unittest.TestCase):
    """A directory of made-up test files. Their names must not be those of real ones: `units` imports them into this process."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def write(self, name, body, pad=0):
        with open(os.path.join(self.dir, name + ".py"), "w", encoding="utf-8") as f:
            f.write(textwrap.dedent(body) + "#" * pad + "\n")


class Units(FakeFiles):
    def test_every_class_is_one_unit_and_the_largest_comes_first(self):
        self.write("test_zz_big", """
            import unittest

            class Base(unittest.TestCase):
                pass

            class Quick(Base):
                def test_a(self): pass

            class Slow(Base):
                def test_a(self): pass
                def test_b(self): pass
                def test_c(self): pass
            """, pad=4000)
        self.write("test_zz_small", """
            import unittest
            from test_zz_big import Base, Slow

            class Own(Base):
                def test_a(self): pass
            """, pad=500)
        self.write("test_zz_broken", "import no_such_module_zz\n")
        with mock.patch.object(sys, "path", list(sys.path)), mock.patch.dict(sys.modules):
            units = timing_run.units(self.dir)
        # Slow is once although two files have it, Base has no tests of its own, and the file that cannot load is run whole
        self.assertEqual(units, ["test_zz_big.Slow", "test_zz_big.Quick", "test_zz_small.Own", "test_zz_broken"])


class Run(FakeFiles):
    def run_script(self):
        script = shutil.copy(timing_run.__file__, self.dir)                     # it runs the files beside itself
        env = {k: v for k, v in os.environ.items() if k not in ("GITHUB_STEP_SUMMARY", "TEST_COVERAGE", "TEST_SHARD")}
        return subprocess.run([sys.executable, script], capture_output=True, text=True, env=env, timeout=60)

    def test_the_end_of_the_output_holds_the_failing_unit_and_its_traceback(self):
        self.write("test_zz_tail", """
            import os
            import unittest

            class Bad(unittest.TestCase):
                def test_bad(self):
                    print("q" * 30000)
                    self.fail("the reason it failed")

            class Noisy(unittest.TestCase):
                def test_noisy(self): print("x" * 30000)

            class Gone(unittest.TestCase):
                def test_gone(self):
                    print("left without a word", flush=True)
                    os._exit(0)
            """)
        proc = self.run_script()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        tail = proc.stdout.encode()[-20000:].decode(errors="replace")           # tests.max_output_bytes
        for expected in ("===== test_zz_tail.Bad FAILED", "FAIL: test_bad", "Traceback (most recent call last)",
                         "AssertionError: the reason it failed", "===== test_zz_tail.Gone FAILED", "left without a word"):
            self.assertIn(expected, tail)
        self.assertTrue(proc.stdout.rstrip().endswith("Failed: test_zz_tail.Bad, test_zz_tail.Gone"), tail)
        self.assertLess(proc.stdout.index("### Test timing"), proc.stdout.rindex("FAIL: test_bad"))
        # printed again, a unit starts at its first failure header: what it printed before is not repeated
        self.assertNotIn("q" * 100, proc.stdout.split("### Test timing")[1])

    def test_a_long_failing_unit_does_not_push_out_another(self):
        self.write("test_zz_two", """
            import os
            import sys
            import unittest

            class First(unittest.TestCase):
                def test_one(self): self.fail("first reason " + "\\u00e9" * 30000)
                def test_two(self): self.fail("y" * 30000)

            class Second(unittest.TestCase):
                def test_crash(self):
                    sys.stderr.write("a line of log\\n" * 3000 + "last words\\n")
                    sys.stderr.flush()
                    os._exit(1)
            """)
        proc = self.run_script()
        self.assertEqual(proc.returncode, 1, proc.stdout[-5000:] + proc.stderr)
        tail = proc.stdout.encode()[-timing_run.KEPT:].decode(errors="replace")
        self.assertIn("===== test_zz_two.First FAILED", tail)
        first, second = tail.split("===== test_zz_two.First FAILED")[1].split("===== test_zz_two.Second FAILED")
        for expected in ("FAIL: test_one", "Traceback (most recent call last)", "AssertionError: first reason", "[... cut"):
            self.assertIn(expected, first)
        self.assertIn("last words", second)

    def test_more_failing_units_than_fit_are_named(self):
        block = "FAIL: test_x\nTraceback (most recent call last)\n" + "y" * 5000
        failed = {f"test_zz_many.C{n:02}": block for n in range(30)}
        text = timing_run.failures_last(failed)
        self.assertLessEqual(len(text.encode()), timing_run.KEPT)
        shown = text.count("===== ")
        self.assertEqual(text.count("Traceback"), shown)
        self.assertIn(f"{30 - shown} more failing units are only named here", text)
        self.assertTrue(text.endswith(f"Failed: {', '.join(sorted(failed))}\n"))

    def test_a_short_block_leaves_its_room_to_a_long_one(self):
        long = "y" * 15000
        text = timing_run.failures_last({"test_zz.Long": long, "test_zz.Short": "short"})
        self.assertIn(long, text)
        self.assertNotIn(timing_run.CUT, text)

    def test_the_names_survive_blocks_longer_than_what_is_kept(self):
        self.write("test_zz_long", """
            import unittest

            class Long(unittest.TestCase):
                def test_long(self): raise ValueError("y" * 30000)
            """)
        proc = self.run_script()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("test_zz_long.Long", proc.stdout[-20000:])

    def test_a_passing_run_ends_with_the_timing_report(self):
        self.write("test_zz_pass", """
            import unittest

            class Good(unittest.TestCase):
                def test_good(self): pass
            """)
        proc = self.run_script()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertRegex(proc.stdout, r"\| Good\.test_good \| [\d.]+ \|\s*\Z")
        self.assertNotIn("Failed:", proc.stdout)

    def test_a_failing_class_fails_the_run_and_its_output_is_printed(self):
        self.write("test_zz_run", """
            import unittest

            class Good(unittest.TestCase):
                def test_good(self): pass

            class Bad(unittest.TestCase):
                def test_bad(self): self.fail("the reason it failed")
            """)
        self.write("test_zz_broken", "import no_such_module_zz\n")
        proc = self.run_script()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        for expected in ("===== test_zz_run.Bad FAILED", "the reason it failed", "===== test_zz_run.Good ok",
                         "===== test_zz_broken FAILED", "no_such_module_zz", "| test_zz_run |", "| Good.test_good |"):
            self.assertIn(expected, proc.stdout)


def fixtures(root):
    """Where a Python file under `root` defines a class or module fixture, or load_tests: each a "file:line name"."""
    names = {"setUpClass", "tearDownClass", "setUpModule", "tearDownModule", "load_tests"}
    found = []
    for path in sorted(pathlib.Path(root).rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_bytes(), str(path))):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = node.name
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                name = node.id
            elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
                name = node.attr
            elif isinstance(node, ast.alias):
                name = node.asname or node.name
            else:
                continue
            if name in names:
                found.append(f"{path.name}:{node.lineno} {name}")
    return found


class Fixtures(FakeFiles):
    def test_no_test_file_has_one(self):
        # timing_run.py runs each class in a process of its own: a module or class fixture would run once per class, and
        # load_tests would not be asked when a class is loaded by name
        self.assertEqual(fixtures(os.path.dirname(os.path.abspath(__file__))), [])

    def test_each_of_them_is_found(self):
        self.write("test_zz_fixtures", """
            def setUpModule(): pass
            def tearDownModule(): pass
            load_tests = None

            class C:
                @classmethod
                def setUpClass(cls): pass
                @classmethod
                def tearDownClass(cls): pass
            """)
        self.assertEqual(sorted(found.split()[1] for found in fixtures(self.dir)),
                         ["load_tests", "setUpClass", "setUpModule", "tearDownClass", "tearDownModule"])
        # brought in by an import, under its own name or another's, or assigned as an attribute
        self.write("test_zz_fixtures", "from helper import setUpModule, x as tearDownModule\nimport helper as load_tests\n"
                                       "C.setUpClass = f\nC.tearDownClass: object = f\n")
        self.assertEqual(sorted(found.split()[1] for found in fixtures(self.dir)),
                         ["load_tests", "setUpClass", "setUpModule", "tearDownClass", "tearDownModule"])


class Shards(unittest.TestCase):
    def test_the_shards_together_run_every_unit_once(self):
        names = [f"m.C{i}" for i in range(7)]
        parts = [timing_run.shard(names, f"{i}/3") for i in (1, 2, 3)]
        self.assertEqual(sorted(n for part in parts for n in part), sorted(names))
        self.assertEqual(timing_run.shard(names, None), names)

    def test_a_shard_that_does_not_exist_is_an_error(self):
        for spec in ("0/2", "3/2", "2", "a/b", "2/2"):      # 2/2 of one unit is nothing
            with self.assertRaises(ValueError, msg=spec):
                timing_run.shard(["m.C"], spec)

if __name__ == "__main__":
    unittest.main()
