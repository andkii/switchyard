"""Events (docs/designs/observability.md 4.2 and 4.3): the registry and level_of, the migration of a store made before the
level and task columns, Store.event and Store.failure (task, scrubbing, the log mirror, the throttle, never raising),
prune_events, and records.query, unseen_errors and seen_ids.
Run: python3 -m unittest tests.test_switchyard_events
"""
import contextlib
import copy
import http.client
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(__file__))

from switchyard import web  # noqa: E402
from switchyard.__main__ import main  # noqa: E402
from switchyard.configuration import config  # noqa: E402
from switchyard.core import logs  # noqa: E402
from switchyard.runs import collector, records, runner, store  # noqa: E402
from test_switchyard_records import CONFIG  # noqa: E402
from test_switchyard_runner import PASS, Base as RunnerBase  # noqa: E402
from test_switchyard_runs import task  # noqa: E402

RUN_A = "aaaa1111-0000-4000-8000-000000000001"
RUN_B = "aaaa2222-0000-4000-8000-000000000002"
SECRET = "sk-live-0123456789abcdef0123"          # 24 characters
LINE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d[+-]\d{4} (INFO|WARN|ERROR) [a-z][a-z0-9_]{0,11} "
                  r"(\[(run|wf|task)=\S+( (run|wf|task)=\S+)*\] )?\S.*$")


def captured(call):
    """(the result of call(), the lines it wrote to stderr)"""
    buffer = io.StringIO()
    with contextlib.redirect_stderr(buffer):
        result = call()
    return result, buffer.getvalue().splitlines()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "s.sqlite3")
        self.now = [1000]
        logs.set_secrets(None)
        self.addCleanup(logs.set_secrets, None)

    def open(self, path=None):
        s = store.Store(path or self.path, clock=lambda: self.now[0])
        self.addCleanup(s.close)                 # closing a closed sqlite connection does nothing
        return s

    def start(self, s, run_id, key):
        s.start_run(run_id, "p", "ref-" + key, {"key": key, "title": "t"}, "claude", "/w", "b", "c0")


class Registry(unittest.TestCase):
    def test_every_kind_has_level_keep_and_show(self):
        self.assertEqual(len(store.EVENT_KINDS), 39)             # the 31 the code wrote before, the five new ones, stage_limited, limit_wait and policy_action
        for name, entry in store.EVENT_KINDS.items():
            self.assertIsInstance(entry, store.EventKind, name)
            self.assertIn(entry.level, ("info", "warn", "error"), name)
            self.assertIsInstance(entry.keep, bool, name)
            self.assertIsInstance(entry.show, tuple, name)
        for name in ("git_error", "background_error", "source_error", "scheduler_paused", "retention", "run_resumed", "orphan_killed",
                     "stage_finalised_from_log", "stage_interrupted", "tests_ended", "tests_skipped"):
            self.assertIn(name, store.EVENT_KINDS)

    def test_what_the_code_reads_back_is_kept(self):
        for name in ("run_started", "owner_action", "pr_created", "run_summary", "run_audit", "run_ended", "task_rearmed", "pr_closed",
                     "run_resumed", "scheduler_paused", "guard_missing", "stage_limited", "limit_wait", "policy_action"):
            self.assertTrue(store.EVENT_KINDS[name].keep, name)
        for name in ("usage", "tracker_error", "run_error", "git_error", "retention", "tests_ended"):
            self.assertFalse(store.EVENT_KINDS[name].keep, name)

    def test_level_of(self):
        self.assertEqual(store.level_of("tracker_error", {}), "error")
        self.assertEqual(store.level_of("dispatch_refused", {}), "warn")
        self.assertEqual(store.level_of("usage", {}), "info")
        self.assertEqual(store.level_of("run_ended", {"outcome": "review_ready"}), "info")
        self.assertEqual(store.level_of("run_ended", {"outcome": "failed"}), "warn")
        self.assertEqual(store.level_of("run_audit", {"crossing": False, "reasons": []}), "info")
        self.assertEqual(store.level_of("run_audit", {"crossing": True}), "warn")
        self.assertEqual(store.level_of("run_audit", {"crossing": False, "fetch_error": "x"}), "warn")
        self.assertEqual(store.level_of("run_audit", {"pr_error": "x"}), "warn")
        self.assertEqual(store.level_of("run_ended", {"crossing": True}), "info")        # the rules are of their kinds only

    def test_message_names_the_show_keys_present_and_is_cut(self):
        self.assertEqual(store.message_of("tracker_error", {"what": "comment", "error": "boom", "other": 1}), "what=comment error=boom")
        self.assertEqual(store.message_of("tracker_error", {"error": "boom"}), "error=boom")
        self.assertEqual(store.message_of("tracker_error", {"what": "task view", "error": "boom", "project": "ex"}),
                         "what=task view project=ex error=boom")
        self.assertEqual(store.message_of("run_error", {"what": "stop session", "error": "boom"}), "what=stop session error=boom")
        self.assertEqual(store.message_of("run_error", {"error": "finish: boom"}), "error=finish: boom")
        self.assertEqual(store.message_of("run_summary", {"a": 1}), "run_summary")
        self.assertEqual(len(store.message_of("tracker_error", {"error": "x" * 1000})), store.MESSAGE_MAX)


