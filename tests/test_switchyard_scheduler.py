"""P3 (design workflow.md section 5D): the scheduler, against a real store and a fake runner and collector.
Run: python3 -m unittest discover -s tests -p "test_switchyard_scheduler.py"
"""
import copy
import dataclasses
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(__file__))

from switchyard.configuration import config
from switchyard.integrations import githost
from switchyard.runs import collector, records, scheduler, store  # noqa: E402
from test_switchyard_runs import raw_config  # noqa: E402

NOW = 1_000_000


class FakeCollector:
    def __init__(self):
        self.cond = threading.Condition()
        self.tasks = {"ex": []}
        self.refreshed_at = {"tasks": 10 ** 9}

    def base_state(self):
        return {"tasks": copy.deepcopy(self.tasks)}


class FakeRunner:
    def __init__(self, cfg, st):
        self.config, self.store, self.projects = cfg, st, {p.id: p for p in cfg.projects}
        self.active, self.restarting, self.gh = {}, False, "gh"
        self.calls, self.answers = [], {}

    def slots_used(self):
        return len(self.active)

    def waiting_run(self, run_id):
        return None

    def dispatch(self, project_id, task_ref, wait=False, trigger="owner", quiet=False):
        self.calls.append((project_id, task_ref, trigger, quiet))
        answer = self.answers.get(task_ref, {"run_id": f"run-{task_ref}" + ("" if not self.store.runs_of(project_id, task_ref) else f"-{len(self.calls)}")})
        if "run_id" in answer:
            self.store.start_run(answer["run_id"], project_id, task_ref, {}, "claude", "/w", f"b-{task_ref}", "base", trigger)
        return answer


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.now = NOW
        self.make()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def make(self, limits=None, mutate=None):
        raw = raw_config(self.dir)
        raw["server"] = {"state_dir": os.path.join(self.dir, "state")}
        raw["limits"].update(limits or {})
        if mutate:
            mutate(raw)
        os.makedirs(raw["server"]["state_dir"], exist_ok=True)
        self.cfg = config.parse(raw)
        if getattr(self, "store", None):
            self.store.close()
        self.store = store.Store(os.path.join(self.dir, "s.sqlite3"), clock=lambda: self.now)
        self.collector = FakeCollector()
        self.runner = FakeRunner(self.cfg, self.store)
        self.sched = scheduler.Scheduler(self.cfg, self.runner, self.collector, clock=lambda: self.now)

    def ready(self, *refs):
        self.collector.tasks["ex"] = [{"ref": r, "ready": True} for r in refs]

    def resume(self):
        self.sched.write_state(paused=False, reason="")

    def tick(self, advance=0):
        self.now += advance
        self.sched.tick(self.now)


