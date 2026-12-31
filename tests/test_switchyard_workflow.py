"""P2d-1 (docs/designs/workflow.md 6.2, 6.4, 6.6): the plan block, scores, rubrics and workflows in the config, the store tables.
Run: python3 -m unittest discover -s tests -p "test_switchyard_workflow.py"
"""
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(__file__))

from switchyard.configuration import config
from switchyard.integrations import githost, tracker
from switchyard.runs import plan, records, store, verdict, workflow  # noqa: E402
from test_switchyard_design import DesignBase  # noqa: E402
from test_switchyard_events import LINE, captured  # noqa: E402
from test_switchyard_runs import raw_config  # noqa: E402


def block(entries):
    return "# Design\n\ntext\n\n```switchyard-plan\n" + json.dumps(entries) + "\n```\n"


ENTRY = {"id": "S1", "title": "First", "brief": "Do it.", "criteria": ["a file exists"]}


class Plan(unittest.TestCase):
    def test_a_good_plan_parses_with_dependencies(self):
        entries = plan.parse(block([ENTRY, dict(ENTRY, id="S2", title="Second", depends_on=["S1"])]))
        self.assertEqual([(e.id, e.depends_on) for e in entries], [("S1", ()), ("S2", ("S1",))])
        self.assertEqual(entries[0].criteria, ("a file exists",))

    def test_what_is_refused(self):
        bad = {
            "no block": "# Design\n",
            "two blocks": block([ENTRY]) + block([ENTRY]),
            "not json": "```switchyard-plan\n[{\n```\n",
            "empty": block([]),
            "not a list": "```switchyard-plan\n{}\n```\n",
            "unknown key": block([dict(ENTRY, size=3)]),
            "no title": block([dict(ENTRY, title=" ")]),
            "no criteria": block([dict(ENTRY, criteria=[])]),
            "blank criterion": block([dict(ENTRY, criteria=["  "])]),
            "bad id": block([dict(ENTRY, id="../x")]),
            "duplicate id": block([ENTRY, ENTRY]),
            "unknown dependency": block([dict(ENTRY, depends_on=["S9"])]),
            "self dependency": block([dict(ENTRY, depends_on=["S1"])]),
            "repeated dependency": block([ENTRY, dict(ENTRY, id="S2", depends_on=["S1", "S1"])]),
            "cycle": block([dict(ENTRY, depends_on=["S2"]), dict(ENTRY, id="S2", depends_on=["S1"])]),
            "depends_on not a list": block([dict(ENTRY, depends_on="S1")]),
            "depends_on not strings": block([dict(ENTRY, depends_on=[1])]),
            "entry not an object": block(["x"]),
            "criterion not a string": block([dict(ENTRY, criteria=[1])]),
            "deeply nested": "```switchyard-plan\n" + "[" * 100000 + "\n```\n",
            "too many": block([dict(ENTRY, id=f"S{i}") for i in range(plan.MAX_ENTRIES + 1)]),
        }
        for name, text in bad.items():
            with self.subTest(name), self.assertRaises(plan.PlanError):
                plan.parse(text)

    def test_a_crlf_document_parses(self):
        self.assertEqual(len(plan.parse(block([ENTRY]).replace("\n", "\r\n"))), 1)

    def test_the_cycle_message_names_the_path(self):
        with self.assertRaisesRegex(plan.PlanError, "S1 -> S2 -> S1"):
            plan.parse(block([dict(ENTRY, depends_on=["S2"]), dict(ENTRY, id="S2", depends_on=["S1"])]))

    def test_the_hash_changes_with_what_the_tracker_shows_and_with_nothing_else(self):
        a = plan.parse(block([ENTRY]))[0]
        b = plan.parse(block([dict(ENTRY, depends_on=[])]))[0]
        self.assertEqual(plan.entry_hash(a), plan.entry_hash(b))
        for change in ({"brief": "Other."}, {"title": "Other"}, {"criteria": ["x"]}):
            self.assertNotEqual(plan.entry_hash(a), plan.entry_hash(plan.parse(block([dict(ENTRY, **change)]))[0]), change)
        self.assertEqual(plan.entry_hash(a), plan.entry_hash(plan.parse(block([dict(ENTRY, id="Z9")]))[0]))      # the id is not shown by the tracker


