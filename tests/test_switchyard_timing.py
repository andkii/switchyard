"""The timing report of tests/timing_run.py (the CI job summary): what it counts and how it orders."""
import os
import sys
import unittest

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


if __name__ == "__main__":
    unittest.main()
