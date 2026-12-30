"""`auto_approve` (docs/designs/automation.md section 3): the scheduler approves trusted, unstarted tasks with criteria. The runner tests'
`local` tracker, behind a command that passes each task's `trusted` through, with a real store, runner and scheduler.
Run: python3 -m unittest discover -s tests -p "test_switchyard_autoapprove.py"
"""
import json
import os
import sys
import time
import unittest
from dataclasses import asdict
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(__file__))

from switchyard.configuration import settings  # noqa: E402
from switchyard.core.model import OPEN_CATEGORIES  # noqa: E402
from switchyard.integrations import tracker  # noqa: E402
from switchyard.runs import scheduler  # noqa: E402
from test_switchyard_runner import Base, asdict_task  # noqa: E402
from test_switchyard_scheduler import FakeCollector  # noqa: E402

# The `local` adapter does not set `trusted`; an adapter of the owner's own may, which this stands in for.
TRUSTING = """import sys
from switchyard.adapters import local
plain = local.to_task
local.to_task = lambda t, data: {**plain(t, data), **({"trusted": t["trusted"]} if "trusted" in t else {})}
sys.exit(local.main())
"""
NO_CRITERIA = "it has no acceptance criteria"
UNTRUSTED = "its tracker does not say that only the owner's people can write it"
MADE = "Switchyard created it from a proposal or a design, so its approval is the owner's"


class Listed(FakeCollector):
    """The tasks as the collector serves them: read from the tracker, with the approvals."""

    def __init__(self, r):
        super().__init__()
        self.r = r

    def base_state(self):
        project = self.r.projects["ex"]
        listed, _ = tracker.list_tasks(self.r.tracker_command(project), project.tracker_project, OPEN_CATEGORIES)
        rows = self.r.store.approvals("ex")
        return {"tasks": {"ex": [tracker.with_approval(asdict(t), rows.get(t.ref)) for t in listed]}}


def a_task(ref, state="Todo", **more):
    return {"ref": ref, "key": "L-" + ref, "title": "Task " + ref, "state": state, "brief": "Do it.", "criteria": ["it works"],
            "plan_approved": False, "trusted": True, **more}


