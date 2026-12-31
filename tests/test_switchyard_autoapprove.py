"""`auto_approve` (docs/designs/automation.md section 3): the scheduler approves trusted, unstarted tasks with criteria. The runner tests'
`local` tracker, behind a command that passes each task's `trusted` through, with a real store, runner and scheduler.
Run: python3 -m unittest discover -s tests -p "test_switchyard_autoapprove.py"
"""
import json
import os
import sys
import threading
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
from switchyard.runs import approvals, autoapprove, scheduler  # noqa: E402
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


class ListedWithoutText(Listed):
    """A custom adapter whose `list` leaves out brief and criteria, as the protocol allows: no digest."""

    def base_state(self):
        rows = self.r.store.approvals("ex")
        listed = super().base_state()["tasks"]["ex"]
        return {"tasks": {"ex": [tracker.with_approval(dict(t, brief="", criteria=(), digest=None), rows.get(t["ref"])) for t in listed]}}


def a_task(ref, state="Todo", **more):
    return {"ref": ref, "key": "L-" + ref, "title": "Task " + ref, "state": state, "brief": "Do it.", "criteria": ["it works"],
            "plan_approved": False, "trusted": True, **more}


class AutoApprove(Base):
    def setup_auto(self, *tasks, auto=True, paused=False, vouch=False):
        self.raw["trackers"]["t"]["command"] = ["env", f"PYTHONPATH={ROOT}", sys.executable, "-S", "-c", TRUSTING, self.tracker_file]
        self.write_tracker(list(tasks) or [a_task("1")])
        self.r = self.make(lambda raw: raw["projects"][0].update(auto_approve=auto, auto_dispatch=False, trust_tracker=vouch))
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
        self.assertIsNone(tracker.fetch_task(command, "P", "1").trusted)

    def test_an_unreadable_trusted_is_refused(self):
        task = {"ref": "1", "key": "L-1", "title": "t", "url": "", "state": "Todo", "category": "unstarted", "plan_approved": False}
        self.assertIsNone(tracker.to_task(task).trusted)
        self.assertIs(tracker.to_task(task | {"trusted": False}).trusted, False)
        for unreadable in ("yes", None):
            with self.subTest(unreadable=unreadable), self.assertRaises(tracker.TrackerError):
                tracker.to_task(task | {"trusted": unreadable})

    def unsaid(self, ref="1", **more):
        """A task as Plane and `local` answer it: no word on `trusted`."""
        return {k: v for k, v in a_task(ref, **more).items() if k != "trusted"}

    def test_trust_tracker_approves_a_task_its_tracker_says_nothing_of(self):
        self.setup_auto(self.unsaid(), vouch=True)
        self.go()
        self.assertEqual((self.row()["by"], self.row()["rule"]), ("policy", "auto_approve"))
        self.assertEqual(self.actions(), [("approve", "1", None, autoapprove.WHY_VOUCHED)])

    def test_trust_tracker_keeps_every_other_condition(self):
        self.setup_auto(self.unsaid("1", state="Backlog"), self.unsaid("2", state="Doing"), self.unsaid("3", criteria=[]),
                        self.unsaid("4"), self.unsaid("5", marker="switchyard-proposal r1/p1"), vouch=True)
        self.r.approvals.approve("ex", "4")
        self.r.approvals.withdraw("ex", "4")
        self.go()
        self.assertEqual([self.row(ref) for ref in ("1", "2", "3", "5")], [None] * 4)
        self.assertEqual(self.row("4")["state"], "withdrawn")
        self.assertEqual(sorted(self.actions()), [("refuse approve", "3", None, NO_CRITERIA), ("refuse approve", "5", None, MADE)])
        # trusted by the setting, so a refusal is also said on the ticket
        self.assertEqual(self.said("3"), [f"Not approved by the project's auto_approve setting: {NO_CRITERIA}."])

    def test_trust_tracker_does_not_override_a_tracker_that_says_not_trusted(self):
        # the GitHub adapter always answers: a public repository or a stranger's issue stays untrusted
        self.setup_auto(a_task("1", trusted=False), vouch=True)
        self.go()
        self.assertIsNone(self.row())
        self.assertEqual(self.actions(), [("refuse approve", "1", None, UNTRUSTED)])
        self.assertEqual(self.said(), [])

    def test_trust_tracker_alone_approves_nothing(self):
        self.setup_auto(self.unsaid(), auto=False, vouch=True)
        self.go()
        self.assertEqual((self.row(), self.actions()), (None, []))

    def test_trust_tracker_is_off_by_default_and_guarded(self):
        self.assertIs(self.make().projects["ex"].trust_tracker, False)
        self.assertTrue(settings.is_guarded(("projects", "ex", "trust_tracker")))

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
        # while it did not qualify it had an approval row: no refusal, on the ticket or in the events
        self.assertEqual(self.said(), [])
        self.assertEqual([a[0] for a in self.actions()], ["approve", "approve"])

    def test_a_lapsed_policy_approval_of_an_untrusted_task_is_not_refused(self):
        self.setup_auto()
        self.go()
        self.change(brief="Do something else.", trusted=False)
        self.go()
        self.assertEqual([a[0] for a in self.actions()], ["approve"])
        self.assertEqual((self.said(), self.sched.view()["waiting"]), ([], {}))

    def test_a_lapsed_policy_approval_is_recorded_again_when_the_list_leaves_out_the_text(self):
        self.setup_auto()
        self.sched.collector = ListedWithoutText(self.r)
        self.go()
        first = self.row()["digest"]
        self.go()
        self.assertEqual(self.row()["version"], 1)
        self.change(brief="Do something else.")
        self.go()
        self.assertNotEqual(self.row()["digest"], first)
        self.assertEqual((self.row()["by"], self.row()["version"]), ("policy", 2))

    def test_the_key_of_a_policy_approval_whose_mark_is_given_up_is_the_tasks(self):
        self.setup_auto()
        with mock.patch.object(tracker, "mark_ready", side_effect=tracker.TrackerError("down")):
            self.go()
            while self.row()["tries"] < approvals.MAX_TRIES:
                self.r.approvals.copy(self.r.projects["ex"], "1")
        self.assertEqual([e["task"] for e in self.r.store.events(kind="tracker_error") if e["data"]["what"] == "mark_ready given up"],
                         ["L-1"])

    def test_an_approval_is_not_kept_without_its_event(self):
        self.setup_auto()
        with mock.patch.object(self.sched.auto_approve, "policy_event", side_effect=RuntimeError("disk full")):
            self.go()
        self.assertEqual((self.row(), self.actions()), (None, []))
        self.go()
        self.assertEqual((self.row()["version"], [a[0] for a in self.actions()]), (1, ["approve"]))

    def test_a_refusal_whose_event_was_not_written_is_not_commented_again(self):
        self.setup_auto(a_task("1", criteria=[]))
        write = self.r.store.event

        def fail(kind, *args, **kw):
            if kind == "policy_action":
                raise RuntimeError("disk full")
            write(kind, *args, **kw)

        with mock.patch.object(self.r.store, "event", fail):
            self.go()
        self.assertEqual((len(self.said()), self.actions()), (1, []))
        self.sched = scheduler.Scheduler(self.r.config, self.r, Listed(self.r), gh=self.r.gh)       # also after a restart
        self.go()
        self.assertEqual((len(self.said()), self.actions()), (1, [("refuse approve", "1", None, NO_CRITERIA)]))

    def test_a_proposals_task_is_not_refused_while_it_is_being_approved(self):
        self.setup_auto(a_task("1", marker="switchyard-proposal r1/p1"))
        held, release = threading.Event(), threading.Event()

        def approving():
            with self.r.proposals.lock:
                held.set()
                release.wait(30)

        thread = threading.Thread(target=approving)
        thread.start()
        try:
            self.assertTrue(held.wait(30))
            self.go()
            self.assertEqual((self.row(), self.actions(), self.said(), self.sched.view()["waiting"]), (None, [], [], {}))
        finally:
            release.set()
            thread.join()
        self.go()                                             # the approval failed: now it is said
        self.assertEqual((len(self.said()), self.actions()), (1, [("refuse approve", "1", None, MADE)]))

    def test_a_failed_tracker_read_is_recorded_and_approves_nothing(self):
        self.setup_auto()
        with mock.patch.object(tracker, "fetch_task", side_effect=tracker.TrackerError("down")):
            self.go()
        self.assertIsNone(self.row())
        self.assertEqual([(e["data"]["what"], e["data"]["error"], e["task"]) for e in self.r.store.events(kind="tracker_error")],
                         [("auto approve", "down", "L-1")])

    def test_one_tasks_bug_does_not_cost_the_others_their_turn(self):
        self.setup_auto(a_task("1"), a_task("2"))
        fetch = tracker.fetch_task

        def bug(command, project, ref):
            if ref == "1":
                raise ValueError("boom")
            return fetch(command, project, ref)

        with mock.patch.object(tracker, "fetch_task", bug):
            self.go()
        self.assertEqual((self.row("1"), self.row("2")["by"]), (None, "policy"))
        self.assertEqual([e["data"]["where"] for e in self.r.store.events(kind="background_error")], ["scheduler.auto_approve"])

    def test_a_pause_between_two_tasks_stops_the_rest_of_the_tick(self):
        self.setup_auto(a_task("1"), a_task("2"))
        act = self.sched.auto_approve.act

        def then_pause(*key):
            act(*key)
            self.sched.write_state(paused=True)

        with mock.patch.object(self.sched.auto_approve, "act", then_pause):
            self.go()
        self.assertEqual([self.row(ref) is None for ref in ("1", "2")].count(True), 1)

    def test_the_least_recently_attempted_tasks_go_first(self):
        refs = [str(n) for n in range(1, autoapprove.PER_TICK + 3)]
        self.setup_auto(*[a_task(ref) for ref in refs])
        with mock.patch.object(tracker, "fetch_task", side_effect=tracker.TrackerError("down")) as fetch:
            self.sched.approve_tasks(100)
            first = [c.args[2] for c in fetch.call_args_list]
            fetch.reset_mock()
            self.sched.approve_tasks(200)
            second = [c.args[2] for c in fetch.call_args_list]
        self.assertEqual((len(first), len(second)), (autoapprove.PER_TICK, autoapprove.PER_TICK))
        self.assertEqual(sorted(second[:2]), sorted(set(refs) - set(first)))

    def test_a_task_created_from_a_proposal_or_a_design_is_never_approved(self):
        self.setup_auto(a_task("1", marker="switchyard-proposal r1/p1"), a_task("2"), a_task("3"),
                        a_task("4", marker="switchyard-child w1/S2"))              # its ref is not in the store yet
        self.r.store.start_run("r1", "ex", "9", asdict_task(), "claude", "/w", "agent/r1", "base")
        [proposal] = self.r.store.add_proposals("r1", [{"title": "t", "kind": "deliver", "brief": "b", "criteria": ["c"]}])
        self.r.store.update_proposal(proposal, task_ref="2")                       # its own approval failed: no row
        self.r.store.start_workflow("w1", "ex", "9", "feature")
        self.r.store.add_child("w1", "S1", [], "hash")
        self.r.store.set_child("w1", "S1", task_ref="3")
        self.go()
        self.assertEqual([self.row(ref) for ref in ("1", "2", "3", "4")], [None, None, None, None])
        # the design's pieces (3, 4) have the design's approval: nothing waits, so nothing is said of them
        self.assertEqual(sorted(self.actions()), [("refuse approve", ref, None, MADE) for ref in ("1", "2")])
        self.assertEqual((self.said("3"), self.said("4")), ([], []))
        self.assertEqual(sorted(self.sched.view()["waiting"]), ["ex/1", "ex/2"])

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
