"""Tests for approval from the page and finished runs (P2h, docs/designs/workflow.md 5F.1).

The runner, the local tracker and the fake `claude` are those of test_switchyard_runner, behind a real `web.Server`."""
import os
import sqlite3
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from switchyard.agents import mcp
from switchyard.integrations import tracker  # noqa: E402
from switchyard.runs import runner, store  # noqa: E402
from test_switchyard_runner import PASS  # noqa: E402
from test_switchyard_running import Fixture  # noqa: E402
from test_switchyard_runs import task  # noqa: E402


class Ready(unittest.TestCase):
    """AC1: `ready` is Switchyard's record or the tracker's mark, on a task not yet started."""

    def test_the_table(self):
        row = lambda state, mirror="ok": {"state": state, "mirror": mirror}      # noqa: E731
        for plan, category, approval, want in [
                (False, "unstarted", None, False), (True, "unstarted", None, True), (True, "backlog", None, True),
                (False, "unstarted", row("approved"), True), (False, "backlog", row("approved", "pending"), True),
                (True, "unstarted", row("withdrawn", "pending"), False),     # the tracker still carries the mark: the withdrawal stands
                (True, "unstarted", row("withdrawn"), False),                # so does a stale read of the mark after it was removed
                (False, "unstarted", row("withdrawn"), False),
                (True, "started", None, False), (True, "completed", row("approved"), False), (False, "cancelled", row("approved"), False)]:
            with self.subTest(plan=plan, category=category, approval=approval):
                self.assertIs(tracker.ready(plan, category, approval), want)

    def test_a_list_answer_without_the_text_has_no_digest_and_the_approval_stands(self):
        answer = {"ref": "1", "key": "L-1", "title": "T", "url": "", "state": "Todo", "category": "unstarted", "plan_approved": False}
        short = tracker.to_task(answer)
        self.assertIsNone(short.digest)
        row = {"state": "approved", "digest": tracker.to_task(answer | {"brief": "b", "criteria": ["c"]}).digest}
        self.assertTrue(tracker.is_ready(short, row))
        self.assertFalse(tracker.is_ready(tracker.to_task(answer | {"brief": "other", "criteria": ["c"]}), row))