class Dispatch(Base):
    def test_it_starts_paused_and_dispatches_nothing_until_resumed(self):
        self.ready("1")
        self.tick()
        self.assertEqual(self.runner.calls, [])
        self.assertTrue(self.sched.view()["paused"])
        self.sched.set_paused(False)
        self.tick()
        self.assertEqual(self.runner.calls, [("ex", "1", "auto", True)])

    def test_a_malformed_state_file_means_paused(self):
        self.resume()
        for text in ("not json", json.dumps({"paused": "no"}), json.dumps([1]), ""):
            with self.subTest(text=text):
                with open(os.path.join(self.cfg.server.state_dir, scheduler.FILE), "w") as f:
                    f.write(text)
                self.assertTrue(self.sched.read_state()["paused"])

    def test_nothing_starts_while_a_restart_waits_for_the_active_runs(self):
        waiting = [True]
        self.sched.restart_waiting = lambda: waiting[0]
        self.ready("1")
        self.resume()
        self.tick()
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.sched.held(self.now)[0], "restarting")
        waiting[0] = False
        self.tick()
        self.assertEqual(self.runner.calls, [("ex", "1", "auto", True)])

    def test_a_saved_config_changes_which_projects_are_dispatched(self):
        self.ready("1")
        self.resume()
        self.sched.reconfigure(dataclasses.replace(self.cfg, projects=tuple(dataclasses.replace(p, auto_dispatch=False) for p in self.cfg.projects)))
        self.tick()
        self.assertEqual(self.runner.calls, [])
        self.sched.reconfigure(self.cfg)
        self.tick()
        self.assertEqual(self.runner.calls, [("ex", "1", "auto", True)])

    def saved(self, **project):
        self.sched.reconfigure(dataclasses.replace(self.cfg, projects=tuple(dataclasses.replace(p, **project) for p in self.cfg.projects)))

    def test_a_saved_config_turns_each_unattended_setting_on_and_off(self):
        duties = (self.sched.auto_done, self.sched.auto_approve, self.sched.auto_merge)
        for on in (True, False):
            with self.subTest(on=on):
                self.saved(auto_done=on, auto_approve=on, auto_merge=on, trust_tracker=on)
                self.assertEqual([duty.enabled for duty in duties], [["ex"] if on else []] * 3)
                self.assertEqual(self.sched.auto_approve.vouched, {"ex"} if on else set())

    def test_a_task_listed_before_a_save_turned_auto_approve_off_is_not_approved(self):
        self.resume()
        self.saved(auto_approve=True)

        def listed():
            self.saved(auto_approve=False)
            return [("ex", "1")], {}

        with mock.patch.object(self.sched.auto_approve, "candidates", listed), mock.patch.object(self.sched.auto_approve, "act") as act:
            self.sched.auto_approve.run(self.now)
        act.assert_not_called()

    def test_a_task_listed_before_a_save_turned_auto_done_off_is_not_marked(self):
        self.resume()
        self.saved(auto_done=True)

        def listed(data):
            self.saved(auto_done=False)
            return [(("ex", "1"), 1, [], None)]

        with mock.patch.object(self.sched.auto_done, "read", return_value={"ex": {"since": 0, "done": {}}}), \
                mock.patch.object(self.sched.auto_done, "candidates", listed), mock.patch.object(self.sched.auto_done, "act") as act:
            self.sched.auto_done.run(self.now)
        act.assert_not_called()

    def test_the_run_is_recorded_as_started_by_the_scheduler(self):
        self.ready("1")
        self.resume()
        self.tick()
        started = self.store.events(kind="run_started")
        self.assertEqual(started[0]["data"]["trigger"], "auto")

    def test_a_project_without_auto_dispatch_is_left_alone(self):
        self.make(mutate=lambda raw: raw["projects"][0].update(auto_dispatch=False))
        self.ready("1")
        self.resume()
        self.tick()
        self.assertEqual(self.runner.calls, [])

    def test_a_task_that_has_run_waits_until_it_has_left_the_ready_state(self):
        self.ready("1")
        self.resume()
        self.tick()
        self.store.end_run("run-1", "review_ready")
        self.tick(100)
        self.assertEqual(len(self.runner.calls), 1)                      # still ready: the guard holds it
        self.assertEqual(self.sched.view()["waiting"]["ex/1"]["gate"], "loop")
        self.ready()                                                     # the owner moved it out
        self.tick(100)
        self.assertEqual(len(self.store.events(kind="task_rearmed")), 1)
        self.ready("1")
        self.tick(100)
        self.assertEqual(len(self.runner.calls), 2)

    def test_a_task_list_read_before_the_run_ended_does_not_rearm_it(self):
        self.ready("1")
        self.resume()
        self.tick()
        self.store.end_run("run-1", "review_ready")
        self.collector.refreshed_at["tasks"] = self.now - 5           # read while the run was still going: it showed the task in progress
        self.ready()
        self.tick(100)
        self.assertEqual(self.store.events(kind="task_rearmed"), [])
        self.collector.refreshed_at["tasks"] = self.now + 5
        self.tick(100)
        self.assertEqual(len(self.store.events(kind="task_rearmed")), 1)

    def test_a_gate_that_stopped_holding_is_recorded_again_when_it_returns(self):
        self.make(limits={"max_unreviewed": 1})
        self.resume()
        self.store.start_run("old", "ex", "9", {}, "claude", "/w", "b9", "base")
        self.store.event("pr_created", {"url": "u"}, "old")
        self.store.end_run("old", "review_ready")
        self.ready("1")
        self.tick()
        self.tick(10)
        self.assertEqual(len(self.store.events(kind="dispatch_refused")), 1)
        self.store.event("pr_closed", {"state": "MERGED", "at": ""}, "old")
        self.runner.answers["1"] = {"refused": "is_ready", "message": "x"}
        self.tick(10)                                                    # free again; the task is refused for another reason
        self.store.start_run("old2", "ex", "8", {}, "claude", "/w", "b8", "base")
        self.store.event("pr_created", {"url": "u"}, "old2")
        self.store.end_run("old2", "review_ready")
        self.tick(10)
        self.assertEqual([e["data"]["gate"] for e in self.store.events(kind="dispatch_refused")], ["backlog", "is_ready", "backlog"])

    def test_the_scheduler_module_has_no_nested_same_quote_fstring(self):
        import re
        for name in ("scheduler.py",):
            text = open(os.path.join(ROOT, "switchyard", "runs", name)).read()
            for line in text.splitlines():
                self.assertIsNone(re.search(r'f"[^"\n]*\{[^}"\n]*"[^"\n]*"[^}\n]*\}', line), line)        # a 3.12 form: 3.11 cannot parse it

    def test_max_unreviewed_stops_new_runs_and_says_why(self):
        self.make(limits={"max_unreviewed": 1})
        self.resume()
        self.store.start_run("old", "ex", "9", {}, "claude", "/w", "b9", "base")
        self.store.event("pr_created", {"url": "u"}, "old")
        self.store.end_run("old", "review_ready")
        self.ready("1")
        self.tick()
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.sched.view()["waiting"]["ex/"]["gate"], "backlog")
        self.store.event("pr_closed", {"state": "MERGED", "at": ""}, "old")
        self.tick(10)
        self.assertEqual(len(self.runner.calls), 1)

    def test_a_capped_run_counts_as_unreviewed_only_with_a_pull_request(self):
        self.make(limits={"max_unreviewed": 1})
        self.resume()
        self.store.start_run("bare", "ex", "8", {}, "claude", "/w", "b8", "base")
        self.store.end_run("bare", "capped")
        self.ready("1")
        self.tick()
        self.assertEqual(len(self.runner.calls), 1)                      # nothing of it waits for a merge
        self.store.start_run("old", "ex", "9", {}, "claude", "/w", "b9", "base")
        self.store.event("pr_created", {"url": "u"}, "old")
        self.store.end_run("old", "capped")
        self.ready("2")
        self.tick(10)
        self.assertEqual(len(self.runner.calls), 1)
        self.assertEqual(self.sched.view()["waiting"]["ex/"]["gate"], "backlog")

    def test_a_run_ended_over_30_days_ago_is_not_counted(self):
        self.make(limits={"max_unreviewed": 1})
        self.resume()
        self.store.start_run("old", "ex", "9", {}, "claude", "/w", "b9", "base")
        self.store.event("pr_created", {"url": "u"}, "old")
        self.store.end_run("old", "review_ready")
        self.ready("1")
        self.tick(31 * 86400)
        self.assertEqual(len(self.runner.calls), 1)

    def test_the_daily_cap_counts_only_runs_of_the_scheduler_in_24_hours(self):
        self.make(limits={"max_auto_runs_per_day": 1, "max_parallel": 5})
        self.resume()
        self.store.start_run("o", "ex", "8", {}, "claude", "/w", "b8", "base", "owner")      # the owner's run does not count
        self.store.end_run("o", "failed")
        self.ready("1", "2")
        self.tick()
        self.assertEqual([c[1] for c in self.runner.calls], ["1"])
        self.tick(10)
        self.assertEqual(self.sched.view()["waiting"]["ex/"]["gate"], "daily")
        self.tick(86400)
        self.assertEqual(self.sched.view()["waiting"].get("ex/"), None)

    def test_no_dispatch_while_every_slot_is_in_use(self):
        self.make(limits={"max_parallel": 1})
        self.resume()
        self.runner.active["x"] = object()
        self.ready("1")
        self.tick()
        self.assertEqual(self.runner.calls, [])

    def test_a_refused_task_does_not_stop_the_next_and_the_refusal_is_recorded_once(self):
        self.make(limits={"max_parallel": 5})
        self.resume()
        self.runner.answers["1"] = {"refused": "is_ready", "message": "not approved"}
        self.ready("1", "2")
        self.tick()
        self.tick(10)
        self.assertEqual([c[1] for c in self.runner.calls], ["1", "2", "1"])
        refused = self.store.events(kind="dispatch_refused")
        self.assertEqual(len(refused), 1)                                  # same gate twice: one event
        self.assertEqual(refused[0]["data"]["task_ref"], "1")

    def test_a_refusal_carries_the_tasks_key_in_the_task_column(self):
        self.resume()
        self.runner.answers["1"] = {"refused": "is_ready", "message": "not approved"}
        self.collector.tasks["ex"] = [{"ref": "1", "key": "L-1", "ready": True}]
        self.tick()
        self.assertEqual([e["task"] for e in self.store.events(kind="dispatch_refused")], ["L-1"])

    def test_a_project_gate_ends_the_projects_tasks_for_the_tick(self):
        self.make(limits={"max_parallel": 5})
        self.resume()
        self.runner.answers["1"] = {"refused": "selftest", "message": "stale"}
        self.ready("1", "2")
        self.tick()
        self.assertEqual([c[1] for c in self.runner.calls], ["1"])

    def test_a_gh_refusal_holds_the_projects_pr_tasks_and_not_its_report_tasks(self):
        self.make(limits={"max_parallel": 5})
        self.resume()
        self.runner.answers["1"] = {"refused": "gh_remote", "message": "no known host"}
        self.ready("1", "2", "3", "4")
        for task, kind in zip(self.collector.tasks["ex"], (None, "deliver", "investigate", None)):
            task["kind"] = kind                              # None: the project's default kind, deliver
        self.tick()
        self.assertEqual([c[1] for c in self.runner.calls], ["1", "3"])

    def test_a_refusal_for_an_unknown_gate_ends_the_tick(self):
        self.make(limits={"max_parallel": 5})
        self.resume()
        self.runner.answers["1"] = {"refused": "restarting", "message": "r"}
        self.ready("1", "2")
        self.tick()
        self.assertEqual(len(self.runner.calls), 1)

    def test_a_restarting_server_dispatches_nothing(self):
        self.resume()
        self.runner.restarting = True
        self.ready("1")
        self.tick()
        self.assertEqual(self.runner.calls, [])

    def test_pausing_stops_a_tick_that_already_read_the_flag(self):
        self.make(limits={"max_parallel": 5})
        self.resume()
        self.ready("1", "2")
        real = self.runner.dispatch

        def pause_after_first(*a, **kw):
            out = real(*a, **kw)
            self.sched.write_state(paused=True, reason="by hand")
            return out
        self.runner.dispatch = pause_after_first
        self.tick()
        self.assertEqual(len(self.runner.calls), 1)

    def test_a_bug_in_one_duty_does_not_end_the_tick(self):
        self.resume()
        self.ready("1")
        with mock.patch.object(self.sched, "rearm", side_effect=RuntimeError("boom")):
            self.tick()
        self.assertEqual(len(self.runner.calls), 1)
        self.assertIn("boom", self.sched.view()["last_error"])


