"""Tests for switchyard/collector.py: project matching, refresh bookkeeping, change notification.
Run: python3 -m unittest discover -s tests -v
"""
import contextlib
import dataclasses
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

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
            stored = self.store.failure(kind, data, throttle=True)
            reported.set()
            return stored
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

    def throttled(self):
        """(collector, clock, the source's message, run one round) with a store on a clock the test moves and the report `serve` sets."""
        clock, message = [1_000_000], ["A"]
        self.store.clock = lambda: clock[0]

        def source():
            if message[0] is None:
                return []
            raise RuntimeError(message[0])
        c = self.collector_of(source, lambda kind, data: self.store.failure(kind, data, throttle=True))

        def round_():
            with contextlib.redirect_stderr(io.StringIO()):
                c.run_source("hand_sessions")
        return c, clock, message, round_

    def stored(self):
        return [e["data"]["error"] for e in self.store.events(kind="source_error")]

    def test_a_changed_message_held_back_by_the_throttle_is_written_when_the_throttle_allows(self):
        c, clock, message, round_ = self.throttled()
        round_()
        message[0] = "B"
        round_()
        self.assertEqual(self.stored(), ["A"])              # inside the 300 s
        clock[0] += store.THROTTLE_S
        round_()
        round_()
        self.assertEqual(self.stored(), ["A", "B"])
        self.assertEqual(self.stored()[-1], c.state()[1]["errors"]["hand_sessions"])

    def test_a_failure_that_returns_inside_the_throttle_and_stays_is_written_later(self):
        c, clock, message, round_ = self.throttled()
        round_()
        message[0] = None
        round_()
        message[0] = "A"
        round_()
        self.assertEqual(self.stored(), ["A"])
        clock[0] += store.THROTTLE_S
        round_()
        self.assertEqual(self.stored(), ["A", "A"])

    def test_an_event_that_could_not_be_written_is_tried_again(self):
        c, clock, message, round_ = self.throttled()
        with mock.patch.object(self.store, "_write_event", side_effect=sqlite3.OperationalError("database is locked")):
            round_()
        self.assertEqual(self.stored(), [])
        round_()
        round_()
        self.assertEqual(self.stored(), ["A"])

    def test_a_failure_never_stored_still_logs_its_recovery(self):
        c = self.collector_of(mock.Mock(side_effect=[RuntimeError("A"), []]), lambda kind, data: False)
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            c.run_source("hand_sessions")
            c.run_source("hand_sessions")
        self.assertIn("source recovered: hand_sessions", out.getvalue())

    def restarted(self, message):
        """One round of a new process: a new store on the same file and a new collector wired as `serve` wires it."""
        db = store.Store(os.path.join(self.tmp.name, "s.sqlite3"))
        self.addCleanup(db.close)

        def source():
            if message is None:
                return []
            raise RuntimeError(message)
        c = collector.Collector(make_config(self.tmp.name, ["true"]), sources={"hand_sessions": source})
        c.record_in(db)
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            c.run_source("hand_sessions")
        return out.getvalue()

    def test_a_standing_error_is_one_event_across_restarts(self):
        for _ in range(3):
            self.restarted("probe failed")
        self.assertEqual(self.stored(), ["probe failed"])
        self.assertEqual(records.unseen_errors(self.store)["count"], 1)
        self.restarted("another")                              # a changed text is news
        self.restarted("another")
        self.assertEqual(self.stored(), ["probe failed", "another"])

    def test_an_error_that_comes_back_after_a_recovery_is_a_new_event(self):
        self.restarted("probe failed")
        self.assertIn("source recovered: hand_sessions", self.restarted(None))        # the recovery is of the process before
        self.restarted("probe failed")
        self.assertEqual(self.stored(), ["probe failed", "probe failed"])
        self.assertEqual(records.unseen_errors(self.store)["count"], 2)

    def test_a_recovery_that_could_not_be_written_is_tried_again(self):
        c = self.collector_of(mock.Mock(side_effect=[RuntimeError("A"), [], []]), None)
        c.record_in(self.store)
        with contextlib.redirect_stderr(io.StringIO()):
            c.run_source("hand_sessions")
            with mock.patch.object(self.store, "db") as db:
                db.execute.side_effect = sqlite3.OperationalError("database is locked")
                c.run_source("hand_sessions")
            self.assertEqual(self.store.failing_sources(), ["hand_sessions"])
            c.run_source("hand_sessions")
        self.assertEqual(self.store.failing_sources(), [])

    def test_an_error_back_before_an_unwritten_recovery_is_written_is_a_new_event(self):
        clock = [1_000_000]
        self.store.clock = lambda: clock[0]
        c = self.collector_of(mock.Mock(side_effect=[RuntimeError("A"), [], RuntimeError("A"), RuntimeError("A"), RuntimeError("A")]), None)
        c.record_in(self.store)
        with contextlib.redirect_stderr(io.StringIO()):
            c.run_source("hand_sessions")
            clock[0] += store.THROTTLE_S
            c.recovered = mock.Mock(return_value=False)
            c.run_source("hand_sessions")            # good, not written
            c.run_source("hand_sessions")            # failing again, still not written: no event yet, and not taken as recorded
            self.assertEqual(self.stored(), ["A"])
            c.recovered = self.store.source_recovered
            c.run_source("hand_sessions")
            c.run_source("hand_sessions")
        self.assertEqual(self.stored(), ["A", "A"])

    def test_what_is_kept_for_a_source_no_longer_configured_is_forgotten(self):
        with contextlib.redirect_stderr(io.StringIO()):
            for key in ("tasks:gone", "codex_usage", "tasks:ex", "hand_sessions"):
                self.store._held.clear()
                self.assertTrue(self.store.source_failed(key, "A"))
        c = collector.Collector(make_config(self.tmp.name, ["true"]), sources={"tasks": list, "hand_sessions": list})
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            c.record_in(self.store)
        self.assertEqual(sorted(self.store.failing_sources()), ["hand_sessions", "tasks:ex"])
        self.assertEqual(sorted(c.failing), ["hand_sessions", "tasks:ex"])
        self.assertIn("source no longer configured, its error is forgotten: tasks:gone", out.getvalue())
        self.store._held.clear()                       # a later process
        with contextlib.redirect_stderr(io.StringIO()):
            self.store.source_failed("tasks:gone", "A")              # configured again: news
        self.assertEqual([e["data"]["source"] for e in self.store.events(kind="source_error")].count("tasks:gone"), 2)

    def test_failing_sources_that_cannot_be_read_do_not_stop_the_start(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.store.source_failed("hand_sessions", "A")
        self.store._held.clear()
        c = self.collector_of(mock.Mock(side_effect=[RuntimeError("A"), []]), None)
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            with mock.patch.object(self.store, "db") as db:
                db.execute.side_effect = sqlite3.OperationalError("database is locked")
                c.record_in(self.store)
            self.assertIn("failing sources not read: OperationalError: database is locked", out.getvalue())
            c.run_source("hand_sessions")
            self.assertEqual(self.stored(), ["A"])         # still the same standing error
            c.run_source("hand_sessions")
        self.assertEqual(self.store.failing_sources(), [])
        self.assertEqual(out.getvalue().count("source recovered: hand_sessions"), 1, out.getvalue())   # it failed here: a recovery

    def test_a_source_that_never_failed_logs_no_recovery_when_the_failing_ones_could_not_be_read(self):
        c = self.collector_of(mock.Mock(side_effect=[[], RuntimeError("A"), []]), None)
        with mock.patch.object(self.store, "failing_sources", return_value=None):
            c.record_in(self.store)
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            c.run_source("hand_sessions")
        self.assertNotIn("source recovered", out.getvalue())
        self.assertEqual(c.failing, {})
        with contextlib.redirect_stderr(out):
            c.run_source("hand_sessions")
            c.run_source("hand_sessions")
        self.assertEqual(out.getvalue().count("source recovered: hand_sessions"), 1, out.getvalue())   # one that did fail

    def test_an_unwritten_first_recovery_of_an_assumed_source_still_logs_none_when_written(self):
        c = self.collector_of(mock.Mock(side_effect=[[], []]), None)
        with mock.patch.object(self.store, "failing_sources", return_value=None):
            c.record_in(self.store)
        c.recovered = mock.Mock(return_value=False)
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            c.run_source("hand_sessions")            # good, not written
            self.assertIn("hand_sessions", c.failing)
            c.recovered = self.store.source_recovered
            c.run_source("hand_sessions")            # good, written
        self.assertEqual(c.failing, {})
        self.assertNotIn("source recovered", out.getvalue())

    def test_a_held_back_source_error_does_not_wait_for_the_database(self):
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            self.assertTrue(self.store.source_failed("hand_sessions", "A"))
            with mock.patch.object(self.store, "db") as db:
                self.assertFalse(self.store.source_failed("hand_sessions", "B"))
            db.execute.assert_not_called()
        self.assertIn("error=B", out.getvalue())

    def test_a_source_error_the_database_refuses_keeps_its_line_and_is_written_later(self):
        real = self.store.db.execute
        for statement in ("BEGIN", "INSERT OR REPLACE INTO source_errors", "COMMIT"):
            with self.subTest(statement=statement):
                key = statement.split()[0].lower()

                def refuse(sql, args=()):
                    if sql.startswith(statement):
                        raise sqlite3.OperationalError("database is locked")
                    return real(sql, args)
                out = io.StringIO()
                with contextlib.redirect_stderr(out):
                    with mock.patch.object(self.store.db, "execute", side_effect=refuse):
                        self.assertFalse(self.store.source_failed(key, "A"))
                    self.assertFalse(self.store.db.raw.in_transaction)     # a refused COMMIT must not leave it open
                    self.assertEqual(out.getvalue().count(f"source_error: source={key} error=A"), 1, out.getvalue())
                    self.assertIn(f"source error not recorded: {key}", out.getvalue())
                    self.assertNotIn(key, self.store.failing_sources())
                    self.assertNotIn(key, self.stored_sources())
                    self.assertTrue(self.store.source_failed(key, "A"))           # its throttle key was not kept
                self.assertIn(key, self.stored_sources())

    def stored_sources(self):
        return [e["data"]["source"] for e in self.store.events(kind="source_error")]

    def test_serve_keeps_the_standing_errors_in_the_runners_store(self):
        from switchyard import web
        from test_switchyard_logs import restore_globals, web_config          # here: that module imports this one
        restore_globals(self)
        with contextlib.redirect_stderr(io.StringIO()):
            self.store.source_failed("hand_sessions", "probe failed")
        self.store._held.clear()                                       # the process that wrote it has ended
        c = collector.Collector(web_config(self.tmp.name, port=0), sources={"hand_sessions": mock.Mock(side_effect=RuntimeError("probe failed"))})
        runner = mock.Mock(store=self.store)
        with mock.patch.object(web.Server, "serve_forever", lambda server: None), mock.patch.object(web, "make_runner", return_value=runner), \
                mock.patch.object(web, "make_scheduler", return_value=None), mock.patch.object(web.signal, "signal"), \
                mock.patch.object(c, "start"), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            web.serve(c.config, c)
            c.run_source("hand_sessions")
        self.assertEqual(self.stored(), ["probe failed"])

    def test_an_exception_with_no_message_is_still_a_failure(self):
        c = self.collector_of(mock.Mock(side_effect=RuntimeError()), self.store.failure)
        with contextlib.redirect_stderr(io.StringIO()):
            c.run_source("hand_sessions")
        self.assertEqual(c.state()[1]["errors"]["hand_sessions"], "RuntimeError")
        self.assertEqual(self.stored(), ["RuntimeError"])

    def test_a_value_json_cannot_hold_is_an_event_and_the_thread_goes_on(self):
        again, calls = threading.Event(), []

        def source():
            calls.append(1)
            if len(calls) == 1:
                return [object()]
            again.set()
            threading.Event().wait()        # the thread outlives the test: it must not log into another one
        c = self.collector_of(source, self.store.failure)
        with mock.patch.dict(collector.INTERVALS, {"hand_sessions": 0}), contextlib.redirect_stderr(io.StringIO()):
            c.start()
            self.assertTrue(again.wait(5))
        [event] = self.store.events(kind="background_error")
        self.assertEqual((event["data"]["where"], event["data"]["error_type"]), ("collector.hand_sessions", "TypeError"))

    def two_projects(self):
        projects = []
        for pid in ("one", "two"):
            repo = os.path.join(self.tmp.name, pid)
            os.makedirs(repo)
            projects.append({"id": pid, "repo": repo, "default_branch": "main", "tracker": "t", "tracker_project": pid})
        cfg = config.parse({"usage": {"ceiling_pct": {"five_hour": 80, "seven_day": 85}, "max_age_s": 900},
                            "agents": {"claude": {"command": "claude"}}, "trackers": {"t": {"command": ["true"]}}, "projects": projects})
        c = collector.Collector(cfg, sources={})
        c.report = self.store.failure
        return c

    def check_each_project_is_its_own_key(self, key, read, patched, fails_for_one):
        down = ["down"]

        def call(*args):
            if down and fails_for_one(args):
                raise RuntimeError(down[0])
            return ([], []) if key == "tasks" else []
        out = io.StringIO()
        with mock.patch(patched, side_effect=call), contextlib.redirect_stderr(out):
            read()
            read()
            self.assertEqual([e["data"]["source"] for e in self.store.events(kind="source_error")], [f"{key}:one"])
            self.assertNotIn("source recovered", out.getvalue())
            down.clear()
            read()
        self.assertEqual(out.getvalue().count("source recovered"), 1, out.getvalue())
        self.assertIn(f"source recovered: {key}:one", out.getvalue())
        self.assertEqual(len(self.store.events(kind="source_error")), 1)

    def test_the_tasks_of_each_project_are_their_own_key(self):
        c = self.two_projects()
        self.check_each_project_is_its_own_key("tasks", c.read_tasks, "switchyard.integrations.tracker.list_tasks",
                                               lambda args: args[1] == "one")

    def test_the_pull_requests_of_each_project_are_their_own_key(self):
        c = self.two_projects()
        self.check_each_project_is_its_own_key("prs", c.read_prs, "switchyard.integrations.githost.open_prs",
                                               lambda args: args[0].endswith("one"))

    def check_a_read_in_flight_across_a_save(self, key, read, patched):
        c = self.two_projects()

        def call(*args):
            if len(c.config.projects) == 2:          # the save lands while project one is read
                c.reconfigure(dataclasses.replace(c.config, projects=c.config.projects[1:]))
                raise RuntimeError("down")
            return ([], []) if key == "tasks" else []
        with mock.patch(patched, side_effect=call), contextlib.redirect_stderr(io.StringIO()):
            getattr(c, read)()
        self.assertEqual(self.store.events(kind="source_error"), [])
        self.assertNotIn(f"{key}:one", c.failing)

    def test_a_task_read_in_flight_stores_no_error_for_a_project_a_save_removed(self):
        self.check_a_read_in_flight_across_a_save("tasks", "read_tasks", "switchyard.integrations.tracker.list_tasks")

    def test_a_pr_read_in_flight_stores_no_error_for_a_project_a_save_removed(self):
        self.check_a_read_in_flight_across_a_save("prs", "read_prs", "switchyard.integrations.githost.open_prs")

    def test_a_read_noted_while_a_save_forgets_its_error_does_not_fail_the_save(self):
        c = self.two_projects()
        c.failing["tasks:one"] = "down"
        readers = []

        def recovered(key):
            if not readers:                  # the read of the removed project ends while the save writes the recovery
                readers.append(threading.Thread(target=c.note, args=("tasks:one", None), daemon=True))
                readers[0].start()
                readers[0].join(0.3)
            return True
        c.recovered = recovered
        with contextlib.redirect_stderr(io.StringIO()):
            c.reconfigure(dataclasses.replace(c.config, projects=c.config.projects[1:]))
            readers[0].join(5)
        self.assertNotIn("tasks:one", c.failing)

    def test_a_retry_that_raises_after_the_tasks_is_an_event(self):
        c = self.two_projects()
        c.after_tasks = mock.Mock(side_effect=RuntimeError("retry broke"))
        with mock.patch("switchyard.integrations.tracker.list_tasks", return_value=([], [])), \
                contextlib.redirect_stderr(io.StringIO()):
            c.read_tasks()
        [event] = self.store.events(kind="background_error")
        self.assertEqual((event["data"]["where"], event["data"]["error"]), ("collector.after_tasks", "retry broke"))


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


class Reconfigure(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_what_was_read_for_a_project_that_moved_is_dropped(self):
        one, two = project("one", "/w/one"), project("two", "/w/two")
        cfg = dataclasses.replace(make_config(self.tmp.name, ["true"]), projects=(one, two))
        c = collector.Collector(cfg, sources={})
        c.values = {"tasks": {"one": {"tasks": []}, "two": {"tasks": []}}, "prs": {"one": [], "two": []}}
        c.good_prs = {"one": [], "two": []}
        c.reconfigure(dataclasses.replace(cfg, projects=(dataclasses.replace(one, tracker_project="Q"), two)))
        self.assertEqual((list(c.values["tasks"]), list(c.values["prs"]), list(c.good_prs)), (["two"], ["two"], ["two"]))

    def test_a_read_that_began_before_a_save_is_not_kept(self):
        cfg = make_config(self.tmp.name, ["true"])

        def saved_meanwhile():
            c.reconfigure(cfg)
            return {"ex": ["of the old config"]}
        c = collector.Collector(cfg, sources={"tasks": saved_meanwhile})
        with contextlib.redirect_stderr(io.StringIO()):
            c.run_source("tasks")
        self.assertNotIn("tasks", c.values)

    def test_the_sources_are_made_again_for_the_snapshot_path(self):
        without = make_config(self.tmp.name, ["true"])
        c = collector.Collector(without)
        c.reconfigure(make_config(self.tmp.name, ["true"], claude_snapshot=os.path.join(self.tmp.name, "snap.json")))
        self.assertIn("claude_usage", c.sources)
        c.reconfigure(without)
        self.assertNotIn("claude_usage", c.sources)

    def test_the_tasks_are_read_with_the_new_tracker_command(self):
        c = collector.Collector(make_config(self.tmp.name, ["true"]))
        c.reconfigure(make_config(self.tmp.name, ["other"]))
        with mock.patch("switchyard.integrations.tracker.list_tasks", return_value=([], [])) as listed:
            c.run_source("tasks")
        self.assertEqual(list(listed.call_args.args[0]), ["other"])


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