class Migration(Base):
    def fixture(self):
        """A store as it was before the level and task columns: the schema without them, rows in it."""
        db = sqlite3.connect(self.path)
        db.executescript(store.SCHEMA)
        for run_id, snapshot in ((RUN_A, json.dumps({"key": "SW-1"})), (RUN_B, json.dumps({"title": "no key"})), ("c" * 8, "not json")):
            db.execute("INSERT INTO runs (id, project, task_ref, task_snapshot, author, worktree, branch, base_commit, started_at) "
                       "VALUES (?, 'p', ?, ?, 'claude', '/w', 'b', 'c0', 1)", (run_id, run_id, snapshot))
        rows = [(RUN_A, "run_started", {}), (RUN_A, "run_ended", {"outcome": "failed"}), (RUN_A, "run_error", {"error": "x"}),
                (RUN_B, "run_audit", {"crossing": True}), (None, "dispatch_refused", {"gate": "g"}), (None, "tracker_error", {"what": "w"}),
                ("c" * 8, "run_started", {})]
        for i, (run_id, kind, data) in enumerate(rows, 1):
            db.execute("INSERT INTO events (at, run_id, kind, data) VALUES (?, ?, ?, ?)", (i, run_id, kind, json.dumps(data)))
        db.commit()
        db.close()

    def test_a_store_made_before_gains_columns_and_indexes_and_keeps_every_row(self):
        self.fixture()
        s = self.open()
        columns = {r["name"] for r in s.db.execute("PRAGMA table_info(events)")}
        self.assertTrue({"level", "task"} <= columns)
        self.assertTrue({"events_run", "events_level"} <= {r["name"] for r in s.db.execute("PRAGMA index_list(events)")})
        rows = s.db.execute("SELECT * FROM events ORDER BY id").rows
        self.assertEqual(len(rows), 7)
        self.assertEqual([r["kind"] for r in rows], ["run_started", "run_ended", "run_error", "run_audit", "dispatch_refused", "tracker_error",
                                                     "run_started"])
        self.assertEqual([r["level"] for r in rows], ["info", "warn", "error", "warn", "warn", "error", "info"])
        self.assertEqual([r["task"] for r in rows], ["SW-1", "SW-1", "SW-1", None, None, None, None])       # where the snapshot has a key

    def test_a_migration_that_dies_half_way_is_done_whole_at_the_next_open(self):
        self.fixture()
        with mock.patch.object(store, "level_of", side_effect=RuntimeError("died")), self.assertRaises(RuntimeError):
            store.Store(self.path)
        s = self.open()
        self.assertEqual(s.db.execute("SELECT count(*) AS n FROM events WHERE task IS NOT NULL").fetchone()["n"], 3)

    def test_a_second_opener_waits_while_the_first_is_migrating(self):
        self.fixture()
        migrating, release, opened, errors = threading.Event(), threading.Event(), [], []
        level_of = store.level_of

        def paused(kind, data):                  # the first opener stops inside its backfill
            if not migrating.is_set():
                migrating.set()
                release.wait(5)
            return level_of(kind, data)

        def open_one():
            try:
                opened.append(self.open())
            except Exception as err:
                errors.append(err)

        first, second = threading.Thread(target=open_one), threading.Thread(target=open_one)
        with mock.patch.object(store, "level_of", side_effect=paused):
            first.start()
            self.assertTrue(migrating.wait(5))
            second.start()
            second.join(0.5)
            waiting = second.is_alive()
            release.set()
            first.join(15)
            second.join(15)
        self.assertTrue(waiting, "the second opener did not wait")
        self.assertEqual((errors, len(opened)), ([], 2))
        for s in opened:
            self.assertEqual(s.db.execute("SELECT count(*) AS n FROM events WHERE level IS NOT NULL").fetchone()["n"], 7)
            self.assertEqual(s.db.execute("SELECT count(*) AS n FROM events WHERE task IS NOT NULL").fetchone()["n"], 3)

    def test_opening_again_changes_nothing_and_a_new_store_has_the_columns(self):
        self.fixture()
        self.open().close()
        s = self.open()
        self.assertEqual(s.db.execute("SELECT count(*) AS n FROM events WHERE task IS NOT NULL").fetchone()["n"], 3)
        fresh = self.open(os.path.join(self.tmp.name, "fresh.sqlite3"))
        fresh.event("run_error", {"error": "x"})
        self.assertEqual(fresh.events()[0]["level"], "error")


