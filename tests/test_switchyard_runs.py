"""P2c-1 (design workflow.md section 7): the local tracker, the store, the pipeline config and the stage argv. No agent runs.
Run: python3 -m unittest discover -s tests -v
"""
import copy
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)

from switchyard.configuration import config
from switchyard.core import enforce
from switchyard.runs import store
from switchyard.integrations import tracker  # noqa: E402
from switchyard.agents.drivers import claude  # noqa: E402
from switchyard.core.model import Caps, StageSpec  # noqa: E402

STATES = [{"name": "Backlog", "category": "backlog"}, {"name": "Doing", "category": "started"},
          {"name": "Review", "category": "started"}, {"name": "Todo", "category": "unstarted"},
          {"name": "Shipped", "category": "completed"}, {"name": "Dropped", "category": "cancelled"}]


def task(ref, state, **more):
    return dict({"ref": ref, "key": "L-" + ref, "title": "Task " + ref, "state": state}, **more)


class LocalTracker(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "tracker.json")
        self.write({"states": STATES, "tasks": [
            task("1", "Todo", plan_approved=True, criteria=["AC1 x"], brief="b", updated_at="2026-01-01"),
            task("2", "Doing", parent_ref="1", updated_at="2026-03-01"),
            task("3", "Shipped", updated_at="2026-02-01"), task("4", "Dropped", updated_at="2026-04-01"),
            task("5", "Shipped", parent_ref="1", updated_at="2026-05-01")]})
        self.command = [sys.executable, "-m", "switchyard.adapters.local", self.path]

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, data):
        with open(self.path, "w") as f:
            json.dump(data, f)

    def read(self):
        with open(self.path) as f:
            return json.load(f)

    def run_adapter(self, req):
        return subprocess.run([sys.executable, "-m", "switchyard.adapters.local", self.path], input=json.dumps(req),
                              capture_output=True, text=True, cwd=ROOT)

    def test_the_adapter_runs_by_its_file_path(self):
        adapter = os.path.abspath(os.path.join(ROOT, "switchyard", "adapters", "local.py"))
        # -S: without site-packages, where an editable install would make `switchyard` importable anyway
        proc = subprocess.run([sys.executable, "-I", "-S", adapter, self.path], input=json.dumps({"op": "states"}),
                              capture_output=True, text=True, cwd=self.tmp.name)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(json.loads(proc.stdout)["states"]), 6)

    def test_states_in_the_files_order(self):
        self.assertEqual([s.name for s in tracker.list_states(self.command, "P")],
                         ["Backlog", "Doing", "Review", "Todo", "Shipped", "Dropped"])
        data = self.read()
        data["states"].reverse()
        self.write(data)
        self.assertEqual(tracker.list_states(self.command, "P")[0].name, "Dropped")

    def test_list_by_category_and_limit(self):
        tasks, states = tracker.list_tasks(self.command, "P", ["unstarted", "started"])
        self.assertEqual([(t.key, t.category) for t in tasks], [("L-1", "unstarted"), ("L-2", "started")])
        self.assertEqual(len(states), 6)
        tasks, _ = tracker.list_tasks(self.command, "P", ["completed", "cancelled"], limit=2)
        self.assertEqual([t.key for t in tasks], ["L-5", "L-4"])            # newest first
        self.assertTrue(tracker.is_ready(tracker.list_tasks(self.command, "P", ["unstarted"])[0][0]))

    def test_fetch_and_children(self):
        fetched = tracker.fetch_task(self.command, "P", "1")
        self.assertEqual((fetched.brief, fetched.criteria, fetched.plan_approved), ("b", ("AC1 x",), True))
        out = tracker.call(self.command, {"op": "list_children", "project": "P", "ref": "1"})
        self.assertEqual([t["key"] for t in out["tasks"]], ["L-2", "L-5"])
        self.assertEqual(out["tasks"][0]["parent_ref"], "1")

    def test_comment_is_kept_in_the_file(self):
        tracker.comment(self.command, "P", "1", "run started")
        tracker.comment(self.command, "P", "1", "run ended")
        self.assertEqual(self.read()["comments"], {"1": ["run started", "run ended"]})

    def test_set_state_moves_a_task_and_refuses_the_rest(self):
        tracker.set_state(self.command, "P", "1", "Review")
        self.assertEqual(self.read()["tasks"][0]["state"], "Review")
        for state in ("Shipped", "Dropped", "Nope"):
            with self.assertRaises(tracker.TrackerError, msg=state):
                tracker.set_state(self.command, "P", "1", state)
            # and the adapter itself refuses it, whatever tracker.set_state checks first
            proc = self.run_adapter({"op": "set_state", "project": "P", "ref": "1", "state": state})
            self.assertEqual(proc.returncode, 2, state)
        self.assertEqual(self.read()["tasks"][0]["state"], "Review")

    def test_refusals(self):
        for req in ({"op": "list", "project": "P", "categories": []}, {"op": "list", "project": "P", "categories": ["ready"]},
                    {"op": "list", "project": "P", "categories": ["started"], "limit": 0}, {"op": "fetch", "ref": "nope"},
                    {"op": "comment", "ref": "1", "body": 3}, {"op": "delete"}, ["x"]):
            self.assertEqual(self.run_adapter(req).returncode, 2, req)

    def test_a_task_in_an_unlisted_state_is_refused_by_fetch_but_does_not_break_list(self):
        self.write({"states": STATES, "tasks": [task("9", "Unknown"), task("8", "Todo")]})
        self.assertEqual(self.run_adapter({"op": "fetch", "ref": "9"}).returncode, 2)
        out = tracker.call(self.command, {"op": "list", "project": "P", "categories": ["unstarted"]})
        self.assertEqual([t["ref"] for t in out["tasks"]], ["8"])

    def test_concurrent_writers_lose_no_comment_and_keep_the_file_mode(self):
        os.chmod(self.path, 0o644)
        procs = [subprocess.Popen([sys.executable, "-m", "switchyard.adapters.local", self.path], stdin=subprocess.PIPE,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True, cwd=ROOT) for _ in range(8)]
        for i, proc in enumerate(procs):
            proc.stdin.write(json.dumps({"op": "comment", "ref": "1", "body": f"c{i}"}))
            proc.stdin.close()
        self.assertEqual([p.wait() for p in procs], [0] * 8)
        self.assertEqual(sorted(self.read()["comments"]["1"]), sorted(f"c{i}" for i in range(8)))
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o644)
        self.assertEqual([f for f in os.listdir(self.tmp.name) if f.startswith("tmp")], [])


    def test_create_child_adds_a_backlog_task_under_the_parent_with_its_marker_and_scrubs_marker_lines(self):
        marker = "switchyard-proposal r1/p1"
        out = tracker.create_child(self.command, "P", "1", "  Two\nlines ", "Real.\nswitchyard-proposal x/y\nMore.", ["a", "switchyard-child q/r"], "investigate", marker)
        child = next(t for t in self.read()["tasks"] if t["ref"] == out["ref"])
        self.assertEqual((child["title"], child["brief"], child["criteria"], child["kind"]), ("Two lines", "Real.\nMore.", ["a"], "investigate"))
        self.assertEqual((child["parent_ref"], child["state"], child["plan_approved"], child["marker"]), ("1", "Backlog", False, marker))
        listed = {t.ref: t for t in tracker.list_children(self.command, "P", "1")}
        self.assertEqual(listed[out["ref"]].marker, marker)
        self.assertIsNone(listed["2"].marker)

    def test_update_child_changes_the_text_of_a_made_task_and_keeps_its_marker(self):
        marker = "switchyard-child w/S1"
        out = tracker.create_child(self.command, "P", "1", "Old", "Old brief.", ["old"], None, marker)
        tracker.update_child(self.command, "P", out["ref"], " New  title ", "New brief.\nswitchyard-child x/y", ["new", "switchyard-child q/r"])
        child = next(t for t in self.read()["tasks"] if t["ref"] == out["ref"])
        self.assertEqual((child["title"], child["brief"], child["criteria"], child["marker"]), ("New title", "New brief.", ["new"], marker))
        for ref, title in (("2", "t"), (out["ref"], " "), ("nope", "t")):           # a task Switchyard did not make, an empty title, no such task
            with self.subTest(ref=ref, title=title):
                with self.assertRaises(tracker.TrackerError):
                    tracker.update_child(self.command, "P", ref, title, "b", [])

    def test_create_adds_a_task_with_no_parent_and_update_changes_any_task(self):
        marker = "switchyard-assistant 0a1b"
        out = tracker.create_task(self.command, "P", "New", "Brief.\nswitchyard-child x/y", ["a"], None, marker)
        made = next(t for t in self.read()["tasks"] if t["ref"] == out["ref"])
        self.assertEqual((made["brief"], made["parent_ref"], made["state"], made["plan_approved"], made["marker"]),
                         ("Brief.", None, "Backlog", False, marker))
        tracker.update_task(self.command, "P", out["ref"], title=" Other  name ")
        tracker.update_task(self.command, "P", "1", brief="c", criteria=["AC2 y"])          # a task Switchyard did not make
        tasks = {t["ref"]: t for t in self.read()["tasks"]}
        self.assertEqual((tasks[out["ref"]]["title"], tasks[out["ref"]]["brief"], tasks[out["ref"]]["marker"]), ("Other name", "Brief.", marker))
        self.assertEqual((tasks["1"]["title"], tasks["1"]["brief"], tasks["1"]["criteria"], tasks["1"]["plan_approved"]),
                         ("Task 1", "c", ["AC2 y"], True))
        for more in ({}, {"brief": "b"}, {"title": " "}, {"criteria": [1], "brief": "b"}):
            with self.subTest(more=more):
                self.assertEqual(self.run_adapter(dict({"op": "update", "ref": "1"}, **more)).returncode, 2)

    def test_create_child_refuses_a_bad_request_and_creates_nothing(self):
        before = self.read()
        base = {"op": "create_child", "project": "P", "parent_ref": "1", "title": "t", "brief": "b", "criteria": [], "kind": None,
                "marker": "switchyard-proposal r1/p1"}
        for more in ({"marker": "free text"}, {"marker": None}, {"parent_ref": "nope"}, {"title": " "}, {"criteria": "a"}, {"kind": 4}):
            with self.subTest(more=more):
                self.assertNotEqual(self.run_adapter(dict(base, **more)).returncode, 0)
        self.assertEqual(self.read(), before)


