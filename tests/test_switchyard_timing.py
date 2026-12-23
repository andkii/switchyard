"""tests/timing_run.py: what it runs (one process per test class) and its timing report (the CI job summary)."""
import os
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
    def test_a_failing_class_fails_the_run_and_its_output_is_printed(self):
        self.write("test_zz_run", """
            import unittest

            class Good(unittest.TestCase):
                def test_good(self): pass

            class Bad(unittest.TestCase):
                def test_bad(self): self.fail("the reason it failed")
            """)
        self.write("test_zz_broken", "import no_such_module_zz\n")
        script = shutil.copy(timing_run.__file__, self.dir)                     # it runs the files beside itself
        env = {k: v for k, v in os.environ.items() if k not in ("GITHUB_STEP_SUMMARY", "TEST_COVERAGE")}
        proc = subprocess.run([sys.executable, script], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        for expected in ("===== test_zz_run.Bad FAILED", "the reason it failed", "===== test_zz_run.Good ok",
                         "===== test_zz_broken FAILED", "no_such_module_zz", "| test_zz_run |", "| Good.test_good |"):
            self.assertIn(expected, proc.stdout)


if __name__ == "__main__":
    unittest.main()