class Writing(Base):
    def test_event_stores_level_and_the_task_of_the_run_or_the_one_given(self):
        s = self.open()
        self.start(s, RUN_A, "SW-1")
        s.event("run_error", {"error": "x"}, RUN_A)
        s.event("dispatch_refused", {"gate": "g"}, task="SW-7")
        s.event("run_error", {"error": "x"}, RUN_A, task="SW-2")
        s.event("usage", {"agent": "claude"})
        self.assertEqual([(e["kind"], e["level"], e["task"]) for e in s.events()],
                         [("run_started", "info", "SW-1"), ("run_error", "error", "SW-1"), ("dispatch_refused", "warn", "SW-7"),
                          ("run_error", "error", "SW-2"), ("usage", "info", None)])

    def test_an_unknown_kind_still_raises(self):
        with self.assertRaises(store.StoreError):
            self.open().event("nope", {})

    def test_warn_and_error_are_mirrored_to_the_log_and_info_is_not(self):
        s = self.open()
        self.start(s, RUN_A, "SW-1")
        _, lines = captured(lambda: s.event("tracker_error", {"what": "comment", "error": "boom", "workflow": "wf123456789"}, RUN_A))
        self.assertEqual(len(lines), 1, lines)
        self.assertRegex(lines[0], LINE)
        self.assertIn(" ERROR store [run=aaaa1111 wf=wf123456 task=SW-1] tracker_error: what=comment error=boom", lines[0])
        _, lines = captured(lambda: s.event("dispatch_refused", {"gate": "g", "message": "m"}, task="SW-7"))
        self.assertRegex(lines[0], r" WARN store \[task=SW-7\] dispatch_refused: gate=g message=m$")
        self.assertEqual(captured(lambda: s.event("run_summary", {}, RUN_A))[1], [])

    def test_data_is_scrubbed_of_the_known_secrets(self):
        s = self.open()
        logs.set_secrets(lambda: [SECRET])
        _, lines = captured(lambda: s.event("tracker_error", {"what": "w", "error": f"bad {SECRET}", "more": [SECRET, {"k": SECRET}]}))
        row = s.db.execute("SELECT data FROM events").fetchone()["data"]
        self.assertNotIn(SECRET, row)
        self.assertNotIn(SECRET, "\n".join(lines))
        self.assertEqual(json.loads(row)["error"], "bad ***")

    def test_a_log_write_that_raises_does_not_raise_out_of_event_or_failure(self):
        s = self.open()
        with mock.patch.object(store.LOG, "error", side_effect=OSError("closed")), mock.patch.object(store.LOG, "warn", side_effect=OSError("closed")):
            s.event("tracker_error", {"what": "w"})
            self.assertTrue(s.failure("run_error", {"error": "x"}))
            self.assertTrue(s.failure("dispatch_refused", {"gate": "g"}))
        self.assertEqual(len(s.events()), 3)
        closed = io.StringIO()
        closed.close()
        with contextlib.redirect_stderr(closed):
            s.event("tracker_error", {"what": "w"})
            self.assertTrue(s.failure("run_error", {"error": "x"}))
        self.assertEqual(len(s.events()), 5)

    def test_a_snapshot_that_is_null_or_not_an_object_has_no_task_key(self):
        for snapshot in (None, "null", "[]", "{", '{"key": 5}'):
            self.assertIsNone(store.Store._snapshot_key(snapshot), snapshot)
        self.assertEqual(store.Store._snapshot_key('{"key": "SW-1"}'), "SW-1")

    def test_the_log_line_of_an_event_in_a_transaction_comes_after_the_commit(self):
        s = self.open()
        seen = []
        with mock.patch.object(store.Store, "_log_event", side_effect=lambda *a: seen.append(len(s.events()))):
            with s.transaction():
                s.event("tracker_error", {"what": "w"})
                self.assertEqual(seen, [])
            self.assertEqual(seen, [1])
            with self.assertRaises(RuntimeError):
                with s.transaction():
                    s.event("tracker_error", {"what": "w"})
                    raise RuntimeError("rolled back")
            self.assertEqual(seen, [1])
            s.event("tracker_error", {"what": "w"})
            self.assertEqual(seen, [1, 2])

    def test_another_threads_log_line_is_not_held_by_an_open_transaction(self):
        s = self.open()
        inserted, opened, logged = threading.Event(), threading.Event(), []

        def between():                           # runs after the other thread's insert, before it decides about its log line
            inserted.set()
            opened.wait(5)

        s.on_change = between
        other = threading.Thread(target=s.event, args=("tracker_error", {"what": "other"}))
        with mock.patch.object(store.Store, "_log_event", side_effect=lambda kind, data, *a: logged.append(data["what"])):
            other.start()
            self.assertTrue(inserted.wait(5))
            with self.assertRaises(RuntimeError):
                with s.transaction():
                    opened.set()
                    other.join(5)
                    self.assertEqual(logged, ["other"])
                    raise RuntimeError("rolled back")
        self.assertEqual(logged, ["other"])

    def test_failure_scrubs_before_the_message_is_cut(self):
        s = self.open()
        logs.set_secrets(lambda: [SECRET])
        error = "x" * (store.MESSAGE_MAX - len("what=push error=") - 10) + SECRET          # the cut falls inside the secret
        ok, lines = captured(lambda: s.failure("git_error", {"what": "push", "error": error}))
        self.assertIs(ok, True)
        self.assertNotIn(SECRET[:10], "\n".join(lines))
        self.assertIn("***", lines[0])
        self.assertNotIn(SECRET[:10], s.db.execute("SELECT data FROM events").fetchone()["data"])


