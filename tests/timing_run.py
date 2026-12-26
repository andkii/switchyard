"""Run the whole suite, verbosely, and say where the time went: the slowest tests and the time per test file, printed and, in CI,
written to the job summary ($GITHUB_STEP_SUMMARY). Unlike `python -m unittest discover -s tests`, which runs a class that other
files import once more for each of them, this runs every class once (see `units`), so the two can report different test counts.
When a unit fails, the failing units are printed again after the report, last and cut to fit what Switchyard's test step keeps: it keeps
only the end of the output (see `failures_last`).
TEST_SHARD ("1/2") runs one part of several and says so before the report (see `shard`); CI uses it.
Standard library only. Not collected as a test (its name does not start with `test`)."""
import collections
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest

SLOWEST = 15
KEPT = 20000                # the bytes of output Switchyard's test step keeps by default (tests.max_output_bytes)
SMALLEST = 2000             # the share of KEPT a failing unit needs to be printed again: less may not hold its traceback
CUT = "\n[... cut: the whole output is above ...]\n"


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


HERE = os.path.dirname(os.path.abspath(__file__))
FAILURE = re.compile(r"^={70}\n(?:ERROR|FAIL|UNEXPECTED SUCCESS)\b", re.MULTILINE)      # how unittest heads each block


def failure_blocks(stdout, stderr):
    """A failed unit's output from unittest's first failure header on. A unit with none (it crashed or exited early) gives all of it."""
    found = FAILURE.search(stderr)
    return stderr[found.start():] if found else stdout + stderr


def shorten(text, limit):
    """`text` in at most `limit` bytes of UTF-8: its start (where unittest puts the first traceback) and its end (where a crash
    says why), with the cut marked."""
    data = text.encode()
    if len(data) <= limit:
        return text
    half = (limit - len(CUT)) // 2
    return data[:half].decode(errors="ignore") + CUT + data[-half:].decode(errors="ignore")


def failures_last(failed):
    """The end of a failed run's output, in at most KEPT bytes: each failing unit's block (`failed`, name to text), then the names.
    The blocks share the room, so a long one cannot push another out. With too many units for that, the rest are only named."""
    names = sorted(failed)
    last = f"Failed: {', '.join(names)}\n"
    shown = names[:max(1, (KEPT - len(last.encode())) // SMALLEST)]
    note = f"{len(names) - len(shown)} more failing units are only named here\n" if len(names) > len(shown) else ""
    blocks = {name: f"===== {name} FAILED\n{failed[name]}\n" for name in shown}
    room = KEPT - len((note + last).encode())
    for done, name in enumerate(sorted(shown, key=lambda n: len(blocks[n].encode()))):     # shortest first: what it
        blocks[name] = shorten(blocks[name], room // (len(shown) - done))                  # leaves goes to the longer ones
        room -= len(blocks[name].encode())
    return "".join(blocks[name] for name in shown) + note + last


def run_one(unit, times_file):
    """One unit (see `units`) in this process; its per-test times go to `times_file` as JSON."""
    sys.path.insert(0, HERE)
    loader = unittest.defaultTestLoader
    suite = loader.loadTestsFromName(unit) if "." in unit else loader.discover(HERE, pattern=unit + ".py")
    result = unittest.TextTestRunner(verbosity=2, resultclass=Timed).run(suite)
    with open(times_file, "w", encoding="utf-8") as f:
        json.dump(Timed.times, f)
    return 0 if result.wasSuccessful() else 1


def workers():
    """TEST_WORKERS, else one per CPU up to 4. The test classes share nothing but their module: each makes its own temporary
    directories and binds its servers to free ports, and no file has a module or class fixture."""
    try:
        return max(1, int(os.environ["TEST_WORKERS"]))
    except (KeyError, ValueError):
        return max(1, min(4, os.cpu_count() or 1))


def units(here=HERE):
    """What to run, each in a process of its own: every test class ("module.Class") once, under the module that defines it (a
    file that imports another's class does not run it again), the largest known cost first. Nothing has been timed before the
    run, so a class's cost is its file's size shared out by its number of tests. A file that cannot be loaded is a unit by
    itself ("module"), and running it says why."""
    loader = unittest.TestLoader()
    tests, broken = collections.defaultdict(set), set()
    for name in sorted(f[:-3] for f in os.listdir(here) if f.startswith("test_") and f.endswith(".py")):
        pending = [loader.discover(here, pattern=name + ".py", top_level_dir=here)]
        while pending:
            item = pending.pop()
            if isinstance(item, unittest.TestSuite):
                pending.extend(item)
            elif type(item).__module__ == "unittest.loader":          # the loader's stand-in for a file it could not load
                broken.add(name)
            else:
                tests[type(item).__module__, type(item).__qualname__].add(item.id())
    in_module = collections.Counter()
    for (module, _), ids in tests.items():
        in_module[module] += len(ids)
    costs = {f"{module}.{cls}": os.path.getsize(sys.modules[module].__file__) * len(ids) / in_module[module]
             for (module, cls), ids in tests.items()}
    costs.update({name: os.path.getsize(os.path.join(here, name + ".py")) for name in broken})
    return sorted(costs, key=lambda unit: (-costs[unit], unit))


def shard(names, spec):
    """The units of one shard of several: `spec` is TEST_SHARD, "2/2" being the second of two; empty is all of them. Every n-th of the
    cost order, so the shards get about the same work. A spec that names no shard is an error, never a run of nothing that passes."""
    if not spec:
        return names
    part, of = (int(x) for x in spec.split("/"))
    if not 1 <= part <= of:
        raise ValueError(f"TEST_SHARD {spec!r}: the shard is not one of 1 to {of}")
    chosen = names[part - 1::of]
    if not chosen:
        raise ValueError(f"TEST_SHARD {spec!r}: there is nothing for it to run")
    return chosen


def main():
    started = time.monotonic()
    times, output, failed = {}, [], {}
    with tempfile.TemporaryDirectory() as tmp:
        def one(name):
            times_file = os.path.join(tmp, name + ".json")
            prefix = [sys.executable, "-m", "coverage", "run"] if os.environ.get("TEST_COVERAGE") else [sys.executable]
            proc = subprocess.run(prefix + [os.path.abspath(__file__), "--only", name, times_file], capture_output=True, text=True)
            return name, proc.returncode, proc.stdout, proc.stderr, times_file
        with concurrent.futures.ThreadPoolExecutor(workers()) as pool:
            for name, code, stdout, stderr, times_file in pool.map(one, shard(units(), os.environ.get("TEST_SHARD"))):
                output.append(f"===== {name} {'ok' if code == 0 else 'FAILED'}\n{stdout + stderr}")
                if code != 0:
                    failed[name] = failure_blocks(stdout, stderr)
                try:
                    with open(times_file, encoding="utf-8") as f:
                        times.update(json.load(f))
                except (OSError, ValueError):
                    failed[name] = failure_blocks(stdout, stderr)      # it ended before it wrote its times
    for chunk in sorted(output):                       # a class's lines stay together: only failures need reading in full
        print(chunk)
    text = report(times, time.monotonic() - started)
    if os.environ.get("TEST_SHARD"):
        text = f"Shard {os.environ['TEST_SHARD']} only: the other shards run the rest.\n\n{text}"
    print("\n" + text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(text)
    if failed:
        print(failures_last(failed), end="")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(run_one(sys.argv[2], sys.argv[3]) if sys.argv[1:2] == ["--only"] else main())