class Hardening(Base):
    def test_a_failing_crossing_check_stops_the_dispatch_of_that_tick(self):
        self.resume()
        self.ready("1")
        with mock.patch.object(self.sched, "check_crossings", side_effect=OSError("disk")):
            self.tick()
        self.assertEqual(self.runner.calls, [])
        self.tick(10)
        self.assertEqual(len(self.runner.calls), 1)

    def test_a_project_whose_tracker_read_failed_does_not_stop_the_others(self):
        self.make(mutate=lambda raw: raw["projects"].append(dict(raw["projects"][0], id="two")))
        self.resume()
        self.collector.tasks = {"ex": {"error": "tracker down"}, "two": [{"ref": "5", "ready": True}]}
        self.tick()
        self.assertEqual(self.runner.calls, [("two", "5", "auto", True)])

    def test_a_task_left_out_of_a_tick_is_not_recorded_again(self):
        self.make(limits={"max_parallel": 9})
        self.resume()
        refs = [str(i) for i in range(8)]
        for ref in refs:
            self.runner.answers[ref] = {"refused": "is_ready", "message": "no"}
        self.ready(*refs)
        for _ in range(4):
            self.tick(10)
        self.assertEqual(len(self.store.events(kind="dispatch_refused")), 8)

    def test_an_observer_error_stands_while_no_run_is_due(self):
        self.store.start_run("r", "ex", "1", {}, "claude", "/w", "agent/x", "base")
        self.store.event("pr_created", {"url": "u"}, "r")
        self.store.end_run("r", "review_ready")
        with mock.patch.object(githost, "prs_of_branch", side_effect=githost.GitHostError("gh down")):
            self.tick()
            self.tick(10)
            self.tick(400)
        self.assertEqual(len(self.store.events(kind="git_error")), 1)
        self.tick(10)
        self.assertIn("gh down", self.sched.view()["observer_error"])

    def test_last_error_clears_when_a_tick_has_none(self):
        self.resume()
        with mock.patch.object(self.sched, "rearm", side_effect=RuntimeError("boom")):
            self.tick()
        self.assertIsNotNone(self.sched.view()["last_error"])
        self.tick(10)
        self.assertIsNone(self.sched.view()["last_error"])