class Failure(Base):
    def test_a_closed_store_whose_log_raises_still_returns_false(self):
        s = self.open()
        s.close()
        with mock.patch.object(store.LOG, "error", side_effect=OSError("closed")):
            self.assertIs(s.failure("git_error", {"what": "push"}), False)

    def test_a_closed_store_returns_false_and_logs_an_error_line(self):
        s = self.open()
        s.close()
        ok, lines = captured(lambda: s.failure("git_error", {"what": "push", "error": "denied"}, RUN_A, task="SW-1"))
        self.assertIs(ok, False)
        self.assertTrue(lines and all(re.match(LINE, line) for line in lines), lines)
        self.assertTrue(all(" ERROR store " in line for line in lines), lines)
        self.assertTrue(any("git_error: what=push error=denied" in line for line in lines), lines)
        self.assertTrue(any("event not stored: ProgrammingError" in line for line in lines), lines)
        self.assertIs(captured(lambda: s.failure("git_error", {"what": "push"}, throttle=True))[0], False)       # also throttled

    def test_an_unknown_kind_is_not_stored_and_does_not_raise(self):
        s = self.open()
        ok, lines = captured(lambda: s.failure("nope", {}))
        self.assertIs(ok, False)
        self.assertTrue(any("event not stored: StoreError" in line for line in lines), lines)

    def test_failure_writes_one_log_line_and_one_event(self):
        s = self.open()
        ok, lines = captured(lambda: s.failure("git_error", {"what": "push", "error": "denied"}, task="SW-1"))
        self.assertIs(ok, True)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(" ERROR store [task=SW-1] git_error: what=push error=denied", lines[0])
        self.assertEqual([(e["kind"], e["level"], e["task"]) for e in s.events()], [("git_error", "error", "SW-1")])
        _, lines = captured(lambda: s.failure("scheduler_paused", {"reason": "crossing"}))
        self.assertIn(" WARN store ", lines[0])

    def test_a_failure_of_a_run_logs_the_runs_task_stored_or_not(self):
        s = self.open()
        self.start(s, RUN_A, "SW-7")
        _, lines = captured(lambda: s.failure("git_error", {"what": "push"}, RUN_A))
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(" [run=aaaa1111 task=SW-7] git_error: ", lines[0])
        with mock.patch.object(s, "_write_event", side_effect=sqlite3.OperationalError("disk full")):
            _, lines = captured(lambda: s.failure("git_error", {"what": "push"}, RUN_A))
        self.assertEqual([" [run=aaaa1111 task=SW-7] " in line for line in lines], [True, True], lines)

    def test_the_task_column_is_scrubbed_of_the_known_secrets(self):
        logs.set_secrets(lambda: [SECRET])
        s = self.open()
        captured(lambda: s.event("dispatch_refused", {"gate": "is_ready"}, task=SECRET))
        captured(lambda: s.failure("dispatch_refused", {"gate": "is_ready"}, task=SECRET))
        self.assertEqual([e["task"] for e in s.events()], ["***", "***"])

    def test_two_throttled_calls_write_one_event_and_the_next_carries_the_count(self):
        s = self.open()
        data = {"what": "design file read", "error": "x", "workflow": "w1"}
        self.assertTrue(s.failure("git_error", dict(data), RUN_A, task="SW-1", throttle=True))
        self.now[0] += 10
        _, lines = captured(lambda: self.assertFalse(s.failure("git_error", dict(data), RUN_A, task="SW-1", throttle=True)))
        self.assertEqual(len(lines), 1)                                             # the log line is written every time
        self.assertEqual(len(s.events(kind="git_error")), 1)
        self.now[0] += store.THROTTLE_S
        self.assertTrue(s.failure("git_error", dict(data), RUN_A, task="SW-1", throttle=True))
        written = s.events(kind="git_error")
        self.assertEqual(len(written), 2)
        self.assertNotIn("suppressed", written[0]["data"])
        self.assertEqual(written[1]["data"]["suppressed"], 1)
        self.now[0] += store.THROTTLE_S
        self.assertTrue(s.failure("git_error", dict(data), RUN_A, task="SW-1", throttle=True))
        self.assertNotIn("suppressed", s.events(kind="git_error")[2]["data"])        # the count was reset by the write

    def test_a_failure_that_differs_in_what_run_task_or_workflow_is_another(self):
        s = self.open()
        base = {"what": "a", "error": "x", "workflow": "w1"}
        for kind, data, run_id, task in (("git_error", base, RUN_A, "SW-1"), ("git_error", dict(base, what="b"), RUN_A, "SW-1"),
                                         ("git_error", dict(base, workflow="w2"), RUN_A, "SW-1"), ("git_error", base, RUN_B, "SW-1"),
                                         ("git_error", base, RUN_A, "SW-2"), ("tracker_error", base, RUN_A, "SW-1")):
            self.assertTrue(s.failure(kind, data, run_id, task=task, throttle=True), (kind, data, run_id, task))
        self.assertEqual(len(s.events()), 6)
        self.assertEqual(store.throttle_key("source_error", {"source": "s"}, None, None), ("source_error", "s", None, None, None, None))
        self.assertEqual(store.throttle_key("tracker_error", {"what": "w", "project": "p"}, None, "r1")[-1], "p")
        self.assertEqual(store.throttle_key("background_error", {"where": "w"}, None, None)[1], "w")

    def throttled(self, s):
        return captured(lambda: s.failure("git_error", {"what": "push"}, throttle=True))[0]

    def one_written_and_one_held_back(self, s):
        self.assertTrue(self.throttled(s))
        self.assertFalse(self.throttled(s))
        self.now[0] += store.THROTTLE_S

    def test_the_held_back_count_survives_a_failed_write(self):
        s = self.open()
        self.one_written_and_one_held_back(s)
        with mock.patch.object(store.Store, "_write_event", side_effect=sqlite3.OperationalError("locked")):
            self.assertFalse(self.throttled(s))
        self.assertTrue(self.throttled(s))
        self.assertEqual(s.events(kind="git_error")[-1]["data"]["suppressed"], 1)

    def test_a_rolled_back_failure_holds_nothing_back_and_keeps_the_count(self):
        s = self.open()
        self.one_written_and_one_held_back(s)
        with self.assertRaises(RuntimeError):
            with s.transaction():
                self.assertTrue(self.throttled(s))
                self.assertFalse(self.throttled(s))          # held back inside the transaction: counted too
                raise RuntimeError("rolled back")
        self.assertEqual(len(s.events(kind="git_error")), 1)
        self.assertTrue(self.throttled(s))
        self.assertEqual(s.events(kind="git_error")[-1]["data"]["suppressed"], 2)

    def test_a_committed_failure_still_holds_its_key(self):
        s = self.open()
        with s.transaction():
            self.assertTrue(self.throttled(s))
        with self.assertRaises(RuntimeError):
            with s.transaction():                            # a later rollback does not give back the committed one's key
                raise RuntimeError("rolled back")
        self.assertFalse(self.throttled(s))

    def test_two_threads_with_one_key_write_one_event(self):
        s = self.open()
        meet = threading.Barrier(2)

        class Meeting(dict):                                 # both readers of a key meet here, unless the lock lets in one at a time
            def get(self, *args):
                value = super().get(*args)
                with contextlib.suppress(threading.BrokenBarrierError):
                    meet.wait(0.5)
                return value

        s._held = Meeting()
        results = []
        threads = [threading.Thread(target=lambda: results.append(s.failure("git_error", {"what": "push"}, throttle=True))) for _ in range(2)]
        captured(lambda: [t.start() for t in threads] + [t.join(5) for t in threads])
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(len(s.events(kind="git_error")), 1)

    def test_a_second_caller_during_a_failing_write_is_counted(self):
        s = self.open()
        writing, fail, results = threading.Event(), threading.Event(), []

        def failing(*args, **kwargs):
            writing.set()
            fail.wait(5)
            raise sqlite3.OperationalError("locked")

        first = threading.Thread(target=lambda: results.append(s.failure("git_error", {"what": "push"}, throttle=True)))

        def both():
            with mock.patch.object(store.Store, "_write_event", side_effect=failing):
                first.start()
                writing.wait(5)
                second = s.failure("git_error", {"what": "push"}, throttle=True)
                fail.set()
                first.join(5)
            return second

        second = captured(both)[0]
        self.assertEqual((results, second), ([False], False))
        self.assertTrue(self.throttled(s))                   # the failed write holds nothing back
        self.assertEqual(s.events(kind="git_error")[0]["data"]["suppressed"], 1)

    def test_without_throttle_every_failure_is_written(self):
        s = self.open()
        self.assertTrue(s.failure("run_error", {"error": "x"}))
        self.assertTrue(s.failure("run_error", {"error": "x"}))
        self.assertEqual(len(s.events(kind="run_error")), 2)

    def test_the_held_keys_start_empty_drop_old_entries_and_a_failed_write_does_not_hold(self):
        s = self.open()
        self.assertEqual(s._held, {})
        captured(lambda: [s.failure("git_error", {"what": f"w{i}"}, throttle=True) for i in range(store.THROTTLE_KEYS_MAX + 1)])
        self.assertEqual(len(s._held), store.THROTTLE_KEYS_MAX + 1)                  # all inside the window: none may go
        self.now[0] += store.THROTTLE_S + 1
        captured(lambda: s.failure("git_error", {"what": "late"}, throttle=True))
        self.assertEqual(list(s._held), [("git_error", "late", None, None, None, None)])
        s.close()
        self.assertFalse(captured(lambda: s.failure("git_error", {"what": "after close"}, throttle=True))[0])
        _, lines = captured(lambda: s.failure("git_error", {"what": "after close"}, throttle=True))
        self.assertTrue(any("event not stored" in line for line in lines), lines)    # the first was not written, so not held
        reopened = self.open()
        self.assertEqual(len(reopened.events(kind="git_error")), store.THROTTLE_KEYS_MAX + 2)
        self.assertEqual(reopened._held, {})


