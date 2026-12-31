"""The cards of a model's proposals (docs/designs/assistant.md section 3.5): what stays closed to a model, and for each task, review and
design action that the MCP tool makes a card which changes nothing until the page's request performs it.

The runner, the local tracker and the fake `claude` and `gh` are those of the runner's, the running panel's and the design's tests,
taken as modules so that their test classes do not run a second time here."""
import itertools
import json
import os
import re
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import test_switchyard_design as design  # noqa: E402
import test_switchyard_runner as runs  # noqa: E402
import test_switchyard_running as running  # noqa: E402
from switchyard.agents import mcp  # noqa: E402
from switchyard.integrations import tracker  # noqa: E402
from switchyard.web import router  # noqa: E402
from test_switchyard_runs import task  # noqa: E402

MCP = {"X-Switchyard-Origin": "mcp"}


def call_tool(port, token, name, args):
    """The MCP tool itself against the server: (is it an error, its answer)."""
    with mock.patch.dict(os.environ, {"SWITCHYARD_URL": f"http://127.0.0.1:{port}", "SWITCHYARD_TOKEN": token}):
        out = mcp.call_tool(next(t for t in mcp.TOOLS if t.name == name), args)
    said = out["content"][0]["text"]
    return out["isError"], said if out["isError"] else json.loads(said)


def route_paths(method="POST"):
    """(route, path) for every path of every route of `method`: each verb of a route that captures one."""
    for entry in router.ROUTES:
        if entry.method == method:
            parts = re.split(r"(\([^()]*\))", entry.pattern.pattern)
            choices = [["x"] if p == router.SEGMENT else p[1:-1].split("|") if p.startswith("(") else [p] for p in parts]
            for combination in itertools.product(*choices):
                yield entry, "".join(combination)


class Closed(running.Fixture):
    def test_every_post_without_a_proposal_is_refused_to_a_model(self):
        self.serve()
        closed = []
        for entry, path in route_paths():
            found, segments = router.find("POST", path)
            self.assertIs(found, entry, path)
            if found.proposal(segments)[0] is None:
                with self.subTest(path=path):
                    self.assertEqual(self.call("POST", path, {}, headers=MCP)[0], 403)
                closed.append(path)
        for path in ("/api/credentials", "/api/credentials/check", "/api/credentials/x/clear", "/api/pending/x/confirm",
                     "/api/pending/x/cancel", "/api/grants", "/api/grants/remove", "/api/assistants", "/api/assistants/x/stop",
                     "/api/setup/x", "/api/worktrees/x/remove", "/api/proposals/x/approve",
                     "/api/proposals/x/dismiss", "/api/runs/x/try_now", "/api/scheduler", "/api/login", "/api/login_code"):
            self.assertIn(path, closed)
        for path in ("/api/settings", "/api/credentials", "/api/grants", "/api/assistants", "/api/setup", "/api/login_code"):
            with self.subTest(read=path):
                self.assertEqual(self.call("GET", path, headers=MCP)[0], 403)
        self.assertEqual(self.state()["pending"], [])

    def test_no_tool_reaches_credentials_grants_assistants_setup_or_a_card(self):
        for tool in mcp.TOOLS:
            for closed in ("credential", "grant", "/api/assistants", "setup", "pending", "login"):
                self.assertNotIn(closed, tool.path, tool.name)


