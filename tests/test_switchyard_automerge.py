"""`auto_merge` (docs/designs/automation.md section 4): the pull request of a reviewed, green run is merged without a click. The runner
tests' fake `claude` and `gh` and the standard `deliver` pipeline: each case starts from a run that every condition holds for, and takes
one away.
Run: python3 -m unittest discover -s tests -p "test_switchyard_automerge.py"
"""
import copy
import dataclasses
import json
import os
import subprocess
import sys
import time
import unittest
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(__file__))

from switchyard.configuration import config, defaults, settings  # noqa: E402
from switchyard.integrations import githost  # noqa: E402
from switchyard.runs import automerge, scheduler  # noqa: E402
from test_switchyard_runner import FAIL, PASS, Base, pipelines  # noqa: E402
from test_switchyard_scheduler import FakeCollector  # noqa: E402

URL = "https://github.com/example/repo/pull/7"
GREEN = [{"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"}]
CLEAN = {"review": {"text": PASS}, "criteria": {"text": PASS}}
TESTS = {"command": ["true"], "sandbox": "none"}
MISSING = object()


class AutoMerge(Base):
    def setUp(self):
        super().setUp()
        self.raw["pipelines"]["deliver"] = copy.deepcopy(defaults.PIPELINES["deliver"])

    def reviewed(self, behavior=CLEAN, auto=True, tests=None, paused=False, title="feat: add a file [L-1]"):
        """A run that ended with a pull request, the scheduler beside it, and `gh` answering that the pull request can be merged."""
        self.behavior(behavior)

        def on(raw):
            raw["projects"][0].update(auto_merge=auto, auto_dispatch=False, **({"tests": tests} if tests else {}))
        self.r = self.make(on)
        self.run_row, self.run_id = self.run_to_end(self.r)
        self.head = self.r.store.step_data(self.run_id, "publish")["head"]
        self.sched = self.scheduler()
        self.sched.write_state(paused=paused, reason="")
        self.title = title
        self.view()

    def scheduler(self):
        return scheduler.Scheduler(self.r.config, self.r, FakeCollector(), gh=self.r.gh)

    def view(self, **changes):
        data = {"url": URL, "title": self.title, "state": "OPEN", "isDraft": False, "headRefName": self.run_row["branch"],
                "headRefOid": self.head, "baseRefName": "main", "mergeStateStatus": "CLEAN", "statusCheckRollup": GREEN,
                "reviewDecision": "", "latestReviews": []}
        data.update(changes)
        with open(os.path.join(self.bin, "view.json"), "w") as f:
            json.dump({k: v for k, v in data.items() if v is not MISSING}, f)

    def tick(self, after=automerge.SETTLE_S + 1):
        """A tick `after` seconds past the newest end of a run: counted from what the store holds, not from the wall clock, which can step back."""
        ended = max(r["ended_at"] for r in self.r.store.runs() if r["ended_at"])
        self.sched.auto_merge.run(ended + after)

    def merges(self):
        return [c["argv"] for c in self.gh_calls() if c["argv"][:2] == ["pr", "merge"]]

    def why(self):
        return self.sched.view()["merge"].get(self.run_id)

    def actions(self):
        return [(e["data"]["action"], e["data"]["reason"]) for e in self.r.store.events(kind="policy_action")]

    def held(self, words, refused=True):
        """Two ticks merge nothing, the card says why, and a refusal is written once."""
        self.tick()
        self.tick()
        self.assertEqual(self.merges(), [])
        self.assertIn(words, self.why() or "")
        self.assertEqual(self.actions(), [("refuse merge", self.why())] if refused else [])

    def set_output(self, name, output):
        seq = next(s["seq"] for s in self.r.store.stages(self.run_id) if s["name"] == name)
        self.r.store.update_stage(self.run_id, seq, output=output)

    # --- the merge -----------------------------------------------------------------------------------------------

    def test_a_reviewed_green_pull_request_is_merged_once_at_its_head_and_never_with_admin(self):
        self.reviewed()
        self.assertEqual(self.run_row["outcome"], "review_ready")
        self.tick()
        self.tick()
        (argv,) = self.merges()
        self.assertEqual(argv[:6], ["pr", "merge", "7", "--squash", "--match-head-commit", self.head])
        self.assertEqual(argv[6:8], ["--subject", "feat: add a file [L-1] (#7)"])
        self.assertNotIn("--admin", argv)
        self.assertEqual([action for action, _ in self.actions()], ["merge"])
        event, opened = self.r.store.events(kind="policy_action")[0], self.r.store.events(kind="pr_created")[0]
        self.assertEqual((event["run_id"], event["task"], event["data"]["ref"]), (self.run_id, opened["task"], "1"))
        self.assertEqual(self.why(), automerge.SENT)

    def test_the_squash_commit_closes_no_issue(self):
        self.reviewed(title="fix: closes #12")
        self.tick()
        (argv,) = self.merges()
        self.assertIn("closes \u200b#12", argv[argv.index("--subject") + 1])

    def test_the_pull_request_body_says_the_setting_may_merge_it(self):
        self.reviewed()
        create = next(c["argv"] for c in self.gh_calls() if c["argv"][:2] == ["pr", "create"])
        body = create[create.index("--body") + 1]
        self.assertIn("auto_merge setting", body)
        self.assertNotIn("merge are yours", body)

    def test_passed_tests_of_the_head_let_it_merge_also_without_checks(self):
        self.reviewed(tests=TESTS)
        self.view(statusCheckRollup=[])
        self.tick()
        self.assertEqual(len(self.merges()), 1)

    def test_a_review_that_requests_changes_holds_it(self):
        self.reviewed()
        self.view(latestReviews=[{"state": "CHANGES_REQUESTED"}])
        self.held("requests changes")

    def test_a_review_decision_that_requests_changes_holds_it(self):
        self.reviewed()
        self.view(reviewDecision="CHANGES_REQUESTED")
        self.held("requests changes")

    def test_skipped_checks_alone_are_not_a_pass_without_tests(self):
        self.reviewed()
        self.view(statusCheckRollup=[dict(GREEN[0], conclusion="SKIPPED")])
        self.held("no check succeeded")

    def test_an_audit_with_a_crossing_holds_it(self):
        self.reviewed()
        self.r.store.event("run_audit", {"reasons": ["x"], "crossing": True}, self.run_id)
        self.held("gate crossing")

    def test_a_head_made_after_the_last_review_holds_it(self):
        self.reviewed()
        real = self.r.store.events

        def earlier(run_id=None, kind=None, **more):
            found = real(run_id, kind, **more)
            if kind != "stage_ended":
                return found
            review = max(s["seq"] for s in self.r.store.stages(self.run_id) if s["name"] == "second_review")
            return [dict(e, data=dict(e["data"], head="0" * 40)) if e["data"]["seq"] == review else e for e in found]
        stages = self.r.store.stages(self.run_id)
        self.assertEqual(stages[-1]["name"], "second_review")
        check = next(s for s in stages if s["name"] == "criteria_check")          # as the verdict of the head, so only the review is older
        verdict_row = (check, self.r.verdict_row(self.r.context(self.run_row)[2], stages)[1])
        with mock.patch.object(self.r.store, "events", earlier), mock.patch.object(self.r, "verdict_row", lambda *a: verdict_row):
            self.held("after the last review")

    # --- the setting and the pause -------------------------------------------------------------------------------

    def saved_while_judged(self, **project):
        """One tick during whose judgement a save changes the project."""
        judge = automerge.AutoMerge.judge

        def judged(merger, run, now):
            found = judge(merger, run, now)
            cfg = dataclasses.replace(self.r.config, projects=tuple(dataclasses.replace(p, **project) for p in self.r.config.projects))
            self.r.reconfigure(cfg)
            self.sched.reconfigure(cfg)
            return found

        with mock.patch.object(automerge.AutoMerge, "judge", judged):
            self.tick()

    def test_nothing_is_merged_when_a_save_turned_it_off_while_it_was_judged(self):
        self.reviewed()
        self.saved_while_judged(auto_merge=False)
        self.assertEqual((self.merges(), self.actions()), ([], []))

    def test_a_save_while_it_was_judged_has_it_judged_again(self):
        self.reviewed()
        self.saved_while_judged(default_branch="release")
        self.assertEqual(self.merges(), [])
        self.assertIn("saved while", self.why())

    def test_a_project_a_save_removed_is_passed_over(self):
        self.reviewed()
        self.r.projects = {}                        # the runner has the new config, the scheduler not yet
        self.tick()
        self.assertEqual(self.merges(), [])
        self.assertIn("no longer in the config", self.why())

    def test_nothing_is_merged_with_the_setting_off(self):
        self.reviewed(auto=False)
        self.tick()
        self.assertEqual((self.merges(), self.actions(), self.sched.view()["enabled"]), ([], [], []))

    def test_the_pause_stops_it(self):
        self.reviewed(paused=True)
        self.tick()
        self.assertEqual((self.merges(), self.actions(), self.sched.view()["enabled"]), ([], [], ["ex"]))
        self.sched.set_paused(False)
        self.tick()
        self.assertEqual(len(self.merges()), 1)

    def test_a_failing_crossing_check_stops_the_merge_of_that_tick(self):
        self.reviewed()
        with mock.patch.object(self.sched, "check_crossings", side_effect=OSError("disk")):
            self.sched.tick(time.time() + 700)
        self.assertEqual(self.merges(), [])
        self.sched.tick(time.time() + 700)
        self.assertEqual(len(self.merges()), 1)

    def test_the_setting_is_off_by_default_guarded_and_needs_the_two_states(self):
        self.assertFalse(config.parse(self.raw).projects[0].auto_merge)
        self.assertTrue(settings.is_guarded(("projects", "ex", "auto_merge")))
        raw = copy.deepcopy(self.raw)
        raw["projects"][0].update(auto_merge=True, auto_dispatch=False)
        del raw["projects"][0]["state_in_review"]
        with self.assertRaisesRegex(config.ConfigError, "auto_merge needs"):
            config.parse(raw)

    # --- the run -------------------------------------------------------------------------------------------------

    def test_a_run_that_is_not_ready_for_review_is_not_merged(self):
        self.reviewed({"review": {"text": FAIL}, "criteria": {"text": FAIL}})
        self.held("the run ended checks_failed")

    def test_a_refusal_is_said_once_also_after_a_restart(self):
        self.reviewed({"review": {"text": FAIL}, "criteria": {"text": FAIL}})
        self.tick()
        self.sched = self.scheduler()
        self.tick()
        self.assertEqual(len(self.actions()), 1)
        self.assertIn("checks_failed", self.why())

    def test_a_failing_line_of_the_last_verdict(self):
        self.reviewed()
        self.set_output("second_review", "AC1: FAIL broken\n## Findings\n")
        self.held("the last verdict has a failing line")

    def test_an_open_finding(self):
        self.reviewed()
        self.set_output("second_review", PASS + "a defect in file.txt\n")
        self.held("open findings")

    def test_an_unverifiable_criterion_is_open(self):
        self.reviewed()
        self.set_output("second_review", "AC1: PASS a\nAC2: UNVERIFIABLE run it\n## Findings\n")
        self.held("open findings")

    def test_a_finding_the_summary_does_not_list_is_open_too(self):
        deliver = pipelines()["deliver"]                   # a second review with no fix stage after it: its findings are in no open item
        deliver["stages"][1]["work"] = "review"
        deliver["stages"].append(dict(deliver["stages"][1], name="late_review"))
        self.raw["pipelines"]["deliver"] = deliver
        self.reviewed({**CLEAN, "review": {"texts": [PASS, "## Findings\na late defect\n"]}})
        self.assertEqual(self.run_row["outcome"], "review_ready")
        self.assertEqual(self.r.open_items(self.r.config.pipelines["deliver"], self.r.store.stages(self.run_id)), [])
        self.held("open findings")

    def two_reviews_then_a_write(self, *after):
        """author, two reviews, a write stage that always runs and so is no fix, a check, then `after`."""
        deliver = pipelines()["deliver"]
        author, review, _, check = deliver["stages"]
        review["work"] = "review"
        check.pop("when")
        deliver["stages"] = [author, review, dict(review, name="late_review"), dict(author, name="polish", asks=False), check, *after]
        self.raw["pipelines"]["deliver"] = deliver

    def test_a_write_stage_that_is_no_fix_settles_no_finding(self):
        self.two_reviews_then_a_write()
        self.reviewed({**CLEAN, "review": {"texts": [PASS + "a defect in file.txt\n", PASS]}})
        self.assertEqual(self.run_row["outcome"], "review_ready")
        self.assertEqual(self.r.open_items(self.r.config.pipelines["deliver"], self.r.store.stages(self.run_id)), [])
        self.held("open findings")

    def test_a_fix_judged_from_a_later_stage_settles_no_earlier_finding(self):
        _, _, fix, check = pipelines()["deliver"]["stages"]
        self.two_reviews_then_a_write(dict(fix, since="final_check"), dict(check, name="last_check", when="after_fix", since="fix"))
        self.reviewed({"review": {"texts": [PASS + "a defect in file.txt\n", PASS]},
                       "criteria": {"texts": ["AC1: FAIL no\nAC2: PASS a\n## Findings\n", PASS]}})
        self.assertEqual(self.run_row["outcome"], "review_ready")
        self.assertEqual([s["status"] for s in self.r.store.stages(self.run_id) if s["name"] == "fix"], ["succeeded"])
        self.assertEqual(self.r.open_items(self.r.config.pipelines["deliver"], self.r.store.stages(self.run_id)), [])
        self.held("open findings")

    def test_a_pipeline_without_the_second_review(self):
        self.raw["pipelines"] = pipelines()
        self.raw["pipelines"]["deliver"]["stages"][1]["work"] = "review"
        self.reviewed()
        self.held("no second review")

    def test_a_run_whose_second_review_did_not_run(self):
        self.reviewed()
        self.r.store.db.execute("DELETE FROM stages WHERE run_id = ? AND name = 'second_review'", (self.run_id,))
        self.held("not every review")

    def test_a_newer_run_of_the_task(self):
        self.reviewed()
        self.r.store.start_run("newer", "ex", "1", {}, "claude", "/w", "agent/newer", "base")
        self.held("a run of the task is active", refused=False)
        self.r.store.end_run("newer", "failed")
        self.tick()
        self.assertEqual(self.merges(), [])
        self.assertIn("a newer run of the task", self.why())

    def test_a_designs_pull_request_is_never_merged(self):
        self.reviewed()
        self.r.store.db.execute("UPDATE runs SET workflow_id = 'w1' WHERE id = ?", (self.run_id,))
        self.held("design's pull request")
        self.assertEqual(self.sched.view()["merge"]["w1"], automerge.DESIGN)          # the design's row on the page reads it here

    def test_a_pull_request_a_workflow_holds_as_its_design_is_never_merged(self):
        self.reviewed()
        self.r.store.db.execute("INSERT INTO workflows (id, project, task_ref, kind, state, design_pr, revisions, created_at)"
                                " VALUES ('w1', 'ex', '9', 'feature', 'awaiting_owner', 7, 0, 0)")
        self.held("design's pull request")

    # --- the tests of the head -----------------------------------------------------------------------------------

    def test_tests_that_did_not_pass(self):
        self.reviewed(tests=TESTS)
        (row,) = self.r.store.tests(self.run_id)
        self.r.store.end_test(self.run_id, row["after_seq"], ["true"], "failed", "none")
        self.held("no passed result for the head commit")

    def test_no_test_row_is_not_a_pass(self):
        self.reviewed(tests=TESTS)
        self.r.store.db.execute("DELETE FROM test_runs")
        self.held("no passed result for the head commit")

    def test_a_passed_row_of_another_commit(self):
        self.reviewed(tests=TESTS)
        self.r.store.end_test(self.run_id, 99, ["true"], "passed", "none")     # the newest row follows a stage whose commit is not known
        self.held("no passed result for the head commit")

    def test_a_verdict_of_another_commit(self):
        self.reviewed()
        done = self.r.store.step_data(self.run_id, "publish")
        self.r.store.done_step(self.run_id, "publish", dict(done, head="0" * 40))
        self.view(headRefOid="0" * 40)
        self.held("the last verdict is not known to be of the head commit")

    # --- the diff ------------------------------------------------------------------------------------------------

    def touching(self, path):
        self.reviewed({**CLEAN, "author": {"touch": [path]}})

    def test_a_diff_that_touches_claude(self):
        self.touching(".claude/agents/x.md")
        self.held(".claude/agents/x.md")

    def test_a_diff_that_touches_a_workflow(self):
        self.touching(".github/workflows/ci.yml")
        self.held(".github/workflows/ci.yml")

    def test_a_diff_that_touches_the_relative_hooks_directory(self):
        self.touching(".githooks/extra")          # the scratch repository's core.hooksPath is .githooks
        self.held(".githooks/extra")

    def test_a_diff_that_touches_the_absolute_hooks_directory(self):
        self.touching("myhooks/pre-commit")
        subprocess.run(["git", "-C", self.repo, "config", "core.hooksPath", os.path.join(self.repo, "myhooks")], check=True)
        self.held("myhooks/pre-commit")

    def test_the_check_that_cannot_run_merges_nothing(self):
        self.reviewed()
        for name in ("fetch_origin", "configured_hooks_dir", "merge_base", "paths_between"):
            with self.subTest(name), mock.patch.object(githost, name, side_effect=githost.GitHostError("boom")):
                self.tick()
                self.assertEqual((self.merges(), self.why()), ([], automerge.NO_DIFF_CHECK))

    def test_an_unset_hooks_path_merges_nothing(self):
        self.reviewed()
        subprocess.run(["git", "-C", self.repo, "config", "--unset", "core.hooksPath"], check=True)
        self.held("core.hooksPath is not set")

    def test_the_protected_paths(self):
        paths = [".claude/a", ".GitHub/b", ".githooks/c", "tools/hooks/d", "src/.github.py", "src/.claude/e", ".claude"]
        fixed = [".claude/a", ".GitHub/b", ".claude"]
        for hooks, more in ((".githooks", [".githooks/c"]), ("./tools/hooks/", ["tools/hooks/d"]),
                            (os.path.join(self.repo, "tools", "hooks"), ["tools/hooks/d"]), ("/somewhere/else", []), ("../other", [])):
            with self.subTest(hooks):
                self.assertEqual(sorted(automerge.protected(paths, self.repo, hooks)), sorted(fixed + more))
        self.assertEqual(automerge.protected(paths, self.repo, "."), paths)
        os.symlink("tools/hooks", os.path.join(self.repo, "linked"))
        self.assertIn("tools/hooks/d", automerge.protected(paths, self.repo, "linked"))
        self.assertEqual(automerge.protected(["linked"], self.repo, "linked"), ["linked"])

    # --- what GitHub says ----------------------------------------------------------------------------------------

    def test_it_waits_ten_minutes_after_the_push(self):
        self.reviewed()
        self.tick(after=automerge.SETTLE_S - 30)
        self.assertEqual((self.merges(), self.actions()), ([], []))
        self.assertIn("10 minutes after the push", self.why())
        self.tick()
        self.assertEqual(len(self.merges()), 1)

    def test_what_the_pull_request_says_holds_the_merge(self):
        self.reviewed()
        bad = [{"__typename": "CheckRun", "name": "lint", "status": "COMPLETED", "conclusion": "FAILURE"}]
        running = [{"__typename": "CheckRun", "name": "slow", "status": "IN_PROGRESS", "conclusion": ""}]
        cases = [({"headRefOid": "0" * 40}, "head is not the commit"), ({"statusCheckRollup": GREEN + bad}, "a check fails: lint"),
                 ({"statusCheckRollup": running}, "checks are pending"), ({"statusCheckRollup": []}, "no checks and the project has no tests"),
                 ({"statusCheckRollup": None}, "no checks and the project has no tests"), ({"statusCheckRollup": MISSING}, automerge.UNREADABLE),
                 ({"statusCheckRollup": "?"}, automerge.UNREADABLE), ({"mergeStateStatus": MISSING}, automerge.UNREADABLE),
                 ({"mergeStateStatus": None}, automerge.UNREADABLE), ({"isDraft": MISSING}, automerge.UNREADABLE),
                 *[({"mergeStateStatus": s}, f"merge state {s}") for s in ("BLOCKED", "BEHIND", "DIRTY", "UNSTABLE", "HAS_HOOKS", "UNKNOWN", "NEW")],
                 ({"isDraft": True}, "draft"), ({"baseRefName": "release"}, "does not merge into main"), ({"state": "CLOSED"}, "not open"),
                 ({"url": URL + "0"}, "not the run's"), ({"headRefName": "other"}, "not the run's")]
        for changes, words in cases:
            with self.subTest(changes=list(changes), words=words):
                self.view(**changes)
                self.tick()
                self.assertEqual(self.merges(), [])
                self.assertIn(words, self.why())

    def test_an_answer_that_is_not_json_is_not_a_pass(self):
        self.reviewed()
        with open(os.path.join(self.bin, "view.json"), "w") as f:
            f.write("not json")
        self.held(automerge.UNREADABLE, refused=False)
        self.assertEqual([e["data"]["what"] for e in self.r.store.events(kind="git_error")], ["auto merge: pull request"])

    def test_a_merge_gh_refuses_is_said_once_and_sent_again_ever_later(self):
        self.reviewed()
        path = os.path.join(self.bin, "merge-error.txt")
        with open(path, "w") as f:
            f.write("Pull request is not mergeable")
        start, wait = automerge.SETTLE_S + 1, automerge.RETRY_S
        # (seconds after the first send, merges sent by then): the wait doubles after each failure
        for after, sent in ((0, 1), (60, 1), (wait - 30, 1), (wait + 30, 2), (2 * wait, 2), (3 * wait + 60, 3)):
            with self.subTest(after=after):
                self.tick(after=start + after)
                self.assertEqual((len(self.merges()), self.why()), (sent, automerge.NOT_TAKEN))
        self.assertEqual(self.actions(), [("refuse merge", automerge.NOT_TAKEN)])
        os.remove(path)
        self.tick(after=start + automerge.RETRY_MAX_S)
        self.assertEqual([action for action, _ in self.actions()], ["refuse merge", "merge"])

    # --- more than one run waits ---------------------------------------------------------------------------------

    def second(self):
        """A second run that every condition holds for, of task 2: (its row, its head)."""
        row, run_id = self.run_to_end(self.r, "2")
        return row, self.r.store.step_data(run_id, "publish")["head"]

    def one_fails_and_the_other_is_merged(self, patch):
        """`patch(see_second)` makes the check of the run judged first raise, after `see_second` made `gh` answer for the other run."""
        self.reviewed()
        other = self.second()
        rows = {self.run_id: (self.run_row, self.head)}
        rows[other[0]["id"]] = other
        first, then = [r["id"] for r in self.sched.awaiting_runs(time.time())[1]]
        self.view(headRefName=rows[first][0]["branch"], headRefOid=rows[first][1])

        def see_second():
            self.view(headRefName=rows[then][0]["branch"], headRefOid=rows[then][1])
        with patch(see_second):
            self.tick()
        (argv,) = self.merges()
        self.assertEqual(argv[argv.index("--match-head-commit") + 1], rows[then][1])
        self.assertEqual(self.sched.view()["merge"][first], "the check of this pull request failed: see the events")
        self.assertEqual([e["run_id"] for e in self.r.store.events(kind="policy_action")], [then])
        self.assertEqual([e["data"]["where"] for e in self.r.store.events(kind="background_error")], ["scheduler.auto_merge"])

    def test_a_bug_in_the_judgement_of_one_run_merges_nothing_of_it_and_the_other_gets_its_turn(self):
        real, calls = githost.pr_view, []

        def patch(see_second):
            def view(*args, **kwargs):
                calls.append(1)
                if len(calls) == 1:
                    see_second()
                    raise RuntimeError("bug")
                return real(*args, **kwargs)
            return mock.patch.object(githost, "pr_view", view)
        self.one_fails_and_the_other_is_merged(patch)

    def test_a_crossing_check_that_raises_right_before_a_merge_holds_it_and_the_other_gets_its_turn(self):
        calls = []

        def patch(see_second):
            def crossings():
                calls.append(1)
                if len(calls) == 1:
                    see_second()
                    raise OSError("disk")
            return mock.patch.object(self.sched, "check_crossings", crossings)
        self.one_fails_and_the_other_is_merged(patch)

    def waiting_runs(self, count, act):
        """`count` waiting runs and `act` in the place of their judgement: the loop of `AutoMerge.run` alone."""
        self.reviewed()
        rows = [{"id": str(n), "project": "ex", "task_ref": str(n), "workflow_id": None, "plan_id": None} for n in range(count)]
        for patch in (mock.patch.object(self.sched, "awaiting_runs", return_value=([], rows)),
                      mock.patch.object(automerge.AutoMerge, "act", act)):
            patch.start()
            self.addCleanup(patch.stop)

    def test_a_tick_judges_a_few_runs_the_least_recently_judged_first(self):
        judged = []
        self.waiting_runs(automerge.PER_TICK + 2, lambda auto, run, now: judged.append(run["id"]) or "held")
        self.tick()
        self.assertEqual(judged, ["0", "1", "2", "3", "4"])
        judged.clear()
        self.tick(after=automerge.SETTLE_S + 61)
        self.assertEqual(judged, ["5", "6", "0", "1", "2"])

    def test_a_pause_between_two_runs_of_a_tick_stops_the_rest(self):
        judged = []

        def act(auto, run, now):
            judged.append(run["id"])
            self.sched.set_paused(True)
            return "held"
        self.waiting_runs(2, act)
        self.tick()
        self.assertEqual(judged, ["0"])

    # --- right before the merge ----------------------------------------------------------------------------------

    def test_what_happens_between_the_judgement_and_the_merge_holds_it(self):
        judge = automerge.AutoMerge.judge
        def start():
            self.r.store.start_run("newer", "ex", "1", {}, "claude", "/w", "agent/newer", "base")

        def start_and_end():
            start()
            self.r.store.end_run("newer", "failed")
        cases = [("a crossing", lambda: self.r.store.event("run_audit", {"crossing": True, "reasons": ["pushed main"]}, self.run_id)),
                 ("a pause", lambda: self.sched.set_paused(True)), ("an active run", start), ("an ended run", start_and_end)]
        self.reviewed()
        for name, happens in cases:
            reached = []

            def judged(auto, run, now, happens=happens, reached=reached):
                out = judge(auto, run, now)
                happens()
                reached.append(True)
                return out
            self.sched.write_state(paused=False, reason="")
            with self.subTest(name), mock.patch.object(automerge.AutoMerge, "judge", judged):
                self.tick()
                self.assertEqual((reached, self.merges()), ([True], []))
            self.r.store.db.execute("DELETE FROM runs WHERE id = 'newer'")
            self.r.store.db.execute("DELETE FROM events WHERE kind = 'run_audit' AND data LIKE '%pushed main%'")     # it would hold the next case
        self.sched.write_state(paused=False, reason="")
        self.tick()
        self.assertEqual(len(self.merges()), 1)

    def test_pause_does_not_wait_for_the_reads_or_for_a_sent_merge(self):
        self.reviewed()
        held = []

        def unlocked(real):
            def call(*args, **kwargs):
                held.append(self.sched.lock.locked())
                return real(*args, **kwargs)
            return call
        with mock.patch.object(githost, "fetch_origin", unlocked(githost.fetch_origin)), \
                mock.patch.object(githost, "pr_view", unlocked(githost.pr_view)), \
                mock.patch.object(githost, "finish_merge", unlocked(githost.finish_merge)):
            self.tick()
        self.assertEqual((held, len(self.merges())), ([False, False, False], 1))

    # --- a merge that was not recorded when it was sent ----------------------------------------------------------

    def merged_on_main(self, body):
        """What GitHub does with a squash merge: a commit on the remote's main, and the observer sees the pull request merged."""
        def git(*args):
            return subprocess.run(["git", "-C", self.remote, "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                                  capture_output=True, text=True, check=True).stdout.strip()
        commit = git("commit-tree", "refs/heads/main^{tree}", "-p", "refs/heads/main", "-m", "feat: add a file (#7)", "-m", body)
        git("update-ref", "refs/heads/main", commit)
        self.r.store.event("pr_closed", {"state": "MERGED", "at": "2026-01-01T00:00:00Z", "base": "main"}, self.run_id)

    def test_a_merge_that_gh_did_not_report_is_recorded_once_it_is_seen(self):
        self.reviewed()
        finish = githost.finish_merge

        def lost(proc):                 # gh ran, and its answer did not arrive
            finish(proc)
            raise githost.GitHostError("timed out")
        with mock.patch.object(githost, "finish_merge", lost):
            self.tick()
        (argv,) = self.merges()
        self.assertEqual([action for action, _ in self.actions()], ["refuse merge"])
        self.merged_on_main(argv[argv.index("--body") + 1])
        self.sched.write_state(paused=True, reason="")          # it records, and merges nothing
        self.sched.auto_merge = automerge.AutoMerge(self.sched)          # as after a restart
        self.tick()
        self.tick()
        self.assertEqual([action for action, _ in self.actions()], ["refuse merge", "merge"])

    def test_a_read_that_fails_leaves_the_merge_to_be_recorded_at_a_later_tick(self):
        self.reviewed(paused=True)
        self.merged_on_main(f"{automerge.MARK}{self.run_id}).")
        for name in ("fetch_origin", "messages_holding"):
            with self.subTest(name), mock.patch.object(githost, name, side_effect=githost.GitHostError("boom")):
                self.tick()
                self.assertEqual((self.actions(), self.run_id in self.sched.auto_merge.looked), ([], False))
        self.assertIn("auto merge: record a merge", [e["data"]["what"] for e in self.r.store.events(kind="git_error")])
        self.tick()
        self.assertEqual([action for action, _ in self.actions()], ["merge"])

    def test_a_merge_by_the_owner_is_not_recorded_as_one_of_auto_merge(self):
        self.reviewed(paused=True)
        self.merged_on_main("merged by hand")
        self.tick()
        self.assertEqual(self.actions(), [])


if __name__ == "__main__":
    unittest.main()
