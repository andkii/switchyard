"""Tests for switchyard/collector.py: project matching, refresh bookkeeping, change notification.
Run: python3 -m unittest discover -s tests -v
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from switchyard.runs import collector, records, store
from switchyard.configuration import config  # noqa: E402
from switchyard.core.model import Project  # noqa: E402

STATE_KEYS = {"projects", "hand_sessions", "tasks", "prs", "usage"}


def project(pid, repo):
    return Project(id=pid, repo=repo, default_branch="main", tracker="t", tracker_project="P")


class ProjectOf(unittest.TestCase):
    def test_symlinked_repo(self):
        # code review P1: a repo configured through a symlink must still match the canonical session cwd
        with tempfile.TemporaryDirectory() as tmp:
            real = os.path.join(tmp, "real")
            os.makedirs(os.path.join(real, "app", "sub"))
            os.symlink(real, os.path.join(tmp, "link"))
            cfg = make_config(os.path.join(tmp, "link", "app"), ["true"])
            self.assertEqual(collector.project_of(os.path.join(real, "app", "sub"), cfg.projects), "ex")
            self.assertEqual(collector.project_of(os.path.join(tmp, "link", "app", "sub"), cfg.projects), "ex")

    def test_match(self):
        projects = [project("a", "/w/a"), project("ab", "/w/ab"), project("sub", "/w/a/sub")]
        cases = {"/w/a": "a", "/w/a/.claude/worktrees/x": "a", "/w/ab/src": "ab", "/w/a/sub/x": "sub",
                 "/w/abc": None, "/w": None, "/other": None}
        for cwd, expected in cases.items():
            with self.subTest(cwd=cwd):
                self.assertEqual(collector.project_of(cwd, projects), expected)


def make_config(repo, tracker_command, **usage):
    return config.parse({
        "usage": {"ceiling_pct": {"five_hour": 80, "seven_day": 85}, "max_age_s": 900, **usage},
        "agents": {"claude": {"command": "claude"}},
        "trackers": {"t": {"command": tracker_command}},
        "projects": [{"id": "ex", "repo": repo, "default_branch": "main", "tracker": "t", "tracker_project": "P"}],
    })


class LockOrder(unittest.TestCase):
    def interleave(self, read):
        """`read(collector)` against a store write that holds the store's lock and calls `poke`. True when both finish."""
        with tempfile.TemporaryDirectory() as tmp:
            c = collector.Collector(make_config(tmp, ["true"]), sources={})
            c.values["tasks"] = {"ex": {"tasks": [{"ref": "1", "plan_approved": False, "category": "backlog"}], "states": []}}
            store_lock, reading, release = threading.RLock(), threading.Event(), threading.Event()

            def approvals(project_id):           # what the store's read does: it needs the store's lock
                reading.set()
                release.wait(5)
                with store_lock:
                    return {}
            c.approvals = approvals

            def writer():
                with store_lock:                 # a write in a transaction
                    reading.wait(5)              # the reader is inside its state read
                    c.poke()                     # the write tells the page
                    release.set()
            threads = [threading.Thread(target=read, args=(c,), daemon=True), threading.Thread(target=writer, daemon=True)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(5)
            return [t.is_alive() for t in threads] == [False, False]

    def test_reading_the_state_while_a_store_write_pokes_does_not_deadlock(self):
        # A store write holds the store's lock and calls `poke` (needs `cond`); a state read must not hold `cond` while it reads the
        # approvals from the store (needs the store's lock): the two in the other order wedged the page and a run that was ending.
        self.assertTrue(self.interleave(lambda c: c.state()))
        self.assertTrue(self.interleave(lambda c: c.snapshot()))

    def test_the_schedulers_task_read_does_not_hold_the_collectors_lock_either(self):
        from types import SimpleNamespace
        from switchyard.runs import scheduler
        self.assertTrue(self.interleave(lambda c: scheduler.Scheduler.tasks(SimpleNamespace(collector=c))))


class Bookkeeping(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = make_config(self.tmp.name, ["true"])
        self.value = [1]
        self.fail = None

        def source():
            if self.fail:
                raise RuntimeError(self.fail)
            return list(self.value)

        self.c = collector.Collector(self.cfg, sources={"hand_sessions": source})

    def tearDown(self):
        self.tmp.cleanup()

    def test_state_keys(self):
        _, state = self.c.state()
        self.assertTrue(STATE_KEYS <= set(state))

    def test_version_moves_only_on_change(self):
        self.c.run_source("hand_sessions")
        v1, state = self.c.state()
        self.assertEqual(state["hand_sessions"], [1])
        self.c.run_source("hand_sessions")
        self.assertEqual(self.c.state()[0], v1)
        self.value = [2]
        self.c.run_source("hand_sessions")
        self.assertEqual(self.c.state()[0], v1 + 1)

    def test_error_keeps_last_value_then_clears(self):
        self.c.run_source("hand_sessions")
        self.fail = "claude agents: exit 1"
        self.c.run_source("hand_sessions")
        v, state = self.c.state()
        self.assertEqual(state["hand_sessions"], [1])
        self.assertEqual(state["errors"], {"hand_sessions": "claude agents: exit 1"})
        self.c.run_source("hand_sessions")
        self.assertEqual(self.c.state()[0], v)
        self.fail = None
        self.c.run_source("hand_sessions")
        self.assertEqual(self.c.state()[1]["errors"], {})

    def test_unexpected_exception_is_recorded_not_raised(self):
        # code review P1: an AttributeError from a parser ended the source's thread for good
        def broken():
            return [].get("x")
        c = collector.Collector(self.cfg, sources={"hand_sessions": broken})
        c.run_source("hand_sessions")
        self.assertIn("AttributeError", c.state()[1]["errors"]["hand_sessions"])

    def test_failed_usage_refresh_drops_the_reading(self):
        # design D11: a failed probe counts as an unknown reading; the last value must not stay on the page
        reading = {"agent": "codex", "window": "five_hour", "used_pct": 40.0}
        fail = []

        def probe():
            if fail:
                raise RuntimeError("app-server: no answer")
            return [reading]
        c = collector.Collector(self.cfg, sources={"codex_usage": probe, "hand_sessions": lambda: [1]})
        c.run_source("codex_usage")
        c.run_source("hand_sessions")
        self.assertEqual(c.state()[1]["usage"], [reading])
        fail.append(True)
        c.run_source("codex_usage")
        self.assertEqual(c.state()[1]["usage"], [])
        self.assertIn("codex_usage", c.state()[1]["errors"])

    def test_wait_wakes_on_change(self):
        version, _ = self.c.state()
        self.value = [3]
        threading.Timer(0.2, self.c.run_source, ["hand_sessions"]).start()
        start = time.monotonic()
        new_version, state = self.c.wait(version, 5)
        self.assertLess(time.monotonic() - start, 2)
        self.assertNotEqual(new_version, version)
        self.assertEqual(state["hand_sessions"], [3])

    def test_wait_times_out(self):
        version, _ = self.c.state()
        start = time.monotonic()
        self.assertEqual(self.c.wait(version, 0.3)[0], version)
        self.assertGreaterEqual(time.monotonic() - start, 0.25)


class Failures(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = store.Store(os.path.join(self.tmp.name, "s.sqlite3"))
        self.addCleanup(self.store.close)

    def collector_of(self, source, report):
        c = collector.Collector(make_config(self.tmp.name, ["true"]), sources={"hand_sessions": source})
        c.report = report
        c.extras["events"] = lambda: records.unseen_errors(self.store)
        return c

    def test_a_source_that_raises_in_its_thread_leaves_an_event(self):
        reported, calls = threading.Event(), []

        def source():
            calls.append(1)
            if len(calls) > 1:
                threading.Event().wait()        # the thread outlives the test: it must not log into another one
            raise RuntimeError("probe failed")

        def report(kind, data):
            self.store.failure(kind, data, throttle=True)
            reported.set()
        c = self.collector_of(source, report)
        with contextlib.redirect_stderr(io.StringIO()):
            c.start()
            self.assertTrue(reported.wait(5))
        events = c.state()[1]["events"]
        self.assertEqual(events["count"], 1)
        self.assertEqual((events["events"][0]["kind"], events["events"][0]["data"]["source"]), ("source_error", "hand_sessions"))

    def test_a_source_is_reported_when_it_starts_failing_not_every_round(self):
        fail = ["probe failed"]

        def source():
            if fail:
                raise RuntimeError(fail[0])
            return []
        # not throttled: only the transition rule keeps the second and third round from writing an event
        c = self.collector_of(source, self.store.failure)
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            for _ in range(3):
                c.run_source("hand_sessions")
            state = c.state()[1]
            self.assertNotIn("source recovered", out.getvalue())
            fail.clear()
            c.run_source("hand_sessions")
            c.run_source("hand_sessions")
        events = self.store.events(kind="source_error")
        self.assertEqual([e["data"]["error"] for e in events], [state["errors"]["hand_sessions"]])
        self.assertEqual(c.state()[1]["events"]["count"], 1)         # nothing for the recovery
        recovered = [line for line in out.getvalue().splitlines() if "source recovered" in line]
        self.assertEqual(len(recovered), 1, out.getvalue())
        self.assertIn(" INFO collector source recovered: hand_sessions", recovered[0])


class Threads(unittest.TestCase):
    def test_start_runs_every_source_in_its_own_thread(self):
        with tempfile.TemporaryDirectory() as tmp:
            slow_started, fast_done = threading.Event(), threading.Event()

            def slow():
                slow_started.set()
                time.sleep(3)
                return []

            def fast():
                fast_done.set()
                return [1]

            c = collector.Collector(make_config(tmp, ["true"]), sources={"tasks": slow, "hand_sessions": fast})
            c.start()
            self.assertTrue(slow_started.wait(2))
            self.assertTrue(fast_done.wait(2))         # not held up by the slow source
            names = {t.name for t in threading.enumerate()}
            self.assertTrue({"collector-tasks", "collector-hand_sessions"} <= names)


class DefaultSources(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_snapshot_source_only_when_configured(self):
        without = collector.Collector(make_config(self.tmp.name, ["true"]))
        self.assertNotIn("claude_usage", without.sources)
        self.assertNotIn("codex_usage", without.sources)
        snap = os.path.join(self.tmp.name, "snap.json")
        with_snapshot = collector.Collector(make_config(self.tmp.name, ["true"], claude_snapshot=snap))
        self.assertIn("claude_usage", with_snapshot.sources)

    def test_tracker_failure_is_per_project(self):
        script = os.path.join(self.tmp.name, "tracker.py")
        with open(script, "w") as f:
            f.write("import sys\nsys.stderr.write('token rejected')\nsys.exit(1)\n")
        c = collector.Collector(make_config(self.tmp.name, [sys.executable, script]))
        c.run_source("tasks")
        _, state = c.state()
        self.assertIn("token rejected", state["tasks"]["ex"]["error"])
        self.assertNotIn("ex", state["task_states"])
        self.assertEqual(state["errors"], {})

    def test_tasks_by_state(self):
        script = os.path.join(self.tmp.name, "tracker.py")
        task = {"ref": "r", "key": "EX-1", "title": "t", "url": "u", "state": "Todo", "category": "unstarted",
                "kind": None, "brief": "b", "criteria": ["c"], "plan_approved": True}
        states = [{"name": "Todo", "category": "unstarted"}, {"name": "Triage", "category": "started"}]
        log = os.path.join(self.tmp.name, "calls")
        with open(script, "w") as f:
            f.write("import json, sys\nreq = json.load(sys.stdin)\n"
                    f"open({log!r}, 'a').write(json.dumps(req) + '\\n')\n"
                    f"print(json.dumps({{'tasks': [{task!r}, dict({task!r}, state='Triage', category='started', plan_approved=True)], "
                    f"'states': {states!r}}}))\n")
        c = collector.Collector(make_config(self.tmp.name, [sys.executable, script]))
        c.run_source("tasks")
        state = c.state()[1]
        self.assertEqual([(t["state"], t["category"], t["ready"]) for t in state["tasks"]["ex"]],
                         [("Todo", "unstarted", True), ("Triage", "started", False)])
        self.assertEqual(state["task_states"]["ex"], states)
        with open(log) as f:     # one `list` per project per refresh, for the open categories only
            self.assertEqual([json.loads(line) for line in f],
                             [{"op": "list", "project": "P", "categories": ["backlog", "unstarted", "started"]}])
        json.dumps(state)     # the state is JSON-serialisable


if __name__ == "__main__":
    unittest.main()