class Scores(unittest.TestCase):
    DIMS = ["fit", "scope"]

    def test_scores_parse_in_the_rubrics_order_with_emphasis_and_a_scale(self):
        text = "PASS\n\n## Scores\n- **scope**: 7/10 - a bit wide\nfit: 9 maps to the brief\n"
        self.assertEqual(verdict.scores(text, self.DIMS), [("fit", 9, "maps to the brief"), ("scope", 7, "a bit wide")])

    def test_a_missing_or_unreadable_section_or_line_fails(self):
        bad = ["no section", "## Scores\nfit: 9 ok\n", "## Scores\nfit: 9 ok\nscope: 11 ok\n", "## Scores\nfit: 0 ok\nscope: 5 ok\n",
               "## Scores\nfit: 9 ok\nscope: 5 ok\nfit: 5 again\n", "## Scores\nfit: 9 ok\nscope: 5 ok\nextra: 5 no\n",
               "## Scores\nfit: 9\nscope: 5 ok\n", "## Scores\nfit nine\nscope: 5 ok\n",
               "## Scores\nfit: 100 ok\nscope: 5 ok\n", "## Scores\nfit: 9.5 ok\nscope: 5 ok\n"]
        for text in bad:
            with self.subTest(text=text), self.assertRaises(verdict.ScoreError):
                verdict.scores(text, self.DIMS)


def pipelines(raw):
    stage = {"name": "write", "role": "write", "agent": "author", "prompt": "Do {task}", "caps": {"turns": 10, "seconds": 100}}
    review = {"name": "review", "role": "read", "agent": "claude", "prompt": "Review", "caps": {"turns": 10, "seconds": 100}}
    raw["pipelines"]["design"] = {"output": "design", "run_caps": {"turns": 30, "seconds": 300}, "stages": [stage, review]}
    raw["rubrics"] = {"design": {"dimensions": [{"id": "fit", "question": "Fits?", "high_means": "every part maps"}]}}
    raw["workflows"] = {"design": {"phases": [{"name": "design", "pipeline": "design", "rubric": "design"},
                                              {"name": "implement", "pipeline": "deliver"}]}}
    return raw