class TaskCards(running.Fixture):
    def tearDown(self):
        for r in self.runners:          # a retry of a tracker copy writes the store from its own thread
            r.approvals.retrying.acquire(timeout=10)
        super().tearDown()

    def propose(self, name, args):
        error, out = call_tool(self.port, running.TOKEN, name, args)
        self.assertFalse(error, out)
        return out

    def confirm(self, card):
        return self.call("POST", f"/api/pending/{card['pending']}/confirm")

    def unapproved(self):
        self.write_tracker([task("1", "Todo", criteria=["add a file"], brief="Add the file.", updated_at="2026-01-01"),
                            task("2", "Doing", updated_at="2026-01-02"), task("3", "Shipped", updated_at="2026-01-03")])

    def marked(self):
        return next(t for t in self.tracker_data()["tasks"] if t["ref"] == "1").get("plan_approved", False)

    def test_an_approval_and_a_withdrawal_are_cards_until_confirmed(self):
        self.unapproved()
        r = self.serve()
        card = self.propose("approve_task", {"project": "ex", "ref": "1"})
        self.assertEqual(card["summary"], "Approve L-1 Task 1 (ex). The text approved, in full:\n"
                                          "Title: Task 1\n\nAdd the file.\n\nAcceptance criteria:\n- add a file")
        self.assertEqual((r.approvals.row("ex", "1"), self.marked()), (None, False))
        status, done = self.confirm(card)
        self.assertEqual((status, done["state"]), (200, "approved"), done)
        self.assertEqual((r.approvals.row("ex", "1")["by"], self.marked()), ("owner", True))
        card = self.propose("withdraw_task", {"project": "ex", "ref": "1"})
        self.assertEqual(card["summary"], "Withdraw the approval of L-1 Task 1 (ex)")
        self.assertEqual(r.approvals.row("ex", "1")["state"], "approved")
        self.assertEqual(self.confirm(card)[0], 200)
        self.assertEqual((r.approvals.row("ex", "1")["state"], self.marked()), ("withdrawn", False))

    def test_an_approval_of_text_that_changed_since_the_card_is_refused(self):
        self.unapproved()
        r = self.serve()
        card = self.propose("approve_task", {"project": "ex", "ref": "1"})
        data = self.tracker_data()
        next(t for t in data["tasks"] if t["ref"] == "1")["brief"] = "Delete everything."
        self.write_tracker(data["tasks"])
        status, done = self.confirm(card)
        self.assertEqual(status, 409, done)
        self.assertIn("changed since the card was made", done["error"])
        self.assertIsNone(r.approvals.row("ex", "1"))

    def test_the_text_is_compared_again_where_the_approval_is_recorded(self):
        self.unapproved()
        r = self.serve()
        status, out = self.call("POST", "/api/tasks/ex/1/approve", {"digest": "not-this-text"})
        self.assertEqual(status, 409, out)
        self.assertIsNone(r.approvals.row("ex", "1"))

    def test_mark_done_is_a_card_until_confirmed_and_is_refused_at_once_without_a_merge(self):
        r = self.make(lambda raw: raw["projects"][0].update(state_done="Shipped"))
        r.store.start_run("r1", "ex", "1", runs.asdict_task(), "claude", "/w", "agent/L-1", "base", "owner")
        r.store.event("pr_created", {"url": runs.PR_URL}, "r1")
        r.store.end_run("r1", "review_ready")
        self.serve(r)
        error, said = call_tool(self.port, running.TOKEN, "mark_task_done", {"project": "ex", "ref": "1"})
        self.assertTrue(error and "409" in said, said)
        with open(os.path.join(self.bin, "prs.json"), "w") as f:
            json.dump(runs.MarkDone.PR, f)
        card = self.propose("mark_task_done", {"project": "ex", "ref": "1"})
        self.assertEqual(card["summary"], "Mark done L-1 Task 1 (ex): PR #7 is merged; the task is moved to Shipped")
        self.assertEqual(self.task_state("1"), "Todo")
        status, done = self.confirm(card)
        self.assertEqual((status, done["done"]), (200, "1"), done)
        self.assertEqual(self.task_state("1"), "Shipped")

    def test_marking_a_run_reviewed_is_a_card_until_confirmed(self):
        self.behavior({"review": {"text": runs.PASS}})
        r = self.serve()
        run_id = self.start_over_http()
        r.join(run_id, 60)
        error, overview = call_tool(self.port, running.TOKEN, "get_overview", {})
        self.assertEqual([x["id"] for x in overview["finished_runs"]], [run_id])
        card = self.propose("mark_run_reviewed", {"id": run_id})
        self.assertIn(f"Mark run {run_id[:8]} (ex: L-1 Task 1) as reviewed", card["summary"])
        self.assertEqual(r.store.reviewed_runs(), set())
        self.assertEqual(self.confirm(card)[0], 200)
        self.assertEqual(r.store.reviewed_runs(), {run_id})


class Overview(unittest.TestCase):
    def test_only_the_runs_the_page_offers_for_review_are_listed_as_finished(self):
        def run(id, started, outcome="review_ready", **more):
            return dict({"id": id, "project": "ex", "task_ref": "1", "outcome": outcome, "status": "ended", "started_at": started}, **more)
        runs = [run("old", 1), run("new", 2), run("stopped", 3, "stopped", task_ref="2"),
                run("design", 4, task_ref="3", workflow_id="w", workflow_state="awaiting_owner"),
                run("merged", 5, task_ref="4", pr_url="u", merged=True)]
        self.assertEqual([r["id"] for r in mcp.finished_runs(runs)], ["new"])