class Prune(Base):
    def test_only_old_rows_of_unprotected_kinds_go(self):
        s = self.open()
        for at, kind in ((10, "usage"), (10, "run_started"), (10, "tracker_error"), (500, "usage"), (500, "tracker_error")):
            self.now[0] = at
            s.event(kind, {"what": "w"} if kind != "run_started" else {})
        self.assertEqual(s.prune_events(100, ("run_started",)), 2)
        self.assertEqual([(e["at"], e["kind"]) for e in s.events()], [(10, "run_started"), (500, "usage"), (500, "tracker_error")])
        self.assertEqual(s.prune_events(100, ()), 1)
        self.assertEqual(s.prune_events(100, ()), 0)


class QueryBase(Base):
    def setUp(self):
        super().setUp()
        self.now[0] = 1
        self.s = s = self.open()
        self.start(s, RUN_A, "SW-1")             # id 1
        self.start(s, RUN_B, "SW-2")             # id 2
        for at, kind, data, run_id, task in ((200, "tracker_error", {"what": "w1", "error": "e1"}, RUN_A, None),         # 3
                                             (300, "tracker_error", {"what": "w2", "error": "e2"}, RUN_B, None),         # 4
                                             (400, "dispatch_refused", {"gate": "g", "message": "m"}, None, "SW-9"),     # 5
                                             (500, "run_error", {"error": "e5"}, RUN_A, None),                           # 6
                                             (600, "run_ended", {"outcome": "failed"}, RUN_A, None)):                    # 7
            self.now[0] = at
            captured(lambda: s.event(kind, data, run_id, task=task))

    def ids(self, **kw):
        return [r["id"] for r in records.query(self.s, **kw)]