class Parsing(unittest.TestCase):
    def raw(self):
        return pipelines(copy.deepcopy(raw_config("/tmp")))

    def test_rubrics_and_workflows_parse(self):
        cfg = config.parse(self.raw())
        self.assertEqual(cfg.rubrics["design"].dimensions[0].id, "fit")
        wf = cfg.workflows["design"]
        self.assertEqual((wf.phases[0].name, wf.phases[0].rubric, wf.phases[1].pipeline, wf.design_dir, wf.max_revisions),
                         ("design", "design", "deliver", "docs/designs", 3))
        self.assertEqual(cfg.pipelines["design"].output, "design")

    def test_what_is_refused(self):
        def change(fn):
            raw = self.raw()
            fn(raw)
            return raw
        cases = {
            "unknown pipeline": lambda r: r["workflows"]["design"]["phases"][1].update(pipeline="nope"),
            "unknown rubric": lambda r: r["workflows"]["design"]["phases"][0].update(rubric="nope"),
            "design phase on a pr pipeline": lambda r: r["workflows"]["design"]["phases"][0].update(pipeline="deliver"),
            "implement phase on a design pipeline": lambda r: r["workflows"]["design"]["phases"][1].update(pipeline="design"),
            "implement first": lambda r: r["workflows"]["design"]["phases"].reverse(),
            "no phases": lambda r: r["workflows"]["design"].update(phases=[]),
            "bad phase name": lambda r: r["workflows"]["design"]["phases"][1].update(name="build"),
            "design_dir absolute": lambda r: r["workflows"]["design"].update(design_dir="/etc"),
            "design_dir up": lambda r: r["workflows"]["design"].update(design_dir="docs/../.."),
            "design_dir hidden": lambda r: r["workflows"]["design"].update(design_dir=".github/x"),
            "design_dir hidden inside": lambda r: r["workflows"]["design"].update(design_dir="docs/.github/workflows"),
            "design_dir empty segment": lambda r: r["workflows"]["design"].update(design_dir="docs//x"),
            "design_dir dot segment": lambda r: r["workflows"]["design"].update(design_dir="docs/./x"),
            "design_dir backslash": lambda r: r["workflows"]["design"].update(design_dir="docs\\x"),
            "a design pipeline as default_kind": lambda r: r["projects"][0].update(default_kind="design"),
            "max_revisions zero": lambda r: r["workflows"]["design"].update(max_revisions=0),
            "empty rubric": lambda r: r["rubrics"]["design"].update(dimensions=[]),
            "duplicate dimension": lambda r: r["rubrics"]["design"]["dimensions"].append(r["rubrics"]["design"]["dimensions"][0]),
            "bad dimension id": lambda r: r["rubrics"]["design"]["dimensions"][0].update(id="Fit"),
            "blank question": lambda r: r["rubrics"]["design"]["dimensions"][0].update(question=" "),
            "unknown key": lambda r: r["rubrics"]["design"].update(scale=5),
            "design pipeline without a write stage": lambda r: r["pipelines"]["design"]["stages"].pop(0),
        }
        for name, fn in cases.items():
            with self.subTest(name), self.assertRaises(config.ConfigError):
                config.parse(change(fn))

    def test_a_config_without_them_has_none(self):
        cfg = config.parse(raw_config("/tmp"))
        self.assertEqual((cfg.rubrics, cfg.workflows), ({}, {}))