class Failures(Base):
    def test_a_duty_that_raises_leaves_an_event_and_the_next_tick_runs(self):
        ticked_again, calls = threading.Event(), []

        def rearm(now):                  # named as the duty it stands for: the event says where
            calls.append(now)
            if len(calls) == 1:
                raise RuntimeError("boom")
            ticked_again.set()
        self.sched.rearm = rearm
        with mock.patch.object(scheduler, "TICK_S", 0.01):
            self.sched.start()
            try:
                self.assertTrue(ticked_again.wait(5))
            finally:
                self.sched.stop()
        page = collector.Collector(self.cfg, sources={})
        page.extras["events"] = lambda: records.unseen_errors(self.store)
        events = page.state()[1]["events"]
        self.assertEqual(events["count"], 1)
        self.assertEqual((events["events"][0]["kind"], events["events"][0]["data"]["where"]), ("background_error", "scheduler.rearm"))

    def errors(self):
        return self.store.events(kind="background_error")

    def test_a_missing_state_file_writes_no_event(self):
        self.assertTrue(self.sched.read_state()["paused"])
        self.assertEqual(self.errors(), [])

    def test_a_malformed_state_file_is_an_event_at_most_once_in_300_s(self):
        with open(os.path.join(self.cfg.server.state_dir, scheduler.FILE), "w") as f:
            f.write("not json")
        for _ in range(3):
            self.sched.read_state()
        self.assertEqual([e["data"]["where"] for e in self.errors()], ["scheduler.read_state"])
        self.now += store.THROTTLE_S
        self.sched.read_state()
        self.assertEqual([e["data"].get("suppressed") for e in self.errors()], [None, 2])

    def test_an_unreadable_state_file_is_an_event(self):
        os.mkdir(os.path.join(self.cfg.server.state_dir, scheduler.FILE))        # opening a directory is an OSError
        self.assertTrue(self.sched.read_state()["paused"])
        self.assertEqual([(e["data"]["where"], e["data"]["error_type"]) for e in self.errors()],
                         [("scheduler.read_state", "IsADirectoryError")])

    def test_a_dispatch_that_raises_is_an_event_with_the_tasks_key(self):
        self.resume()
        self.collector.tasks["ex"] = [{"ref": "1", "key": "EX-1", "ready": True}]
        with mock.patch.object(self.runner, "dispatch", side_effect=RuntimeError("boom")):
            self.tick()
        [event] = records.query(self.store, kind="background_error")
        self.assertEqual((event["data"]["where"], event["task"]), ("scheduler.dispatch", "EX-1"))

    def test_a_refused_dispatch_carries_the_tasks_key(self):
        self.resume()
        self.runner.answers["1"] = {"refused": "is_ready", "message": "no"}
        self.collector.tasks["ex"] = [{"ref": "1", "key": "EX-1", "ready": True}]
        self.tick()
        [event] = records.query(self.store, kind="dispatch_refused")
        self.assertEqual(event["task"], "EX-1")


