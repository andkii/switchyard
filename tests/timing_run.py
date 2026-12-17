"""Run the whole suite like `python -m unittest discover -s tests -v` and say where the time went: the slowest tests and the time
per test file, printed and, in CI, written to the job summary ($GITHUB_STEP_SUMMARY). Standard library only. Not collected as a
test (its name does not start with `test`)."""
import collections
import os
import sys
import time
import unittest

SLOWEST = 15


class Timed(unittest.TextTestResult):
    times = {}

    def startTest(self, test):
        self.started = time.monotonic()
        super().startTest(test)

    def stopTest(self, test):
        Timed.times[test.id()] = time.monotonic() - self.started
        super().stopTest(test)


def report(times, wall):
    by_file = collections.Counter()
    for test_id, seconds in times.items():
        by_file[test_id.split(".")[0]] += seconds
    total = sum(times.values()) or 1
    lines = [f"### Test timing", "", f"{len(times)} tests, {wall:.0f} s wall, {total:.0f} s in tests", "",
             "| test file | seconds | share |", "|---|---:|---:|"]
    lines += [f"| {name} | {s:.1f} | {100 * s / total:.0f}% |" for name, s in by_file.most_common()]
    lines += ["", f"| slowest {SLOWEST} tests | seconds |", "|---|---:|"]
    lines += [f"| {test_id.split('.', 1)[1]} | {s:.1f} |" for test_id, s in sorted(times.items(), key=lambda kv: -kv[1])[:SLOWEST]]
    return "\n".join(lines) + "\n"


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, here)
    suite = unittest.defaultTestLoader.discover(here)
    started = time.monotonic()
    result = unittest.TextTestRunner(verbosity=2, resultclass=Timed).run(suite)
    text = report(Timed.times, time.monotonic() - started)
    print("\n" + text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(text)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
