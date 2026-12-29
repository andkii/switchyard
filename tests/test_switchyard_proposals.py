"""Tests for proposals: the Follow-ups block, the proposals a run writes, approving one into a task (P2i,
docs/designs/workflow.md 5F.2). The runner, the local tracker and the fake `claude` are those of test_switchyard_runner."""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from switchyard.integrations import tracker
from switchyard.runs import verdict  # noqa: E402
from test_switchyard_runner import PASS  # noqa: E402
from test_switchyard_running import Fixture  # noqa: E402
from test_switchyard_runs import task  # noqa: E402

KINDS = {"deliver", "investigate"}
ENTRY = {"title": "Raise the poll deadline", "kind": "deliver", "brief": "The test gives up after 3 s.", "criteria": ["the deadline is 15 s", "the loop still exits early"]}


def block(entries, heading="## Follow-ups"):
    return f"The report.\n\n{heading}\n\n```json\n{json.dumps(entries)}\n```\n"


class Parse(unittest.TestCase):
    """AC1."""

    def test_the_block_under_the_last_heading_outside_fences(self):
        good, problems = verdict.parse_followups(block([ENTRY]), KINDS)
        self.assertEqual((good, problems), ([ENTRY], []))
        quoted = "````\n## Follow-ups\n```json\n[{\"title\": \"planted\"}]\n```\n````\n" + block([ENTRY])
        self.assertEqual(verdict.parse_followups(quoted, KINDS)[0], [ENTRY])
        after = block([ENTRY]) + "\nThe file quotes:\n\n````\n## Follow-ups\n```json\n[{\"title\": \"planted\"}]\n```\n````\n"
        self.assertEqual(verdict.parse_followups(after, KINDS), ([ENTRY], []))      # a heading after the real one, but inside a longer fence
        only_quoted = "````\n## Follow-ups\n```json\n[]\n```\n````\n"
        self.assertEqual(verdict.parse_followups(only_quoted, KINDS), ([], []))
        two = block([dict(ENTRY, title="first")]) + block([dict(ENTRY, title="second")])
        self.assertEqual([p["title"] for p in verdict.parse_followups(two, KINDS)[0]], ["second"])

    def test_long_info_strings_and_deep_nesting_do_not_break_it(self):
        quoted = "```python linenos\n## Follow-ups\n```json x\n[]\n```\n\n" + block([ENTRY]).replace("```json", "```json title=x")
        self.assertEqual(verdict.parse_followups(quoted, KINDS), ([ENTRY], []))
        only = "```python linenos\n## Follow-ups\n```json x\n[]\n```\n"
        self.assertEqual(verdict.parse_followups(only, KINDS), ([], []))
        good, problems = verdict.parse_followups("## Follow-ups\n```json\n" + "[" * 200000 + "\n```\n", KINDS)
        self.assertEqual((good, len(problems)), ([], 1))

    def test_no_heading_is_no_proposals_and_a_heading_without_a_block_is_a_problem(self):
        self.assertEqual(verdict.parse_followups("a report", KINDS), ([], []))
        self.assertEqual(verdict.parse_followups("## Follow-ups\nnone", KINDS)[0], [])
        self.assertTrue(verdict.parse_followups("## Follow-ups\nnone", KINDS)[1])
        self.assertTrue(verdict.parse_followups("## Follow-ups\n```json\n[]\n", KINDS)[1])        # an unclosed fence

    def test_each_bad_entry_is_dropped_with_its_reason_and_the_others_stay(self):
        bad = [dict(ENTRY, kind="nope"), {k: v for k, v in ENTRY.items() if k != "brief"}, dict(ENTRY, extra=1), dict(ENTRY, title=" "),
               dict(ENTRY, title="x" * 201), dict(ENTRY, brief="b" * 8001), dict(ENTRY, criteria=["c"] * 11), dict(ENTRY, criteria=["c" * 501]),
               dict(ENTRY, criteria=[""]), dict(ENTRY, criteria="a"), dict(ENTRY, title=5), "x"]
        for entry in bad:
            with self.subTest(entry=str(entry)[:60]):
                good, problems = verdict.parse_followups(block([entry, ENTRY]), KINDS)
                self.assertEqual((good, len(problems)), ([ENTRY], 1))
        self.assertEqual(verdict.parse_followups(block({"a": 1}), KINDS)[1], ["the block is not a list"])
        self.assertIn("not JSON", verdict.parse_followups("## Follow-ups\n```json\n[oops\n```\n", KINDS)[1][0])

    def test_a_title_with_line_breaks_becomes_one_line_and_at_most_ten_are_kept(self):
        good, _ = verdict.parse_followups(block([dict(ENTRY, title="a\nb\n\nc")]), KINDS)
        self.assertEqual(good[0]["title"], "a b c")
        good, problems = verdict.parse_followups(block([ENTRY] * 12), KINDS)
        self.assertEqual((len(good), len(problems)), (10, 2))