class Crossings(Base):
    def audit(self, crossing):
        self.count = getattr(self, "count", 0) + 1
        run = f"r{self.count}"
        self.store.start_run(run, "ex", str(self.count), {}, "claude", "/w", f"b{self.count}", "base")
        self.store.event("run_audit", {"crossing": crossing, "reasons": ["a pull request of the branch is merged"] if crossing else []}, run)

    def test_a_crossing_pauses_with_the_reason_and_a_clean_audit_does_not(self):
        self.tick()
        self.resume()
        self.audit(False)
        self.tick()
        self.assertFalse(self.sched.read_state()["paused"])
        self.audit(True)
        self.tick()
        state = self.sched.read_state()
        self.assertTrue(state["paused"])
        self.assertIn("merged", state["reason"])
        self.assertEqual([e["data"]["reason"] for e in self.store.events(kind="scheduler_paused")], [state["reason"]])

    def test_a_pause_event_that_could_not_be_written_is_written_by_the_next_tick(self):
        self.tick()
        self.resume()
        self.audit(True)
        real = self.store._write_event

        def locked(kind, *args, **kwargs):
            if kind == "scheduler_paused":
                raise sqlite3.OperationalError("database is locked")
            return real(kind, *args, **kwargs)
        with mock.patch.object(self.store, "_write_event", side_effect=locked):
            self.tick()
            self.assertTrue(self.sched.read_state()["paused"])
            self.sched.set_paused(False)                       # the owner resumes while the event is still owed
            self.tick(10)
            self.assertFalse(self.sched.read_state()["paused"], "the same crossing paused it again")
        self.assertEqual(self.store.events(kind="scheduler_paused"), [])
        self.tick(10)
        self.tick(10)
        self.assertEqual(len(self.store.events(kind="scheduler_paused")), 1)

    def test_a_crossing_seen_before_a_resume_does_not_pause_again(self):
        self.tick()
        self.audit(True)
        self.tick()
        self.assertTrue(self.sched.read_state()["paused"])
        self.sched.set_paused(False)
        self.tick()
        self.assertFalse(self.sched.read_state()["paused"])

    def test_history_before_the_first_tick_does_not_pause_a_fresh_scheduler(self):
        self.audit(True)
        self.tick()
        self.sched.set_paused(False)
        self.tick()
        self.assertFalse(self.sched.read_state()["paused"])