class Store(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.now = 1000
        self.store = store.Store(os.path.join(self.tmp.name, "s.sqlite3"), clock=lambda: self.now)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def start(self, run_id, task_ref="t1", project="p"):
        self.store.start_run(run_id, project, task_ref, {"key": "L-1"}, "claude", "/w/" + run_id, "agent/L-1-" + run_id, "abc123")

    def test_a_second_active_run_for_a_task_fails_and_a_finished_one_frees_the_claim(self):
        self.start("r1")
        with self.assertRaises(store.ActiveRun):
            self.start("r2")
        self.start("r3", task_ref="t2")                      # another task is not blocked
        self.start("r4", project="q")                        # nor the same ref in another project
        self.assertEqual(self.store.active_run("p", "t1")["id"], "r1")
        self.store.end_run("r1", "review_ready")
        self.start("r2")                                     # a re-run: a new run, a new branch and worktree
        self.assertEqual([r["id"] for r in self.store.runs(active_only=True)], ["r2", "r3", "r4"])

    def test_the_outcome_is_set_once(self):
        self.start("r1")
        self.assertIsNone(self.store.run("r1")["outcome"])
        self.now = 1500
        self.store.end_run("r1", "capped")
        self.assertEqual((self.store.run("r1")["outcome"], self.store.run("r1")["ended_at"]), ("capped", 1500))
        with self.assertRaises(store.StoreError):
            self.store.end_run("r1", "failed")
        self.assertEqual(self.store.run("r1")["outcome"], "capped")
        with self.assertRaises(store.StoreError):
            self.store.end_run("r2-missing", "failed")
        self.start("r5", task_ref="t5")
        with self.assertRaises(store.StoreError):
            self.store.end_run("r5", "done")                 # not an outcome
        self.assertIsNone(self.store.run("r5")["outcome"])

    def test_stages_and_the_task_snapshot(self):
        self.start("r1")
        self.store.add_stage("r1", 1, "author", "claude")
        self.store.add_stage("r1", 2, "review", "claude")
        self.store.update_stage("r1", 1, status="succeeded", turns=7, output="done")
        self.assertEqual([(s["seq"], s["status"], s["turns"]) for s in self.store.stages("r1")], [(1, "succeeded", 7), (2, "queued", None)])
        self.assertEqual(json.loads(self.store.run("r1")["task_snapshot"]), {"key": "L-1"})
        for bad in ({"status": "done"}, {"nope": 1}, {}):
            with self.assertRaises(store.StoreError):
                self.store.update_stage("r1", 1, **bad)
        with self.assertRaises(store.StoreError):
            self.store.update_stage("r1", 9, status="running")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.add_stage("nope", 1, "x", "claude")            # a stage belongs to a run

    def test_events_are_appended_in_order_with_their_run(self):
        self.start("r1")
        self.store.event("dispatch_refused", {"gate": "usage"})
        self.store.end_run("r1", "stopped")
        self.assertEqual([e["kind"] for e in self.store.events()], ["run_started", "dispatch_refused", "run_ended"])
        self.assertEqual([e["kind"] for e in self.store.events(run_id="r1")], ["run_started", "run_ended"])
        self.assertEqual(self.store.events(kind="dispatch_refused")[0]["data"], {"gate": "usage"})
        with self.assertRaises(store.StoreError):
            self.store.event("made_up", {})

    def test_a_run_and_its_event_are_written_together(self):
        original = self.store.event

        def failing(kind, data, run_id=None):
            raise RuntimeError("disk full")
        self.store.event = failing
        with self.assertRaises(RuntimeError):
            self.start("r1")
        self.store.event = original
        self.assertIsNone(self.store.run("r1"))                # no run without its event: the claim is not held
        self.start("r1")                                       # and the task is free
        self.store.event = failing
        with self.assertRaises(RuntimeError):
            self.store.end_run("r1", "failed")
        self.store.event = original
        self.assertIsNone(self.store.run("r1")["outcome"])     # still active, not half ended

    def test_one_of_many_threads_gets_the_claim(self):
        import threading
        wins, losses = [], []

        def go(n):
            try:
                self.start(f"r{n}")
                wins.append(n)
            except store.ActiveRun:
                losses.append(n)
        threads = [threading.Thread(target=go, args=(n,)) for n in range(12)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual((len(wins), len(losses)), (1, 11))
        self.assertEqual([e["kind"] for e in self.store.events()], ["run_started"])

    def test_a_reused_run_id_is_not_reported_as_a_claim(self):
        self.start("r1", task_ref="t1")
        with self.assertRaises(sqlite3.IntegrityError):
            self.start("r1", task_ref="t2")

    def test_reopening_keeps_the_rows(self):
        self.start("r1")
        path = os.path.join(self.tmp.name, "s.sqlite3")
        again = store.Store(path)
        self.assertEqual(again.run("r1")["branch"], "agent/L-1-r1")
        with self.assertRaises(store.ActiveRun):             # the claim survives a restart
            again.start_run("r9", "p", "t1", {}, "claude", "/w", "b", "c")
        again.close()


def raw_config(repo):
    return {
        "usage": {"ceiling_pct": {"five_hour": 80, "seven_day": 85}, "max_age_s": 900},
        "limits": {"max_parallel": 2, "max_parallel_per_agent": {"claude": 2}, "max_diff_bytes": 200000},
        "agents": {"claude": {"command": "claude", "guard_plugin": "eng-laws@eng-laws", "plugins": {"other@x": False},
                              "roles": {"write": {"allow": ["Read", "Edit", "Bash(git status:*)", "Bash(git commit:*)"]},
                                        "read": {"allow": ["Read", "Grep"], "deny": ["Edit", "Write"]}}},
                   "codex": {"command": "codex"}},
        "trackers": {"t": {"command": ["true"]}},
        "projects": [{"id": "ex", "repo": repo, "default_branch": "main", "tracker": "t", "tracker_project": "P",
                      "worktree_setup": [["npm", "ci"]], "auto_dispatch": True, "default_kind": "deliver",
                      "state_in_progress": "Doing", "state_in_review": "In review",
                      "worktree_dir": ".claude/worktrees", "branch": "agent/{key}-{run8}",
                      "extra_allow": {"write": ["Bash(npm test)"], "read": []}}],
        "pipelines": {
            "deliver": {"output": "pr", "run_caps": {"turns": 215, "seconds": 9900}, "stages": [
                {"name": "author", "role": "write", "agent": "author", "prompt": "prompts/author.md",
                 "caps": {"turns": 50, "seconds": 2700}, "asks": True},
                {"name": "review", "role": "read", "agent": "claude", "prompt": "prompts/review.md",
                 "caps": {"turns": 25, "seconds": 900}, "model": "sonnet", "effort": "low"},
                {"name": "fix", "role": "write", "agent": "author", "prompt": "prompts/fix.md",
                 "caps": {"turns": 40, "seconds": 1800}, "when": "on_findings", "asks": True}]},
            "investigate": {"output": "report", "run_caps": {"turns": 125, "seconds": 6300}, "stages": [
                {"name": "investigate", "role": "read", "agent": "author", "prompt": "prompts/investigate.md",
                 "caps": {"turns": 50, "seconds": 2700}, "asks": True}]},
        },
    }


class CloseWaitsForAStatement(unittest.TestCase):
    """Closing the connection while another thread runs a statement on it crashed the interpreter (the approval retry thread,
    as a test closed the store), so close takes the lock every statement holds."""

    def test_close_does_not_close_the_connection_under_a_running_statement(self):
        running, release, order = threading.Event(), threading.Event(), []

        class Raw:
            def execute(self, sql, args):
                running.set()
                release.wait(10)
                order.append("statement ended")
                return type("Cursor", (), {"description": None, "rowcount": 0})()

            def close(self):
                order.append("closed")

        db = store.Locked(Raw(), threading.RLock())
        statement = threading.Thread(target=db.execute, args=("UPDATE x",))
        statement.start()
        self.assertTrue(running.wait(10))
        closing = threading.Thread(target=db.close)
        closing.start()
        closing.join(0.3)
        release.set()
        statement.join(10)
        closing.join(10)
        self.assertEqual(order, ["statement ended", "closed"])


class PipelineConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.raw = raw_config(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def changed(self, edit):
        raw = copy.deepcopy(self.raw)
        edit(raw)
        return raw

    def test_proposals_from_names_one_of_the_pipelines_stages(self):
        names = [st["name"] for st in self.raw["pipelines"]["deliver"]["stages"]]
        ok = config.parse(self.changed(lambda r: r["pipelines"]["deliver"].update(proposals_from=names[-1])))
        self.assertEqual(ok.pipelines["deliver"].proposals_from, names[-1])
        self.assertIsNone(config.parse(self.raw).pipelines["deliver"].proposals_from)
        for bad in ("nope", 3, ""):
            with self.subTest(bad=bad):
                with self.assertRaises(config.ConfigError):
                    config.parse(self.changed(lambda r: r["pipelines"]["deliver"].update(proposals_from=bad)))

    def test_parses(self):
        cfg = config.parse(self.raw)
        self.assertEqual((cfg.limits.max_parallel, cfg.limits.max_diff_bytes, cfg.limits.max_parallel_per_agent), (2, 200000, {"claude": 2}))
        claude_cfg = cfg.agents["claude"]
        self.assertEqual((claude_cfg.guard_plugin, claude_cfg.plugins), ("eng-laws@eng-laws", {"other@x": False}))
        self.assertEqual(claude_cfg.roles["read"].deny, ("Edit", "Write"))
        self.assertEqual(cfg.agents["codex"].roles, {})
        deliver = cfg.pipelines["deliver"]
        self.assertEqual((deliver.output, deliver.run_caps.turns, [s.name for s in deliver.stages]), ("pr", 215, ["author", "review", "fix"]))
        self.assertEqual((deliver.stages[1].model, deliver.stages[1].effort, deliver.stages[0].model), ("sonnet", "low", None))
        self.assertEqual((deliver.stages[2].when, deliver.stages[0].asks, deliver.stages[1].asks), ("on_findings", True, False))
        project = cfg.projects[0]
        self.assertEqual((project.worktree_setup, project.auto_dispatch, project.branch, project.extra_allow),
                         ((("npm", "ci"),), True, "agent/{key}-{run8}", {"write": ("Bash(npm test)",), "read": ()}))

    def test_defaults_when_absent(self):
        raw = copy.deepcopy(self.raw)
        for key in ("limits", "pipelines"):
            del raw[key]
        for key in ("worktree_setup", "auto_dispatch", "default_kind", "worktree_dir", "branch", "extra_allow"):
            del raw["projects"][0][key]
        cfg = config.parse(raw)
        self.assertEqual((cfg.limits.max_parallel, cfg.pipelines), (2, {}))
        self.assertEqual((cfg.projects[0].branch, cfg.projects[0].default_kind, cfg.projects[0].auto_dispatch),
                         ("agent/{key}-{run8}", "deliver", False))

    def rejected(self, message, edit):
        with self.assertRaisesRegex(config.ConfigError, message):
            config.parse(self.changed(edit))

    def stage(self, raw, kind="deliver", i=0):
        return raw["pipelines"][kind]["stages"][i]

    def test_a_missing_or_zero_cap(self):
        self.rejected("run_caps", lambda r: r["pipelines"]["deliver"].pop("run_caps"))
        self.rejected("run_caps.turns", lambda r: r["pipelines"]["deliver"]["run_caps"].update(turns=0))
        self.rejected(r"run_caps: missing seconds", lambda r: r["pipelines"]["deliver"]["run_caps"].pop("seconds"))
        self.rejected("caps", lambda r: self.stage(r).pop("caps"))
        self.rejected("caps.turns", lambda r: self.stage(r)["caps"].update(turns=0))
        self.rejected("caps.seconds", lambda r: self.stage(r)["caps"].update(seconds=-5))
        self.rejected("caps.turns", lambda r: self.stage(r)["caps"].update(turns=True))

    def test_the_stage_of_a_send_back_is_not_a_name_for_a_configured_one(self):
        self.rejected("findings_fix", lambda r: self.stage(r).update(name="findings_fix"))

    def test_a_branch_without_run8(self):
        self.rejected(r"\{run8\}", lambda r: r["projects"][0].update(branch="agent/{key}"))
        self.rejected(r"\{run8\}", lambda r: r["projects"][0].update(branch="agent/{key}-{run8}-{other}"))

    def test_a_stage_naming_an_agent_whose_driver_has_no_argv(self):
        self.rejected("no stages yet|without argv", lambda r: self.stage(r, i=1).update(agent="codex"))
        def only_codex(r):
            del r["agents"]["claude"]
            r["projects"][0]["author"] = "codex"
            r["pipelines"] = {"deliver": r["pipelines"]["deliver"]}
            for s in r["pipelines"]["deliver"]["stages"]:
                s["agent"] = "claude" if s["agent"] == "author" else s["agent"]
        self.rejected(r"\[agents\]", only_codex)                    # the stage-level check: the agent is named but not defined
        self.rejected("no stages yet", lambda r: (r["projects"][0].update(author="codex")))        # `author` resolves per project

    def test_a_forbidden_allow_entry_in_roles_and_in_extra_allow(self):
        for entry in ("Bash", "Bash(*)", "Bash(git push:*)", "Bash(git config:*)", "Bash(gh pr:*)", "Bash(python3:*)", "Bash(bash:*)"):
            with self.subTest(entry=entry):
                self.rejected("forbidden set", lambda r: r["agents"]["claude"]["roles"]["write"]["allow"].append(entry))
                self.rejected("forbidden set", lambda r: r["agents"]["claude"]["roles"]["read"]["allow"].append(entry))
                self.rejected("forbidden set", lambda r: r["projects"][0]["extra_allow"]["write"].append(entry))
                self.rejected("forbidden set", lambda r: r["projects"][0]["extra_allow"]["read"].append(entry))

    def test_a_stage_needs_a_role_its_agent_has(self):
        self.rejected("has no roles.read", lambda r: r["agents"]["claude"]["roles"].pop("read"))
        self.rejected("has no roles.write", lambda r: r["agents"]["claude"]["roles"].pop("write"))

    def test_bypasses_of_the_forbidden_set(self):
        for entry in ("Bash(git:*)", "Bash(git *)", "Bash(git p*)", "Bash(g*)", "Bash(*gh*)", "Bash(/usr/bin/gh:*)",
                      "Bash(/usr/bin/git push:*)", "Bash(/usr/bin/python3:*)", "Bash(command gh:*)", "Bash(sudo gh:*)",
                      "Bash(nohup gh:*)", "Bash(xargs gh:*)", "Bash(xargs:*)", "Bash(time python3:*)", 'Bash("gh":*)',
                      "Bash('git' push:*)", "Bash(find . -exec:*)", "Bash(npm exec:*)", "Bash(pnpm exec:*)", "Bash(uv run:*)",
                      "Bash(curl:*)", "Bash(ssh:*)", "Bash(docker:*)", "Bash(git -c x=y push:*)", "Bash(git -C . config:*)",
                      "Bash(  git   push:*)", "Bash(GH pr:*)", "Bash(Python3:*)", "Bash(env:*)", "Bash(sh -c:*)", "Bash(npx:*)",
                      "*", "mcp__plane__workitem", "mcp__*", "Bash(git log --format=%H,%s:*)"):
            with self.subTest(entry=entry):
                self.assertIsNotNone(enforce.forbidden(entry), entry)

    def test_what_the_forbidden_set_leaves_alone(self):
        for entry in ("Bash(git commit -m push)", "Bash(git -c user.name=x commit:*)", "Bash(git -C /tmp status:*)",
                      "Bash(git stash list)", "Bash(npm test)", "Bash(npm run build)", "Bash(pytest:*)", "Bash(ls:*)", "Read",
                      "Glob", "Bash(git diff:*)"):
            with self.subTest(entry=entry):
                self.assertIsNone(enforce.forbidden(entry), entry)

    def test_the_read_role_is_read_only(self):
        for entry in ("Write", "Edit", "NotebookEdit", "Edit(//x/**)", "Bash(git commit:*)", "Bash(git -C . add:*)", "Bash(rm:*)"):
            with self.subTest(entry=entry):
                self.rejected("read role is read-only", lambda r: r["agents"]["claude"]["roles"]["read"]["allow"].append(entry))
                self.rejected("read role is read-only", lambda r: r["projects"][0]["extra_allow"]["read"].append(entry))
        config.parse(self.changed(lambda r: r["agents"]["claude"]["roles"]["write"]["allow"].append("Edit")))   # write may

    def test_a_role_with_only_deny_still_parses(self):
        config.parse(self.changed(lambda r: r["agents"]["claude"]["roles"]["read"].pop("allow")))

    def test_branch_templates(self):
        for template in ("agent/{key}-{run8:.0}", "agent/{key}-{run8!r}", "agent/{run8", "a}b{run8}", "agent/{key}"):
            with self.subTest(template=template):
                self.rejected("branch", lambda r: r["projects"][0].update(branch=template))
        config.parse(self.changed(lambda r: r["projects"][0].update(branch="x/{run8}")))

    def test_default_kind_names_a_pipeline(self):
        self.rejected("default_kind", lambda r: r["projects"][0].update(default_kind="build"))

    def test_report_and_pr_pipelines(self):
        self.rejected("read stages only", lambda r: self.stage(r, "investigate").update(role="write"))
        self.rejected("needs a write stage", lambda r: [s.update(role="read") for s in r["pipelines"]["deliver"]["stages"]])

    def test_a_pipeline_name_outside_the_allowed_characters(self):
        for name in ("de liver", "../x", "a/b", "dé", ""):
            with self.subTest(name=name):
                self.rejected("letters, digits", lambda r: r["pipelines"].update({name: r["pipelines"]["deliver"]}))

    def test_other_pipeline_rejections(self):
        self.rejected("unknown key", lambda r: r["pipelines"]["deliver"].update(extra=1))
        self.rejected("unknown key", lambda r: self.stage(r).update(prompts="x"))
        self.rejected(r"stages\[0\].role: Input should be 'write' or 'read'", lambda r: self.stage(r).update(role="admin"))
        self.rejected(r"stages\[0\].when: Input should be", lambda r: self.stage(r).update(when="never"))
        self.rejected("duplicate stage", lambda r: self.stage(r, i=1).update(name="author"))
        self.rejected(r"stages: List should have at least 1 item", lambda r: r["pipelines"]["deliver"].update(stages=[]))
        self.rejected(r"\[pipelines.deliver\].output: Input should be .pr., .report. or .design.", lambda r: r["pipelines"]["deliver"].update(output="merge"))
        self.rejected("limits|max_parallel", lambda r: r["limits"].update(max_parallel=0))
        self.rejected("plugins", lambda r: r["agents"]["claude"].update(plugins={"x": "yes"}))
        self.rejected("worktree_setup", lambda r: r["projects"][0].update(worktree_setup=["npm ci"]))
        self.rejected("worktree_dir", lambda r: r["projects"][0].update(worktree_dir="../out"))
        self.rejected("unknown key", lambda r: r["agents"]["claude"]["roles"]["write"].update(permit=[]))


class StageArgv(unittest.TestCase):
    REPO, WORKTREE, HOOKS = "/repo", "/repo/.claude/worktrees/run-L-1-ab12cd34", ".githooks"

    def argv(self, spec, role="write", resume=False, allow=("Read", "Edit"), session="11111111-2222-3333-4444-555555555555"):
        deny = ("Edit(//x/**)",) if role == "read" else ()
        return claude.stage_argv("claude", spec, allow, deny + enforce.deny_rules(self.REPO, self.WORKTREE, self.HOOKS),
                                 "/state/stage-settings.json", session, resume)

    def spec(self, **more):
        return StageSpec("author", "write", "author", "p.md", Caps(50, 2700), **more)

    def value(self, argv, flag):
        return argv[argv.index(flag) + 1]

    def test_the_flags_of_section_7_2(self):
        argv = self.argv(self.spec())
        self.assertEqual(argv[:2], ["claude", "-p"])
        self.assertEqual((self.value(argv, "--output-format"), self.value(argv, "--max-turns"), self.value(argv, "--permission-prompts")),
                         ("stream-json", "50", "none"))
        self.assertIn("--verbose", argv)
        self.assertIn("--strict-mcp-config", argv)
        self.assertEqual(self.value(argv, "--session-id"), "11111111-2222-3333-4444-555555555555")
        self.assertNotIn("--resume", argv)
        self.assertEqual(self.value(argv, "--allowedTools"), "Read,Edit")
        self.assertEqual(self.value(argv, "--settings"), "/state/stage-settings.json")

    def test_resume_replaces_session_id(self):
        argv = self.argv(self.spec(), resume=True)
        self.assertEqual(self.value(argv, "--resume"), "11111111-2222-3333-4444-555555555555")
        self.assertNotIn("--session-id", argv)

    def test_model_and_effort_only_when_the_stage_sets_them(self):
        plain = self.argv(self.spec())
        self.assertNotIn("--model", plain)
        self.assertNotIn("--effort", plain)
        both = self.argv(self.spec(model="sonnet", effort="low"))
        self.assertEqual((self.value(both, "--model"), self.value(both, "--effort")), ("sonnet", "low"))
        only_model = self.argv(self.spec(model="haiku"))
        self.assertEqual(self.value(only_model, "--model"), "haiku")
        self.assertNotIn("--effort", only_model)

    def test_deny_rules_are_absolute_and_cover_git_hooks_and_settings_in_both_trees(self):
        deny = self.value(self.argv(self.spec()), "--disallowedTools").split(",")
        for tool in ("Edit", "Write", "NotebookEdit"):
            for path in (f"{self.REPO}/.git/**", f"{self.REPO}/.githooks/**", f"{self.WORKTREE}/.githooks/**",
                         f"{self.REPO}/.claude/settings*", f"{self.WORKTREE}/.claude/settings*"):
                self.assertIn(f"{tool}(/{path})", deny)
        self.assertTrue(all(d.split("(", 1)[1].startswith("//") for d in deny if "(" in d))
        absolute = enforce.deny_rules(self.REPO, self.WORKTREE, "/etc/hooks")
        self.assertIn("Edit(//etc/hooks/**)", absolute)
        self.assertFalse(any(".githooks" in d for d in absolute))

    def test_paths_are_normalised_and_a_comma_is_refused(self):
        rules = enforce.deny_rules("/repo/", "/repo/w//", ".githooks/")
        self.assertIn("Edit(//repo/w/.githooks/**)", rules)
        self.assertFalse(any("//" in r.split("(", 1)[1][2:] for r in rules))
        with self.assertRaises(ValueError):
            enforce.deny_rules("/a b,c", "/a b,c/w", ".githooks")

    def test_stage_argv_refuses_what_config_would_have_refused(self):
        spec = self.spec()
        for allow in (("Bash(git push:*)",), ("Bash(gh pr:*)",), ("Edit", "Bash"), ("Bash(git log --format=%H,%s:*)",)):
            with self.assertRaises(ValueError, msg=allow):
                claude.stage_argv("claude", spec, allow, (), "/s.json", "11111111-2222-3333-4444-555555555555")
        with self.assertRaises(ValueError):
            claude.stage_argv("claude", spec, ("Read",), ("Edit(//a,b/**)",), "/s.json", "11111111-2222-3333-4444-555555555555")

    def test_the_role_deny_list_comes_with_it(self):
        deny = self.value(self.argv(self.spec(), role="read"), "--disallowedTools").split(",")
        self.assertIn("Edit(//x/**)", deny)

    def test_never_bare_and_never_a_permission_mode_override(self):
        for spec, role, resume in ((self.spec(), "write", False), (self.spec(model="m", effort="e"), "read", True)):
            argv = self.argv(spec, role, resume)
            self.assertNotIn("--bare", argv)
            self.assertNotIn("--dangerously-skip-permissions", argv)
            self.assertNotIn("--permission-mode", argv)
            self.assertFalse(any("bypassPermissions" in a for a in argv))

    def test_the_settings_file_enables_the_guard_and_the_plugins_map(self):
        self.assertEqual(claude.stage_settings("eng-laws@eng-laws", {"other@x": False}),
                         {"enabledPlugins": {"other@x": False, "eng-laws@eng-laws": True}})
        self.assertEqual(claude.stage_settings(None, {}), {"enabledPlugins": {}})

    def test_the_shipped_allow_lists_pass_the_forbidden_set(self):
        for entry in ("Read", "Grep", "Glob", "Edit", "Write", "Bash(git status:*)", "Bash(git diff:*)", "Bash(git add:*)",
                      "Bash(git commit:*)", "Bash(git log:*)", "Bash(git show:*)", "Bash(npm test)"):
            self.assertIsNone(enforce.forbidden(entry), entry)

    def test_the_stage_environment_is_the_allow_list(self):
        environ = {"HOME": "/home/o", "PATH": "/bin", "LANG": "C", "TERM": "xterm", "USER": "o", "SHELL": "/bin/zsh",
                   "PLANE_API_KEY": "secret", "PLANE_BASE_URL": "https://p", "GH_TOKEN": "t", "ANTHROPIC_API_KEY": "k",
                   "SWYD_PLANE_TASK_URL": "u"}
        env = claude.stage_env(environ)
        self.assertEqual(env, {"HOME": "/home/o", "PATH": "/bin", "LANG": "C", "TERM": "xterm", "USER": "o"})
        for name in ("PLANE_API_KEY", "PLANE_BASE_URL", "GH_TOKEN", "ANTHROPIC_API_KEY", "SWYD_PLANE_TASK_URL"):
            self.assertNotIn(name, env)
        self.assertEqual(claude.stage_env({"PATH": "/bin"}), {"PATH": "/bin"})


if __name__ == "__main__":
    unittest.main()
