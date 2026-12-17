"""Tests for approval from the page and finished runs (P2h, docs/designs/workflow.md 5F.1).

The runner, the local tracker and the fake `claude` are those of test_switchyard_runner, behind a real `web.Server`."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from switchyard import mcp, tracker  # noqa: E402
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


class Approving(Fixture):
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

    def test_only_open_tasks_known_projects_and_tasks(self):
        self.unapproved()
        self.serve()
        self.assertEqual(self.approve("3")[0], 409)                                  # completed
        self.assertEqual(self.call("POST", "/api/tasks/nope/1/approve", {})[0], 404)
        self.assertEqual(self.approve("nothing")[0], 502)
        self.assertEqual(self.approve("1", body={"run": "yes"})[0], 400)
        self.assertEqual(self.call("POST", "/api/tasks/ex/1/approve", [1])[0], 400)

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