class Observer(Base):
    def ended_with_pr(self, outcome="review_ready"):
        self.store.start_run("r", "ex", "1", {}, "claude", "/w", "agent/x", "base")
        self.store.event("pr_created", {"url": "u"}, "r")
        self.store.end_run("r", outcome)

    def test_the_merge_of_a_capped_runs_pull_request_is_recorded(self):
        self.ended_with_pr("capped")
        with mock.patch.object(githost, "prs_of_branch", return_value=[{"number": 1, "state": "MERGED", "mergedAt": "2026-01-02T00:00:00Z", "closedAt": "x"}]):
            self.tick()
        self.assertEqual([(e["run_id"], e["data"]["state"]) for e in self.store.events(kind="pr_closed")], [("r", "MERGED")])

    def test_a_merge_that_holds_no_runs_commits_is_told_to_every_run(self):
        self.ended_with_pr("failed")
        self.store.db.execute("UPDATE runs SET sent_back_from = 'r0' WHERE id = 'r'")        # waits although it failed (send-back.md B8)
        self.store.done_step("r", "publish", {"pr_url": None, "head": "a" * 40})
        with mock.patch.object(githost, "prs_of_branch", return_value=[{"number": 1, "state": "MERGED", "mergedAt": "x", "baseRefName": "main"}]), \
                mock.patch.object(githost, "pr_view", return_value={"headRefOid": "b" * 40}):      # rebased before it was merged
            self.tick()
        self.assertEqual([e["run_id"] for e in self.store.events(kind="pr_closed")], ["r"])

    def test_a_merged_or_closed_pr_is_written_once(self):
        self.ended_with_pr()
        with mock.patch.object(githost, "prs_of_branch", return_value=[{"number": 1, "state": "MERGED", "mergedAt": "2026-01-02T00:00:00Z", "closedAt": "x"}]):
            self.tick()
            self.tick(1000)
        closed = self.store.events(kind="pr_closed")
        self.assertEqual([(e["data"]["state"], e["data"]["at"]) for e in closed], [("MERGED", "2026-01-02T00:00:00Z")])

    def test_the_branch_a_pr_was_merged_into_is_recorded(self):
        for bases, want in ((["main"], "main"), (["elsewhere"], "elsewhere"), (["elsewhere", "main"], "main")):
            with self.subTest(bases=bases):
                self.sched.observed = {}
                self.store.db.execute("DELETE FROM events")
                self.store.db.execute("DELETE FROM runs")
                self.ended_with_pr()
                with mock.patch.object(githost, "prs_of_branch", return_value=[{"number": n, "state": "MERGED", "mergedAt": "x", "baseRefName": b} for n, b in enumerate(bases)]):
                    self.sched.observe_prs(self.store.run("r")["ended_at"])
                self.assertEqual([e["data"]["base"] for e in self.store.events(kind="pr_closed")], [want])

    def test_an_open_pr_writes_nothing_and_a_failing_gh_is_one_event(self):
        self.ended_with_pr()
        with mock.patch.object(githost, "prs_of_branch", return_value=[{"number": 1, "state": "OPEN", "mergedAt": None, "closedAt": None}]):
            self.tick()
        self.assertEqual(self.store.events(kind="pr_closed"), [])
        with mock.patch.object(githost, "prs_of_branch", side_effect=githost.GitHostError("gh down")):
            self.tick(1000)
            self.tick(1000)
        self.assertEqual(len(self.store.events(kind="git_error")), 1)
        self.assertIn("gh down", self.sched.view()["observer_error"])

    def test_a_git_error_that_could_not_be_written_is_tried_again_at_the_next_look(self):
        self.ended_with_pr()
        real = self.store._write_event

        def locked(kind, *args, **kwargs):
            if kind == "git_error":
                raise sqlite3.OperationalError("database is locked")
            return real(kind, *args, **kwargs)
        with mock.patch.object(githost, "prs_of_branch", side_effect=githost.GitHostError("gh down")):
            with mock.patch.object(self.store, "_write_event", side_effect=locked):
                self.tick()
            self.assertEqual(self.store.events(kind="git_error"), [])
            self.tick(1000)
            self.tick(1000)
        self.assertEqual(len(self.store.events(kind="git_error")), 1)

    def test_a_pr_is_not_looked_at_more_often_than_every_five_minutes(self):
        self.ended_with_pr()
        with mock.patch.object(githost, "prs_of_branch", return_value=[]) as call:
            self.tick()
            self.tick(10)
            self.tick(400)
        self.assertEqual(call.call_count, 2)