class Tables(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = [1000]
        self.st = store.Store(os.path.join(self.tmp.name, "s.db"), clock=lambda: self.t[0])

    def tearDown(self):
        self.st.close()
        self.tmp.cleanup()

    def test_one_active_workflow_per_task_and_its_transitions(self):
        self.st.start_workflow("w1", "ex", "1", "design")
        with self.assertRaises(store.ActiveRun):
            self.st.start_workflow("w2", "ex", "1", "design")
        self.st.start_workflow("w3", "ex", "2", "design")                              # another task is free
        self.st.transition("w1", "awaiting_owner", "switchyard", "review_ready", expect=("designing", "revising"), design_pr=7)
        w = self.st.workflow("w1")
        self.assertEqual((w["state"], w["design_pr"], w["ended_at"]), ("awaiting_owner", 7, None))
        self.assertEqual([(r["from_state"], r["to_state"], r["actor"]) for r in self.st.transitions_of("w1")],
                         [(None, "designing", "owner"), ("designing", "awaiting_owner", "switchyard")])

    def test_ending_frees_the_claim_and_retry_takes_it_back_unless_another_is_active(self):
        self.st.start_workflow("w1", "ex", "1", "design")
        self.st.transition("w1", "failed", "switchyard", "failed", expect="designing")
        self.assertIsNotNone(self.st.workflow("w1")["ended_at"])
        self.st.start_workflow("w2", "ex", "1", "design")                              # a new one while the first has ended
        with self.assertRaisesRegex(store.StoreError, "already has an active workflow"):
            self.st.transition("w1", "designing", "owner", "retry", expect="failed")
        self.assertEqual(self.st.workflow("w1")["state"], "failed")                    # nothing changed
        self.st.transition("w2", "stopped", "owner", "stop", expect="designing")
        self.st.transition("w1", "designing", "owner", "retry", expect="failed")
        self.assertIsNone(self.st.workflow("w1")["ended_at"])

    def test_the_listing_holds_every_design_however_many_have_ended(self):
        def add(wid, state=None):
            self.t[0] += 1
            self.st.start_workflow(wid, "ex", wid, "design")
            if state:
                self.st.transition(wid, state, "switchyard", state, expect="designing")

        for n in range(8):
            add(f"ready{n}", "ready")
        for n in range(6):
            add(f"failed{n}", "failed")
        add("live")
        flows = workflow.Workflows(mock.Mock(store=self.st))
        self.assertEqual([w["id"] for w in flows.listing()],
                         ["live", *[f"failed{n}" for n in range(5, -1, -1)], *[f"ready{n}" for n in range(7, -1, -1)]])

    def test_expect_refuses_a_state_that_has_moved(self):
        self.st.start_workflow("w1", "ex", "1", "design")
        with self.assertRaisesRegex(store.StoreError, "not awaiting_owner"):
            self.st.transition("w1", "approved", "owner", "x", expect="awaiting_owner")
        self.assertEqual(len(self.st.transitions_of("w1")), 1)

    def test_an_ended_workflow_other_than_failed_cannot_be_reopened_or_re_ended(self):
        self.st.start_workflow("w1", "ex", "1", "design")
        self.st.transition("w1", "stopped", "owner", "stop", expect="designing")
        ended = self.st.workflow("w1")["ended_at"]
        for to in ("failed", "designing"):
            with self.subTest(to), self.assertRaisesRegex(store.StoreError, "has ended"):
                self.st.transition("w1", to, "switchyard", "late", expect="stopped")
        self.assertEqual(self.st.workflow("w1")["ended_at"], ended)

    def test_set_child_and_transition_refuse_what_is_not_there(self):
        self.st.start_workflow("w1", "ex", "1", "design")
        with self.assertRaisesRegex(store.StoreError, "no child"):
            self.st.set_child("w1", "S9", task_ref="1")
        with self.assertRaises(store.StoreError):
            self.st.set_child("w1", "S9")
        with self.assertRaises(store.StoreError):
            self.st.add_child("w1", "S1", "S0", "h")
        with self.assertRaises(store.StoreError):
            self.st.transition("w1", "approvd", "owner", "x", expect="designing")
        with self.assertRaises(store.StoreError):
            self.st.transition("nope", "approved", "owner", "x", expect="designing")
        with self.assertRaisesRegex(store.StoreError, "names the state it expects"):
            self.st.transition("w1", "approved", "owner", "x")

    def test_a_child_written_twice_is_a_store_error(self):
        self.st.start_workflow("w1", "ex", "1", "design")
        self.st.add_child("w1", "S1", [], "h")
        with self.assertRaises(store.StoreError):
            self.st.add_child("w1", "S1", [], "h")

    def test_bad_actor_and_bad_fields_are_refused(self):
        self.st.start_workflow("w1", "ex", "1", "design")
        with self.assertRaises(store.StoreError):
            self.st.transition("w1", "approved", "model", "x", expect="designing")
        with self.assertRaises(store.StoreError):
            self.st.transition("w1", "approved", "owner", "x", expect="designing", state="ready")

    def test_children_scores_and_the_run_columns(self):
        self.st.start_workflow("w1", "ex", "1", "design")
        self.st.add_child("w1", "S1", [], "h1")
        self.st.add_child("w1", "S2", ["S1"], "h2")
        self.st.set_child("w1", "S1", task_ref="9", task_key="L-9")
        children = self.st.children_of("w1")
        self.assertEqual([(c["plan_id"], c["task_ref"], c["depends_on"]) for c in children], [("S1", "9", []), ("S2", None, ["S1"])])
        with self.assertRaises(store.StoreError):
            self.st.set_child("w1", "S1", foo=1)
        self.st.start_run("r1", "ex", "1", {}, "claude", "/w", "b", "base", workflow_id="w1", plan_id="S1")
        self.assertEqual((self.st.run("r1")["workflow_id"], self.st.run("r1")["plan_id"]), ("w1", "S1"))
        self.st.add_stage("r1", 1, "review", "claude")
        self.st.add_scores("r1", 1, "design", [("fit", 9, "ok"), ("scope", 7, "wide")])
        self.assertEqual([(s["dimension"], s["value"]) for s in self.st.scores_of("r1")], [("fit", 9), ("scope", 7)])
        for bad in ([("fit", 9.5, "float")], [("fit", 9, "ok"), ("scope", 11, "x")], [("fit", 9, " ")]):
            with self.subTest(bad=bad), self.assertRaises(store.StoreError):
                self.st.add_scores("r1", 1, "design", bad)
        self.assertEqual(len(self.st.scores_of("r1")), 2)

    def test_an_older_store_gains_the_run_columns(self):
        path = os.path.join(self.tmp.name, "old.db")
        import sqlite3
        db = sqlite3.connect(path)
        db.executescript("CREATE TABLE runs (id TEXT PRIMARY KEY, project TEXT NOT NULL, task_ref TEXT NOT NULL, task_snapshot TEXT NOT NULL,"
                         " author TEXT NOT NULL, worktree TEXT NOT NULL, branch TEXT NOT NULL, base_commit TEXT NOT NULL,"
                         " started_at INTEGER NOT NULL, ended_at INTEGER, outcome TEXT);")
        db.commit()
        db.close()
        st = store.Store(path)
        st.start_run("r1", "ex", "1", {}, "claude", "/w", "b", "base", workflow_id=None)
        self.assertIn("workflow_id", st.run("r1"))
        st.close()


# the `local` tracker, except that `create_child` exits 1
NO_CHILDREN = """import io, json, sys
from switchyard.adapters import local
request = sys.stdin.read()
if json.loads(request)["op"] == "create_child":
    sys.exit("no child today")
sys.stdin = io.StringIO(request)
sys.exit(local.main())
"""


class Failures(DesignBase):
    """What a failure in a workflow leaves behind (observability.md 5.2 rows A58, A60 and A61)."""

    def events(self, kind):
        return records.query(self.r.store, kind=(kind,), limit=500)

    def test_a_design_file_that_cannot_be_read_is_a_git_error_once_in_300_seconds(self):
        wid = self.start()["workflow_id"]
        sha = self.head(wid)
        self.view(sha=sha)
        self.r.store.db.execute("UPDATE workflows SET design_path = 'docs/designs/missing.md' WHERE id = ?", (wid,))
        row = self.state(wid)
        now = [self.r.store.clock()]
        self.r.store.clock = lambda: now[0]

        def plan_at():
            with self.assertRaisesRegex(workflow.WorkflowError, "could not be read"):
                self.flows.plan_at(self.flows.project_of(row), row, sha)

        def document():
            self.assertIn("could not be read", self.flows.document(row)["problems"][0])

        def reads():
            return [e for e in self.events("git_error") if e["data"]["what"] == "design file read"]

        for name, call in (("plan_at", plan_at), ("document", document)):
            with self.subTest(name):
                now[0] += store.THROTTLE_S          # past the window of the call before
                before = len(reads())
                call()
                call()
                self.assertEqual(len(reads()), before + 1)
                self.assertEqual(reads()[0]["data"]["workflow"], wid)

    def test_a_child_that_cannot_be_made_is_a_tracker_error_and_the_workflow_stays_approved(self):
        wid = self.start()["workflow_id"]
        sha = self.head(wid)
        self.view(sha=sha)
        self.r.config.trackers["t"] = ("env", f"PYTHONPATH={ROOT}", sys.executable, "-c", NO_CHILDREN, self.tracker_file)
        done = self.flows.approve(wid, sha)
        self.assertIn("no child today", done["children_error"])
        self.assertEqual(self.state(wid)["state"], "approved")
        self.assertEqual([(e["data"]["workflow"], e["task"]) for e in self.events("tracker_error")], [(wid, "L-1")])

    def test_a_child_failure_that_is_neither_the_trackers_nor_gits_is_a_background_error(self):
        wid = self.start()["workflow_id"]
        sha = self.head(wid)
        self.view(sha=sha)
        with mock.patch.object(tracker, "list_children", side_effect=KeyError("ref")):
            self.flows.approve(wid, sha)
        (event,) = self.events("background_error")
        data = event["data"]
        self.assertEqual((data["where"], data["error_type"], data["workflow"], data["what"], event["task"]),
                         ("workflow.create_children", "KeyError", wid, "children of a design", "L-1"))
        self.assertEqual(self.events("tracker_error"), [])

    def git_errors(self, what):
        """(workflow, task, run, error) of each `git_error` of one step, newest first."""
        return [(e["data"]["workflow"], e["task"], e["run_id"], e["data"]["error"]) for e in self.events("git_error") if e["data"]["what"] == what]

    def freeze_clock(self):
        """The store's clock, held still; add to `[0]` to move it past a throttle window."""
        now = [self.r.store.clock()]
        self.r.store.clock = lambda: now[0]
        return now

    def fails_twice_and_says_it_once(self, what, call, wid, error="boom"):
        for _ in range(2):
            with self.assertRaisesRegex(workflow.WorkflowError, "could not be read"):
                call()
        ((workflow_id, key, run_id, text),) = self.git_errors(what)
        self.assertEqual((workflow_id, key, run_id), (wid, "L-1", None))
        self.assertIn(error, text)

    def show_times_out(self):
        real = subprocess.run

        def run(args, *rest, **kw):
            if "show" in args:
                raise subprocess.TimeoutExpired(args, 60)
            return real(args, *rest, **kw)
        return mock.patch.object(subprocess, "run", run)

    def test_a_design_file_read_that_raises_or_times_out_is_a_git_error(self):
        wid = self.start()["workflow_id"]
        sha = self.head(wid)
        self.view(sha=sha)
        row = self.state(wid)
        missing = dict(row, design_path="docs/designs/missing.md")        # `document` fetches only after a `git show` that failed
        now = self.freeze_clock()

        def plan_at():
            with self.assertRaisesRegex(workflow.WorkflowError, "could not be read"):
                self.flows.plan_at(self.flows.project_of(row), row, sha)

        def document(of):
            self.assertIn("could not be read", self.flows.document(of)["problems"][0])

        fetch = lambda: mock.patch.object(githost, "fetch_origin", side_effect=githost.GitHostError("fetch boom"))
        for name, patch, call, error in (("plan_at fetch", fetch, plan_at, "fetch boom"),
                                         ("plan_at show", self.show_times_out, plan_at, "timed out"),
                                         ("document fetch", fetch, lambda: document(missing), "fetch boom"),
                                         ("document show", self.show_times_out, lambda: document(row), "timed out")):
            with self.subTest(name):
                now[0] += store.THROTTLE_S
                before = len(self.git_errors("design file read"))
                with patch():
                    call()
                    call()
                found = self.git_errors("design file read")
                self.assertEqual(len(found), before + 1)
                self.assertEqual(found[0][:2], (wid, "L-1"))
                self.assertIn(error, found[0][3])

    def test_a_comment_that_cannot_be_posted_on_the_design_pr_is_a_git_error(self):
        wid = self.start()["workflow_id"]
        with mock.patch.object(githost, "pr_comment", side_effect=githost.GitHostError("boom")):
            self.flows.record(self.state(wid), "a step", "a record")
        self.assertEqual(self.git_errors("workflow record on the pr"), [(wid, "L-1", None, "boom")])
        self.assertEqual(self.events("tracker_error"), [])

    def test_owner_comments_that_cannot_be_read_are_a_git_error_and_the_request_text_stays(self):
        out = self.start()
        wid = out["workflow_id"]
        self.r.store.transition(wid, "revising", "owner", "Cut S2.", expect="awaiting_owner")
        with mock.patch.object(githost, "pr_view", side_effect=githost.GitHostError("boom")):
            text = self.flows.owner_comment_text(self.r.store.run(out["run_id"]))
        self.assertEqual(text, "- Cut S2.")
        self.assertEqual(self.git_errors("owner comments"), [(wid, "L-1", out["run_id"], "boom")])

    def test_a_tracker_that_cannot_be_read_at_start_is_a_tracker_error_with_the_ref(self):
        with mock.patch.object(tracker, "fetch_task", side_effect=tracker.TrackerError("down")):
            with self.assertRaisesRegex(workflow.WorkflowError, "could not be read"):
                self.flows.start("ex", "1")
        self.assertEqual([(e["data"]["what"], e["data"]["error"], e["task"]) for e in self.events("tracker_error")],
                         [("start: fetch", "down", "1")])

    def test_a_pr_that_cannot_be_read_for_request_changes_or_approve_is_a_git_error_once(self):
        wid = self.start()["workflow_id"]
        sha = self.head(wid)
        self.freeze_clock()
        with mock.patch.object(githost, "pr_view", side_effect=githost.GitHostError("boom")):
            for what, call in (("request changes: comments", lambda: self.flows.request_changes(wid, "Cut S2.")),
                               ("approve: pr view", lambda: self.flows.approve(wid, sha))):
                with self.subTest(what):
                    self.fails_twice_and_says_it_once(what, call, wid)

    def test_a_drawer_reload_with_a_pr_that_cannot_be_read_says_it_once(self):
        wid = self.start()["workflow_id"]
        self.freeze_clock()
        with mock.patch.object(githost, "pr_view", side_effect=githost.GitHostError("boom")):
            for _ in range(2):
                self.assertIn("boom", self.flows.document(self.state(wid))["problems"])
        self.assertEqual(self.git_errors("document: pr view"), [(wid, "L-1", None, "boom")])

    def test_a_merge_that_cannot_be_read_is_a_git_error_of_the_design_and_of_the_child(self):
        wid = self.start()["workflow_id"]
        sha = self.head(wid)
        self.view(sha=sha)
        self.flows.approve(wid, sha)
        self.freeze_clock()
        with mock.patch.object(githost, "pr_view", side_effect=githost.GitHostError("boom")):
            self.fails_twice_and_says_it_once("design merged", lambda: self.flows.run_child(wid, "S1"), wid)
        with open(os.path.join(self.bin, "view.json")) as f:
            view = json.load(f)
        with open(os.path.join(self.bin, "view.json"), "w") as f:
            json.dump(dict(view, state="MERGED"), f)
        self.r.join(self.flows.run_child(wid, "S1")["run_id"], 60)          # a child's run, whose branch is then asked about
        with mock.patch.object(githost, "prs_of_branch", side_effect=githost.GitHostError("boom")):
            self.fails_twice_and_says_it_once("child merged", lambda: self.flows.run_child(wid, "S1"), wid)

    def test_a_design_run_that_ends_after_the_owners_stop_is_only_a_line(self):
        out = self.start()
        self.flows.stop(out["workflow_id"])
        run = self.r.store.run(out["run_id"])
        before = len(records.query(self.r.store, limit=500))
        _, lines = captured(lambda: self.flows.on_design_end(run, "failed", {}))
        self.assertEqual(len(lines), 1, lines)
        self.assertRegex(lines[0], LINE)
        self.assertIn(" INFO workflow ", lines[0])
        self.assertEqual(len(records.query(self.r.store, limit=500)), before)

    def test_a_design_outcome_that_is_lost_is_a_background_error(self):
        out = self.start()
        wid = out["workflow_id"]
        self.r.store.transition(wid, "failed", "switchyard", "forced", expect="awaiting_owner")
        captured(lambda: self.flows.on_design_end(self.r.store.run(out["run_id"]), "review_ready", {}))
        (event,) = self.events("background_error")
        self.assertEqual((event["data"]["where"], event["data"]["outcome"], event["data"]["state"], event["data"]["workflow"], event["run_id"]),
                         ("workflow.on_design_end", "review_ready", "failed", wid, out["run_id"]))


if __name__ == "__main__":
    unittest.main()