class Approving(Fixture):
    def tearDown(self):
        # A retry of a tracker copy writes the store from its own thread: wait for one that is running, and keep its lock so
        # that no other starts, before the store is closed and its directory removed.
        for runner in self.runners:
            runner.approvals.retrying.acquire(timeout=10)
        super().tearDown()

    def unapproved(self, **more):
        self.write_tracker([task("1", "Todo", criteria=["add a file", "test it"], brief="Add the file.", updated_at="2026-01-01", **more),
                            task("2", "Doing", updated_at="2026-01-02"), task("3", "Shipped", updated_at="2026-01-03")])

    def tasks(self):
        return {t["ref"]: t for t in self.state()["tasks"]["ex"]}

    def approve(self, ref="1", what="approve", body=None, **kw):
        return self.call("POST", f"/api/tasks/ex/{ref}/{what}", {} if body is None else body, **kw)

    def test_a_task_not_approved_is_refused_then_runs_after_approve_and_not_after_withdraw(self):
        self.unapproved()
        self.serve()
        self.assertFalse(self.tasks()["1"]["ready"])
        status, out = self.call("POST", "/api/runs", {"project": "ex", "task_ref": "1"})
        self.assertEqual((status, out["refused"]), (409, "is_ready"))
        self.assertIn("is not approved", out["message"])
        status, out = self.approve()
        self.assertEqual(status, 200)
        self.assertEqual((out["key"], out["state"], out["mirrored"]), ("L-1", "approved", True))
        t = self.tasks()["1"]
        self.assertTrue(t["ready"])
        self.assertEqual((t["approval"]["state"], t["approval"]["by"], t["approval"]["mirror"]), ("approved", "owner", "ok"))
        self.assertTrue(self.tracker_data()["tasks"][0]["plan_approved"])        # the tracker's copy
        status, out = self.approve(what="withdraw")
        self.assertEqual((status, out["state"], out["mirrored"]), (200, "withdrawn", True))
        self.assertFalse(self.tasks()["1"]["ready"])
        self.assertFalse(self.tracker_data()["tasks"][0]["plan_approved"])
        self.assertEqual(self.call("POST", "/api/runs", {"project": "ex", "task_ref": "1"})[1]["refused"], "is_ready")
        self.collector.values["tasks"]["ex"]["tasks"][0]["plan_approved"] = True      # a read of the tracker from before the removal
        self.assertFalse(self.tasks()["1"]["ready"])
        actions = [e["data"]["action"] for e in self.runner.store.events(kind="owner_action")]
        self.assertEqual(actions, ["approve", "withdraw"])

    def test_approve_and_run_starts_the_run_and_a_refusal_keeps_the_approval(self):
        self.unapproved()
        r = self.serve()
        status, out = self.approve(body={"run": True})
        self.assertEqual(status, 200, out)
        self.wait_for(lambda: self.run_of(out["run"]["run_id"]), "the run")
        r.join(out["run"]["run_id"], 60)
        self.unapproved()
        self.runner.approvals.store.put_approval("ex", "1", "withdrawn")
        with mock.patch.object(self.runner, "marker_current", lambda: False):
            status, out = self.approve(body={"run": True})
        self.assertEqual((status, out["run"]["refused"]), (200, "selftest"))       # the gate refused; the approval stands
        self.assertEqual(self.runner.store.approval("ex", "1")["state"], "approved")

    def test_a_failed_tracker_copy_keeps_the_record_shows_it_and_is_retried_with_backoff(self):
        self.unapproved()
        self.serve()
        now = [1000.0]
        self.runner.approvals.clock = lambda: now[0]
        boom = tracker.TrackerError("plane is down")
        with mock.patch.object(tracker, "mark_ready", side_effect=boom):
            status, out = self.approve()
            self.assertEqual((status, out["mirrored"], out["mirror_error"]), (200, False, "plane is down"))
            self.assertTrue(self.tasks()["1"]["ready"])                             # the record approves; the tracker copy follows
            self.assertEqual(self.tasks()["1"]["approval"]["mirror"], "pending")
            self.assertEqual(self.runner.approvals.retry(), 0)                      # not before the backoff is over
            now[0] += 59
            self.assertEqual(self.runner.approvals.retry(), 0)
            now[0] += 2
            self.assertEqual(self.runner.approvals.retry(), 0)                      # tried again, failed again: doubles to 120 s
            row = self.runner.store.approval("ex", "1")
            self.assertEqual((row["tries"], row["next_try"]), (2, 1061 + 120))
        now[0] += 200
        self.assertEqual(self.runner.approvals.retry(), 1)
        self.assertEqual(self.runner.store.approval("ex", "1")["mirror"], "ok")
        self.assertTrue(self.tracker_data()["tasks"][0]["plan_approved"])

    def test_a_withdrawal_that_did_not_reach_the_tracker_still_withdraws(self):
        self.unapproved(plan_approved=True)                                          # the tracker carries the mark
        self.serve()
        self.assertTrue(self.tasks()["1"]["ready"])
        with mock.patch.object(tracker, "mark_ready", side_effect=tracker.TrackerError("plane is down")):
            status, out = self.approve(what="withdraw")
        self.assertEqual((status, out["mirrored"]), (200, False))
        self.assertTrue(self.tracker_data()["tasks"][0]["plan_approved"])            # the label is still there
        self.assertFalse(self.tasks()["1"]["ready"])
        self.assertEqual(self.call("POST", "/api/runs", {"project": "ex", "task_ref": "1"})[1]["refused"], "is_ready")
        self.runner.approvals.clock = lambda: 10 ** 10
        self.assertEqual(self.runner.approvals.retry(), 1)                           # the retry removes it
        self.assertFalse(self.tracker_data()["tasks"][0]["plan_approved"])

    def test_a_late_copy_cannot_mark_a_newer_state_mirrored(self):
        self.unapproved()
        self.serve()
        store = self.runner.store
        v1 = store.put_approval("ex", "1", "approved")
        v2 = store.put_approval("ex", "1", "withdrawn")
        self.assertFalse(store.mirror_ok("ex", "1", v1))
        self.assertEqual(store.approval("ex", "1")["mirror"], "pending")
        self.assertTrue(store.mirror_ok("ex", "1", v2))

    def change_task(self, **fields):
        """Edit task 1 in the tracker, as the owner would, and read the tasks again."""
        data = self.tracker_data()
        data["tasks"][0].update(fields)
        self.write_tracker(data["tasks"])
        self.collector.run_source("tasks")

    def run_refusal(self):
        """The gate that refuses a run of task 1. The selftest marker is held back, so `selftest` says `is_ready` was passed."""
        with mock.patch.object(self.runner, "marker_current", lambda: False):
            return self.call("POST", "/api/runs", {"project": "ex", "task_ref": "1"})[1]

    def test_a_changed_title_brief_or_criteria_lapses_the_approval_and_approving_again_restores_it(self):
        self.unapproved()
        self.serve()
        for field, value in (("title", "Another title"), ("brief", "Add two files."), ("criteria", ["add a file"])):
            with self.subTest(field=field):
                self.approve()
                self.assertTrue(self.tasks()["1"]["ready"])
                self.assertFalse(self.tasks()["1"]["approval"]["lapsed"])
                self.change_task(**{field: value})
                self.assertTrue(self.tracker_data()["tasks"][0]["plan_approved"])        # the label is still set
                t = self.tasks()["1"]
                self.assertEqual((t["ready"], t["approval"]["lapsed"]), (False, True))
                drawer = self.call("GET", "/api/tasks/ex/1?fresh=1")[1]
                self.assertEqual((drawer["ready"], drawer["approval"]["lapsed"]), (False, True))
                refused = self.run_refusal()
                self.assertEqual(refused["refused"], "is_ready")
                self.assertIn("changed since it was approved", refused["message"])
                self.assertEqual(self.approve()[0], 200)
                t = self.tasks()["1"]
                self.assertEqual((t["ready"], t["approval"]["lapsed"]), (True, False))
                self.assertEqual(self.run_refusal()["refused"], "selftest")
        actions = [e["data"]["action"] for e in self.runner.store.events(kind="owner_action")]
        self.assertEqual(actions, ["approve"] * 4)                                       # one, then one after each change

    def test_approving_again_shows_at_once_though_the_last_reads_hold_older_text(self):
        self.unapproved()
        self.serve()
        self.approve()
        self.call("GET", "/api/tasks/ex/1")                                              # the drawer's cache holds the old text
        data = self.tracker_data()
        data["tasks"][0]["brief"] = "Add two files."
        self.write_tracker(data["tasks"])                                                # the collector has not read it
        self.approve()
        for t in (self.tasks()["1"], self.call("GET", "/api/tasks/ex/1")[1]):
            self.assertEqual((t["ready"], t["approval"]["lapsed"], t["brief"]), (True, False, "Add two files."))

    def edit_brief(self):
        """Change task 1 in the tracker; nothing reads it."""
        data = self.tracker_data()
        data["tasks"][0]["brief"] = "Add two files."
        self.write_tracker(data["tasks"])

    def assert_new_text_approved(self, t):
        self.assertEqual((t["ready"], t["approval"]["lapsed"], t["brief"]), (True, False, "Add two files."))

    def test_a_list_read_in_flight_at_an_approval_does_not_put_the_older_text_back(self):
        self.unapproved()
        self.serve()
        self.approve()
        read = self.collector.sources["tasks"]

        def slow():
            older = read()
            self.edit_brief()
            self.approve()
            return older

        with mock.patch.dict(self.collector.sources, {"tasks": slow}):
            self.collector.run_source("tasks")
        self.assert_new_text_approved(self.tasks()["1"])
        data = self.tracker_data()
        data["tasks"][0]["brief"] = "Add three files."
        self.write_tracker(data["tasks"])
        self.collector.run_source("tasks")                  # a read begun after the approval is newer than what it saw
        self.assertEqual(self.tasks()["1"]["brief"], "Add three files.")

    def test_a_state_read_overlapping_an_approval_does_not_show_it_lapsed(self):
        self.unapproved()
        self.serve()
        self.approve()
        rows, done = self.collector.approvals, []

        def during(project_id):
            if not done:
                done.append(True)
                self.edit_brief()
                self.approve()
            return rows(project_id)

        with mock.patch.object(self.collector, "approvals", during):
            listed = self.collector.snapshot()[1]["tasks"]["ex"]
        self.assert_new_text_approved(next(t for t in listed if t["ref"] == "1"))

    def test_a_drawer_read_in_flight_at_an_approval_does_not_keep_the_older_text(self):
        self.unapproved()
        self.serve()
        self.approve()
        fetch, done = tracker.fetch_task, []

        def slow(*args):
            got = fetch(*args)
            if not done:
                done.append(True)
                self.edit_brief()
                self.approve()
            return got

        with mock.patch.object(tracker, "fetch_task", slow):
            self.assert_new_text_approved(self.call("GET", "/api/tasks/ex/1?fresh=1")[1])
        self.assert_new_text_approved(self.call("GET", "/api/tasks/ex/1")[1])

    def test_an_approval_landing_after_the_drawer_read_the_text_does_not_show_it_lapsed(self):
        self.unapproved()
        self.serve()
        self.approve()
        views, done = self.server.task_views, []
        read = views.task

        def then_approve(*args):
            got = read(*args)
            if not done:
                done.append(True)
                self.edit_brief()
                self.approve()
            return got

        with mock.patch.object(views, "task", then_approve):
            self.assert_new_text_approved(self.call("GET", "/api/tasks/ex/1")[1])

    def test_a_drawer_opened_while_the_tracker_is_being_marked_shows_the_new_approval(self):
        self.unapproved()
        self.serve()
        self.approve()
        self.call("GET", "/api/tasks/ex/1")                  # the cache holds the old text
        self.edit_brief()
        seen = []
        with mock.patch.object(tracker, "mark_ready", lambda *a: seen.append(self.call("GET", "/api/tasks/ex/1")[1])):
            self.approve()
        self.assert_new_text_approved(seen[0])

    def test_the_drawer_shows_a_tracker_copy_made_while_it_read_the_text(self):
        self.unapproved()
        self.serve()
        with mock.patch.object(tracker, "mark_ready", side_effect=tracker.TrackerError("plane is down")):
            self.approve()
        views = self.server.task_views
        read = views.task

        def then_copy(*args):
            got = read(*args)
            self.runner.approvals.copy(self.runner.approvals.project("ex"), "1")
            return got

        with mock.patch.object(views, "task", then_copy):
            self.assertEqual(self.call("GET", "/api/tasks/ex/1")[1]["approval"]["mirror"], "ok")

    def viewed_brief(self):
        return self.call("GET", "/api/tasks/ex/1/view")[1]["task"]["brief"]

    def test_an_approval_drops_the_task_view_that_holds_older_text(self):
        self.unapproved()
        self.serve()
        self.approve()
        self.assertEqual(self.viewed_brief(), "Add the file.")                          # the view's cache holds the old text
        self.edit_brief()
        self.approve()
        self.assertEqual(self.viewed_brief(), "Add two files.")

    def test_a_task_view_read_in_flight_at_an_approval_is_not_kept(self):
        self.unapproved()
        self.serve()
        self.approve()
        children, done = tracker.list_children, []

        def slow(*args):
            if not done:                                    # the view has read the task's text by now
                done.append(True)
                self.edit_brief()
                self.approve()
            return children(*args)

        with mock.patch.object(tracker, "list_children", slow):
            self.viewed_brief()
        self.assertEqual(self.viewed_brief(), "Add two files.")

    def test_an_approval_that_read_older_text_does_not_overwrite_a_later_one(self):
        self.unapproved()
        self.serve()
        self.approve()
        fetch, later = tracker.fetch_task, []

        def slow(*args):
            got = fetch(*args)
            if not later:                                   # the first approval has the old text; a second one starts
                later.append(threading.Thread(target=self.runner.approvals.approve, args=("ex", "1")))
                self.edit_brief()
                later[0].start()
                later[0].join(2)                            # it waits for the first one, so this times out
            return got

        with mock.patch.object(tracker, "fetch_task", slow):
            self.runner.approvals.approve("ex", "1")
            later[0].join(30)
        self.assertFalse(later[0].is_alive())
        self.collector.run_source("tasks")
        self.assert_new_text_approved(self.tasks()["1"])

    def test_an_unchanged_task_stays_approved_across_a_restart(self):
        self.unapproved()
        first = self.serve()
        self.approve()
        again = runner.Runner(first.config, store.Store(os.path.join(self.dir, "s0.db")), gh=os.path.join(self.bin, "gh"),
                              marker_current=lambda: True, usage_wait_s=0.05, poll_s=0.02)
        self.runners.append(again)
        self.serve(again)
        t = self.tasks()["1"]
        self.assertEqual((t["ready"], t["approval"]["lapsed"]), (True, False))
        self.assertEqual(self.run_refusal()["refused"], "selftest")

    def test_an_approval_recorded_without_a_digest_stays_valid(self):
        self.unapproved()
        self.serve()
        self.runner.store.put_approval("ex", "1", "approved")
        self.change_task(brief="Something else.")
        t = self.tasks()["1"]
        self.assertEqual((t["ready"], t["approval"]["lapsed"]), (True, False))
        self.assertEqual(self.run_refusal()["refused"], "selftest")

    def test_a_store_made_before_digests_gains_the_column_and_keeps_its_approvals(self):
        path = os.path.join(self.dir, "old.db")
        db = sqlite3.connect(path)
        db.executescript("CREATE TABLE approvals (project TEXT NOT NULL, task_ref TEXT NOT NULL, state TEXT NOT NULL, by TEXT NOT NULL,"
                         " at INTEGER NOT NULL, run_id TEXT, rule TEXT, mirror TEXT NOT NULL, version INTEGER NOT NULL,"
                         " tries INTEGER NOT NULL DEFAULT 0, next_try INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (project, task_ref));"
                         "INSERT INTO approvals VALUES ('ex', '1', 'approved', 'owner', 1, NULL, NULL, 'ok', 1, 0, 0);")
        db.commit()
        db.close()
        old = store.Store(path)
        self.addCleanup(old.close)
        row = old.approval("ex", "1")
        self.assertIsNone(row["digest"])
        self.assertTrue(tracker.ready(False, "unstarted", row, "a digest of today's text"))

    def test_only_open_tasks_known_projects_and_tasks(self):
        self.unapproved()
        self.serve()
        self.assertEqual(self.approve("3")[0], 409)                                  # completed
        self.assertEqual(self.call("POST", "/api/tasks/nope/1/approve", {})[0], 404)
        self.assertEqual(self.approve("nothing")[0], 502)
        self.assertEqual(self.approve("1", body={"run": "yes"})[0], 400)
        self.assertEqual(self.call("POST", "/api/tasks/ex/1/approve", [1])[0], 400)

    def test_copies_cannot_land_out_of_order(self):
        """An approve whose tracker call is slow, then a withdraw: the tracker ends where the record does."""
        self.unapproved()
        self.serve()
        calls, release = [], threading.Event()

        def slow(command, project, ref, ready):
            calls.append(ready)
            if len(calls) == 1:
                release.wait(10)

        with mock.patch.object(tracker, "mark_ready", slow):
            first = threading.Thread(target=lambda: self.approve())
            first.start()
            self.wait_for(lambda: calls, "the first copy to start")
            second = threading.Thread(target=lambda: self.approve(what="withdraw"))
            second.start()
            threading.Event().wait(0.3)
            self.assertEqual(calls, [True])                                   # the withdraw waits for the first copy
            release.set()
            first.join(10)
            second.join(10)
        self.assertEqual(calls, [True, False])
        row = self.runner.store.approval("ex", "1")
        self.assertEqual((row["state"], row["mirror"]), ("withdrawn", "ok"))

    def test_the_version_is_taken_and_written_as_one_step(self):
        self.unapproved()
        store = self.serve().store
        versions = []
        threads = [threading.Thread(target=lambda: versions.append(store.put_approval("ex", "1", "approved"))) for _ in range(40)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(sorted(versions), list(range(1, 41)))

    def test_a_second_click_changes_nothing_and_a_pending_copy_is_tried_again_at_once(self):
        self.unapproved()
        self.serve()
        calls = []
        with mock.patch.object(tracker, "mark_ready", lambda *a: calls.append(a[-1])):
            self.approve()
            version = self.runner.store.approval("ex", "1")["version"]
            self.assertEqual(self.approve()[1]["mirrored"], True)
        self.assertEqual((calls, self.runner.store.approval("ex", "1")["version"]), ([True], version))
        self.assertEqual(len(self.runner.store.events(kind="owner_action")), 1)
        with mock.patch.object(tracker, "mark_ready", side_effect=tracker.TrackerError("down")):
            self.approve(what="withdraw")
        self.runner.store.mirror_failed("ex", "1", 2, 10 ** 12)
        with mock.patch.object(tracker, "mark_ready", lambda *a: calls.append(a[-1])):
            self.assertTrue(self.approve(what="withdraw")[1]["mirrored"])    # the owner's click does not wait for the backoff
        self.assertEqual(self.runner.store.approval("ex", "1")["mirror"], "ok")

    def test_any_failure_of_the_copy_leaves_the_row_pending_and_a_hopeless_one_is_given_up_on(self):
        self.unapproved()
        self.serve()
        now = [1000.0]
        self.runner.approvals.clock = lambda: now[0]
        with mock.patch.object(tracker, "mark_ready", side_effect=OSError("adapter vanished")):
            status, out = self.approve()
            self.assertEqual((status, out["mirrored"]), (200, False))
            for _ in range(20):
                now[0] += 700
                self.runner.approvals.retry()
        row = self.runner.store.approval("ex", "1")
        self.assertEqual((row["mirror"], row["tries"]), ("pending", 8))                # tried 8 times in all, then left
        errors = [e["data"]["what"] for e in self.runner.store.events(kind="tracker_error")]
        self.assertEqual(errors, ["mark_ready"] * 8 + ["mark_ready given up"])         # given up is said once
        self.assertEqual(self.runner.store.events(kind="tracker_error")[-1]["task"], "L-1")      # found by the task's key
        self.assertTrue(self.tasks()["1"]["ready"])
        self.assertEqual(self.tasks()["1"]["approval"]["tries"], 8)

    def test_a_task_that_cannot_be_read_at_approve_is_a_tracker_error(self):
        self.unapproved()
        self.serve()
        with mock.patch.object(tracker, "fetch_task", side_effect=tracker.TrackerError("plane is down")):
            self.assertEqual(self.approve()[0], 502)
        (event,) = self.runner.store.events(kind="tracker_error")
        self.assertEqual((event["data"]["what"], event["data"]["error"], event["task"]), ("approve: fetch", "plane is down", "1"))

    def test_a_task_that_cannot_be_read_at_withdraw_is_recorded_as_a_withdraw(self):
        self.unapproved()
        self.serve()
        with mock.patch.object(tracker, "fetch_task", side_effect=tracker.TrackerError("plane is down")):
            self.assertEqual(self.approve(what="withdraw")[0], 502)
        (event,) = self.runner.store.events(kind="tracker_error")
        self.assertEqual((event["data"]["what"], event["data"]["error"], event["task"]), ("withdraw: fetch", "plane is down", "1"))

    def test_a_retry_thread_that_raises_is_a_throttled_background_error_and_frees_its_lock(self):
        approvals = self.make().approvals
        with mock.patch.object(approvals, "retry", side_effect=RuntimeError("boom")) as retry:
            for _ in range(2):
                approvals.retry_async()
                self.assertTrue(approvals.retrying.acquire(timeout=10))          # the thread let go of it
                approvals.retrying.release()
        self.assertEqual(retry.call_count, 2)
        (event,) = approvals.store.events(kind="background_error")
        self.assertEqual((event["data"]["where"], event["data"]["error_type"], event["data"]["error"]),
                         ("approvals.retry", "RuntimeError", "boom"))

    def test_without_a_runner_the_drawer_still_says_whether_a_task_is_ready(self):
        self.write_tracker([task("1", "Todo", plan_approved=True, criteria=["a"], brief="b", updated_at="2026-01-01")])
        r = self.make()
        from switchyard.runs import collector
        from switchyard import web
        c = collector.Collector(r.config, sources={"tasks": None})
        c.sources["tasks"] = c.read_tasks
        c.run_source("tasks")
        server = web.Server(0, c, token="test-token-0123456789")
        self.port = server.server_address[1]
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        status, got = self.call("GET", "/api/tasks/ex/1")
        self.assertEqual((status, got["ready"], got["approval"]), (200, True, None))

    def test_the_task_drawer_reads_the_approval_now(self):
        self.unapproved()
        self.serve()
        self.assertEqual(self.call("GET", "/api/tasks/ex/1")[1]["ready"], False)
        self.approve()
        got = self.call("GET", "/api/tasks/ex/1")[1]
        self.assertEqual((got["ready"], got["approval"]["state"]), (True, "approved"))

    def test_the_routes_are_the_pages_only(self):
        self.unapproved()
        r = self.serve()
        run_id = self.finished_run()
        paths = ["/api/tasks/ex/1/approve", "/api/tasks/ex/1/withdraw", f"/api/runs/{run_id}/reviewed"]
        for path in paths:
            with self.subTest(path=path):
                self.assertEqual(self.call("POST", path, {}, token=None)[0], 401)
                self.assertEqual(self.call("POST", path, {}, host="evil.example")[0], 403)
                self.assertEqual(self.call("POST", path, {}, headers={"X-Switchyard-Origin": "mcp"})[0], 403)
                self.assertEqual(self.call("POST", path, {}, headers={"Origin": "http://evil.example"})[0], 403)
        self.assertIsNone(r.approvals.row("ex", "1"))                                # none of them changed anything
        self.assertEqual(r.store.reviewed_runs(), set())
        names = {t.name for t in mcp.TOOLS}
        self.assertFalse({n for n in names if "approve" in n or "withdraw" in n or "review" in n})

    def finished_run(self):
        self.behavior({"review": {"text": PASS}})
        self.write_tracker([task("1", "Todo", plan_approved=True, criteria=["add a file", "test it"], brief="Add the file.",
                                 updated_at="2026-01-01"), task("2", "Doing", updated_at="2026-01-02"),
                            task("3", "Shipped", updated_at="2026-01-03")])
        run_id = self.start_over_http()
        self.runner.join(run_id, 60)
        return run_id

    def test_a_run_ready_for_review_stays_in_the_state_until_reviewed(self):
        r = self.serve()
        run_id = self.finished_run()
        run = self.wait_for(lambda: (x := self.run_of(run_id)) and x["status"] == "ended" and x, "the run to end")
        self.assertEqual((run["outcome"], run["reviewed"]), ("review_ready", False))
        status, out = self.call("POST", f"/api/runs/{run_id}/reviewed", {})
        self.assertEqual((status, out), (200, {"reviewed": run_id}))
        self.assertTrue(self.run_of(run_id)["reviewed"])
        self.call("POST", f"/api/runs/{run_id}/reviewed", {})
        self.assertEqual([e["data"]["action"] for e in r.store.events(run_id, "owner_action")], ["reviewed"])      # once
        self.assertEqual(self.call("POST", "/api/runs/nope/reviewed", {})[0], 404)

    def test_a_run_that_has_not_ended_cannot_be_reviewed(self):
        self.behavior({"author": {"sleep": 60}})
        self.serve()
        self.write_tracker([task("1", "Todo", plan_approved=True, criteria=["a"], brief="b", updated_at="2026-01-01")])
        run_id = self.start_over_http()
        self.wait_for(lambda: (x := self.run_of(run_id)) and x["stage"] and x["stage"]["status"] == "running", "a running stage")
        self.assertEqual(self.call("POST", f"/api/runs/{run_id}/reviewed", {})[0], 409)
        self.call("POST", f"/api/runs/{run_id}/stop")
        self.runner.join(run_id, 15)


if __name__ == "__main__":
    unittest.main()