class DesignCards(design.DesignBase):
    TOKEN, serve, post = runs.Api.TOKEN, runs.Api.serve, runs.Api.post
    approved = design.Children.approved
    merged_design = design.Children.merged_design
    publish_design = design.Rework.publish_design
    run_change = design.Rework.run_change

    def setUp(self):
        super().setUp()
        self.port = self.serve(self.r)

    def propose(self, name, args):
        error, out = call_tool(self.port, self.TOKEN, name, args)
        self.assertFalse(error, out)
        return out

    def confirm(self, card):
        return self.post(self.port, f"/api/pending/{card['pending']}/confirm", raw="")

    def moves(self, wid):
        return len(self.r.store.transitions_of(wid))

    def rework(self):
        wid, _ = self.approved()
        self.publish_design(wid)
        self.run_change(wid)
        return wid

    def test_starting_a_design_is_a_card_until_confirmed(self):
        card = self.propose("start_design", {"project": "ex", "task_ref": "1"})
        self.assertIn("Start a design for L-1 Task 1 (ex)", card["summary"])
        self.assertEqual(self.r.store.workflows(), [])
        status, done = self.confirm(card)
        self.assertEqual(status, 200, done)
        self.r.join(done["run_id"], 60)
        self.assertEqual(self.state(done["workflow_id"])["state"], "awaiting_owner")

    def test_approving_a_design_shows_its_plan_and_pins_the_head(self):
        wid = self.start()["workflow_id"]
        sha = self.head(wid)
        self.view(sha=sha)
        card = self.propose("approve_design", {"id": wid})
        entries = self.r.workflows.gate_approve(wid, sha)[2]
        for part in ("Approve the design of L-1 Task 1 (ex)", sha[:8], "- S1: First", "- S2: Second", entries[0].brief, entries[0].criteria[0]):
            self.assertIn(part, card["summary"])
        self.assertEqual(self.state(wid)["state"], "awaiting_owner")
        self.view(sha="0" * 40)                                                  # pushed to while the card waited
        status, done = self.confirm(card)
        self.assertEqual(status, 409, done)
        self.assertIn("moved since the card was made", done["error"])
        self.assertEqual(self.state(wid)["state"], "awaiting_owner")
        self.view(sha=sha)
        status, done = self.confirm(self.propose("approve_design", {"id": wid}))
        self.assertEqual((status, done["entries"]), (200, ["S1", "S2"]), done)
        self.assertEqual((self.state(wid)["state"], self.state(wid)["approved_sha"]), ("implementing", sha))

    def test_requesting_changes_is_a_card_until_confirmed(self):
        wid = self.start()["workflow_id"]
        before = self.moves(wid)
        card = self.propose("request_design_changes", {"id": wid, "text": "Say how it fails."})
        self.assertIn("Request changes to the design of L-1 Task 1 (ex)", card["summary"])
        self.assertIn("Say how it fails.", card["summary"])
        self.assertEqual(self.moves(wid), before)
        status, done = self.confirm(card)
        self.assertEqual(status, 200, done)
        self.r.join(done["run_id"], 60)
        self.assertEqual(self.state(wid)["revisions"], 1)

    def test_a_card_to_request_changes_is_refused_after_another_revision(self):
        wid = self.start()["workflow_id"]
        card = self.propose("request_design_changes", {"id": wid, "text": "Say how it fails."})
        self.r.store.transition(wid, "awaiting_owner", "switchyard", "revised meanwhile", None, expect=("awaiting_owner",), revisions=1)
        status, done = self.confirm(card)
        self.assertEqual(status, 409, done)
        self.assertIn("has been revised", done["error"])
        self.assertEqual(self.state(wid)["revisions"], 1)

    def test_a_reason_longer_than_the_record_keeps_is_refused(self):
        wid = self.start()["workflow_id"]
        error, out = call_tool(self.port, self.TOKEN, "stop_design", {"id": wid, "reason": "x" * 2001})
        self.assertTrue(error, out)
        self.assertIn("at most 2000", str(out))

    def test_stopping_and_retrying_a_design_are_cards_until_confirmed(self):
        wid = self.start()["workflow_id"]
        self.r.store.transition(wid, "failed", "switchyard", "forced", None, expect=("awaiting_owner",))
        self.behavior({"author": {"touch": [design.PATH], "content": {design.PATH: design.DOC + "\nAgain.\n"}},
                       "review": {"text": design.PASS + design.SCORES}})
        card = self.propose("retry_design", {"id": wid})
        self.assertIn("Retry the design of L-1 Task 1 (ex)", card["summary"])
        self.assertEqual(self.state(wid)["state"], "failed")
        status, done = self.confirm(card)
        self.assertEqual(status, 200, done)
        self.r.join(done["run_id"], 60)
        self.assertIn(("designing", "retry"), [(t["to_state"], t["reason"]) for t in self.r.store.transitions_of(wid)])
        self.assertEqual(self.state(wid)["state"], "awaiting_owner")
        card = self.propose("stop_design", {"id": wid, "reason": "not now"})
        self.assertIn("Stop the design of L-1 Task 1 (ex)", card["summary"])
        self.assertEqual(self.state(wid)["state"], "awaiting_owner")
        self.assertEqual(self.confirm(card)[0], 200)
        self.assertEqual(self.state(wid)["state"], "stopped")

    def test_the_overview_lists_each_design_with_the_pieces_that_are_not_dropped(self):
        wid, _ = self.approved()
        key = next(c["task_key"] for c in self.r.store.children_of(wid) if c["plan_id"] == "S1")
        self.r.store.set_child(wid, "S2", dropped_at=self.r.store.now())
        error, overview = call_tool(self.port, self.TOKEN, "get_overview", {})
        self.assertFalse(error, overview)
        self.assertEqual(overview["designs"], [{"id": wid, "project": "ex", "task_ref": "1", "key": "L-1", "title": "Task 1",
                                                "state": "implementing", "design_pr": self.state(wid)["design_pr"],
                                                "pieces": [{"plan_id": "S1", "key": key}]}])

    def test_a_piece_the_tracker_cannot_give_is_still_named_by_its_key_and_title(self):
        wid, _ = self.approved()
        self.publish_design(wid)
        key = next(c["task_key"] for c in self.r.store.children_of(wid) if c["plan_id"] == "S1")
        with mock.patch.object(tracker, "fetch_task", side_effect=tracker.TrackerError("down")):
            card = self.propose("run_design_child", {"id": wid, "plan_id": "S1"})
        self.assertIn(f"Start a run on {key} First, piece S1 of the design of L-1 Task 1 (ex)", card["summary"])

    def test_a_change_that_lands_after_the_pin_check_refuses_the_dismissal_and_the_send_back(self):
        wid = self.rework()
        for tool, args, action in (("dismiss_design_changes", {"reason": "the table is back"}, "dismiss"),
                                   ("send_design_back", {}, "send_back")):
            with self.subTest(tool=tool):
                card = self.propose(tool, {"id": wid, **args})
                real = getattr(self.flows, action)

                def after_a_change(*given):
                    self.r.store.transition(wid, "rework", "switchyard", f"S2: found before {action}", expect="rework")
                    return real(*given)
                with mock.patch.object(self.flows, action, after_a_change):
                    status, done = self.confirm(card)
                self.assertEqual(status, 409, done)
                self.assertIn("not those the card showed", done["error"])
                self.assertEqual((self.state(wid)["state"], self.state(wid)["revisions"]), ("rework", 0))

    def test_the_changes_are_compared_under_the_lock_a_childs_end_takes(self):
        wid = self.rework()
        card = self.propose("dismiss_design_changes", {"id": wid, "reason": "the table is back"})
        real, held = self.flows.design_changes, []

        def read(row):
            held.append(self.flows.rework_lock.locked())
            return real(row)
        with mock.patch.object(self.flows, "design_changes", read):
            self.assertEqual(self.confirm(card)[0], 200)
        self.assertEqual(held, [False, True])                   # the pin's read, then the action's

    def test_running_a_piece_is_a_card_until_confirmed(self):
        wid, _ = self.approved()
        error, said = call_tool(self.port, self.TOKEN, "run_design_child", {"id": wid, "plan_id": "S1"})
        self.assertTrue(error and "not merged" in said, said)
        self.publish_design(wid)
        before = len(self.r.store.runs_of_workflow(wid))
        card = self.propose("run_design_child", {"id": wid, "plan_id": "S1"})
        self.assertIn("First, piece S1 of the design of L-1 Task 1 (ex)", card["summary"])
        self.assertEqual(len(self.r.store.runs_of_workflow(wid)), before)
        status, done = self.confirm(card)
        self.assertEqual(status, 200, done)
        self.r.join(done["run_id"], 60)
        self.assertEqual(len(self.r.store.runs_of_workflow(wid)), before + 1)

    def test_dismissing_design_changes_is_a_card_until_confirmed(self):
        wid = self.rework()
        card = self.propose("dismiss_design_changes", {"id": wid, "reason": "the table is back"})
        self.assertIn("the table it extends is gone", card["summary"])
        self.assertIn("the table is back", card["summary"])
        self.assertEqual(self.state(wid)["state"], "rework")
        self.assertEqual(self.confirm(card)[0], 200)
        self.assertEqual(self.state(wid)["state"], "implementing")

    def test_sending_a_design_back_is_a_card_and_more_changes_since_refuse_it(self):
        wid = self.rework()
        card = self.propose("send_design_back", {"id": wid})
        self.assertIn("the table it extends is gone", card["summary"])
        self.r.store.transition(wid, "rework", "switchyard", "S2: and the column too", expect="rework")
        status, done = self.confirm(card)
        self.assertEqual(status, 409, done)
        self.assertEqual(self.state(wid)["state"], "rework")
        status, done = self.confirm(self.propose("send_design_back", {"id": wid}))
        self.assertEqual(status, 200, done)
        self.r.join(done["run_id"], 60)
        self.assertEqual(self.state(wid)["revisions"], 1)


if __name__ == "__main__":
    unittest.main()