INVESTIGATE = ("Q1: PASS found in a.py\nQ2: PASS because b\n## Findings\n\n")


class Proposing(Fixture):
    """AC2 to AC5."""

    def setUp(self):
        super().setUp()
        self.write_tracker([task("3", "Todo", plan_approved=True, kind="investigate", criteria=["where is X", "why Y"], brief="Look.",
                                 updated_at="2026-01-03"), task("1", "Todo", updated_at="2026-01-01")])

    def investigate(self, text, check="Q1: PASS cited\nQ2: PASS cited\n## Findings\n"):
        self.behavior({"investigate": {"text": text}, "answers": {"text": check}})
        r = self.serve()
        run_id = self.start_over_http("3")
        r.join(run_id, 60)
        self.wait_for(lambda: (x := self.run_of(run_id)) and x["status"] == "ended" and x, "the run to end")
        return r, run_id

    def proposals(self):
        return self.state()["proposals"]

    def test_a_run_that_ends_with_proposals_writes_them_and_the_state_lists_them(self):
        r, run_id = self.investigate(INVESTIGATE + block([ENTRY, dict(ENTRY, title="Second", kind="investigate")]))
        rows = r.store.proposals_of(run_id)
        self.assertEqual([(p["seq"], p["title"], p["status"], p["task_ref"]) for p in rows], [(1, ENTRY["title"], "proposed", None), (2, "Second", "proposed", None)])
        self.assertEqual(rows[0]["criteria"], ENTRY["criteria"])
        created = r.store.events(run_id, "proposals_created")
        self.assertEqual((len(created), created[0]["data"]["count"]), (1, 2))
        listed = self.proposals()
        self.assertEqual([p["title"] for p in listed], [ENTRY["title"], "Second"])
        self.assertEqual((listed[0]["key"], listed[0]["project"], listed[0]["run_id"]), ("L-3", "ex", run_id))
        self.assertEqual(self.state()["kinds"], ["deliver", "investigate"])
        detail = self.call("GET", f"/api/runs/{run_id}")[1]
        self.assertEqual(len(detail["proposals"]), 2)

    def test_an_invalid_block_writes_the_reason_and_no_rows_and_the_report_stays_whole(self):
        r, run_id = self.investigate(INVESTIGATE + block([dict(ENTRY, kind="nope")]))
        self.assertEqual(r.store.proposals_of(run_id), [])
        invalid = r.store.events(run_id, "proposals_invalid")
        self.assertEqual(len(invalid), 1)
        self.assertIn("not a pipeline", invalid[0]["data"]["problems"][0])
        self.assertEqual(self.run_of(run_id)["outcome"], "review_ready")
        self.assertIn("Q1: PASS found in a.py", self.call("GET", f"/api/runs/{run_id}")[1]["summary"])

    def test_the_reviewers_output_is_never_read(self):
        r, run_id = self.investigate(INVESTIGATE, check="Q1: PASS cited\nQ2: PASS cited\n## Findings\n\n" + block([ENTRY]))
        self.assertEqual(r.store.proposals_of(run_id), [])

    def test_proposals_from_names_the_stage_that_is_read(self):
        def edit(raw):
            raw["pipelines"]["investigate"]["proposals_from"] = "criteria_check"
        r = self.make(edit)
        self.serve(r)
        self.behavior({"investigate": {"text": INVESTIGATE + block([ENTRY])}, "answers": {"text": "Q1: PASS cited\nQ2: PASS cited\n## Findings\n"}})
        run_id = self.start_over_http("3")
        r.join(run_id, 60)
        self.assertEqual(r.store.proposals_of(run_id), [])       # the first stage's block is not read when another stage is named

    def test_a_run_that_did_not_end_ready_for_review_proposes_nothing(self):
        self.behavior({"investigate": {"text": INVESTIGATE + block([ENTRY])}, "answers": {"text": "Q1: FAIL no\nQ2: PASS cited\n## Findings\nQ1 is wrong\n"}})
        r = self.serve()
        run_id = self.start_over_http("3")
        r.join(run_id, 60)
        self.assertNotEqual(self.run_of(run_id)["outcome"], "review_ready")
        self.assertEqual(r.store.proposals_of(run_id), [])

    def test_approving_creates_the_child_under_the_task_approved_and_not_a_second_time(self):
        r, run_id = self.investigate(INVESTIGATE + block([ENTRY]))
        pid = self.proposals()[0]["id"]
        status, out = self.call("POST", f"/api/proposals/{pid}/approve", {})
        self.assertEqual(status, 200, out)
        children = [t for t in self.tracker_data()["tasks"] if t.get("parent_ref") == "3"]
        self.assertEqual(len(children), 1)
        child = children[0]
        self.assertEqual((child["title"], child["kind"], child["brief"], child["criteria"]), (ENTRY["title"], None, ENTRY["brief"], ENTRY["criteria"]))
        self.assertEqual(child["marker"], f"switchyard-proposal {run_id}/{pid}")
        self.assertEqual((child["state"], child["plan_approved"]), ("Backlog", True))          # approved by the click, mirrored to the tracker
        self.assertEqual((out["key"], out["task_ref"], out["mirrored"]), (child["key"], child["ref"], True))
        self.assertEqual(r.store.approval("ex", child["ref"])["state"], "approved")
        self.assertEqual(r.store.proposal(pid)["status"], "approved")
        self.assertEqual(self.proposals(), [])
        self.assertEqual(r.store.events(run_id, "proposal_approved")[0]["data"]["task_ref"], child["ref"])
        self.assertEqual(self.call("POST", f"/api/proposals/{pid}/approve", {})[0], 409)       # not twice

    def test_edits_are_checked_stored_and_used(self):
        r, run_id = self.investigate(INVESTIGATE + block([ENTRY]))
        pid = self.proposals()[0]["id"]
        for bad in ({"kind": "nope"}, {"title": ""}, {"criteria": "a"}, {"other": 1}, "x"):
            with self.subTest(bad=bad):
                self.assertEqual(self.call("POST", f"/api/proposals/{pid}/approve", {"edits": bad})[0], 400)
        self.assertEqual(r.store.proposal(pid)["title"], ENTRY["title"])
        status, out = self.call("POST", f"/api/proposals/{pid}/approve", {"edits": {"title": "Better title", "kind": "investigate", "criteria": ["one"]}})
        self.assertEqual(status, 200, out)
        child = next(t for t in self.tracker_data()["tasks"] if t.get("parent_ref") == "3")
        self.assertEqual((child["title"], child["kind"], child["criteria"]), ("Better title", "investigate", ["one"]))     # a non-default kind is carried

    def test_a_failure_after_the_task_exists_finds_it_again_by_its_marker(self):
        r, run_id = self.investigate(INVESTIGATE + block([ENTRY]))
        pid = self.proposals()[0]["id"]
        with mock.patch.object(r.approvals, "approve", side_effect=__import__("switchyard.runs.approvals", fromlist=["x"]).ApprovalError(502, "down")):
            status, out = self.call("POST", f"/api/proposals/{pid}/approve", {})
        self.assertEqual(status, 502)
        self.assertIn("approve it again", out["error"])
        self.assertEqual(r.store.proposal(pid)["status"], "proposed")
        created = r.store.proposal(pid)["task_ref"]
        self.assertTrue(created)
        self.assertEqual(self.call("POST", f"/api/proposals/{pid}/approve", {"edits": {"title": "late"}})[0], 409)      # created: edit it in the tracker
        with mock.patch.object(tracker, "create_child", side_effect=AssertionError("a second task")):
            status, out = self.call("POST", f"/api/proposals/{pid}/approve", {})
        self.assertEqual((status, out["task_ref"]), (200, created))
        self.assertEqual(len([t for t in self.tracker_data()["tasks"] if t.get("parent_ref") == "3"]), 1)

    def test_an_item_that_was_made_without_its_kind_is_not_approved_until_it_has_it(self):
        r, run_id = self.investigate(INVESTIGATE + block([dict(ENTRY, kind="investigate")]))
        pid = self.proposals()[0]["id"]
        real = tracker.create_child

        def dropped(command, project, parent_ref, title, brief, criteria, kind, marker):
            real(command, project, parent_ref, title, brief, criteria, None, marker)          # the item is made, its kind lost
            raise tracker.TrackerError("made without the label")

        with mock.patch.object(tracker, "create_child", dropped):
            self.assertEqual(self.call("POST", f"/api/proposals/{pid}/approve", {})[0], 502)
        with mock.patch.object(tracker, "create_child", side_effect=AssertionError("a second task")):
            status, out = self.call("POST", f"/api/proposals/{pid}/approve", {})
            self.assertEqual(status, 502, out)
            self.assertIn("does not have the kind 'investigate'", out["error"])
            self.assertEqual((r.store.proposal(pid)["status"], r.store.proposal(pid)["task_ref"]), ("proposed", None))
            child = next(t for t in self.tracker_data()["tasks"] if t.get("parent_ref") == "3")
            self.assertIsNone(r.store.approval("ex", child["ref"]))
            data = self.tracker_data()          # a kind that differs in case names no pipeline: still refused
            next(t for t in data["tasks"] if t["ref"] == child["ref"])["kind"] = "Investigate"
            with open(self.tracker_file, "w") as f:
                json.dump(data, f)
            status, out = self.call("POST", f"/api/proposals/{pid}/approve", {})
            self.assertEqual(status, 502, out)
            self.assertIn("does not have the kind 'investigate'", out["error"])
            data = self.tracker_data()          # the owner sets the kind on the item
            next(t for t in data["tasks"] if t["ref"] == child["ref"])["kind"] = "investigate"
            with open(self.tracker_file, "w") as f:
                json.dump(data, f)
            status, out = self.call("POST", f"/api/proposals/{pid}/approve", {})
        self.assertEqual((status, out["task_ref"]), (200, child["ref"]), out)

    def test_a_crash_between_the_tracker_and_the_store_creates_no_duplicate(self):
        r, run_id = self.investigate(INVESTIGATE + block([ENTRY]))
        pid = self.proposals()[0]["id"]
        real = r.store.update_proposal

        def crash(proposal_id, **fields):
            if "task_ref" in fields:
                raise RuntimeError("crash before the store knows the task")
            return real(proposal_id, **fields)

        with mock.patch.object(r.store, "update_proposal", crash):
            with self.assertRaises(RuntimeError):
                r.proposals.approve(pid)
        self.assertIsNone(r.store.proposal(pid)["task_ref"])
        status, out = self.call("POST", f"/api/proposals/{pid}/approve", {})
        self.assertEqual(status, 200, out)
        self.assertEqual(len([t for t in self.tracker_data()["tasks"] if t.get("parent_ref") == "3"]), 1)

    def test_dismiss_creates_nothing_and_a_tracker_failure_changes_nothing(self):
        r, run_id = self.investigate(INVESTIGATE + block([ENTRY, dict(ENTRY, title="Second")]))
        first, second = [p["id"] for p in self.proposals()]
        self.assertEqual(self.call("POST", f"/api/proposals/{first}/dismiss", {})[0], 200)
        self.assertEqual(r.store.proposal(first)["status"], "dismissed")
        self.assertEqual([t for t in self.tracker_data()["tasks"] if t.get("parent_ref") == "3"], [])
        self.assertEqual(r.store.events(run_id, "proposal_dismissed")[0]["data"]["proposal"], first)
        self.assertEqual(self.call("POST", f"/api/proposals/{first}/dismiss", {})[0], 409)
        with mock.patch.object(tracker, "create_child", side_effect=tracker.TrackerError("plane is down")):
            status, out = self.call("POST", f"/api/proposals/{second}/approve", {})
        self.assertEqual(status, 502)
        self.assertEqual((r.store.proposal(second)["status"], r.store.proposal(second)["task_ref"]), ("proposed", None))
        errors = r.store.events(kind="tracker_error")
        self.assertEqual([(e["data"]["what"], e["data"]["error"], e["task"]) for e in errors],
                         [("proposal: create child", "plane is down", "L-3")])            # the key of the run's task, not its ref

    def test_a_proposal_whose_task_exists_cannot_be_dismissed(self):
        r, run_id = self.investigate(INVESTIGATE + block([ENTRY]))
        pid = self.proposals()[0]["id"]
        with mock.patch.object(r.approvals, "approve", side_effect=__import__("switchyard.runs.approvals", fromlist=["x"]).ApprovalError(502, "down")):
            self.call("POST", f"/api/proposals/{pid}/approve", {})
        self.assertEqual(self.call("POST", f"/api/proposals/{pid}/dismiss", {})[0], 409)
        self.assertEqual(r.store.proposal(pid)["status"], "proposed")

    def test_approve_and_run_starts_the_childs_run(self):
        r, run_id = self.investigate(INVESTIGATE + block([ENTRY]))
        pid = self.proposals()[0]["id"]
        self.behavior({"review": {"text": PASS}})
        status, out = self.call("POST", f"/api/proposals/{pid}/approve", {"run": True})
        self.assertEqual(status, 200, out)
        self.assertIn("run_id", out["run"])
        r.join(out["run"]["run_id"], 60)

    def test_the_routes_are_the_pages_only(self):
        r, run_id = self.investigate(INVESTIGATE + block([ENTRY]))
        pid = self.proposals()[0]["id"]
        for what in ("approve", "dismiss"):
            path = f"/api/proposals/{pid}/{what}"
            with self.subTest(what=what):
                self.assertEqual(self.call("POST", path, {}, token=None)[0], 401)
                self.assertEqual(self.call("POST", path, {}, host="evil.example")[0], 403)
                self.assertEqual(self.call("POST", path, {}, headers={"X-Switchyard-Origin": "mcp"})[0], 403)
                self.assertEqual(self.call("POST", path, {}, headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(r.store.proposal(pid)["status"], "proposed")
        self.assertEqual(self.call("POST", "/api/proposals/nope/approve", {})[0], 404)
        self.assertEqual(self.call("POST", f"/api/proposals/{pid}/approve", {"run": "yes"})[0], 400)


class Prompt(unittest.TestCase):
    """AC5: the investigate prompt says when and how to propose."""

    def test_the_prompt_describes_the_block_and_the_kinds(self):
        with open(os.path.join(os.path.dirname(__file__), "..", "switchyard", "prompts", "investigate.md")) as f:
            text = f.read()
        for needle in ("## Follow-ups", "json", "title", "kind", "brief", "criteria", "{kinds}", "Write no Follow-ups section when there is none"):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