class Query(QueryBase):
    def test_newest_first_and_each_filter_alone(self):
        self.assertEqual(self.ids(), [7, 6, 5, 4, 3, 2, 1])
        self.assertEqual(self.ids(run=RUN_A), [7, 6, 3, 1])
        self.assertEqual(self.ids(run="aaaa"), [7, 6, 4, 3, 2, 1])
        self.assertEqual(self.ids(run="AAAA1"), [7, 6, 3, 1])
        self.assertEqual(self.ids(run="aaaa9"), [])
        self.assertEqual(self.ids(task="SW-1"), [7, 6, 3, 1])
        self.assertEqual(self.ids(task="sw-9"), [5])
        self.assertEqual(self.ids(kind=("tracker_error",)), [4, 3])
        self.assertEqual(self.ids(kind="run_error"), [6])
        self.assertEqual(self.ids(kind=("tracker_error", "run_error")), [6, 4, 3])
        self.assertEqual(self.ids(since=300), [7, 6, 5, 4])
        self.assertEqual(self.ids(errors=True), [6, 4, 3])
        self.assertEqual(self.ids(limit=2), [7, 6])

    def test_filters_combine(self):
        self.assertEqual(self.ids(run=RUN_A, errors=True), [6, 3])
        self.assertEqual(self.ids(task="SW-1", kind="run_error", since=500), [6])
        self.assertEqual(self.ids(errors=True, since=400), [6])
        self.assertEqual(self.ids(run="aaaa2", task="SW-1"), [])
        self.assertEqual(self.ids(run="aaaa", kind=("tracker_error",), errors=True, limit=1), [4])

    def test_a_run_that_is_not_a_prefix_of_at_least_4_hex_digits_is_refused(self):
        for bad in ("aaa", "", "zzzz", "aa%a", "aa_a", "----", "a-b-", "aaa-", 1234, b"aaaa", ["aaaa"]):
            with self.assertRaises(ValueError, msg=bad):
                records.query(self.s, run=bad)

    def test_the_row(self):
        row = records.query(self.s, kind="tracker_error", limit=1)[0]
        self.assertEqual(sorted(row), ["at", "data", "id", "kind", "level", "message", "run_id", "seen", "task", "time"])
        self.assertEqual((row["id"], row["at"], row["level"], row["run_id"], row["task"], row["message"], row["seen"]),
                         (4, 300, "error", RUN_B, "SW-2", "what=w2 error=e2", False))
        self.assertEqual(row["data"], {"what": "w2", "error": "e2"})
        self.assertRegex(row["time"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d$")
        self.assertEqual(records.query(self.s, kind="run_started", limit=1)[0]["message"], "project=p task_ref=ref-SW-2 trigger=owner")

    def test_the_limit_is_at_most_500(self):
        for _ in range(510):
            self.s.event("usage", {})
        self.assertEqual(len(records.query(self.s, limit=10000)), records.MAX_LIMIT)


class Seen(QueryBase):
    def test_a_seen_mark_removes_the_named_errors_and_leaves_the_others(self):
        self.assertEqual(records.seen_ids(self.s), set())
        before = records.unseen_errors(self.s)
        self.assertEqual((before["count"], [r["id"] for r in before["events"]]), (3, [6, 4, 3]))
        self.s.event("owner_action", {"action": "seen", "events": [4]})
        self.s.event("owner_action", {"action": "reviewed"}, RUN_A)
        self.assertEqual(records.seen_ids(self.s), {4})
        after = records.unseen_errors(self.s)
        self.assertEqual((after["count"], [r["id"] for r in after["events"]]), (2, [6, 3]))
        self.assertTrue(records.query(self.s, kind="tracker_error")[0]["seen"])           # id 4
        self.assertFalse(records.query(self.s, kind="tracker_error")[1]["seen"])

    def test_the_limit_cuts_the_list_and_not_the_count(self):
        result = records.unseen_errors(self.s, limit=1)
        self.assertEqual((result["count"], [r["id"] for r in result["events"]]), (3, [6]))
        self.assertEqual(records.unseen_errors(self.s, limit=0), {"count": 3, "events": []})

    def test_marks_add_up(self):
        self.s.event("owner_action", {"action": "seen", "events": [3, 6]})
        self.s.event("owner_action", {"action": "seen", "events": [4]})
        self.assertEqual(records.unseen_errors(self.s), {"count": 0, "events": []})


class AgreementTest(RunnerBase):
    """One mix of failures, read four ways: what the state reports as failing, records.query, GET /api/eventlog and the CLI's
    --json hold the same ids and messages (observability.md 7, AC9)."""

    TOKEN = "test-token-0123456789"

    def test_the_state_the_query_the_api_and_the_cli_agree(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.check()

    def check(self):
        state_dir = self.raw["server"]["state_dir"]
        os.makedirs(state_dir)
        db = store.Store(os.path.join(state_dir, "switchyard.sqlite3"))              # where the CLI looks
        r = runner.Runner(config.parse(copy.deepcopy(self.raw)), db, gh=os.path.join(self.bin, "gh"), marker_current=lambda: True,
                          usage_wait_s=0.05, poll_s=0.02)
        self.runners.append(r)

        # a failed run (its push is refused) and a refused dispatch
        self.write_tracker([task("1", "Todo", plan_approved=True, criteria=["add a file", "test it"], brief="Add the file."),
                            task("2", "Todo", plan_approved=False, criteria=["x"])])
        self.behavior({"review": {"text": PASS}})
        with open(os.path.join(self.repo, ".githooks", "pre-push"), "w") as f:
            f.write("#!/bin/sh\nexit 1\n")
        run, _ = self.run_to_end(r)
        self.assertEqual(run["outcome"], "failed")
        self.assertEqual(r.dispatch("ex", "2", wait=True)["refused"], "is_ready")

        # a failing tracker, a failing gh and a source that fails whole, as the collector meets them
        failing_bin = os.path.join(self.dir, "failing")
        os.mkdir(failing_bin)
        gh = os.path.join(failing_bin, "gh")
        with open(gh, "w") as f:
            f.write(f"#!{sys.executable}\nimport sys\nsys.stderr.write('gh is down')\nsys.exit(1)\n")
        os.chmod(gh, 0o755)
        raw = copy.deepcopy(self.raw)
        raw["trackers"] = {"t": {"command": ["false"]}}
        page = collector.Collector(config.parse(raw))

        def sessions():
            raise RuntimeError("claude is down")
        page.sources["hand_sessions"] = sessions
        page.report = lambda kind, data: db.failure(kind, data, throttle=True)
        with mock.patch.dict(os.environ, {"PATH": failing_bin + os.pathsep + os.environ["PATH"]}):
            for name in ("tasks", "prs", "hand_sessions"):
                page.run_source(name)

        server = web.Server(0, page, token=self.TOKEN, runner=r)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        config_path = os.path.join(self.dir, "switchyard.toml")
        with open(config_path, "w") as f:
            f.write(CONFIG.format(port=server.server_address[1], tmp=self.dir))

        # what the page's state shows as failing (a project's tracker and pull requests in their own panels)
        _, state = page.state()
        failing = dict(state["errors"])
        for part in ("tasks", "prs"):
            failing.update({f"{part}:{project}": value["error"] for project, value in state[part].items() if isinstance(value, dict)})
        self.assertEqual(set(failing), {"hand_sessions", "tasks:ex", "prs:ex"})
        errors = records.query(db, errors=True, limit=500)
        self.assertEqual({e["data"]["source"]: e["data"]["error"] for e in errors if e["kind"] == "source_error"}, failing)
        self.assertIn("git_error", [e["kind"] for e in errors])
        self.assertEqual((state["events"]["count"], [e["id"] for e in state["events"]["events"]]),
                         (len(errors), [e["id"] for e in errors[:5]]))

        everything = records.query(db, limit=500)
        self.assertIn("dispatch_refused", [e["kind"] for e in everything])
        self.assertIn(("run_ended", "outcome=failed"), [(e["kind"], e["message"]) for e in everything])
        for rows, query, flags in ((errors, "errors=1&limit=500", ["--errors"]), (everything, "limit=500", [])):
            with self.subTest(query=query):
                expected = [(e["id"], e["message"]) for e in rows]
                conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
                conn.request("GET", "/api/eventlog?" + query, headers={web.TOKEN_HEADER: self.TOKEN})
                answered = json.loads(conn.getresponse().read())["events"]
                conn.close()
                self.assertEqual([(e["id"], e["message"]) for e in answered], expected)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(main(["events", "--json", "--limit", "500", *flags, "--config", config_path]), 0)
                printed = [json.loads(line) for line in out.getvalue().splitlines()]
                self.assertEqual([(e["id"], e["message"]) for e in printed], expected)


if __name__ == "__main__":
    unittest.main()