class AutoApprove(Base):
    def setup_auto(self, *tasks, auto=True, paused=False):
        self.raw["trackers"]["t"]["command"] = ["env", f"PYTHONPATH={ROOT}", sys.executable, "-S", "-c", TRUSTING, self.tracker_file]
        self.write_tracker(list(tasks) or [a_task("1")])
        self.r = self.make(lambda raw: raw["projects"][0].update(auto_approve=auto, auto_dispatch=False))
        os.makedirs(self.r.config.server.state_dir, exist_ok=True)
        self.sched = scheduler.Scheduler(self.r.config, self.r, Listed(self.r), gh=self.r.gh)
        self.sched.write_state(paused=paused, reason="")

    def go(self):
        self.sched.approve_tasks(time.time())

    def row(self, ref="1"):
        return self.r.store.approval("ex", ref)

    def actions(self):
        return [(e["data"]["action"], e["data"]["ref"], e["data"]["run_id"], e["data"]["reason"])
                for e in self.r.store.events(kind="policy_action")]

    def said(self, ref="1"):
        return [c for c in self.comments(ref) if "auto_approve" in c]

    def change(self, ref="1", **fields):
        data = self.tracker_data()
        next(t for t in data["tasks"] if t["ref"] == ref).update(fields)
        with open(self.tracker_file, "w") as f:
            json.dump(data, f)

    def test_a_trusted_unstarted_task_with_criteria_is_approved_once(self):
        self.setup_auto()
        self.go()
        row = self.row()
        self.assertEqual((row["state"], row["by"], row["rule"]), ("approved", "policy", "auto_approve"))
        self.assertTrue(next(t for t in self.tracker_data()["tasks"] if t["ref"] == "1")["plan_approved"])      # mirrored
        self.go()
        self.assertEqual([a[:3] for a in self.actions()], [("approve", "1", None)])
        self.assertEqual(self.row()["version"], 1)
        self.assertEqual([e for e in self.r.store.events(kind="owner_action")], [])              # not an act of the owner's

    def test_nothing_is_approved_with_the_setting_off_or_the_scheduler_paused(self):
        for kw in ({"auto": False}, {"paused": True}):
            with self.subTest(kw=kw):
                self.setup_auto(**kw)
                self.go()
                self.assertIsNone(self.row())
                self.assertEqual(self.actions(), [])

    def test_a_task_in_the_backlog_or_started_is_left_without_a_word(self):
        self.setup_auto(a_task("1", "Backlog"), a_task("2", "Doing"))
        self.go()
        self.assertEqual((self.row("1"), self.row("2"), self.actions()), (None, None, []))

    def test_a_refusal_is_said_on_the_task_once_also_after_a_restart(self):
        self.setup_auto(a_task("1", criteria=[]))
        self.go()
        self.go()
        self.sched = scheduler.Scheduler(self.r.config, self.r, Listed(self.r), gh=self.r.gh)
        self.go()
        self.assertIsNone(self.row())
        self.assertEqual(self.said(), [f"Not approved by the project's auto_approve setting: {NO_CRITERIA}."])
        self.assertEqual(self.actions(), [("refuse approve", "1", None, NO_CRITERIA)])
        self.assertEqual(self.sched.view()["waiting"]["ex/1"]["message"], f"not approved by auto_approve: {NO_CRITERIA}")

    def test_a_task_the_adapter_does_not_trust_is_not_approved_and_gets_no_ticket_comment(self):
        self.setup_auto(a_task("1", trusted=False), {k: v for k, v in a_task("2").items() if k != "trusted"})
        self.go()
        self.go()
        self.assertEqual((self.row("1"), self.row("2")), (None, None))
        self.assertEqual(sorted(self.actions()), [("refuse approve", r, None, UNTRUSTED) for r in ("1", "2")])
        self.assertEqual((self.said("1"), self.said("2")), ([], []))

    def test_the_local_adapter_does_not_set_trusted(self):
        self.write_tracker([a_task("1")])                     # the field in the file is not the adapter's to pass on
        command = self.make().config.trackers["t"]
        self.assertIs(tracker.fetch_task(command, "P", "1").trusted, False)

    def test_an_unreadable_trusted_is_refused(self):
        task = {"ref": "1", "key": "L-1", "title": "t", "url": "", "state": "Todo", "category": "unstarted", "plan_approved": False}
        self.assertIs(tracker.to_task(task).trusted, False)
        with self.assertRaises(tracker.TrackerError):
            tracker.to_task(task | {"trusted": "yes"})

    def test_a_withdrawn_approval_and_an_owners_lapsed_one_stay(self):
        self.setup_auto(a_task("1"), a_task("2"))
        self.r.approvals.approve("ex", "1")
        self.r.approvals.withdraw("ex", "1")
        self.r.approvals.approve("ex", "2")
        self.change("2", brief="Do something else.")
        before = (self.row("1"), self.row("2"))
        self.go()
        self.assertEqual((self.row("1")["state"], self.row("1")["version"]), ("withdrawn", before[0]["version"]))
        self.assertEqual((self.row("2")["by"], self.row("2")["digest"]), ("owner", before[1]["digest"]))
        self.assertEqual(self.actions(), [])

    def test_a_withdrawal_made_after_the_list_was_read_is_not_written_over(self):
        self.setup_auto()
        stale = Listed(self.r).base_state()
        self.r.approvals.approve("ex", "1")
        self.r.approvals.withdraw("ex", "1")
        self.sched.collector.base_state = lambda: stale
        self.go()
        self.assertEqual(self.row()["state"], "withdrawn")

    def test_a_lapsed_policy_approval_is_recorded_again_only_while_the_task_qualifies(self):
        self.setup_auto()
        self.go()
        first = self.row()["digest"]
        self.change(brief="Do something else.", state="Backlog")
        self.go()
        self.assertEqual(self.row()["digest"], first)
        self.change(state="Todo", criteria=[])
        self.go()
        self.assertEqual(self.row()["digest"], first)
        self.change(criteria=["it still works"])
        self.go()
        self.assertNotEqual(self.row()["digest"], first)
        self.assertEqual((self.row()["by"], self.row()["version"]), ("policy", 2))

    def test_a_task_created_from_a_proposal_or_a_design_is_never_approved(self):
        self.setup_auto(a_task("1", marker="switchyard-proposal r1/p1"), a_task("2"), a_task("3"))
        self.r.store.start_run("r1", "ex", "9", asdict_task(), "claude", "/w", "agent/r1", "base")
        [proposal] = self.r.store.add_proposals("r1", [{"title": "t", "kind": "deliver", "brief": "b", "criteria": ["c"]}])
        self.r.store.update_proposal(proposal, task_ref="2")                       # its own approval failed: no row
        self.r.store.start_workflow("w1", "ex", "9", "feature")
        self.r.store.add_child("w1", "S1", [], "hash")
        self.r.store.set_child("w1", "S1", task_ref="3")
        self.go()
        self.assertEqual([self.row(ref) for ref in ("1", "2", "3")], [None, None, None])
        self.assertEqual(sorted(self.actions()), [("refuse approve", ref, None, MADE) for ref in ("1", "2", "3")])

    def test_a_task_the_tracker_marks_ready_gets_no_refusal(self):
        self.setup_auto(a_task("1", plan_approved=True, criteria=[]))
        self.go()
        self.assertEqual((self.row(), self.actions(), self.said()), (None, [], []))

    def test_a_comment_the_tracker_does_not_take_is_tried_again(self):
        self.setup_auto(a_task("1", criteria=[]))
        with mock.patch.object(tracker, "comment", side_effect=tracker.TrackerError("down")):
            self.go()
        self.assertEqual(self.actions(), [])
        self.go()
        self.assertEqual((len(self.said()), len(self.actions())), (1, 1))

    def test_the_setting_is_guarded_and_the_page_can_resume_a_project_that_has_only_it(self):
        self.setup_auto()
        self.assertTrue(settings.is_guarded(("projects", "ex", "auto_approve")))
        self.assertEqual(self.sched.view()["enabled"], ["ex"])


if __name__ == "__main__":
    unittest.main()
