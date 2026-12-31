"""`auto_done` (docs/designs/automation.md section 5): a merged task is moved to `state_done` without a click. The runner tests' `local`
tracker and fake `gh`, with rows written as the observer and the runner write them.
Run: python3 -m unittest discover -s tests -p "test_switchyard_autodone.py"
"""
import json
import os
import sys
import time
import unittest
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(__file__))

from switchyard.configuration import settings  # noqa: E402
from switchyard.integrations import githost, tracker  # noqa: E402
from switchyard.core import credentials  # noqa: E402
from switchyard.runs import autodone, scheduler  # noqa: E402
from test_switchyard_runner import Base, asdict_task  # noqa: E402
from test_switchyard_scheduler import FakeCollector  # noqa: E402

MERGED = {"number": 7, "state": "MERGED", "mergedAt": "2026-01-02T00:00:00Z", "closedAt": "2026-01-02T00:00:00Z", "baseRefName": "main"}
SAID = "Marked done by the project's auto_done setting, not by the owner: PR #7 merged."


class AutoDone(Base):
    def on(self, raw, auto=True):
        raw["projects"][0].update(state_done="Shipped", auto_done=auto, auto_dispatch=False)

    def setup_auto(self, auto=True, paused=False, prs=None):
        self.r = self.make(lambda raw: self.on(raw, auto))
        os.makedirs(self.r.config.server.state_dir, exist_ok=True)
        self.prs([MERGED] if prs is None else prs)
        self.sched = self.scheduler(self.r)
        self.sched.write_state(paused=paused, reason="")
        self.sched.auto_done.ensure()
        return self.r

    def scheduler(self, r):
        return scheduler.Scheduler(r.config, r, FakeCollector(), gh=r.gh)

    def prs(self, prs):
        with open(os.path.join(self.bin, "prs.json"), "w") as f:
            json.dump(prs, f)

    def ended(self, run_id, ref="1", **kw):
        snapshot = dict(asdict_task(), ref=ref, key="L-" + ref)
        self.r.store.start_run(run_id, "ex", ref, snapshot, "claude", "/w", "agent/" + run_id, "base", **kw)
        self.r.store.event("pr_created", {"url": "https://github.com/example/repo/pull/7"}, run_id)
        self.r.store.end_run(run_id, "review_ready")

    def seen(self, run_id, base="main"):
        self.r.store.event("pr_closed", {"state": "MERGED", "at": "x", "base": base}, run_id)

    def move(self):
        self.sched.auto_done.run(time.time())

    def said(self, ref="1"):
        return [c for c in self.comments(ref) if "auto_done" in c]

    def actions(self):
        return [e["data"] for e in self.r.store.events(kind="policy_action")]

    def reopen(self, ref="1"):
        self.move_by_hand("Todo", ref)

    def move_by_hand(self, state, ref="1"):
        data = self.tracker_data()
        next(t for t in data["tasks"] if t["ref"] == ref)["state"] = state
        with open(self.tracker_file, "w") as f:
            json.dump(data, f)

    def restart(self):
        self.sched = self.scheduler(self.r)
        self.sched.auto_done.ensure()

    def state_file(self):
        return os.path.join(self.r.config.server.state_dir, "auto_done.json")

    def test_two_merged_pull_requests_of_a_branch_are_both_acted_on_once(self):
        both = [MERGED, dict(MERGED, number=9)]
        self.setup_auto(prs=both)
        self.ended("r1")
        self.seen("r1")
        self.move()
        self.assertEqual(self.said(), ["Marked done by the project's auto_done setting, not by the owner: PR #7, #9 merged."])
        self.reopen()
        self.prs(both[::-1])            # `gh` may list them in any order
        self.seen("r1")
        self.move()
        self.assertEqual((self.task_state("1"), len(self.actions())), ("Todo", 1))

    def test_the_owners_click_covers_every_merged_pull_request_of_the_branch(self):
        both = [MERGED, dict(MERGED, number=9)]
        self.setup_auto(prs=both)
        self.ended("r1")
        self.assertEqual(self.r.mark_done("ex", "1")["pr"], 7)
        self.reopen()
        self.prs(both[::-1])
        self.seen("r1")
        self.move()
        self.assertEqual((self.task_state("1"), self.actions()), ("Todo", []))

    def test_the_assistants_mark_done_covers_the_merge_as_the_owners_does(self):
        self.setup_auto()
        self.ended("r1")
        self.assertEqual(self.r.mark_done("ex", "1", by="assistant")["pr"], 7)
        self.reopen()
        self.seen("r1")
        self.move()
        self.assertEqual((self.task_state("1"), [a["by"] for a in self.actions()]), ("Todo", ["assistant"]))

    def test_a_task_closed_by_hand_gets_no_word_and_stays_open_when_reopened(self):
        self.setup_auto()
        self.ended("r1")
        self.seen("r1")
        self.move_by_hand("Shipped")
        self.move()
        self.assertEqual((self.said(), self.actions()), ([], []))
        self.reopen()
        self.seen("r1")
        self.move()
        self.assertEqual((self.task_state("1"), self.actions()), ("Todo", []))

    def test_a_state_file_that_cannot_be_written_costs_neither_the_event_nor_the_comment(self):
        self.setup_auto()
        self.ended("r1")
        self.seen("r1")
        with mock.patch.object(credentials, "write_private", side_effect=OSError("disk full")):
            self.move()
            self.assertEqual((self.task_state("1"), self.said(), len(self.actions())), ("Shipped", [SAID], 1))
            self.reopen()
            self.move()
        self.assertEqual((self.task_state("1"), self.said(), len(self.actions())), ("Todo", [SAID], 1))
        self.sched.auto_done.ensure()           # written now
        self.restart()
        self.seen("r1")
        self.move()
        self.assertEqual((self.task_state("1"), self.said()), ("Todo", [SAID]))

    def test_a_comment_the_tracker_did_not_take_is_posted_later(self):
        self.setup_auto()
        self.ended("r1")
        self.seen("r1")
        with mock.patch.object(tracker, "comment", side_effect=tracker.TrackerError("boom")):
            self.move()
            self.move()
        self.assertEqual((self.task_state("1"), self.said(), len(self.actions())), ("Shipped", [], 1))
        self.assertEqual([e["data"]["what"] for e in self.r.store.events(kind="tracker_error")], ["auto done"])
        self.restart()
        self.move()
        self.move()
        self.assertEqual((self.said(), len(self.actions())), ([SAID], 1))

    def test_a_state_file_that_cannot_be_read_is_left_as_it_is(self):
        self.setup_auto()
        self.ended("r1")
        self.seen("r1")
        with mock.patch.object(autodone, "open", side_effect=PermissionError("no"), create=True):
            self.sched.auto_done.ensure()
            self.move()
        self.assertEqual(self.task_state("1"), "Todo")
        self.sched.auto_done.ensure()
        self.move()
        self.assertEqual(self.task_state("1"), "Shipped")

    def test_the_scheduler_starts_when_the_state_file_cannot_be_written(self):
        self.setup_auto()
        os.remove(self.state_file())
        with mock.patch.object(credentials, "write_private", side_effect=OSError("disk full")):
            self.sched.auto_done.ensure()
        self.assertFalse(os.path.exists(self.state_file()))

    def test_an_answered_pull_request_is_not_refused_when_its_merge_is_recorded_again(self):
        self.setup_auto()
        self.ended("r1")
        self.seen("r1")
        self.move()
        self.reopen()
        self.ended("r2")
        self.seen("r1")
        self.move()
        self.assertEqual((self.task_state("1"), self.said(), len(self.actions())), ("Todo", [SAID], 1))

    def test_the_owners_click_on_a_closed_task_says_so_also_when_gh_fails(self):
        self.setup_auto()
        self.ended("r1")
        self.move_by_hand("Shipped")
        with mock.patch.object(githost, "prs_of_branch", side_effect=githost.GitHostError("logged out")):
            self.assertEqual(self.r.mark_done("ex", "1")["code"], 409)

    def test_a_malformed_state_file_starts_again_from_now(self):
        self.setup_auto()
        self.ended("r1")
        self.seen("r1")
        with open(self.state_file(), "w") as f:
            f.write("{")
        self.restart()
        self.move()
        self.assertEqual(self.task_state("1"), "Todo")
        self.seen("r1")
        self.move()
        self.assertEqual(self.task_state("1"), "Shipped")

    def test_the_page_lists_a_project_with_only_auto_done_so_it_can_be_resumed(self):
        self.setup_auto()
        self.assertEqual(self.sched.view()["enabled"], ["ex"])
        self.setup_auto(auto=False)
        self.assertEqual(self.sched.view()["enabled"], [])

    def test_a_merge_the_observer_records_marks_the_task_done_in_the_same_tick(self):
        self.setup_auto()
        self.ended("r1")
        self.sched.tick(time.time())
        self.assertEqual(self.task_state("1"), "Shipped")
        self.assertEqual(self.said(), [SAID])
        self.assertEqual(self.actions(), [{"action": "mark done", "ref": "1", "run_id": "r1", "reason": "PR #7 merged"}])
        self.assertEqual(self.r.store.events(kind="owner_action")[-1:], [])

    def test_it_is_a_guarded_setting(self):
        self.assertTrue(settings.is_guarded(("projects", "ex", "auto_done")))

    def test_nothing_is_moved_with_the_setting_off(self):
        self.setup_auto(auto=False)
        self.ended("r1")
        self.seen("r1")
        self.move()
        self.assertEqual((self.task_state("1"), self.actions()), ("Todo", []))

    def test_nothing_is_moved_while_paused_and_the_merge_waits_for_the_resume(self):
        self.setup_auto(paused=True)
        self.ended("r1")
        self.seen("r1")
        self.move()
        self.assertEqual(self.task_state("1"), "Todo")
        self.sched.set_paused(False)
        self.move()
        self.assertEqual(self.task_state("1"), "Shipped")

    def test_a_merge_recorded_before_the_setting_was_on_is_left_alone_also_after_a_restart(self):
        r = self.make(lambda raw: self.on(raw, False))
        os.makedirs(r.config.server.state_dir, exist_ok=True)
        self.r = r
        self.prs([MERGED])
        self.ended("r1")
        self.seen("r1")
        for _ in range(2):              # the first start with the setting on, then another restart
            r.config = self.make(self.on).config
            r.projects = {p.id: p for p in r.config.projects}
            self.sched = self.scheduler(r)
            self.sched.write_state(paused=False, reason="")
            self.sched.auto_done.ensure()
            self.move()
            self.assertEqual(self.task_state("1"), "Todo")

    def test_a_merge_recorded_while_on_is_acted_on_after_a_restart(self):
        self.setup_auto()
        self.ended("r1")
        self.seen("r1")
        self.sched = self.scheduler(self.r)
        self.sched.auto_done.ensure()
        self.move()
        self.assertEqual(self.task_state("1"), "Shipped")

    def test_turning_it_off_and_on_again_starts_from_then(self):
        self.setup_auto()
        on = self.r.config
        self.r.config = self.make(lambda raw: self.on(raw, False)).config
        self.scheduler(self.r).auto_done.ensure()
        self.ended("r1")
        self.seen("r1")
        self.r.config = on
        self.sched = self.scheduler(self.r)
        self.sched.auto_done.ensure()
        self.move()
        self.assertEqual(self.task_state("1"), "Todo")

    def test_a_reopened_task_is_not_closed_again_by_the_same_merge(self):
        self.setup_auto()
        self.ended("r1")
        self.seen("r1")
        self.move()
        self.reopen()
        self.move()
        self.seen("r1")                 # the same pull request, recorded again
        self.move()
        self.assertEqual((self.task_state("1"), self.said(), len(self.actions())), ("Todo", [SAID], 1))

    def test_a_task_the_owner_marked_done_and_reopened_stays_open(self):
        self.setup_auto()
        self.ended("r1")
        self.seen("r1")
        self.assertEqual(self.r.mark_done("ex", "1")["pr"], 7)
        self.reopen()
        self.move()
        self.seen("r1")
        self.move()
        self.assertEqual((self.task_state("1"), self.actions()), ("Todo", []))

    def test_a_tracker_or_gh_failure_is_tried_again_and_not_recorded_at_every_tick(self):
        cases = [(tracker, "fetch_task", tracker.TrackerError, "tracker_error"), (githost, "prs_of_branch", githost.GitHostError, "git_error"),
                 (tracker, "set_state", tracker.TrackerError, "tracker_error")]
        for n, (module, name, error, kind) in enumerate(cases):
            with self.subTest(name):
                if n:           # each case starts over: a new store, and no answer of the case before
                    os.remove(os.path.join(self.r.config.server.state_dir, "auto_done.json"))
                self.reopen()
                self.setup_auto()
                self.ended(f"f{n}")
                self.seen(f"f{n}")
                with mock.patch.object(module, name, side_effect=error("boom")):
                    self.move()
                    self.move()
                self.assertEqual([e["data"]["what"] for e in self.r.store.events(kind=kind)], ["auto done"])
                self.assertEqual((self.task_state("1"), self.actions()), ("Todo", []))
                self.move()
                self.assertEqual(self.task_state("1"), "Shipped")

    def test_a_refusal_says_why_on_the_task_once(self):
        self.setup_auto(prs=[dict(MERGED, baseRefName="elsewhere")])
        self.ended("r1")
        self.seen("r1")
        self.move()
        self.move()
        why = "no pull request of the branch is merged into main"
        self.assertEqual(self.said(), [f"Not marked done by the project's auto_done setting: {why}."])
        self.assertEqual(self.actions(), [{"action": "refuse mark done", "ref": "1", "run_id": "r1", "reason": why}])
        self.assertEqual(self.task_state("1"), "Todo")

    def test_a_newer_run_that_was_not_part_of_the_merge_is_a_refusal(self):
        self.setup_auto()
        self.ended("r1")
        self.ended("r2")
        self.seen("r1")
        self.move()
        self.assertEqual((self.task_state("1"), [a["action"] for a in self.actions()]), ("Todo", ["refuse mark done"]))

    def design(self, pieces):
        """A workflow of task 1 with a merged design and the pieces `pieces`: {plan id: (task ref, whether its merge is recorded)}."""
        self.r.store.start_workflow("w", "ex", "1", "design")
        self.ended("design", workflow_id="w")
        self.seen("design")
        for plan_id, (ref, merged) in pieces.items():
            self.r.store.add_child("w", plan_id, [], "hash")
            self.r.store.set_child("w", plan_id, task_ref=ref, task_key="L-" + ref)
            self.ended(plan_id, ref, workflow_id="w", plan_id=plan_id)
            if merged:
                self.seen(plan_id)

    def test_the_designs_own_pull_request_never_marks_the_parent_and_a_ready_workflow_does(self):
        self.setup_auto()
        self.design({"S1": ("2", True)})
        self.r.store.transition("w", "implementing", "switchyard", "approved", expect="designing")
        self.move()
        self.assertEqual((self.task_state("1"), self.task_state("2")), ("Todo", "Shipped"))
        self.r.store.transition("w", "ready", "switchyard", "all ready", expect="implementing")
        self.move()
        self.move()
        self.assertEqual(self.task_state("1"), "Shipped")
        self.assertEqual(self.said("1"), ["Marked done by the project's auto_done setting, not by the owner: "
                                          "every piece of its design is merged (PR #7)."])
        self.assertEqual([e["task"] for e in self.r.store.events(kind="policy_action")], ["L-2", "L-1"])     # each filed with its own task

    def test_a_parent_with_an_active_run_waits_for_its_end(self):
        self.setup_auto()
        self.design({"S1": ("2", True)})
        self.r.store.transition("w", "ready", "switchyard", "all ready", expect="designing")
        self.r.store.start_run("again", "ex", "1", asdict_task(), "claude", "/w", "agent/again", "base")
        self.move()
        self.assertEqual((self.task_state("1"), self.said("1")), ("Todo", []))
        self.r.store.end_run("again", "failed")
        self.move()
        self.assertEqual(self.task_state("1"), "Shipped")

    def test_a_ready_workflow_with_an_unmerged_piece_leaves_the_parent(self):
        self.setup_auto()
        self.design({"S1": ("2", True), "S2": ("3", False)})
        self.r.store.transition("w", "ready", "switchyard", "all ready", expect="designing")
        self.move()
        self.assertEqual((self.task_state("1"), self.task_state("2"), self.task_state("3")), ("Todo", "Shipped", "Todo"))


if __name__ == "__main__":
    unittest.main()