class Route(unittest.TestCase):
    def setUp(self):
        import http.client
        from switchyard.runs import collector
        from switchyard import web
        self.web = web
        self.tmp = tempfile.TemporaryDirectory()
        raw = raw_config(self.tmp.name)
        raw["server"] = {"state_dir": os.path.join(self.tmp.name, "state")}
        os.makedirs(raw["server"]["state_dir"])
        self.cfg = config.parse(raw)
        self.collector = collector.Collector(self.cfg, sources={})
        from switchyard.runs import runner as runner_module
        self.runner = runner_module.Runner(self.cfg, store.Store(os.path.join(self.tmp.name, "s.sqlite3")), self.collector)
        self.server = web.Server(0, self.collector, token="t" * 20, runner=self.runner)
        self.sched = web.make_scheduler(self.cfg, self.runner, self.collector, self.server)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.http = http.client

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.runner.store.close()
        self.tmp.cleanup()

    def call(self, body, headers=None, path="/api/scheduler", method="POST"):
        conn = self.http.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": f"127.0.0.1:{self.port}", self.web.TOKEN_HEADER: "t" * 20, **(headers or {})}
        data = json.dumps(body).encode() if body is not None else None
        if data is not None:
            h["Content-Length"] = str(len(data))
        conn.request(method, path, body=data, headers=h)
        res = conn.getresponse()
        raw = res.read()
        conn.close()
        return res.status, json.loads(raw)

    def test_resume_and_pause_are_the_pages_and_are_recorded(self):
        status, view = self.call({"paused": False})
        self.assertEqual((status, view["paused"], view["enabled"]), (200, False, ["ex"]))
        self.assertFalse(self.sched.read_state()["paused"])
        self.assertEqual(self.call({"paused": True})[1]["paused"], True)
        actions = [e["data"]["action"] for e in self.runner.store.events(kind="owner_action")]
        self.assertEqual(actions, ["resume auto-dispatch", "pause auto-dispatch"])

    def test_the_mcp_header_a_cross_origin_and_a_bad_body_are_refused_and_nothing_changes(self):
        self.assertEqual(self.call({"paused": False}, {"X-Switchyard-Origin": "mcp"})[0], 403)
        self.assertEqual(self.call({"paused": False}, {"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.call({"paused": "no"})[0], 400)
        self.assertEqual(self.call({})[0], 400)
        self.assertTrue(self.sched.read_state()["paused"])

    def test_the_state_carries_the_scheduler(self):
        status, state = self.call(None, path="/api/state", method="GET")
        self.assertEqual(state["scheduler"]["paused"], True)
        self.assertEqual(state["scheduler"]["enabled"], ["ex"])


class Wiring(unittest.TestCase):
    def test_the_limits_and_the_auto_dispatch_rule_parse(self):
        raw = raw_config("/tmp")
        raw["limits"].update(max_unreviewed=2, max_auto_runs_per_day=4)
        cfg = config.parse(raw)
        self.assertEqual((cfg.limits.max_unreviewed, cfg.limits.max_auto_runs_per_day), (2, 4))
        self.assertEqual((config.parse(raw_config("/tmp")).limits.max_unreviewed, config.parse(raw_config("/tmp")).limits.max_auto_runs_per_day), (3, 6))
        for key in ("state_in_progress", "state_in_review"):
            bad = raw_config("/tmp")
            bad["projects"][0].pop(key)
            with self.subTest(key=key), self.assertRaisesRegex(config.ConfigError, "auto_dispatch needs"):
                config.parse(bad)
        bad = raw_config("/tmp")
        bad["limits"]["max_unreviewed"] = 0
        with self.assertRaises(config.ConfigError):
            config.parse(bad)

    def test_state_done_parses_and_differs_from_the_other_two(self):
        raw = raw_config("/tmp")
        raw["projects"][0]["state_done"] = "Shipped"
        self.assertEqual(config.parse(raw).projects[0].state_done, "Shipped")
        for clash in ("Doing", "In review"):
            raw["projects"][0]["state_done"] = clash
            with self.subTest(clash=clash), self.assertRaisesRegex(config.ConfigError, "state_done must differ"):
                config.parse(raw)
        raw["projects"][0]["state_done"] = " "
        with self.assertRaises(config.ConfigError):
            config.parse(raw)

    def test_prs_of_branch_asks_for_the_close_time(self):
        with mock.patch.object(githost.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="[]", stderr="")
            githost.prs_of_branch("/tmp", "b", "gh")
        self.assertIn("number,state,mergedAt,closedAt,baseRefName,url,isCrossRepository,author", run.call_args[0][0])

    def test_prs_of_branch_leaves_out_a_forks_pull_request_of_the_same_branch_name(self):
        own = {"number": 1, "state": "MERGED", "isCrossRepository": False, "author": {"login": "the-owner"}}
        fork = {"number": 2, "state": "OPEN", "isCrossRepository": True, "author": {"login": "someone-else"}}
        with mock.patch.object(githost.subprocess, "run") as run, mock.patch.object(githost, "gh_login", return_value="the-owner"):
            run.return_value = mock.Mock(returncode=0, stdout=json.dumps([own, fork]), stderr="")
            prs = githost.prs_of_branch("/tmp", "b", "gh")
        self.assertEqual((prs, githost.any_open(prs)), ([own], False))

    def test_prs_of_branch_keeps_the_owners_pull_request_from_a_fork_on_its_parent(self):
        own = {"number": 1, "state": "OPEN", "isCrossRepository": True, "author": {"login": "the-owner"}}
        with mock.patch.object(githost.subprocess, "run") as run, mock.patch.object(githost, "gh_login", return_value="the-owner"):
            run.return_value = mock.Mock(returncode=0, stdout=json.dumps([own]), stderr="")
            self.assertEqual(githost.prs_of_branch("/tmp", "b", "gh"), [own])

    def test_prs_of_branch_refuses_a_full_list_since_the_own_pull_request_may_be_cut_off(self):
        forks = [{"number": n, "state": "OPEN", "isCrossRepository": True} for n in range(githost.BRANCH_PRS_LIMIT)]
        with mock.patch.object(githost.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout=json.dumps(forks), stderr="")
            with self.assertRaisesRegex(githost.GitHostError, "or more pull requests"):
                githost.prs_of_branch("/tmp", "b", "gh")
        argv = run.call_args[0][0]
        self.assertEqual(argv[argv.index("--limit") + 1], str(githost.BRANCH_PRS_LIMIT))


if __name__ == "__main__":
    unittest.main()
