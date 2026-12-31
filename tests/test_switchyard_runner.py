"""P2c-3 (design workflow.md section 7): the runner. A fake `claude` and a fake `gh`, the `local` tracker, a scratch repository
with a bare remote; no real agent runs.
Run: python3 -m unittest discover -s tests -v
"""
import contextlib
import copy
import dataclasses
import datetime
import http.client
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(__file__))

from switchyard.runs import collector, records, runner, scheduler, store, verdict
from switchyard.runs.runner import recovery
from switchyard.runs.runner import types as run_types
from switchyard.configuration import config, defaults
from switchyard.integrations import githost, tracker
from switchyard.agents import mcp, selftest
from switchyard import web  # noqa: E402
from switchyard.agents.drivers import claude  # noqa: E402
from test_switchyard_runs import STATES, raw_config, task  # noqa: E402
from test_switchyard_logs import LINE  # noqa: E402

FAKE_CLAUDE = r'''
import json, os, re, subprocess, sys, time
here = os.path.dirname(os.path.abspath(sys.argv[0]))
args = sys.argv[1:]
if args == ["--version"]:
    print("2.1.999 (Claude Code)"); sys.exit(0)
if args[:2] == ["plugin", "list"]:
    print(json.dumps([{"id": "eng-laws@eng-laws", "version": "0.1.3", "installPath": os.path.join(here, "plugin")}])); sys.exit(0)
_beh = json.load(open(os.path.join(here, "behavior.json"))) if os.path.exists(os.path.join(here, "behavior.json")) else {}
for _ in range(_beh.get("default", {}).get("flood", 0)):       # output before the prompt is read: a parent that writes first deadlocks
    print(json.dumps({"type": "system", "subtype": "hook_started", "pad": "x" * 1000}), flush=True)
prompt = sys.stdin.read()
kinds = (("Findings to address", "fix"), ("You are the author", "author"), ("cold reviewer", "review"), ("cold checker of an investigation", "answers"),
         ("cold checker", "criteria"), ("investigating task", "investigate"))
kind = next((k for marker, k in kinds if marker in prompt), "answer" if "--resume" in args else "other")
records = os.path.join(here, "record.jsonl")
prior = [json.loads(l) for l in open(records)] if os.path.exists(records) else []
count = sum(1 for r in prior if r["kind"] == kind)
with open(records, "a") as f:
    f.write(json.dumps({"kind": kind, "argv": args, "cwd": os.getcwd(), "env": sorted(os.environ), "prompt": prompt,
                        "settings": json.load(open(args[args.index("--settings") + 1])) if "--settings" in args else None}) + "\n")
beh = json.load(open(os.path.join(here, "behavior.json"))) if os.path.exists(os.path.join(here, "behavior.json")) else {}
b = {**beh.get("default", {}), **beh.get(kind, {})}
session = args[args.index("--session-id") + 1] if "--session-id" in args else args[args.index("--resume") + 1]
plugins = [] if b.get("no_guard") else [{"name": "eng-laws", "source": "eng-laws@eng-laws", "version": "0.1.3"}]
print(json.dumps({"type": "system", "subtype": "hook_started", "session_id": session}), flush=True)
print(json.dumps(dict({"type": "system", "subtype": "init", "session_id": session, "claude_code_version": "2.1.999", "plugins": plugins,
                      "tools": ["Bash", "Read"]}, **({"model": b["model_seen"]} if b.get("model_seen") else {}))), flush=True)
if b.get("print_env"):                                         # the whole environment into the stage's output
    print(json.dumps({"type": "system", "subtype": "env", "env": dict(os.environ)}), flush=True)
for _ in range(b.get("rounds", 0)):                            # tool rounds before the sleep: an assistant line, then its tool result
    print(json.dumps({"type": "assistant", "message": {"id": "m", "content": []}}), flush=True)
    print(json.dumps({"type": "user", "message": {"role": "user", "content": []}}, separators=(",", ":")), flush=True)
for i, u in enumerate(b.get("usage_rounds", [])):              # a message that says its counts, written twice (a text block and a tool block) with one id
    for _ in range(2):
        print(json.dumps({"type": "assistant", "message": {"id": "msg" + str(i), "content": [], "usage": dict(u, output_tokens=7)}}, separators=(",", ":")), flush=True)
if b.get("open_tool"):                                         # a call whose result has not come: the stage is in the middle of this tool
    print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "x"}, {"type": "tool_use", "id": "t", "name": b["open_tool"],
                      "input": {"command": b["secret"]}}]}}, separators=(",", ":")), flush=True)
if b.get("sleep"):
    time.sleep(b["sleep"])
if b.get("bg_child"):
    child = subprocess.Popen(["sleep", "300"])
    open(os.path.join(here, "bg.pid"), "w").write(str(child.pid))
if kind in ("author", "fix") and b.get("commit", True):
    for path in b.get("touch", [f"{kind}-{count}.txt"]):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        open(path, "w").write(b.get("content", {}).get(path, f"{kind} {count}\n"))
    subprocess.run(["git", "add", "-A"], check=True)
    subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@example.test", "commit", "-q", "-m", b.get("message", f"{kind} {count}")], check=True)
for path in b.get("loose", []):                                # written after the commit: never added
    open(path, "w").write("loose\n")
util = b.get("util", 0.2)
refused = {k: b[v] for k, v in (("rateLimitType", "window"), ("resetsAt", "resets_at")) if v in b}    # what a refusing event names
print(json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": b.get("limit_status", "allowed"), **refused, "unifiedWindows": {
    "five_hour": {"utilization": util, "resetsAt": 1900000000, "status": "allowed"},
    "seven_day": {"utilization": 0.1, "resetsAt": 1900100000, "status": "allowed"}}}}), flush=True)
texts = b.get("texts")
text = texts[min(count, len(texts) - 1)] if texts else b.get("text", "done")
result = {"type": "result", "subtype": b.get("subtype", "success"), "is_error": bool(b.get("is_error")), "num_turns": b.get("turns", 3), "result": text}
if "usage" in b:
    result["usage"], result["total_cost_usd"] = b["usage"], b.get("cost")
print(json.dumps(result), flush=True)
if b.get("linger"):                                            # the result is written and the process does not exit
    time.sleep(b["linger"])
sys.exit(b.get("exit", 0))
'''
FAKE_GH = r'''
import json, os, sys
here = os.path.dirname(os.path.abspath(sys.argv[0]))
with open(os.path.join(here, "gh.jsonl"), "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd()}) + "\n")
if sys.argv[1:3] == ["pr", "create"]:
    print("https://github.com/example/repo/pull/7")
elif sys.argv[1:3] == ["api", "user"]:
    print("the-owner")
elif sys.argv[1:3] == ["pr", "view"]:
    path = os.path.join(here, "view.json")
    print(open(path).read() if os.path.exists(path) else json.dumps({"headRefOid": "", "state": "OPEN", "comments": [], "reviews": []}))
elif sys.argv[1:3] == ["pr", "merge"]:
    path = os.path.join(here, "merge-error.txt")
    if os.path.exists(path):
        sys.stderr.write(open(path).read()); sys.exit(1)
elif sys.argv[1:3] == ["pr", "comment"]:
    path = os.path.join(here, "comment-error.txt")
    if os.path.exists(path):
        sys.stderr.write(open(path).read()); sys.exit(1)
elif sys.argv[1:3] == ["pr", "ready"]:
    path = os.path.join(here, "ready-error.txt")
    if os.path.exists(path):
        sys.stderr.write(open(path).read()); sys.exit(1)
elif sys.argv[1:3] == ["pr", "list"]:
    path = os.path.join(here, "probe-error.txt")
    if "--limit" in sys.argv and "--head" not in sys.argv and os.path.exists(path):     # the dispatch gate's read only
        sys.stderr.write(open(path).read()); sys.exit(1)
    path = os.path.join(here, "prs.json")
    print(open(path).read() if os.path.exists(path) else "[]")
'''
PASS = "AC1: PASS file.txt:1\nAC2: PASS test.py:3\n## Findings\n"
FAIL = "AC1: PASS file.txt:1\nAC2: FAIL no test for it\n## Findings\nAC2 has no test\n"
TURN_CAPPED = {"subtype": "error_max_turns", "is_error": True, "exit": 1, "turns": 51, "text": ""}        # the behavior of a stage over its turn cap (it commits first)
# names a general review question may not use: this repository, languages, frameworks
NAMES = re.compile(r"\b(switchyard|python|javascript|typescript|java|kotlin|swift|ruby|rust|golang|php|scala|elixir|sqlite|postgres|django|flask|fastapi|rails|"
                   r"spring|react|vue|angular|node|express|pytest|unittest|asyncio|pydantic)\b", re.I)


def pipelines():
    def stage(name, role, agent, prompt, turns, seconds, **more):
        return dict({"name": name, "role": role, "agent": agent, "prompt": prompt, "caps": {"turns": turns, "seconds": seconds}}, **more)
    return {
        "deliver": {"output": "pr", "run_caps": {"turns": 215, "seconds": 9900}, "stages": [
            stage("author", "write", "author", "prompts/author.md", 50, 2700, asks=True),
            stage("review", "read", "claude", "prompts/review.md", 25, 900),
            stage("fix", "write", "author", "prompts/fix.md", 40, 1800, when="on_findings", asks=True),
            stage("final_check", "read", "claude", "prompts/criteria.md", 25, 900, when="after_fix")]},
        "investigate": {"output": "report", "run_caps": {"turns": 125, "seconds": 6300}, "stages": [
            stage("investigate", "read", "author", "prompts/investigate.md", 50, 2700, asks=True),
            stage("criteria_check", "read", "claude", "prompts/answers.md", 25, 900)]},
    }


def unset_states(raw):
    for key in ("state_in_progress", "state_in_review"):
        raw["projects"][0].pop(key, None)
    raw["projects"][0]["auto_dispatch"] = False             # auto_dispatch needs both names (workflow.md 5D.1): these tests are about an owner's run


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        scratch = os.path.join(self.dir, "scratch")
        os.mkdir(scratch)
        self.remote, self.repo, _ = selftest.make_scratch(scratch)
        subprocess.run(["git", "-C", self.repo, "worktree", "remove", "--force", os.path.join(self.repo, ".claude", "worktrees", "selftest")], check=True)
        subprocess.run(["git", "-C", self.repo, "branch", "-D", "selftest-run"], check=True, capture_output=True)
        self.hook_log = os.path.join(self.dir, "pre-push.log")
        hook = os.path.join(self.repo, ".githooks", "pre-push")                      # an uncommitted edit of the main checkout's hook
        with open(hook) as f:
            text = f.read()
        with open(hook, "w") as f:
            f.write(text.replace("exit 0\n", f'echo "$PWD $@" >> {self.hook_log}\nexit 0\n'))
        bin_dir = os.path.join(self.dir, "bin")
        os.makedirs(os.path.join(bin_dir, "plugin"))
        with open(os.path.join(bin_dir, "plugin", "ENGINEERING_LAWS.md"), "w") as f:
            f.write("LAWS-TEXT: be careful\n")
        self.bin = bin_dir
        for name, body in (("claude", FAKE_CLAUDE), ("gh", FAKE_GH)):
            path = os.path.join(bin_dir, name)
            with open(path, "w") as f:
                f.write(f"#!{sys.executable} -S\n{body}")         # -S: no `site`, which is half of an interpreter's start; the fakes use the standard library only
            os.chmod(path, 0o755)
        self.tracker_file = os.path.join(self.dir, "tracker.json")
        self.write_tracker([task("1", "Todo", plan_approved=True, criteria=["add a file", "test it"], brief="Add the file.",
                                 updated_at="2026-01-01"),
                            task("2", "Todo", plan_approved=True, criteria=["add another"], brief="More.", updated_at="2026-01-02"),
                            task("3", "Todo", plan_approved=True, kind="investigate", criteria=["where is X", "why Y"],
                                 brief="Look.", updated_at="2026-01-03")])
        self.raw = raw_config(self.repo)
        self.raw["agents"]["claude"]["command"] = os.path.join(bin_dir, "claude")
        self.raw["trackers"] = {"t": {"command": ["env", f"PYTHONPATH={ROOT}", sys.executable, "-S", "-m", "switchyard.adapters.local", self.tracker_file]}}
        self.raw["server"] = {"state_dir": os.path.join(self.dir, "state")}
        self.raw["pipelines"] = pipelines()
        project = self.raw["projects"][0]
        project.update(worktree_setup=[], state_in_progress="Doing", state_in_review="Review")
        self.behavior({})
        self.environ = mock.patch.dict(os.environ, {"PLANE_API_KEY": "secret"})
        self.environ.start()
        self.runners = []

    def tearDown(self):
        for r in self.runners:
            for rid in list(r.active):
                r.stop(rid)
                r.join(rid, 10)
        for r in self.runners:
            r.store.close()
        self.environ.stop()
        try:
            with open(os.path.join(self.bin, "bg.pid")) as f:
                os.kill(int(f.read()), 9)
        except (OSError, ValueError):
            pass
        self.tmp.cleanup()

    def behavior(self, data):
        with open(os.path.join(self.bin, "behavior.json"), "w") as f:
            json.dump(data, f)

    def write_tracker(self, tasks):
        with open(self.tracker_file, "w") as f:
            json.dump({"states": STATES, "tasks": tasks}, f)

    def tracker_data(self):
        with open(self.tracker_file) as f:
            return json.load(f)

    def task_state(self, ref):
        return next(t for t in self.tracker_data()["tasks"] if t["ref"] == ref)["state"]

    def make(self, edit=None, marker=True, **kw):
        raw = copy.deepcopy(self.raw)
        if edit:
            edit(raw)
        cfg = config.parse(raw)
        db = store.Store(os.path.join(self.dir, f"s{len(self.runners)}.db"))
        r = runner.Runner(cfg, db, gh=os.path.join(self.bin, "gh"), marker_current=lambda: marker, usage_wait_s=0.05, poll_s=0.02, **kw)
        self.runners.append(r)
        return r

    def records(self, kind=None):
        path = os.path.join(self.bin, "record.jsonl")
        rows = self.jsonl(path)
        return [r for r in rows if kind is None or r["kind"] == kind]

    def jsonl(self, path):
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [json.loads(line) for line in f]

    def gh_calls(self):
        return self.jsonl(os.path.join(self.bin, "gh.jsonl"))

    def comments(self, ref):
        return self.tracker_data().get("comments", {}).get(ref, [])

    @contextlib.contextmanager
    def said(self):
        """[(body, public_body)] of the ticket comments posted meanwhile (the `local` tracker keeps the body only)."""
        out, post = [], tracker.comment

        def record(command, project, ref, body, public_body=None):
            out.append((body, public_body))
            post(command, project, ref, body, public_body)
        with mock.patch.object(tracker, "comment", record):
            yield out

    def run_to_end(self, r, ref="1", project="ex"):
        out = r.dispatch(project, ref, wait=True)
        self.assertIn("run_id", out, out)
        return r.store.run(out["run_id"]), out["run_id"]

    def kinds(self, r, run_id=None):
        return [e["kind"] for e in r.store.events(run_id)]


class GhRemote(Base):
    """A repository `gh` cannot open a pull request for is refused before any work."""

    UNKNOWN_HOST = ("none of the git remotes configured for this repository point to a known GitHub host. "
                    "To tell gh about a new GitHub host, please use `gh auth login`\n")

    def gh_says(self, text):
        with open(os.path.join(self.bin, "probe-error.txt"), "w") as f:
            f.write(text)

    def test_no_remote_on_a_known_host_refuses_the_dispatch_before_the_worktree_and_any_agent(self):
        self.gh_says(self.UNKNOWN_HOST)
        r = self.make()
        out = r.dispatch("ex", "1", wait=True)
        self.assertEqual(out.get("refused"), "gh_remote", out)
        self.assertIn("point to a known GitHub host", out["message"])
        self.assertIn("gh auth login --hostname", out["message"])
        self.assertEqual((self.records(), r.store.runs()), ([], []))
        worktrees = os.path.join(self.repo, ".claude", "worktrees")
        self.assertEqual([n for n in (os.listdir(worktrees) if os.path.isdir(worktrees) else []) if n.startswith("run-")], [])
        self.assertIn("gh_remote", scheduler.PR_GATES)               # the scheduler leaves the project's other PR tasks alone too

    def test_a_pipeline_that_opens_no_pull_request_does_not_ask_gh(self):
        self.gh_says(self.UNKNOWN_HOST)
        out = self.make().dispatch("ex", "3", wait=True)
        self.assertIn("run_id", out, out)

    def test_another_failure_of_gh_does_not_refuse_the_run(self):
        self.gh_says("error connecting to api.github.com\n")
        out = self.make().dispatch("ex", "1", wait=True)
        self.assertIn("run_id", out, out)
        self.assertTrue(self.records("author"))

    def test_the_refusal_is_found_however_much_gh_prints_after_it(self):
        self.gh_says(self.UNKNOWN_HOST + "a line of debug output\n" * 40)
        out = self.make().dispatch("ex", "1", wait=True)
        self.assertEqual(out.get("refused"), "gh_remote", out)
        self.assertNotIn("none of the git remotes", out["message"])   # cut for display only: the shown end no longer has it

    def test_gh_that_times_out_or_cannot_start_does_not_refuse_the_run(self):
        real = subprocess.run
        for error in (subprocess.TimeoutExpired("gh", 30), FileNotFoundError("gh")):
            def run(argv, **kw):
                if argv[1:4] == ["pr", "list", "--limit"]:              # the dispatch gate's read only
                    raise error
                return real(argv, **kw)

            with self.subTest(error=error):
                self.write_tracker([task("1", "Todo", plan_approved=True, criteria=["add a file", "test it"], brief="Add the file.")])
                r = self.make()
                with mock.patch.object(githost.subprocess, "run", run):
                    out = r.dispatch("ex", "1", wait=True)
                self.assertIn("run_id", out, out)


class Gates(Base):
    def refused(self, r, ref="1"):
        out = r.dispatch("ex", ref, wait=True)
        self.assertIn("refused", out, out)
        return out

    def fresh_reading(self, r):
        """A low usage reading: else a second dispatch is refused for `usage` or not by whether the first run's agent process has started yet."""
        r.store.event("usage", {"agent": "claude", "window": "five_hour", "used_pct": 5.0, "resets_at": 2000000000,
                                "source": "claude_rate_limit_event", "observed_at": int(time.time())})

    def test_each_gate_refuses_by_name_and_in_order(self):
        r = self.make()
        # 1 is_ready
        self.write_tracker([task("1", "Todo", plan_approved=False, criteria=["x"])])
        self.assertEqual(self.refused(r)["refused"], "is_ready")
        self.write_tracker([task("1", "Doing", plan_approved=True, criteria=["x"])])
        self.assertEqual(self.refused(r)["refused"], "is_ready")                # a started task is not ready
        self.write_tracker([task("1", "Todo", plan_approved=True, criteria=["x"])])
        # 2 selftest (before hooks, kind, criteria)
        r2 = self.make(marker=False)
        self.write_tracker([task("1", "Todo", plan_approved=True, criteria=[], kind="nope")])
        self.assertEqual(self.refused(r2)["refused"], "selftest")
        # 3 hooks_path (before kind and criteria)
        subprocess.run(["git", "-C", self.repo, "config", "--unset", "core.hooksPath"], check=True)
        self.assertEqual(self.refused(r)["refused"], "hooks_path")
        subprocess.run(["git", "-C", self.repo, "config", "core.hooksPath", ".githooks"], check=True)
        # 4 pipeline (before criteria)
        self.assertEqual(self.refused(r)["refused"], "pipeline")
        # 5 criteria
        self.write_tracker([task("1", "Todo", plan_approved=True, criteria=[])])
        self.assertEqual(self.refused(r)["refused"], "criteria")
        # 6 fetch
        self.write_tracker([task("1", "Todo", plan_approved=True, criteria=["x"])])
        subprocess.run(["git", "-C", self.repo, "remote", "set-url", "origin", os.path.join(self.dir, "nowhere.git")], check=True)
        self.assertEqual(self.refused(r)["refused"], "fetch")
        subprocess.run(["git", "-C", self.repo, "remote", "set-url", "origin", self.remote], check=True)
        # 7 usage
        r.store.event("usage", {"agent": "claude", "window": "five_hour", "used_pct": 95.0, "resets_at": 2000000000,   # ahead of the stages' own: a clock
                                "source": "claude_rate_limit_event", "observed_at": int(time.time()) + 60})             # that steps back (WSL2) is no newer reading
        out = self.refused(r)
        self.assertEqual(out["refused"], "usage")
        self.assertIn("at or over the ceiling", out["message"])
        events = [e["data"]["gate"] for e in r.store.events(kind="dispatch_refused")]
        self.assertEqual(events, ["is_ready", "is_ready", "hooks_path", "pipeline", "criteria", "fetch", "usage"])
        self.assertEqual(r.store.runs(), [])                                    # nothing was claimed

    def test_concurrency_and_claim(self):
        self.behavior({"author": {"sleep": 30}})
        r = self.make(lambda raw: (raw["limits"].update(max_parallel=1, max_parallel_per_agent={"claude": 1}), unset_states(raw)))
        self.fresh_reading(r)
        first = r.dispatch("ex", "1")
        self.assertIn("run_id", first)
        out = r.dispatch("ex", "2")
        self.assertEqual(out["refused"], "concurrency")
        r.stop(first["run_id"])
        r.join(first["run_id"], 20)

    def test_a_selftest_running_from_the_page_holds_every_dispatch(self):
        r = self.make(unset_states)
        r.hold = lambda: "a selftest is running from the page: it replaces the marker"
        out = r.dispatch("ex", "1")
        self.assertEqual(out["refused"], "selftest")
        self.assertEqual(r.store.runs(), [])

    def test_a_quiet_refusal_writes_no_event_and_the_trigger_and_slots_are_recorded(self):
        r = self.make(unset_states)
        out = r.dispatch("nope", "1", trigger="auto", quiet=True)
        self.assertEqual(out["refused"], "project")
        self.assertEqual(r.store.events(kind="dispatch_refused"), [])
        r.dispatch("nope", "1")
        self.assertEqual(len(r.store.events(kind="dispatch_refused")), 1)        # the owner's click is never quiet
        self.behavior({"author": {"sleep": 30}})
        first = r.dispatch("ex", "1", trigger="auto", quiet=True)
        self.assertEqual((r.store.events(first["run_id"], "run_started")[0]["data"]["trigger"], r.trigger_of(first["run_id"]), r.slots_used()),
                         ("auto", "auto", 1))
        r.stop(first["run_id"])
        r.join(first["run_id"], 20)
        self.assertEqual(r.slots_used(), 0)

    def test_the_claim_prevents_a_second_run_of_a_task(self):
        self.behavior({"author": {"sleep": 30}})
        r = self.make(unset_states)
        self.fresh_reading(r)
        first = r.dispatch("ex", "1")
        self.assertIn("run_id", first)
        self.assertEqual(r.dispatch("ex", "1")["refused"], "claim")
        r.stop(first["run_id"])
        r.join(first["run_id"], 20)

    def test_a_rerun_gets_a_new_branch_and_worktree(self):
        r = self.make()
        self.behavior({"review": {"text": PASS}})
        first, _ = self.run_to_end(r)
        self.assertEqual(first["outcome"], "review_ready")
        self.write_tracker([task("1", "Todo", plan_approved=True, criteria=["add a file", "test it"], brief="Add the file.")])
        second, _ = self.run_to_end(r)
        self.assertNotEqual(first["branch"], second["branch"])
        self.assertNotEqual(first["worktree"], second["worktree"])
        self.assertTrue(os.path.isdir(first["worktree"]) and os.path.isdir(second["worktree"]))

    def test_an_unknown_project_is_refused(self):
        self.assertEqual(self.make().dispatch("nope", "1")["refused"], "project")


class CommitList(Base):
    """`githost.commits_text` in a clean worktree on its own branch (the main checkout of the fixture is dirty on purpose)."""

    def setUp(self):
        super().setUp()
        self.tree = os.path.join(self.dir, "commit-list")
        githost.add_worktree(self.repo, self.tree, "work", "HEAD")
        githost.git(self.tree, "config", "user.name", "a")
        githost.git(self.tree, "config", "user.email", "a@example.test")
        self.base = githost.rev(self.tree, "HEAD")

    def commit(self, message, **files):
        for name, text in files.items():
            self.write(name, text)
        githost.git(self.tree, "add", ".")
        subprocess.run(["git", "-C", self.tree, "commit", "-q", "--allow-empty", "-F", "-"], input=message, check=True)

    def write(self, name, text):
        with open(os.path.join(self.tree, name), "w") as f:
            f.write(text)

    def listed(self):
        return re.sub(r"(?m)^- [0-9a-f]{7,} ", "- ", githost.commits_text(self.tree, self.base)).split("\n")

    def test_no_commits(self):
        self.assertEqual(self.listed(), ["(no commits)"])

    def test_a_file_edited_again_after_its_commit_is_listed_as_not_committed_too(self):
        self.commit(b"fix: one", a="1")
        self.write("a", "2")
        self.assertEqual(self.listed(), ["- fix: one", "  A\ta", "- (not committed)", "  M\ta"])

    def test_a_file_changed_only_in_a_merge_is_listed_under_the_merge(self):
        githost.git(self.tree, "checkout", "-q", "-b", "side")
        self.commit(b"feat: side", side="1")
        githost.git(self.tree, "checkout", "-q", "work")
        self.commit(b"feat: own", own="1")
        githost.git(self.tree, "merge", "-q", "--no-ff", "--no-commit", "side")
        self.commit(b"merge side", only_here="1")
        listed = self.listed()
        self.assertEqual(listed[listed.index("- merge side") + 1:], ["  A\tonly_here", "  A\tside"])

    def test_a_subject_that_is_not_utf8_is_listed_with_the_byte_replaced(self):
        githost.git(self.tree, "config", "i18n.commitEncoding", "no-such-encoding")       # git cannot convert it, and prints the bytes as they are
        self.commit(b"fix: caf\xe9 x")
        self.assertEqual(self.listed(), ["- fix: caf\ufffd x"])

    def test_a_lone_carriage_return_does_not_break_a_line_of_the_diff(self):
        self.write("a", "x = 1\r-y = 2\ndos\r\n")
        lines = githost.diff_text(self.tree, self.base).split("\n")
        self.assertIn("+x = 1\\r-y = 2", lines)
        self.assertNotIn("-y = 2", lines)                    # it would read as a removed line
        self.assertIn("+dos", lines)                         # CRLF stays an ordinary line end

    def test_a_lone_carriage_return_in_a_subject_does_not_add_a_file_line_to_the_commit_list(self):
        self.commit(b"fix: a\rD  important.py", a="1")
        self.assertEqual(self.listed(), ["- fix: a\\rD  important.py", "  A\ta"])

    def test_a_name_is_written_on_one_line(self):
        self.assertEqual(githost.printable("a\nb\rc\td\x1b\x85\u2028\udcff"), "a\\nb\\rc\\td\\x1b\\x85\\u2028\\udcff")
        self.assertEqual(githost.printable("caf\u00e9 \u00a0\\x.md"), "caf\u00e9 \u00a0\\x.md")        # any other name is as it is

    def test_output_that_is_not_text_is_a_git_error(self):
        githost.git(self.tree, "config", "i18n.commitEncoding", "no-such-encoding")       # git cannot convert it, and prints the bytes as they are
        self.commit(b"fix: caf\xe9 x")
        with self.assertRaises(githost.GitHostError):
            githost.git(self.tree, "log", "-1", "--format=%s")

    def pre_push(self, code):
        """A pre-push hook that prints a byte that is not text and exits with `code`."""
        with open(os.path.join(self.repo, ".githooks", "pre-push"), "w") as f:
            f.write(f"#!/bin/sh\nprintf 'odd \\377\\n' >&2\nexit {code}\n")

    def test_a_push_whose_hook_prints_bytes_that_are_not_text_succeeds(self):
        self.pre_push(0)
        githost.push_branch(self.repo, "work", "main")
        self.assertEqual(githost.rev(self.remote, "refs/heads/work"), self.base)

    def test_a_push_refused_by_a_hook_that_prints_bytes_that_are_not_text_says_what_it_printed(self):
        self.pre_push(1)
        with self.assertRaisesRegex(githost.GitHostError, "odd \ufffd"):
            githost.push_branch(self.repo, "work", "main")


class Runs(Base):
    def test_a_deliver_task_reaches_review_ready_with_a_pr_pushed_from_the_main_checkout(self):
        self.behavior({"review": {"text": PASS}})
        r = self.make()
        run, run_id = self.run_to_end(r)
        self.assertEqual(run["outcome"], "review_ready")
        self.assertEqual(self.task_state("1"), "Review")
        calls = [e["data"]["what"] for e in r.store.events(run_id, "tracker_call")]
        self.assertLess(calls.index("set_state in_progress"), calls.index("set_state in_review"))
        comments = self.comments("1")
        self.assertEqual(len(comments), 2)
        self.assertIn("started", comments[0])
        self.assertIn("ended review_ready", comments[1])
        self.assertIn("Pull request: https://github.com/example/repo/pull/7", comments[1])
        self.assertIn("author: succeeded, 3 turns", comments[1])
        self.assertIn("Usage: before five_hour 20%", comments[1])
        # the branch is on the remote, pushed by the main checkout, with a non-default refspec
        head = subprocess.run(["git", "-C", self.remote, "rev-parse", f"refs/heads/{run['branch']}"], capture_output=True, text=True).stdout.strip()
        self.assertEqual(head, subprocess.run(["git", "-C", self.repo, "rev-parse", f"refs/heads/{run['branch']}"], capture_output=True, text=True).stdout.strip())
        with open(self.hook_log) as f:
            pushed = f.read()
        self.assertIn(self.repo, pushed.split()[0])                              # the hook ran in the main checkout
        self.assertNotIn(run["worktree"], pushed)
        main = subprocess.run(["git", "-C", self.remote, "rev-parse", "refs/heads/main"], capture_output=True, text=True).stdout.strip()
        self.assertEqual(main, run["base_commit"])                               # the default branch did not move
        create = next(c for c in self.gh_calls() if c["argv"][:2] == ["pr", "create"])
        argv = create["argv"]
        self.assertEqual((argv[argv.index("--head") + 1], argv[argv.index("--base") + 1]), (run["branch"], "main"))
        self.assertIn("Delegation record", argv[argv.index("--body") + 1])
        self.assertIn(run["branch"], argv[argv.index("--body") + 1])
        self.assertEqual(create["cwd"], self.repo)
        # stages: author and review ran, fix and final_check did not
        self.assertEqual([s["name"] for s in r.store.stages(run_id)], ["author", "review"])
        audit = r.store.events(run_id, "run_audit")[0]["data"]
        self.assertFalse(audit["crossing"])

    def pr_title_of_a_run(self, message, **behavior):
        self.behavior({"author": {"message": message}, "review": {"text": PASS}, **behavior})
        r = self.make()
        run, run_id = self.run_to_end(r)
        self.assertEqual(run["outcome"], "review_ready")
        argv = next(c["argv"] for c in self.gh_calls() if c["argv"][:2] == ["pr", "create"])
        return argv[argv.index("--title") + 1], r, run_id

    def test_a_pr_title_is_a_conventional_subject_that_already_ends_with_the_key(self):
        self.assertEqual(self.pr_title_of_a_run("fix(x): y [L-1]")[0], "fix(x): y [L-1]")

    def test_a_pr_title_is_a_conventional_subject_with_the_key_appended(self):
        self.assertEqual(self.pr_title_of_a_run("fix(x): y")[0], "fix(x): y [L-1]")

    def test_a_pr_title_is_only_the_first_line_of_a_message_with_no_blank_line_after_it(self):
        self.assertEqual(self.pr_title_of_a_run("fix(x): y\nbody line\nTrailer: z")[0], "fix(x): y [L-1]")

    def test_a_pr_title_is_the_subject_of_the_oldest_commit_of_the_branch(self):
        title, _, _ = self.pr_title_of_a_run("feat!: first", review={"text": FAIL}, fix={"message": "docs: later"},
                                             criteria={"text": PASS})
        self.assertEqual([r["kind"] for r in self.records()], ["author", "review", "fix", "criteria"])
        self.assertEqual(title, "feat!: first [L-1]")

    def test_a_pr_title_is_the_task_title_when_the_oldest_subject_is_not_a_conventional_commit(self):
        self.assertEqual(self.pr_title_of_a_run("added the file")[0], "Task 1 [L-1]")

    def test_a_subject_that_cannot_be_read_leaves_the_task_title_and_says_why(self):
        with mock.patch.object(githost, "oldest_subject", side_effect=githost.GitHostError("git log: boom")):
            title, r, run_id = self.pr_title_of_a_run("fix(x): y")
        self.assertEqual(title, "Task 1 [L-1]")
        errors = [e["data"]["error"] for e in r.store.events(run_id, "run_error")]
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("git log: boom", errors[0])

    def test_the_shape_of_a_conventional_subject(self):
        for subject in ("fix: y", "fix(x): y", "feat!: y", "refactor(a b)!: y"):
            self.assertTrue(githost.is_conventional(subject), subject)
        for subject in ("", "y", "Fix the thing: y", "fix:y", "fix: ", "fix(): y", "fix (x): y", "design: ", "Merge branch 'main'"):
            self.assertFalse(githost.is_conventional(subject), subject)
        with self.assertRaises(githost.GitHostError):
            githost.oldest_subject(self.repo, "no-such-commit", "HEAD", "refs/remotes/origin/main")

    def test_a_pr_title_is_not_taken_from_an_upstream_commit_of_a_rebased_branch(self):
        self.behavior({"author": {"message": "fix(x): y"}, "review": {"text": PASS}})
        r = self.make()
        push = githost.push_branch

        def git(path, *args):
            return subprocess.run(["git", "-C", path, "-c", "user.name=o", "-c", "user.email=o@example.test", *args],
                                  check=True, capture_output=True, text=True).stdout.strip()

        def rebased_then_pushed(repo, branch, default_branch):         # the default branch moves on and the run's branch is rebased onto it
            upstream = git(repo, "commit-tree", "origin/main^{tree}", "-p", "origin/main", "-m", "feat: another ticket [L-9]")
            git(repo, "update-ref", "refs/remotes/origin/main", upstream)
            git(r.store.runs()[0]["worktree"], "rebase", "-q", upstream)
            push(repo, branch, default_branch)

        with mock.patch.object(githost, "push_branch", side_effect=rebased_then_pushed):
            run, _ = self.run_to_end(r)
        self.assertEqual(run["outcome"], "review_ready")
        argv = next(c["argv"] for c in self.gh_calls() if c["argv"][:2] == ["pr", "create"])
        self.assertEqual(argv[argv.index("--title") + 1], "fix(x): y [L-1]")

    def test_a_subject_that_is_not_text_leaves_the_task_title_and_says_why(self):
        # git writes the subject in Latin-1, which does not decode as UTF-8
        subprocess.run(["git", "-C", self.repo, "config", "i18n.logOutputEncoding", "ISO-8859-1"], check=True)
        title, r, run_id = self.pr_title_of_a_run("fix(x): caf\u00e9")
        self.assertEqual(title, "Task 1 [L-1]")
        errors = [e["data"]["error"] for e in r.store.events(run_id, "run_error")]
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("git log:", errors[0])

    def test_the_subject_is_not_read_when_the_pull_request_already_exists(self):
        self.behavior({"review": {"text": PASS}})
        url = "https://github.com/example/repo/pull/7"
        with open(os.path.join(self.bin, "prs.json"), "w") as f:
            json.dump([{"number": 7, "state": "OPEN", "url": url}], f)
        r = self.make()
        with mock.patch.object(githost, "oldest_subject", side_effect=githost.GitHostError("git log: boom")) as read:
            run, run_id = self.run_to_end(r)
        self.assertEqual(run["outcome"], "review_ready")
        read.assert_not_called()                                    # an open pull request of the branch
        self.assertEqual(r.store.events(run_id, "run_error"), [])
        self.assertEqual([c for c in self.gh_calls() if c["argv"][:2] == ["pr", "create"]], [])
        self.assertEqual(r.ensure_pr(None, run, self.fail, ""), url)        # a repeated publish: the run's own event answers

    def test_an_investigate_task_ends_with_a_report_and_no_pr(self):
        self.behavior({"investigate": {"text": "Q1: PASS found in a.py\nQ2: PASS because b\n## Findings\n"},
                       "answers": {"text": "Q1: PASS cited\nQ2: PASS cited\n## Findings\n"}})
        r = self.make()
        run, run_id = self.run_to_end(r, "3")
        self.assertEqual(run["outcome"], "review_ready")
        self.assertEqual(self.task_state("3"), "Review")
        self.assertFalse([c for c in self.gh_calls() if c["argv"][:2] == ["pr", "create"]])
        summary = self.comments("3")[-1]
        self.assertIn("Report:", summary)
        self.assertIn("Q1: PASS found in a.py", summary)
        refs = subprocess.run(["git", "-C", self.remote, "for-each-ref", "refs/heads"], capture_output=True, text=True).stdout
        self.assertNotIn("agent/", refs)
        # the checker read the investigation, not a diff
        self.assertIn("Q1: PASS found in a.py", self.records("answers")[0]["prompt"])

    def test_the_laws_text_comes_from_the_newest_install_of_the_plugin_whatever_the_list_order(self):
        paths = {}
        for version in ("0.1.3", "0.1.10", "0.1.5"):
            directory = os.path.join(self.dir, "plugin-" + version)
            os.makedirs(directory)
            with open(os.path.join(directory, "ENGINEERING_LAWS.md"), "w") as f:
                f.write(f"LAWS {version}\n")
            paths[version] = directory
        listing = [{"id": "g@g", "version": v, "installPath": paths[v], "scope": "local"} for v in ("0.1.3", "0.1.10", "0.1.5")]
        listing.append({"id": "other@x", "version": "9.9.9", "installPath": paths["0.1.3"]})
        gone = {"id": "g@g", "version": "0.2.0", "installPath": os.path.join(self.dir, "gone")}       # newest, but its file is not there
        script = os.path.join(self.bin, "claude-list")
        for entries, expected in ((listing, "LAWS 0.1.10\n"), (listing + [gone], "LAWS 0.1.10\n"), (list(reversed(listing)), "LAWS 0.1.10\n")):
            with open(script, "w") as f:
                f.write(f"#!{sys.executable}\nimport json, sys\nprint(json.dumps({entries!r}))\n")
            os.chmod(script, 0o755)
            self.assertEqual(claude.laws_text(script, "g@g"), expected)

    def test_every_stage_prompt_carries_the_laws_text_and_no_credential_reaches_a_stage(self):
        self.behavior({"review": {"text": FAIL}, "final_check": {}})
        r = self.make()
        run, run_id = self.run_to_end(r)
        records = self.records()
        self.assertGreaterEqual(len(records), 4)
        for rec in records:
            self.assertIn("LAWS-TEXT: be careful", rec["prompt"], rec["kind"])
            self.assertNotIn("PLANE_API_KEY", rec["env"])
            self.assertTrue(rec["cwd"].endswith(os.path.basename(run["worktree"])) or rec["cwd"] == os.path.realpath(run["worktree"]))
            self.assertIn("--strict-mcp-config", rec["argv"])
        # the fix stage got the findings, the review the diff and the criteria
        fix = self.records("fix")[0]["prompt"]
        self.assertIn("AC2: FAIL no test for it", fix)
        self.assertIn("AC2 has no test", fix)
        review = self.records("review")[0]["prompt"]
        self.assertIn("author-0.txt", review)
        self.assertIn("AC1: add a file", review)

    def tools_said(self, kind):
        return self.records(kind)[-1]["prompt"].split("## Your tools\n")[1].split("\n\n---\n\n")[0]

    def test_a_write_and_a_read_stage_are_told_their_own_tools_and_that_the_rest_is_refused(self):
        self.behavior({"review": {"text": PASS}})
        self.run_to_end(self.make())
        write, read = self.tools_said("author"), self.tools_said("review")
        self.assertIn("\n- Tools: `Read`, `Edit`\n", write)
        self.assertIn("\n- Shell commands: `git status *`, `git commit *`, `npm test`\n", write)      # the project's extra entry too
        self.assertNotIn("Denied", write)
        self.assertIn("Change files with `Edit`, not with a shell command", write)
        self.assertIn("\n- Tools: `Read`, `Grep`\n- Shell commands: none\n- Denied, whatever else says: `Edit`, `Write`\n", read)
        self.assertNotIn("git commit", read)
        self.assertNotIn("Change files with", read)
        for said in (write, read):
            self.assertIn("it is refused unless Claude Code needs no approval for it or a Claude Code settings file allows it", said)
            self.assertIn("Inside the working directory, no approval is needed to read files, to use `Grep`, or for the read-only commands", said)
        self.assertNotIn(os.path.join(self.dir, "state"), write + read)          # the path rules of section 10 are not listed

    def test_the_tools_a_stage_is_told_follow_the_config(self):
        def edit(raw):
            roles = raw["agents"]["claude"]["roles"]
            roles["write"] = {"allow": ["Read", "Write", "Bash(git add:*)"], "deny": ["Bash(git add -A)"]}
            roles["read"]["allow"].append("Bash(git log:*)")
        self.behavior({"review": {"text": PASS}})
        self.run_to_end(self.make(edit))
        write, read = self.tools_said("author"), self.tools_said("review")
        self.assertIn("\n- Tools: `Read`, `Write`\n- Shell commands: `git add *`, `npm test`\n", write)
        self.assertNotIn("git status", write)
        self.assertIn("\n- Denied, whatever else says: `git add -A`\n", write)
        self.assertIn("Change files with `Write`, not", write)
        self.assertIn("\n- Shell commands: `git log *`\n", read)

    def test_a_stage_with_a_path_scoped_edit_entry_is_told_to_change_files_with_it(self):
        def edit(raw):
            raw["agents"]["claude"]["roles"]["write"] = {"allow": ["Read", "Edit(src/**)"], "deny": ["Edit(src/vendor/**)"]}
        self.behavior({"review": {"text": PASS}})
        self.run_to_end(self.make(edit))
        write = self.tools_said("author")
        self.assertIn("\n- Tools: `Read`, `Edit(src/**)`\n", write)
        self.assertIn("Change files with `Edit`, not with a shell command", write)

    def test_the_review_and_criteria_prompts_list_each_commit_with_its_files(self):
        self.behavior({"author": {"message": "feat(x): caf\u00e9", "touch": ["a.txt", "docs/b.md"], "loose": ["loose.txt"]}, "review": {"text": FAIL},
                       "fix": {"message": "docs: later", "touch": ["a.txt", "c.txt"]}, "criteria": {"text": PASS}})
        subprocess.run(["git", "-C", self.repo, "config", "i18n.logOutputEncoding", "ISO-8859-1"], check=True)      # the list is UTF-8 all the same
        self.run_to_end(self.make())

        def listed(kind):
            section = self.records(kind)[0]["prompt"].split("\n## Commits\n")[1].split("\n\n## Test run\n")[0]
            return re.sub(r"(?m)^- [0-9a-f]{7,} ", "- ", section).split("\n")[1:]                    # without the sentence above the list and the hashes
        first = ["- feat(x): caf\u00e9", "  A\ta.txt", "  A\tdocs/b.md"]
        self.assertEqual(listed("review"), [*first, "- (not committed)", "  A\tloose.txt"])
        self.assertIn("loose.txt", self.records("review")[0]["prompt"])
        self.assertEqual(listed("criteria"), [*first, "- docs: later", "  M\ta.txt", "  A\tc.txt", "  A\tloose.txt"])

    def test_a_base_that_is_not_there_is_an_error(self):
        with self.assertRaises(githost.GitHostError):
            githost.commits_text(self.repo, "no-such-commit")

    def test_stages_follow_when_conditions(self):
        self.behavior({"review": {"texts": [FAIL]}, "criteria": {"text": PASS}})
        r = self.make()
        run, run_id = self.run_to_end(r)
        self.assertEqual([s["name"] for s in r.store.stages(run_id)], ["author", "review", "fix", "final_check"])
        self.assertEqual(run["outcome"], "review_ready")                          # the last verdict is the final check's

    def test_a_finding_about_shared_state_reaches_the_fix_stage_as_any_other_does(self):
        finding = "cache.txt:4 a second caller reads the cache while it is rebuilt"
        said = PASS.replace("## Findings\n", f"Shared state and failure paths: asked about the new cache\n## Findings\n{finding}\n")
        parsed = verdict.parse(said)
        self.assertEqual(parsed, verdict.parse(PASS + finding + "\n"))       # the reviewer line changes nothing the parser reads
        self.assertEqual(parsed.findings, (finding,))
        self.behavior({"review": {"text": said}, "criteria": {"text": PASS}})
        r = self.make()
        _, run_id = self.run_to_end(r)
        self.assertEqual([s["name"] for s in r.store.stages(run_id)], ["author", "review", "fix", "final_check"])
        self.assertIn(finding, self.records("fix")[0]["prompt"])

    def test_the_reviewer_line_for_nothing_of_the_kind_is_not_a_finding(self):
        self.behavior({"review": {"text": PASS.replace("## Findings\n", "Shared state and failure paths: nothing of the kind\n## Findings\nnone\n")}})
        r = self.make()
        run, run_id = self.run_to_end(r)
        self.assertEqual([s["name"] for s in r.store.stages(run_id)], ["author", "review"])
        self.assertEqual(run["outcome"], "review_ready")

    def test_the_reviewer_line_for_nothing_of_the_kind_written_under_findings_is_not_a_finding(self):
        for line in ("Shared state and failure paths: nothing of the kind", "**Shared state and failure paths:** `nothing of the kind`.",
                     "- **Shared state and failure paths**: none", "nothing of the kind"):
            self.assertFalse(verdict.parse(PASS + line + "\n").has_findings, line)
        # a defect written after the label is still a finding
        for line in ("Shared state and failure paths: cache.txt:4 a second caller reads half a cache",
                     "Shared state and failure paths: nothing of the kind is tested"):
            self.assertEqual(verdict.parse(PASS + line + "\n").findings, (line,))

    def test_checks_failed_when_the_last_verdict_has_a_fail_or_no_pass(self):
        for text in (FAIL, "AC1: UNVERIFIABLE needs a browser\n## Findings\n"):
            with self.subTest(text=text):
                self.behavior({"review": {"text": text}, "criteria": {"text": text}})
                r = self.make()
                self.write_tracker([task("1", "Todo", plan_approved=True, criteria=["a"])])
                run, _ = self.run_to_end(r)
                self.assertEqual(run["outcome"], "checks_failed")
                self.assertEqual(self.task_state("1"), "Review")                  # in_review for every outcome
                self.assertIn("Open items", self.comments("1")[-1])

    def test_a_run_with_no_commits_opens_no_pr_and_audits_no_crossing(self):
        self.behavior({"author": {"commit": False}, "review": {"text": PASS}})
        r = self.make()
        run, run_id = self.run_to_end(r)
        self.assertFalse([c for c in self.gh_calls() if c["argv"][:2] == ["pr", "create"]])
        self.assertIn("no commits", self.comments("1")[-1])
        audit = r.store.events(run_id, "run_audit")[0]["data"]
        self.assertFalse(audit["head_differs"])
        self.assertFalse(audit["crossing"])

    def test_a_project_without_state_names_still_dispatches_and_logs_the_skip(self):
        self.behavior({"review": {"text": PASS}})
        r = self.make(unset_states)
        run, run_id = self.run_to_end(r)
        self.assertEqual(run["outcome"], "review_ready")
        self.assertEqual(self.task_state("1"), "Todo")
        skipped = [e["data"]["what"] for e in r.store.events(run_id, "tracker_call") if "skipped" in e["data"]["what"]]
        self.assertEqual(len(skipped), 2)

    def test_the_summary_warns_when_the_diff_touches_hooks_or_claude(self):
        self.behavior({"author": {"touch": [".githooks/pre-commit", ".claude/x.json"]}, "review": {"text": PASS}})
        r = self.make()
        self.run_to_end(r)
        summary = self.comments("1")[-1]
        self.assertIn("WARNING: the diff touches the hooks directory or .claude/", summary)
        self.assertIn(".githooks/pre-commit", summary)
        self.assertIn(".claude/x.json", summary)

    def test_the_public_text_of_a_summary_is_the_outcome_the_link_and_the_warning_without_paths(self):
        self.behavior({"author": {"touch": [".claude/x.json"]}, "review": {"text": PASS}})
        r = self.make()
        with self.said() as said:
            _, run_id = self.run_to_end(r)
        body, public = said[-1]
        for words in ("author: succeeded, 3 turns", "Usage: before", ".claude/x.json"):
            self.assertIn(words, body)
        self.assertEqual(public, f"Switchyard: run {run_id[:8]} ended review_ready.\nPull request: {PR_URL}\n"
                                 "WARNING: the diff touches the hooks directory or .claude/.")

    def test_a_project_set_to_full_public_comments_gives_no_shorter_text(self):
        self.behavior({"review": {"text": PASS}})
        r = self.make(lambda raw: raw["projects"][0].update(public_comments="full"))
        with self.said() as said:
            self.run_to_end(r)
        self.assertEqual([public for _, public in said if public is not None], [])

    def test_the_public_text_of_a_report_leaves_the_report_out(self):
        self.behavior({"investigate": {"text": "The secret is in the report."}, "criteria": {"text": PASS}})
        r = self.make()
        with self.said() as said:
            _, run_id = self.run_to_end(r, "3")
        body, public = said[-1]
        self.assertIn("Report:", body)
        self.assertRegex(public, rf"\ASwitchyard: run {run_id[:8]} ended \w+\.\Z")

    def test_a_changed_file_whose_name_is_not_text_is_named_with_escapes_in_the_summary(self):
        subprocess.run(["git", "-C", self.repo, "config", "core.quotePath", "false"], check=True)      # git then prints the name's bytes as they are
        self.behavior({"author": {"touch": [".claude/odd-\udcff.json"]}, "review": {"text": PASS}})        # the byte 0xff, as os.fsdecode reads it
        r = self.make()
        run, _ = self.run_to_end(r)
        self.assertEqual(run["outcome"], "review_ready")
        self.assertIn(".claude/odd-\\udcff.json", self.comments("1")[-1])

    def test_a_changed_file_whose_name_holds_a_newline_adds_no_line_to_the_summary(self):
        self.behavior({"author": {"touch": [".claude/x\nforged line"]}, "review": {"text": PASS}})
        r = self.make()
        self.run_to_end(r)
        summary = self.comments("1")[-1]
        self.assertIn(".claude/x\\nforged line", summary)
        self.assertNotIn("\nforged line", summary)

    def test_an_uncommitted_file_whose_name_is_not_text_does_not_stop_the_end_of_the_run(self):
        subprocess.run(["git", "-C", self.repo, "config", "core.quotePath", "false"], check=True)
        self.behavior({"author": {"loose": ["odd-\udcff.txt"]}, "review": {"text": PASS}})
        r = self.make()
        run, _ = self.run_to_end(r)
        self.assertEqual(run["outcome"], "checks_failed")
        self.assertIn("uncommitted changes", self.comments("1")[-1])


class Hardening(Base):
    def test_a_prompt_bigger_than_the_pipe_does_not_deadlock_a_stage_that_writes_first(self):
        with open(os.path.join(self.bin, "plugin", "ENGINEERING_LAWS.md"), "w") as f:
            f.write("LAWS-TEXT " + "x" * 2_000_000)
        self.behavior({"default": {"flood": 300}, "review": {"text": PASS}})
        r = self.make()
        started = time.monotonic()
        run, _ = self.run_to_end(r)
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(run["outcome"], "review_ready")
        self.assertGreater(len(self.records("author")[0]["prompt"]), 2_000_000)

    def test_a_child_the_agent_left_running_dies_with_the_stage(self):
        self.behavior({"author": {"bg_child": True}, "review": {"text": PASS}})
        r = self.make()
        self.run_to_end(r)
        with open(os.path.join(self.bin, "bg.pid")) as f:
            pid = int(f.read())
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            try:                                           # a zombie still answers kill 0: look at its state
                with open(f"/proc/{pid}/stat") as f:
                    if f.read().split(")")[-1].split()[0] == "Z":
                        return
            except OSError:
                return
            time.sleep(0.05)
        self.fail("the background child of the stage is still running")

    def test_a_file_the_author_never_added_is_in_the_review_diff_and_blocks_review_ready(self):
        self.behavior({"author": {"loose": ["new_module.py"]}, "review": {"text": PASS}})
        r = self.make()
        run, _ = self.run_to_end(r)
        self.assertIn("new_module.py", self.records("review")[0]["prompt"])
        self.assertEqual(run["outcome"], "checks_failed")                       # not review_ready: the PR lacks that file
        self.assertIn("uncommitted changes", self.comments("1")[-1])

    def test_each_stage_gets_its_own_settings_file_and_it_is_removed(self):
        self.behavior({"review": {"text": PASS}})
        r = self.make()
        self.run_to_end(r)
        paths = [rec["argv"][rec["argv"].index("--settings") + 1] for rec in self.records()]
        self.assertEqual(len(set(paths)), len(paths))
        self.assertFalse([p for p in paths if os.path.exists(p)])

    def test_logs_are_private(self):
        self.behavior({"review": {"text": PASS}})
        r = self.make()
        run, run_id = self.run_to_end(r)
        log_dir = os.path.join(self.dir, "state", "logs", run_id)
        self.assertEqual(os.stat(log_dir).st_mode & 0o777, 0o700)
        for name in os.listdir(log_dir):
            self.assertEqual(os.stat(os.path.join(log_dir, name)).st_mode & 0o777, 0o600, name)

    def test_the_audit_fetches_so_a_merge_during_the_run_is_seen(self):
        self.behavior({"review": {"text": PASS}})
        r = self.make()
        run, run_id = self.run_to_end(r)
        project, task_, _ = r.context(run)
        head = subprocess.run(["git", "-C", self.repo, "rev-parse", f"refs/heads/{run['branch']}"], capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "-C", self.remote, "update-ref", "refs/heads/main", head], check=True)       # merged on the remote; no local fetch
        r.audit(run, project, task_)
        data = r.store.events(run_id, "run_audit")[-1]["data"]
        self.assertTrue(data["crossing"])
        self.assertIn("the branch head is reachable from the default branch", data["reasons"])

    def test_a_hanging_worktree_setup_is_stopped_and_a_failing_one_fails_the_run(self):
        r = self.make(lambda raw: raw["projects"][0].update(worktree_setup=[["sleep", "300"]]))
        out = r.dispatch("ex", "1")
        deadline = time.time() + 10
        while not (r.active.get(out["run_id"]) and r.active[out["run_id"]].proc):
            self.assertLess(time.time(), deadline)
            time.sleep(0.02)
        r.stop(out["run_id"])
        r.join(out["run_id"], 15)
        self.assertEqual(r.store.run(out["run_id"])["outcome"], "stopped")
        self.assertEqual(self.records(), [])                                     # no stage was started
        self.write_tracker([task("1", "Todo", plan_approved=True, criteria=["x"])])
        r2 = self.make(lambda raw: raw["projects"][0].update(worktree_setup=[["false"]]))
        run, run_id = self.run_to_end(r2)
        self.assertEqual(run["outcome"], "failed")
        self.assertIn("worktree_setup false: exit 1", self.comments("1")[-1])

    def test_an_expired_usage_window_is_not_a_reason_to_wait(self):
        r = self.make()
        now = int(time.time())
        r.store.event("usage", {"agent": "claude", "window": "five_hour", "used_pct": 99.0, "resets_at": now - 10,
                                "source": "claude_rate_limit_event", "observed_at": now - 5})
        self.assertIsNone(r.usage_gate("claude"))
        r.store.event("usage", {"agent": "claude", "window": "five_hour", "used_pct": 99.0, "resets_at": now + 600,
                                "source": "claude_rate_limit_event", "observed_at": now})
        self.assertIsNotNone(r.usage_gate("claude"))

    def test_a_stage_waiting_for_usage_waits_without_caps_and_can_be_stopped(self):
        r = self.make()
        now = int(time.time())
        run_over = {"agent": "claude", "window": "five_hour", "used_pct": 99.0, "resets_at": now + 600,
                    "source": "claude_rate_limit_event", "observed_at": now}
        out = r.dispatch("ex", "1")                           # passes the gates, then the usage appears before the stage
        r.stop(out["run_id"])
        r.join(out["run_id"], 20)
        self.write_tracker([task("1", "Todo", plan_approved=True, criteria=["x"])])
        r.store.event("usage", run_over)
        self.assertEqual(r.dispatch("ex", "1")["refused"], "usage")             # the gate refuses a new run
        # a run already going waits at the stage: give the stage the gate's refusal directly
        events_before = len(r.store.events(kind="dispatch_refused"))
        with mock.patch.object(r, "usage_gate", side_effect=["over the ceiling"] * 1000):
            active = runner.Active("claude")
            run = r.store.run(out["run_id"])
            threading.Timer(0.3, active.stop.set).start()
            spec = r.config.pipelines["deliver"].stages[0]
            self.assertIsNone(r.start_stage_process("claude", ["true"], run, spec, active, None, run["id"]))
        self.assertEqual(len(r.store.events(kind="dispatch_refused")), events_before + 1)       # told once, not every poll

    def test_unknown_project_is_an_event_and_recover_survives_a_changed_config(self):
        r = self.make()
        self.assertEqual(r.dispatch("nope", "1")["refused"], "project")
        self.assertEqual(r.store.events(kind="dispatch_refused")[-1]["data"]["gate"], "project")
        self.behavior({"author": {"text": "## Questions for the owner\nWhich?\n"}})
        waiting = r.dispatch("ex", "1", wait=True)["run_id"]
        gone = self.make(lambda raw: raw["pipelines"].pop("investigate"))           # a later server's config lacks a pipeline
        gone.store.close()
        again = runner.Runner(config.parse(dict(copy.deepcopy(self.raw), projects=[dict(self.raw["projects"][0], id="other")])), r.store,
                              gh=r.gh, marker_current=lambda: True)
        r.store.start_run("orphan", "ex", "9", {"ref": "9"}, "claude", "/nope", "agent/x-orphan", "0" * 40)
        again.recover()                                                             # no project "ex" any more: must not raise
        self.assertEqual(r.store.run("orphan")["outcome"], "failed")
        self.assertIsNone(r.store.run(waiting)["outcome"] if again.waiting_run(waiting) is None else None)
        self.assertIn("error", again.answer(waiting, "x"))

    def test_shutdown_kills_a_running_stage(self):
        self.behavior({"author": {"sleep": 60}})
        r = self.make()
        out = r.dispatch("ex", "1")
        deadline = time.time() + 10
        while not (r.active.get(out["run_id"]) and r.active[out["run_id"]].proc):
            self.assertLess(time.time(), deadline)
            time.sleep(0.02)
        proc = r.active[out["run_id"]].proc
        r.shutdown()
        self.assertIsNotNone(proc.wait(10))
        r.join(out["run_id"], 15)
        self.assertEqual(r.store.run(out["run_id"])["outcome"], "stopped")          # only a stage that waits at the usage gate is left (AtTheGate)
        self.assertEqual([s["status"] for s in r.store.stages(out["run_id"])], ["stopped"])


class Caps(Base):
    def test_a_stage_over_its_wall_clock_cap_is_killed_and_the_run_is_capped(self):
        self.behavior({"author": {"sleep": 30}})
        r = self.make(lambda raw: raw["pipelines"]["deliver"]["stages"][0]["caps"].update(seconds=1))
        started = time.monotonic()
        run, run_id = self.run_to_end(r)
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(run["outcome"], "capped")
        self.assertEqual(r.store.stages(run_id)[0]["status"], "capped")
        self.assertEqual(self.task_state("1"), "Review")
        self.assertIn("ended capped", self.comments("1")[-1])
        self.assertFalse([c for c in self.gh_calls() if c["argv"][:2] == ["pr", "create"]])

    def test_the_turns_of_a_running_stage_follow_its_tool_results(self):
        self.behavior({"author": {"rounds": 4, "sleep": 6, "turns": 5}})
        r = self.make()
        out = r.dispatch("ex", "1")
        self.assertIn("run_id", out, out)
        run_id = out["run_id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            stage = r.store.stages(run_id)[0] if r.store.stages(run_id) else None
            if stage and stage["status"] == "running" and stage["turns"] == 5:
                break
            time.sleep(0.05)
        else:
            self.fail(f"the running stage never showed 5 turns: {r.store.stages(run_id)}")
        self.assertEqual(r.run_view(r.store.run(run_id))["stage"]["turns"], 5)       # what the page shows while the stage runs
        seen = r.run_view(r.store.run(run_id))["stage"]["last_output_at"]            # and when the agent last wrote
        self.assertIsNotNone(seen)
        self.assertLess(abs(time.time() - seen), 10)
        r.stop(run_id)
        deadline = time.monotonic() + 15
        while r.store.run(run_id)["ended_at"] is None and time.monotonic() < deadline:
            time.sleep(0.05)

    def test_a_running_stage_names_the_tool_it_is_in_the_middle_of_and_never_its_input(self):
        self.behavior({"author": {"rounds": 1, "open_tool": "Bash", "secret": "sk-test-NOT-A-REAL-SECRET", "sleep": 6}})
        r = self.make()
        out = r.dispatch("ex", "1")
        self.assertIn("run_id", out, out)
        run_id = out["run_id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and (r.run_view(r.store.run(run_id))["stage"] or {}).get("tool") != "Bash":
            time.sleep(0.05)
        view = r.run_view(r.store.run(run_id))
        self.assertEqual((view["stage"]["tool"], view["stage"]["stall_after"]), ("Bash", 300))
        self.assertNotIn("sk-test-NOT-A-REAL-SECRET", json.dumps(view))                  # the name and nothing of the call
        self.assertNotIn("sk-test-NOT-A-REAL-SECRET", json.dumps(r.run_detail(run_id)))
        r.stop(run_id)
        deadline = time.monotonic() + 15
        while r.store.run(run_id)["ended_at"] is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIsNone(r.run_view(r.store.run(run_id))["stage"]["tool"])             # a stage that is not running has no tool

    def test_reading_a_running_stage_holds_neither_the_runner_lock_nor_the_stores_across_the_file_read(self):
        """SWYD-35: the log's modified time is read with no lock held, so a slow disk cannot stall the runner or the web server behind a lock."""
        self.behavior({"author": {"rounds": 1, "sleep": 6}})
        r = self.make()
        out = r.dispatch("ex", "1")
        self.assertIn("run_id", out, out)
        run_id = out["run_id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (r.store.stages(run_id) and r.store.stages(run_id)[0]["status"] == "running"):
            time.sleep(0.05)
        free, real_stat, mine = [], os.stat, threading.get_ident()

        def watching(path, *args, **kwargs):
            if str(path).endswith(".jsonl") and threading.get_ident() == mine:         # the stage's own threads stat their files too, and may hold a lock for it
                free.append((r.lock._is_owned(), r.store.lock._is_owned()))             # whether this thread holds the lock (RLock's own check: another thread taking it for a moment says nothing)
            return real_stat(path, *args, **kwargs)

        with mock.patch.object(os, "stat", watching):
            r.runs_cache = None
            r.runs_state()
            r.run_view(r.store.run(run_id))
        self.assertTrue(free, "the log's time was never read")
        self.assertEqual(set(free), {(False, False)})
        r.stop(run_id)
        deadline = time.monotonic() + 15
        while r.store.run(run_id)["ended_at"] is None and time.monotonic() < deadline:
            time.sleep(0.05)

    def test_a_running_stage_counts_its_tokens_from_the_stream_once_per_message(self):
        """SWYD-35: the page shows the input and cache tokens of a running stage; a message written twice counts once, and nothing but numbers is kept."""
        secret = "sk-test-NOT-A-REAL-SECRET"
        self.behavior({"author": {"sleep": 6, "usage_rounds": [{"input_tokens": 2, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 10, "note": secret},
                                                              {"input_tokens": 3, "cache_creation_input_tokens": 5, "cache_read_input_tokens": 200}]}})
        r = self.make()
        out = r.dispatch("ex", "1")
        self.assertIn("run_id", out, out)
        run_id = out["run_id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (r.run_view(r.store.run(run_id))["stage"] or {}).get("tokens"):
            time.sleep(0.05)
        view = r.run_view(r.store.run(run_id))
        self.assertEqual(view["stage"]["tokens"], {"input": 5, "cache_write": 105, "cache_read": 210})
        self.assertNotIn(secret, json.dumps(view))
        r.stop(run_id)
        deadline = time.monotonic() + 15
        while r.store.run(run_id)["ended_at"] is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIsNone(r.run_view(r.store.run(run_id))["stage"]["tokens"])                    # a stage that is not running has none; its row has the result line's figures

    def test_message_tokens_reads_numbers_of_one_line_only(self):
        line = lambda **m: json.dumps({"type": "assistant", "message": m})
        self.assertEqual(claude.message_tokens(line(id="a", usage={"input_tokens": 2, "cache_read_input_tokens": 9})), ("a", 2, 0, 9))
        self.assertIsNone(claude.message_tokens(line(usage={"input_tokens": 2})))                  # no id
        self.assertIsNone(claude.message_tokens(line(id="a")))                                      # no counts
        self.assertIsNone(claude.message_tokens("not json"))
        self.assertEqual(claude.message_tokens(line(id="a", usage={"input_tokens": True, "cache_read_input_tokens": -1})), ("a", 0, 0, 0))

    def test_a_stage_over_its_turn_cap_ends_capped(self):
        self.behavior({"author": {"subtype": "error_max_turns", "is_error": True, "exit": 1, "turns": 51, "text": ""}})
        r = self.make()
        run, run_id = self.run_to_end(r)
        self.assertEqual((run["outcome"], r.store.stages(run_id)[0]["status"], r.store.stages(run_id)[0]["turns"]), ("capped", "capped", 51))
        self.assertEqual(self.records("author")[0]["argv"][self.records("author")[0]["argv"].index("--max-turns") + 1], "50")

    def test_a_rate_limited_stage_ends_capped(self):
        self.behavior({"author": {"limit_status": "rejected", "is_error": True, "exit": 1, "text": "limit"}})
        r = self.make()
        run, _ = self.run_to_end(r)
        self.assertEqual(run["outcome"], "capped")

    def test_the_run_caps_count_stage_turns(self):
        self.behavior({"author": {"turns": 50}, "review": {"text": FAIL, "turns": 25}, "fix": {"turns": 40}})
        r = self.make(lambda raw: raw["pipelines"]["deliver"]["run_caps"].update(turns=100))
        run, run_id = self.run_to_end(r)
        self.assertEqual(run["outcome"], "capped")
        self.assertEqual([s["name"] for s in r.store.stages(run_id)], ["author", "review", "fix"])
        self.assertIn("run turn cap 100", self.comments("1")[-1])
        body = self.pr_creates()[0][self.pr_creates()[0].index("--body") + 1]
        for text in (body, self.comments("1")[-1]):
            self.assertIn("Cap reached: run turn cap 100 reached (115 turns)", text)
            self.assertIn("Stages that did not run: final_check (runs only after a fix)", text)
            self.assertIn("Older than the last commits, and so not about them: the last verdict (stage review)", text)

    def pr_creates(self):
        return [c["argv"] for c in self.gh_calls() if c["argv"][:2] == ["pr", "create"]]

    def pushes(self):
        if not os.path.exists(self.hook_log):
            return []
        with open(self.hook_log) as f:
            return f.read().splitlines()

    def test_a_capped_run_with_commits_is_pushed_once_and_gets_one_draft_pull_request(self):
        self.behavior({"author": TURN_CAPPED})
        r = self.make()
        run, run_id = self.run_to_end(r)
        self.assertEqual((run["outcome"], len(self.pushes()), len(self.pr_creates())), ("capped", 1, 1))
        argv = self.pr_creates()[0]
        self.assertIn("--draft", argv)
        head = lambda repo: subprocess.run(["git", "-C", repo, "rev-parse", f"refs/heads/{run['branch']}"], capture_output=True, text=True, check=True).stdout
        self.assertEqual(head(self.remote), head(self.repo))
        comment = self.comments("1")[-1]
        self.assertIn("Pull request: https://github.com/example/repo/pull/7", comment)
        for text in (argv[argv.index("--body") + 1], comment):
            self.assertIn("Cap reached: the turn cap of stage author (50 turns)", text)
            self.assertIn("Stages that did not run: review, fix (runs only on findings), final_check (runs only after a fix)", text)
            self.assertIn("No review gave a verdict.", text)
        self.assertEqual(self.task_state("1"), "Review")

    def test_a_pull_request_of_a_run_that_was_not_capped_is_no_draft_and_names_no_cap(self):
        self.behavior({"review": {"text": PASS}})
        self.run_to_end(self.make())
        argv = self.pr_creates()[0]
        self.assertNotIn("--draft", argv)
        self.assertNotIn("Cap reached", argv[argv.index("--body") + 1])

    def test_a_capped_review_is_named_with_its_time_cap_and_a_refused_stage_with_the_usage_limit(self):
        self.behavior({"review": {"sleep": 30}})
        self.run_to_end(self.make(lambda raw: raw["pipelines"]["deliver"]["stages"][1]["caps"].update(seconds=1)))
        self.assertIn("Cap reached: the time cap of stage review (1 s)", self.comments("1")[-1])
        self.behavior({"author": {"limit_status": "rejected", "is_error": True, "exit": 1, "text": "limit"}})
        self.run_to_end(self.make(), "2")
        self.assertIn("Cap reached: the plan's usage limit, in stage author", self.comments("2")[-1])

    def test_a_failed_push_leaves_a_capped_run_capped_with_a_note_and_a_git_error(self):
        self.behavior({"author": TURN_CAPPED})
        r = self.make()
        subprocess.run(["git", "-C", self.repo, "remote", "set-url", "--push", "origin", os.path.join(self.dir, "gone.git")], check=True)
        run, run_id = self.run_to_end(r)
        self.assertEqual((run["outcome"], self.pr_creates()), ("capped", []))
        self.assertIn("push or pull request failed", self.comments("1")[-1])
        self.assertEqual([e["data"]["what"] for e in r.store.events(run_id, "git_error")], ["push or pr create"])

    def test_a_capped_run_with_no_commits_a_failed_run_and_a_stopped_run_push_nothing(self):
        self.behavior({"author": dict(TURN_CAPPED, commit=False)})
        r = self.make()
        run, _ = self.run_to_end(r)
        self.assertEqual(run["outcome"], "capped")
        self.assertNotIn("Cap reached", self.comments("1")[-1])
        self.behavior({"author": {"exit": 1, "is_error": True, "text": "boom"}})           # it committed, then failed
        run, _ = self.run_to_end(r, "2")
        self.assertEqual(run["outcome"], "failed")
        self.write_tracker([task("1", "Todo", plan_approved=True, criteria=["x"])])
        self.behavior({"review": {"sleep": 30}})                                           # stopped after the author committed
        run_id = r.dispatch("ex", "1")["run_id"]
        deadline = time.time() + 15
        while not any(s["name"] == "review" and s["status"] == "running" for s in r.store.stages(run_id)):
            self.assertLess(time.time(), deadline)
            time.sleep(0.05)
        r.stop(run_id)
        r.join(run_id, 15)
        self.assertEqual(r.store.run(run_id)["outcome"], "stopped")
        self.assertEqual((self.pushes(), self.pr_creates()), ([], []))

    def test_an_init_line_without_the_guard_plugin_kills_the_stage(self):
        self.behavior({"author": {"no_guard": True, "sleep": 30}})
        r = self.make()
        started = time.monotonic()
        run, run_id = self.run_to_end(r)
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(run["outcome"], "failed")
        self.assertEqual(r.store.stages(run_id)[0]["status"], "failed")
        events = r.store.events(run_id, "guard_missing")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["data"]["guard_plugin"], "eng-laws@eng-laws")
        self.assertIn("lacked the guard plugin", r.store.stages(run_id)[0]["output"])


class Outcomes(Base):
    def test_failed_and_stopped_runs_still_go_to_in_review_with_a_summary(self):
        self.behavior({"author": {"exit": 1, "is_error": True, "text": "boom"}})
        r = self.make()
        run, _ = self.run_to_end(r)
        self.assertEqual(run["outcome"], "failed")
        self.assertEqual(self.task_state("1"), "Review")
        self.assertIn("ended failed", self.comments("1")[-1])
        self.behavior({"author": {"sleep": 30}})
        self.write_tracker([task("1", "Todo", plan_approved=True, criteria=["x"])])
        out = r.dispatch("ex", "1")
        deadline = time.time() + 10
        while not r.store.stages(out["run_id"]) or r.store.stages(out["run_id"])[0]["status"] != "running":
            self.assertLess(time.time(), deadline)
            time.sleep(0.05)
        r.stop(out["run_id"])
        r.join(out["run_id"], 15)
        self.assertEqual(r.store.run(out["run_id"])["outcome"], "stopped")
        self.assertEqual(self.task_state("1"), "Review")
        self.assertIn("ended stopped", self.comments("1")[-1])
        self.assertIn("owner_action", self.kinds(r, out["run_id"]))

    def test_an_asking_review_stage_fails_and_is_never_resumed(self):
        self.behavior({"review": {"text": "AC1: PASS\n## Questions for the owner\nWhich one?\n"}})
        r = self.make()
        run, run_id = self.run_to_end(r)
        self.assertEqual(run["outcome"], "failed")
        self.assertEqual(r.store.stages(run_id)[1]["status"], "failed")
        self.assertIn("error", r.answer(run_id, "this one"))

    def test_an_empty_review_output_fails_the_stage(self):
        self.behavior({"review": {"text": "  "}})
        run, run_id = self.run_to_end(self.make())
        self.assertEqual(run["outcome"], "failed")

    def test_a_tracker_failure_at_the_start_stops_the_run_before_any_worktree(self):
        r = self.make(lambda raw: raw["projects"][0].update(state_in_progress="No such state"))
        run, run_id = self.run_to_end(r)
        self.assertEqual(run["outcome"], "failed")
        self.assertEqual(self.records(), [])
        self.assertFalse(os.path.isdir(run["worktree"]))
        self.assertIn("tracker_error", self.kinds(r, run_id))

    def test_a_failed_push_ends_the_run_failed_and_says_so(self):
        self.behavior({"review": {"text": PASS}})
        r = self.make()
        subprocess.run(["git", "-C", self.repo, "remote", "set-url", "--push", "origin", os.path.join(self.dir, "gone.git")], check=True)
        run, run_id = self.run_to_end(r)
        self.assertEqual(run["outcome"], "failed")
        self.assertIn("push or pull request failed", self.comments("1")[-1])
        self.assertFalse([c for c in self.gh_calls() if c["argv"][:2] == ["pr", "create"]])


class Failures(Base):
    """The run path's failures as events and log lines (docs/designs/observability.md rows A19 to A51)."""

    def test_a_tracker_command_that_exits_1_leaves_a_tracker_error_event(self):
        r = self.make(lambda raw: raw["trackers"].update(t={"command": ["false"]}))
        self.assertFalse(r.tracker_step(r.projects["ex"], None, "comment run started", tracker.comment, "1", "hello"))
        self.assertEqual([(e["data"]["what"], bool(e["data"]["error"])) for e in r.store.events(kind="tracker_error")], [("comment run started", True)])

    def test_killing_the_group_of_a_reaped_process_logs_one_line(self):
        proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
        proc.wait()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            runner.Active.kill_group(proc)
        lines = err.getvalue().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertRegex(lines[0], LINE)
        self.assertIn(" INFO runner ", lines[0])

    def test_a_failed_push_is_a_git_error_and_not_a_tracker_error(self):
        self.behavior({"review": {"text": PASS}})
        r = self.make()
        with open(os.path.join(self.repo, ".githooks", "pre-push"), "w") as f:
            f.write("#!/bin/sh\nexit 1\n")
        run, run_id = self.run_to_end(r)
        self.assertEqual(run["outcome"], "failed")
        self.assertEqual([e["data"]["what"] for e in r.store.events(run_id, "git_error")], ["push or pr create"])
        self.assertEqual(r.store.events(run_id, "tracker_error"), [])

    def test_a_refused_dispatch_is_found_by_the_tasks_key_and_a_failed_read_by_the_ref(self):
        r = self.make()
        self.write_tracker([task("1", "Todo", plan_approved=False, criteria=["x"])])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(r.dispatch("ex", "1", wait=True)["refused"], "is_ready")
        rows = records.query(r.store, task="L-1")
        self.assertEqual([(e["kind"], e["data"]["gate"], e["run_id"], e["task"]) for e in rows], [("dispatch_refused", "is_ready", None, "L-1")])
        self.assertRegex(err.getvalue(), r" WARN store \[task=L-1\] dispatch_refused: ")
        self.assertEqual(r.dispatch("ex", "999", wait=True)["refused"], "is_ready")        # the tracker has no such task: the read fails
        self.assertEqual([(e["kind"], e["task"]) for e in records.query(r.store, task="999")], [("dispatch_refused", "999")])

    def git_errors(self, r, run_id):
        return [e["data"]["what"] for e in r.store.events(run_id, "git_error")]

    def logged(self, call):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            call()
        return err.getvalue().splitlines()

    def test_a_worktree_that_cannot_be_added_is_a_git_error(self):
        r = self.make()
        with mock.patch.object(githost, "add_worktree", side_effect=githost.GitHostError("git worktree add: boom")):
            run, run_id = self.run_to_end(r)
        self.assertEqual(run["outcome"], "failed")
        self.assertEqual([(e["data"]["what"], e["data"]["error"]) for e in r.store.events(run_id, "git_error")], [("worktree", "git worktree add: boom")])

    def test_a_failing_worktree_setup_command_is_a_run_error(self):
        r = self.make(lambda raw: raw["projects"][0].update(worktree_setup=[["false"]]))
        _, run_id = self.run_to_end(r)
        errors = [e["data"]["error"] for e in r.store.events(run_id, "run_error")]
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("worktree_setup false: exit 1", errors[0])

    def test_a_usage_reading_that_cannot_be_used_is_a_throttled_background_error(self):
        r = self.make(lambda raw: raw.update(work={"implement": {"auto": {"low": {"model": "haiku"}, "low_at_pct": 50}}}))
        spec = dataclasses.replace(r.config.pipelines["deliver"].stages[0], work="implement", model=None, effort=None)
        picked = []
        with mock.patch.object(r, "fresh_readings", side_effect=RuntimeError("boom")):
            lines = self.logged(lambda: picked.extend(r.choose_model(spec, mock.Mock(key="L-1", criteria=[]), "claude") for _ in range(2)))
        self.assertEqual(picked, [(None, None, "base")] * 2)
        self.assertEqual([(e["data"]["where"], e["data"]["error"], e["task"]) for e in r.store.events(kind="background_error")],
                         [("runner.choose_model", "boom", "L-1")])
        self.assertEqual(len([line for line in lines if "background_error" in line]), 2, lines)

    def test_a_head_or_a_dirty_check_that_fails_at_the_end_is_a_git_error(self):
        self.behavior({"review": {"text": PASS}})
        real = githost.rev

        def rev(repo, ref):
            if ref == "HEAD":
                raise githost.GitHostError("boom")
            return real(repo, ref)
        for ref, what, name, fake in (("1", "finish: head", "rev", rev), ("2", "finish: dirty", "is_dirty", mock.Mock(side_effect=githost.GitHostError("boom")))):
            with self.subTest(what):
                r = self.make()
                with mock.patch.object(githost, name, fake):
                    _, run_id = self.run_to_end(r, ref)
                self.assertEqual(self.git_errors(r, run_id), [what])

    def test_a_check_for_touched_paths_that_fails_is_said_in_the_comment(self):
        self.behavior({"review": {"text": PASS}})
        r = self.make()
        with mock.patch.object(githost, "changed_paths", side_effect=githost.GitHostError("boom")), self.said() as said:
            run, run_id = self.run_to_end(r)
        warning = "the check for changes to the hooks directory or .claude/ failed"
        self.assertIn(warning, self.comments("1")[-1])
        self.assertIn(warning, said[-1][1])                  # the text for a public repository keeps it
        self.assertEqual(self.git_errors(r, run_id), ["summary: touched paths"])
        project, task_, pipeline = r.context(run)
        with mock.patch.object(githost, "hooks_path", side_effect=githost.GitHostError("boom")):
            body = r.summary_comment(run, project, task_, pipeline, r.store.stages(run_id), "review_ready", None, [], {})
        self.assertIn(warning, body)
        self.assertEqual(self.git_errors(r, run_id), ["summary: touched paths"] * 2)

    def test_a_branch_head_that_cannot_be_read_makes_the_audit_a_warning(self):
        self.behavior({"review": {"text": PASS}})
        r = self.make()
        run, run_id = self.run_to_end(r)
        project, task_, _ = r.context(run)
        with mock.patch.object(githost, "rev", side_effect=githost.GitHostError("boom")):
            r.audit(run, project, task_)
        audit = r.store.events(run_id, "run_audit")[-1]
        self.assertEqual((audit["data"]["head_error"], audit["level"]), ("boom", "warn"))

    def test_a_stage_log_that_cannot_be_written_warns_once_and_keeps_the_lines(self):
        r = self.make()
        log, lines = mock.Mock(), []
        log.write.side_effect = OSError("closed")
        warned = self.logged(lambda: r.read_lines(mock.Mock(stdout=["a\n", "b\n"]), lines, log, None, runner.Active("claude"), "abcdef12-run"))
        self.assertEqual(lines, ["a\n", "b\n"])
        self.assertEqual(len(warned), 1, warned)
        self.assertIn(" WARN runner [run=abcdef12] ", warned[0])

    def test_the_log_lines_of_a_stages_process_name_its_run(self):
        proc = mock.Mock(pid=4242)
        proc.stdin.write.side_effect = OSError("broken pipe")
        lines = self.logged(lambda: runner.Runner.write_prompt(proc, "text", "abcdef12-run"))
        gone = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
        gone.wait()
        lines += self.logged(lambda: runner.Active.kill_group(gone, "abcdef12-run"))
        self.assertEqual([" runner [run=abcdef12] " in line for line in lines], [True, True], lines)


class NeedsInput(Base):
    def test_the_public_text_of_a_waiting_run_leaves_the_questions_out(self):
        self.behavior({"author": {"texts": ["Need a choice.\n## Questions for the owner\nSqlite or files?\n"]}})
        r = self.make()
        with self.said() as said:
            run_id = r.dispatch("ex", "1", wait=True)["run_id"]
        body, public = said[-1]
        self.assertIn("Sqlite or files?", body)
        self.assertEqual(public, f"Switchyard: run {run_id[:8]} is waiting for your answer.")

    def test_a_stage_that_asks_waits_and_an_answer_resumes_it(self):
        self.behavior({"author": {"texts": ["Need a choice.\n## Questions for the owner\nSqlite or files?\n", "done, used files"]},
                       "review": {"text": PASS}})
        r = self.make()
        out = r.dispatch("ex", "1", wait=True)
        run_id = out["run_id"]
        run = r.store.run(run_id)
        self.assertIsNone(run["outcome"])                                         # waiting: no outcome, claim kept
        self.assertEqual(r.store.stages(run_id)[-1]["status"], "needs_input")
        self.assertEqual(self.task_state("1"), "Doing")                           # still in its started state
        self.assertIn("Sqlite or files?", self.comments("1")[-1])
        self.assertEqual(r.dispatch("ex", "1")["refused"], "is_ready")            # and nothing else can start it
        self.assertEqual(r.store.active_run("ex", "1")["id"], run_id)
        session = r.store.stages(run_id)[0]["session_id"]
        self.assertEqual(r.answer(run_id, "files", wait=True), {"run_id": run_id})
        resumed = self.records("answer")[0]
        self.assertEqual(resumed["argv"][resumed["argv"].index("--resume") + 1], session)
        self.assertNotIn("--session-id", resumed["argv"])
        self.assertEqual(resumed["prompt"], "files")
        self.assertEqual(r.store.run(run_id)["outcome"], "review_ready")
        self.assertEqual([s["name"] for s in r.store.stages(run_id)], ["author", "answer:author", "review"])
        self.assertEqual(self.task_state("1"), "Review")

    def test_a_second_answer_is_refused_once_the_run_goes_on_and_a_waiting_run_can_be_stopped(self):
        self.behavior({"author": {"text": "## Questions for the owner\nWhich?\n"}})
        r = self.make()
        run_id = r.dispatch("ex", "1", wait=True)["run_id"]
        self.assertEqual(r.stop(run_id), {"stopped": run_id})
        self.assertEqual(r.store.run(run_id)["outcome"], "stopped")
        self.assertEqual(self.task_state("1"), "Review")
        self.assertIn("error", r.answer(run_id, "late"))

    def test_an_answer_needs_text_and_a_waiting_run(self):
        r = self.make()
        self.assertIn("error", r.answer("nope", "x"))
        self.assertIn("error", r.answer("nope", ""))


class Worktrees(Base):
    def test_a_finished_runs_worktree_can_be_removed_and_an_active_one_cannot(self):
        self.behavior({"author": {"sleep": 30}})
        r = self.make()
        out = r.dispatch("ex", "1")
        deadline = time.time() + 10
        while not os.path.isdir(r.store.run(out["run_id"])["worktree"]):
            self.assertLess(time.time(), deadline)
            time.sleep(0.05)
        self.assertIn("still active", r.remove_worktree(out["run_id"])["error"])
        r.stop(out["run_id"])
        r.join(out["run_id"], 20)
        worktree = r.store.run(out["run_id"])["worktree"]
        self.assertEqual(r.remove_worktree(out["run_id"]), {"removed": worktree})
        self.assertFalse(os.path.isdir(worktree))
        self.assertIn("gone", r.remove_worktree(out["run_id"])["error"])
        self.assertIn("error", r.remove_worktree("nope"))

    def test_recover_ends_a_run_whose_server_died_and_leaves_a_waiting_one(self):
        self.behavior({"author": {"text": "## Questions for the owner\nWhich?\n"}})
        r = self.make()
        waiting = r.dispatch("ex", "1", wait=True)["run_id"]
        task_json = json.dumps(__import__("dataclasses").asdict(tracker.fetch_task(r.tracker_command(r.projects["ex"]), "P", "2")))
        r.store.start_run("dead", "ex", "2", json.loads(task_json), "claude", os.path.join(self.dir, "nope"), "agent/x-dead", "0" * 40)
        r.store.db.execute("UPDATE runs SET phase = NULL WHERE id = 'dead'")         # made by a server before the position was stored: nothing says where it was
        r.recover()
        self.assertEqual(r.store.run("dead")["outcome"], "failed")
        self.assertIsNone(r.store.run(waiting)["outcome"])
        self.assertIn("the server stopped", self.comments("2")[-1])


class Resume(Base):
    """The start-up recovery goes on with a run the last server lost between two stages instead of failing it (SWYD-37)."""

    def lost(self, r, forge, marker=True, join=True, keep=1):
        """A finished run of `r`, forged into the state a server that died would leave, then recovered by a second runner on the same
        store. `forge(run_id)` edits the store. Returns (the second runner, the run id)."""
        run_id = r.dispatch("ex", "1", wait=True)["run_id"]
        for kind in ("run_ended", "run_summary", "run_audit", "pr_created"):
            r.store.db.execute("DELETE FROM events WHERE run_id = ? AND kind = ?", (run_id, kind))
        r.store.db.execute("UPDATE runs SET ended_at = NULL, outcome = NULL WHERE id = ?", (run_id,))
        r.store.db.execute("DELETE FROM run_steps WHERE run_id = ?", (run_id,))                  # the end of the run had not begun
        if keep < 2:                                                            # the review's row and scores go with the lost stage
            r.store.db.execute("DELETE FROM scores WHERE run_id = ?", (run_id,))
            r.store.db.execute("DELETE FROM stages WHERE run_id = ? AND seq > 1", (run_id,))
        r.store.db.execute("UPDATE runs SET phase = 'stages', next_stage = ? WHERE id = ?", (1 if keep < 2 else 2, run_id))        # the position the dead server stored
        forge(run_id)
        r2 = runner.Runner(config.parse(copy.deepcopy(self.raw)), store.Store(os.path.join(self.dir, f"s{self.runners.index(r)}.db")),
                           gh=os.path.join(self.bin, "gh"), marker_current=lambda: marker, usage_wait_s=0.05, poll_s=0.02)
        self.runners.append(r2)
        r2.recover()
        if join:
            r2.join(run_id, 30)
        return r2, run_id

    def setUp(self):
        super().setUp()
        self.behavior({"review": {"text": PASS}})

    def test_a_run_lost_before_its_next_stage_started_goes_on_without_running_the_earlier_stages_again(self):
        r = self.make()
        r2, run_id = self.lost(r, lambda run_id: r.store.add_stage(run_id, 2, "review", "claude", "queued", str(uuid.uuid4())))
        self.assertEqual([(s["seq"], s["name"], s["status"]) for s in r2.store.stages(run_id)], [(1, "author", "succeeded"), (2, "review", "succeeded")])
        self.assertEqual(r2.store.run(run_id)["outcome"], "review_ready")
        self.assertEqual(len(self.records("author")), 1)                       # the author ran once, in the first server
        self.assertEqual(len(self.records("review")), 2)                       # the review ran in the first server and again after the restart
        self.assertEqual([e["data"]["stage"] for e in r2.store.events(run_id, "run_resumed")], ["review"])

    def test_a_run_whose_last_stage_succeeded_goes_on_with_the_next_one(self):
        r = self.make()
        r2, run_id = self.lost(r, lambda run_id: None)
        self.assertEqual([s["name"] for s in r2.store.stages(run_id)], ["author", "review"])
        self.assertEqual(len(self.records("author")), 1)
        self.assertEqual([e["data"]["stage"] for e in r2.store.events(run_id, "run_resumed")], ["review"])
        detail = r2.run_detail(run_id)
        self.assertEqual((detail["resumed"], detail["position"]), (1, {"phase": "done", "next_stage": None}))          # the drawer says it was resumed

    def test_a_run_whose_last_stage_succeeded_with_none_after_it_goes_to_its_end(self):
        r = self.make()
        r2, run_id = self.lost(r, lambda run_id: None, keep=2)
        self.assertEqual([s["name"] for s in r2.store.stages(run_id)], ["author", "review"])
        self.assertEqual(len(self.records("review")), 1)                       # nothing ran again
        self.assertEqual(r2.store.run(run_id)["outcome"], "review_ready")
        self.assertEqual([e["data"]["stage"] for e in r2.store.events(run_id, "run_resumed")], ["fix"])
        self.assertEqual(self.task_state("1"), "Review")

    def test_a_lost_answer_is_not_started_again_from_scratch(self):
        def answering(r, run_id):
            r.store.update_stage(run_id, 1, status="needs_input")
            r.store.add_stage(run_id, 2, "answer:author", "claude", "queued", str(uuid.uuid4()))
        self.still_fails(answering)

    def test_a_process_still_in_the_worktree_fails_the_run_instead_of_a_second_stage_beside_it(self):
        r = self.make()
        holder = []

        def orphan(run_id):
            holder.append(subprocess.Popen(["sleep", "60"], cwd=r.store.run(run_id)["worktree"]))
        try:
            r2, run_id = self.lost(r, orphan)
            self.assertEqual(r2.store.run(run_id)["outcome"], "failed")
            self.assertEqual(r2.store.events(run_id, "run_resumed"), [])
        finally:
            for p in holder:
                p.kill()
                p.wait()

    def test_a_pipeline_that_changed_meanwhile_is_not_resumed_into(self):
        r = self.make()
        run_id = r.dispatch("ex", "1", wait=True)["run_id"]
        r.store.db.execute("DELETE FROM events WHERE run_id = ? AND kind IN ('pr_created', 'run_summary', 'run_audit')", (run_id,))
        r.store.db.execute("DELETE FROM stages WHERE run_id = ? AND seq > 1", (run_id,))
        r.store.db.execute("UPDATE runs SET phase = 'stages', next_stage = 1 WHERE id = ?", (run_id,))
        pipeline = r.config.pipelines["deliver"]
        author, review = pipeline.stages[0], pipeline.stages[1]

        def point(*stages):
            return r.resume_point(r.store.run(run_id), dataclasses.replace(pipeline, stages=tuple(stages)))
        self.assertEqual(point(author, review), 1)
        self.assertIsNone(point(review, author))                                          # a stage added before the one that ran never ran
        self.assertIsNone(point(dataclasses.replace(author, name="setup"), review))       # the stage that ran is gone from the pipeline

    def test_a_failure_inside_the_resume_never_stops_the_server_from_starting(self):
        r = self.make()
        with mock.patch.object(runner.Runner, "worktree_busy", side_effect=RuntimeError("boom")):
            r2, run_id = self.lost(r, lambda run_id: None)
        self.assertEqual(r2.store.run(run_id)["outcome"], "failed")
        self.assertNotIn(run_id, r2.active)

    def test_a_resumed_run_ends_the_way_a_run_ends(self):
        r = self.make()
        r2, run_id = self.lost(r, lambda run_id: None)
        self.assertIsNotNone(r2.store.run(run_id)["ended_at"])
        self.assertNotIn(run_id, r2.active)
        self.assertEqual(self.task_state("1"), "Review")

    def test_a_run_made_before_the_position_was_stored_is_not_resumed(self):
        self.still_fails(lambda r, run_id: r.store.db.execute("UPDATE runs SET phase = NULL, next_stage = NULL WHERE id = ?", (run_id,)))

    def test_a_stored_position_that_disagrees_with_the_stage_rows_is_not_resumed(self):
        r = self.make()
        run_id = r.dispatch("ex", "1", wait=True)["run_id"]
        pipeline = r.config.pipelines["deliver"]
        r.store.db.execute("DELETE FROM events WHERE run_id = ? AND kind IN ('pr_created', 'run_summary', 'run_audit')", (run_id,))
        r.store.db.execute("DELETE FROM stages WHERE run_id = ? AND seq > 1", (run_id,))          # only the author ran
        for phase, index, expected in (("stages", 1, 1), ("finishing", 1, None), ("setup", 1, None), ("waiting", 1, None), ("done", 1, None),
                                       ("stages", 0, None),                                       # not after the stage that succeeded
                                       ("stages", len(pipeline.stages) + 1, None), ("stages", -1, None), ("stages", None, None)):
            with self.subTest(phase=phase, index=index):
                r.store.db.execute("UPDATE runs SET phase = ?, next_stage = ? WHERE id = ?", (phase, index, run_id))
                self.assertEqual(r.resume_point(r.store.run(run_id), pipeline), expected)

    def still_fails(self, forge, **kw):
        r = self.make()
        r2, run_id = self.lost(r, lambda run_id: forge(r, run_id), **kw)
        self.assertEqual(r2.store.run(run_id)["outcome"], "failed")
        self.assertEqual(r2.store.events(run_id, "run_resumed"), [])
        self.assertEqual(len(self.records("review")), 1)                       # only the first server's review ran

    def test_a_stale_selftest_marker_still_fails_the_run(self):
        self.still_fails(lambda r, run_id: None, marker=False)

    def test_a_gone_worktree_still_fails_the_run(self):
        self.still_fails(lambda r, run_id: subprocess.run(["git", "-C", self.repo, "worktree", "remove", "--force", r.store.run(run_id)["worktree"]],
                                                           check=True, capture_output=True))

    def test_a_resumed_run_obeys_the_owners_stop(self):
        r = self.make()
        # the sleep is set once the first server's run is over, so only the recovered run sleeps
        r2, run_id = self.lost(r, lambda run_id: self.behavior({"review": {"text": PASS, "sleep": 30}}), join=False)
        for _ in range(100):
            if any(s["status"] == "running" for s in r2.store.stages(run_id)):
                break
            time.sleep(0.05)
        asked = time.monotonic()
        r2.stop(run_id)
        r2.join(run_id, 30)
        self.assertLess(time.monotonic() - asked, 10)                          # it did not wait out the stage's 30 s
        self.assertEqual(r2.store.run(run_id)["outcome"], "stopped")

    def test_only_a_stage_that_never_started_is_dropped(self):
        r = self.make()
        run_id = r.dispatch("ex", "1", wait=True)["run_id"]
        self.assertFalse(r.store.drop_unstarted_stage(run_id, 1))               # it ran
        r.store.add_stage(run_id, 9, "review", "claude", "queued", str(uuid.uuid4()))
        self.assertTrue(r.store.drop_unstarted_stage(run_id, 9))


class Died(BaseException):
    """The server's death, simulated: not an Exception, so nothing in the runner catches it and the run's thread just stops."""


class OrphanStage(Base):
    """A stage process that outlived the dead server is killed at the next start (docs/designs/durable-runs.md R8): found by the pid and
    start time its row stored, never by the pid alone."""

    lost = Resume.lost                    # a run forged into what a dead server leaves, recovered by a second runner

    def setUp(self):
        super().setUp()
        self.behavior({"review": {"text": PASS}})

    def orphan(self):
        proc = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(lambda: (proc.poll() is None and os.killpg(proc.pid, signal.SIGKILL), proc.wait()))
        return proc

    def running(self, r, proc, started):
        def forge(run_id):
            r.store.db.execute("UPDATE stages SET status = 'running', ended_at = NULL, pid = ?, pid_started = ? WHERE run_id = ? AND seq = 1",
                               (proc.pid, started, run_id))
        return forge

    def test_a_stage_row_records_its_process_and_start_time(self):
        r = self.make()
        run_id = r.dispatch("ex", "1", wait=True)["run_id"]
        stage = r.store.stages(run_id)[0]
        self.assertTrue(stage["pid"] > 0)
        self.assertEqual(type(stage["pid_started"]), int)

    def test_the_process_of_a_running_stage_is_killed_at_start_up(self):
        r = self.make()
        proc = self.orphan()
        r2, run_id = self.lost(r, self.running(r, proc, runner.process_start(proc.pid)))
        self.assertIsNotNone(proc.wait(5))                                              # it died: wait() would time out otherwise
        killed = r2.store.events(run_id, "orphan_killed")
        self.assertEqual([(e["data"]["pid"], e["data"]["gone"]) for e in killed], [(proc.pid, True)])

    def stage_with_a_tool_child(self):
        """A process in its own session (the stage) that has started a child in a session of its own (what the Bash tool does); (stage, child pid)."""
        pidfile = os.path.join(self.dir, "child.pid")
        code = ("import subprocess, sys, time\n"
                "c = subprocess.Popen(['sleep', '60'], start_new_session=True)\n"
                f"open({pidfile!r}, 'w').write(str(c.pid))\n"
                "time.sleep(60)\n")
        proc = subprocess.Popen([sys.executable, "-c", code], start_new_session=True)
        for _ in range(100):
            if os.path.exists(pidfile) and open(pidfile).read():
                break
            time.sleep(0.05)
        child = int(open(pidfile).read())
        self.addCleanup(lambda: [os.kill(p, signal.SIGKILL) for p in (child, proc.pid) if runner.process_start(p) is not None])
        return proc, child

    @staticmethod
    def proc_state(pid):
        """What /proc says of a process that should be gone, for the failure message of a test that finds it alive (SWYD-57)."""
        try:
            with open(f"/proc/{pid}/stat") as f:
                text = f.read()
            return f"/proc/{pid}/stat: state {text[text.rindex(')') + 2:].split()[0]}, parent {text[text.rindex(')') + 2:].split()[1]}, in full: {text[:160]!r}"
        except OSError as err:
            return f"/proc/{pid}/stat: {err}"

    def test_killing_a_stage_also_kills_what_its_tools_started_in_their_own_session(self):
        proc, child = self.stage_with_a_tool_child()
        self.assertIsNotNone(runner.process_start(child))
        found, kills = [], []                                   # what kill_group saw and did, for the failure message (SWYD-78)
        descendants, kill = run_types.descendants, os.kill

        def seen_descendants(pid):
            found.append(descendants(pid))
            return found[-1]

        def seen_kill(pid, sig):
            try:
                kill(pid, sig)
            except BaseException as err:
                kills.append((pid, int(sig), f"raised {err!r}"))
                raise
            kills.append((pid, int(sig), "did not raise"))

        with mock.patch.object(run_types, "descendants", seen_descendants), mock.patch.object(os, "kill", seen_kill):
            runner.Active.kill_group(proc)
        proc.wait(5)
        for _ in range(100):
            if runner.process_start(child) is None:
                break
            time.sleep(0.05)
        self.assertIsNone(runner.process_start(child),                                   # it is not in the stage's group: only the tree finds it
                          f"{self.proc_state(child)}\ndescendants() returned (pid, start time): {found}\nos.kill calls (pid, signal, outcome): {kills}")

    def test_the_orphan_kill_at_start_up_also_reaches_the_tool_child(self):
        r = self.make()
        proc, child = self.stage_with_a_tool_child()
        self.lost(r, self.running(r, proc, runner.process_start(proc.pid)))
        for _ in range(100):
            if runner.process_start(child) is None:
                break
            time.sleep(0.05)
        self.assertIsNone(runner.process_start(child), self.proc_state(child))

    def test_a_process_with_the_pid_but_another_start_time_is_left_alone(self):
        r = self.make()
        proc = self.orphan()
        r2, run_id = self.lost(r, self.running(r, proc, runner.process_start(proc.pid) - 1))       # the pid was given out again
        self.assertIsNone(proc.poll())
        self.assertEqual(r2.store.events(run_id, "orphan_killed"), [])

    def test_a_dead_process_that_is_being_reaped_has_no_start_time(self):
        for state, expected in (("S", 77), ("Z", None), ("X", None), ("x", None)):      # Z turns to X while its parent reaps it (SWYD-57)
            stat = f"123 (sleep) {state} " + "0 " * 18 + "77 0\n"
            with mock.patch.object(run_types, "open", mock.mock_open(read_data=stat), create=True):
                self.assertEqual(runner.process_start(123), expected, state)

    def test_the_start_time_of_a_process_is_read_past_a_name_with_brackets(self):
        link = os.path.join(self.dir, "a b) c")
        # a copy of the shell, not of `sleep`: that is a multi-command binary on Ubuntu 26.04 (uutils), which exits at once under an unknown name
        shutil.copy(shutil.which("sh"), link)
        proc = subprocess.Popen([link, "-c", "read line"], stdin=subprocess.PIPE, start_new_session=True)        # `read` is a builtin: no other program runs
        self.addCleanup(lambda: (proc.poll() is None and os.killpg(proc.pid, signal.SIGKILL), proc.wait(), proc.stdin.close()))
        self.assertIn("(a b) c)", self.proc_state(proc.pid))
        self.assertEqual(type(runner.process_start(proc.pid)), int, self.proc_state(proc.pid))
        self.assertEqual(runner.process_start(proc.pid), runner.process_start(proc.pid))
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        self.assertIsNone(runner.process_start(proc.pid))                                # gone: no such process


class FromLog(Base):
    """A stage that ended while the server was down is finalised from its log (docs/designs/durable-runs.md R6)."""

    lost = Resume.lost

    def setUp(self):
        super().setUp()
        self.behavior({"review": {"text": PASS}})

    def running(self, r, nolog=False):
        def forge(run_id):
            r.store.db.execute("UPDATE stages SET status = 'running', ended_at = NULL, exit_code = NULL, output = NULL, turns = NULL, pid = NULL, pid_started = NULL "
                               "WHERE run_id = ? AND seq = 1", (run_id,))
            r.store.db.execute("UPDATE runs SET phase = 'stages', next_stage = 0 WHERE id = ?", (run_id,))
            if nolog:
                os.unlink(os.path.join(self.dir, "state", "logs", run_id, "1.jsonl"))
        return forge

    def test_a_running_stage_with_a_result_line_in_its_log_is_finalised_and_the_run_goes_on(self):
        r = self.make()
        r2, run_id = self.lost(r, self.running(r))
        first = r2.store.stages(run_id)[0]
        self.assertEqual((first["status"], first["exit_code"], first["output"]), ("succeeded", None, "done"))
        self.assertEqual([s["name"] for s in r2.store.stages(run_id)], ["author", "review"])
        self.assertEqual(r2.store.run(run_id)["outcome"], "review_ready")
        self.assertEqual(len(self.records("author")), 1)                         # the author did not run again
        self.assertEqual([e["data"]["status"] for e in r2.store.events(run_id, "stage_finalised_from_log")], ["succeeded"])

    def test_a_running_stage_with_no_result_line_is_not_finalised_but_interrupted(self):
        r = self.make()
        def forge(run_id):
            self.running(r)(run_id)
            path = os.path.join(self.dir, "state", "logs", run_id, "1.jsonl")
            with open(path) as f:
                kept = [line for line in f if '"type":"result"' not in line.replace(" ", "")]
            with open(path, "w") as f:
                f.writelines(kept)
        r2, run_id = self.lost(r, forge)
        self.assertEqual(r2.store.events(run_id, "stage_finalised_from_log"), [])
        self.assertEqual([e["data"]["name"] for e in r2.store.events(run_id, "stage_interrupted")], ["author"])          # continued: ContinueStage tests the rest
        self.assertEqual(len(self.records("author")), 1)

    def test_a_stage_that_asked_questions_while_the_server_was_down_leaves_the_run_waiting(self):
        self.behavior({"author": {"text": "## Questions for the owner\nWhich?\n"}})
        r = self.make()
        r2, run_id = self.lost(r, self.running(r))
        self.assertEqual(r2.store.stages(run_id)[0]["status"], "needs_input")
        self.assertEqual(r2.store.run(run_id)["phase"], "waiting")
        self.assertIsNotNone(r2.waiting_run(run_id))


class ContinueStage(Base):
    """A stage whose process died with the server, with no result in its log, is continued from its session (docs/designs/durable-runs.md R7)."""

    lost = Resume.lost

    def setUp(self):
        super().setUp()
        self.behavior({"review": {"text": PASS}, "answer": {"text": PASS}})

    def running(self, r, log=False):
        def forge(run_id):
            r.store.add_stage(run_id, 2, "review", "claude", "queued", str(uuid.uuid4()))
            r.store.update_stage(run_id, 2, status="running", started_at=r.store.now())
            if not log:
                os.unlink(os.path.join(self.dir, "state", "logs", run_id, "2.jsonl"))       # the process died before it wrote a result
        return forge

    def test_an_interrupted_stage_is_continued_from_its_session_and_the_run_goes_on(self):
        r = self.make()
        r2, run_id = self.lost(r, self.running(r))
        rows = [(s["name"], s["status"]) for s in r2.store.stages(run_id)]
        self.assertEqual(rows, [("author", "succeeded"), ("review", "failed"), ("answer:review", "succeeded")])
        self.assertEqual(r2.store.stages(run_id)[1]["output"], recovery.INTERRUPTED)
        self.assertEqual(r2.store.run(run_id)["outcome"], "review_ready")
        resumed = self.records("answer")[0]
        self.assertEqual(resumed["prompt"], recovery.CONTINUE_PROMPT)               # the session got the prompt that says to check first
        self.assertIn("--resume", resumed["argv"])
        self.assertEqual(len(self.records("author")), 1)
        self.assertEqual([e["data"]["name"] for e in r2.store.events(run_id, "stage_interrupted")], ["review"])
        self.assertIsNone(r2.store.run(run_id)["pending_answer"])

    def test_a_second_death_after_the_continuation_can_still_be_resumed(self):
        r = self.make()
        r2, run_id = self.lost(r, self.running(r))
        run = r2.store.run(run_id)
        pipeline = r2.context(run)[2]
        self.assertEqual(r2.resume_point(dict(run, phase="stages", next_stage=2), pipeline), 2)

    def test_an_interrupted_stage_that_cannot_be_continued_fails_the_run(self):
        r = self.make()
        r2, run_id = self.lost(r, self.running(r), marker=False)            # the selftest marker is stale: no stage may start
        run = r2.store.run(run_id)
        self.assertEqual((run["outcome"], run["pending_answer"]), ("failed", None))
        self.assertEqual(len(self.records("review")), 1)


class StageFigures(Base):
    """The counts and the cost of a stage's result line are stored on its row and summed for the run (SWYD-36)."""

    SECRET = "sk-fake-0123456789"
    FIGURES = {"input_tokens": 6, "output_tokens": 2574, "cache_creation_input_tokens": 43477, "cache_read_input_tokens": 122565, "note": SECRET}

    def test_a_stage_stores_the_figures_of_its_result_line_and_nothing_else_of_it(self):
        self.behavior({"author": {"text": "done", "usage": self.FIGURES, "cost": 0.25}, "review": {"text": PASS}})
        r = self.make()
        run_id = r.dispatch("ex", "1", wait=True)["run_id"]
        author, review = r.store.stages(run_id)
        self.assertEqual((author["input_tokens"], author["output_tokens"], author["cache_write_tokens"], author["cache_read_tokens"], author["cost_usd"]), (6, 2574, 43477, 122565, 0.25))
        self.assertEqual((review["input_tokens"], review["cost_usd"]), (None, None))              # a stream whose result line says nothing stores nothing and the stage still ends
        self.assertEqual(review["status"], "succeeded")
        detail = r.run_detail(run_id)
        self.assertEqual(detail["figures"], {"input": 6, "output": 2574, "cache_write": 43477, "cache_read": 122565, "cost_usd": 0.25, "stages": 1, "of": 2})
        self.assertEqual(detail["stages"][0]["cost_usd"], 0.25)
        stored = json.dumps([[row[k] for k in store.STAGE_FIGURE_COLUMNS] for row in r.store.stages(run_id)] + [detail["figures"]])
        self.assertNotIn(self.SECRET, stored)                                                       # only the numbers are taken from the line

    def test_the_run_detail_carries_the_task_of_the_snapshot_and_the_sessions_of_the_stages(self):
        self.behavior({"author": {"text": "done"}, "review": {"text": PASS}})
        r = self.make()
        run_id = r.dispatch("ex", "1", wait=True)["run_id"]
        data = self.tracker_data()
        data["tasks"][0]["brief"] = "Changed since."
        self.write_tracker(data["tasks"])
        detail = r.run_detail(run_id)
        self.assertEqual((detail["task"]["brief"], detail["task"]["criteria"]), ("Add the file.", ["add a file", "test it"]))
        self.assertEqual(detail["task"]["url"], json.loads(r.store.run(run_id)["task_snapshot"])["url"])
        sessions = [s["session_id"] for s in r.store.stages(run_id)]
        self.assertTrue(all(sessions))
        self.assertEqual([s["session_id"] for s in detail["stages"]], sessions)

    def test_an_answer_stage_is_a_stage_of_its_own_in_the_total(self):
        self.behavior({"author": {"text": "## Questions for the owner\nWhich?\n", "usage": self.FIGURES, "cost": 0.25},
                       "answer": {"text": "done", "usage": dict(self.FIGURES, output_tokens=100), "cost": 0.5}, "review": {"text": PASS}})
        r = self.make()
        run_id = r.dispatch("ex", "1", wait=True)["run_id"]
        r.answer(run_id, "the second", wait=True)
        figures = r.run_detail(run_id)["figures"]
        self.assertEqual((figures["output"], figures["cost_usd"], figures["stages"]), (2574 + 100, 0.75, 2))

    def test_a_task_total_adds_every_run_of_the_task(self):
        self.behavior({"author": {"text": "done", "usage": self.FIGURES, "cost": 0.25}, "review": {"text": PASS}})
        r = self.make()
        first = r.dispatch("ex", "1", wait=True)["run_id"]
        data = self.tracker_data()
        for t in data["tasks"]:
            t["state"] = "Todo"                                                      # the owner put the task back to run it again
        self.write_tracker(data["tasks"])
        second = r.dispatch("ex", "1", wait=True)["run_id"]
        self.assertNotEqual(first, second)
        detail = r.run_detail(second)
        self.assertEqual((detail["figures"]["cost_usd"], detail["task_figures"]["cost_usd"]), (0.25, 0.5))          # this run, and the task's runs together
        self.assertEqual(detail["task_figures"]["stages"], 2)

    def test_figures_are_numbers_only(self):
        read = lambda usage, cost: claude.read_stage([json.dumps({"type": "result", "subtype": "success", "usage": usage, "total_cost_usd": cost, "result": "x"})])
        got = read({"input_tokens": True, "output_tokens": -1, "cache_read_input_tokens": "9"}, "1.0")
        self.assertEqual((got.input_tokens, got.output_tokens, got.cache_read_tokens, got.cost_usd), (None, None, None, None))
        self.assertEqual(read({}, None).input_tokens, None)
        self.assertEqual(claude.read_stage([]).cost_usd, None)


class Dying(Base):
    """A first runner whose thread dies at a chosen point, and a second one on the same database that recovers."""

    def setUp(self):
        super().setUp()
        self.behavior({"review": {"text": PASS}})
        hook = threading.excepthook
        threading.excepthook = lambda args: None if issubclass(args.exc_type, Died) else hook(args)        # a simulated death is not a traceback
        self.addCleanup(setattr, threading, "excepthook", hook)

    def die_at(self, r, step, before_record=False):
        """Make the first runner's thread die right after `step` is recorded as done (or right before it is, with `before_record`)."""
        original = r.store.done_step

        def die():
            r.finish = lambda *args, **kw: None                      # a killed process runs no `finally`: what `execute` would still write on its way out
            r.store.set_position = lambda *args, **kw: None          # is not written
            raise Died()

        def done(run_id, name, data=None):
            if before_record and name == step:
                die()
            original(run_id, name, data)
            if not before_record and name == step:
                die()
        r.store.done_step = done

    def reopen(self, r, run_id, marker=True, wait=30, **kw):
        """A second runner on the first one's database, which recovers: the next server."""
        r2 = runner.Runner(config.parse(copy.deepcopy(self.raw)), store.Store(os.path.join(self.dir, f"s{self.runners.index(r)}.db")),
                           gh=os.path.join(self.bin, "gh"), marker_current=lambda: marker, usage_wait_s=0.05, poll_s=0.02, **kw)
        self.runners.append(r2)
        r2.recover()
        r2.join(run_id, wait)
        return r2


class EndSteps(Dying):
    """The end of a run is steps, each recorded when done (docs/designs/durable-runs.md R4, R5): a server that dies between two goes on at the next."""

    def counts(self, r, run_id):
        summaries = [c for c in self.comments("1") if "ended review_ready" in c]
        return {"pull requests": len([c for c in self.gh_calls() if c["argv"][:2] == ["pr", "create"]]), "summaries": len(summaries),
                "pr_created": len(r.store.events(run_id, "pr_created")), "audits": len(r.store.events(run_id, "run_audit"))}

    def test_a_finished_run_has_every_step_recorded_in_order(self):
        r = self.make()
        run, run_id = self.run_to_end(r)
        # by the order the rows were written, not by `done_at`: that is the wall clock in whole seconds, and a host can set it back during a run
        done = [row["step"] for row in r.store.db.execute("SELECT step FROM run_steps WHERE run_id = ? AND done_at IS NOT NULL ORDER BY rowid", (run_id,))]
        self.assertEqual(done, [*runner.SETUP_STEPS, *runner.finish.END_STEPS])
        self.assertEqual(r.store.step_data(run_id, "publish")["outcome"], "review_ready")
        self.assertEqual((run["phase"], run["outcome"]), ("done", "review_ready"))

    def test_a_death_after_any_step_of_the_end_finishes_it_once(self):
        for step in runner.finish.END_STEPS:
            with self.subTest(died_after=step):
                for path in ("gh.jsonl",):
                    if os.path.exists(os.path.join(self.bin, path)):
                        os.unlink(os.path.join(self.bin, path))
                data = self.tracker_data()
                data.get("comments", {}).pop("1", None)
                for t in data["tasks"]:
                    if t["ref"] == "1":
                        t["state"] = "Todo"
                with open(self.tracker_file, "w") as f:
                    json.dump(data, f)
                r = self.make()
                self.die_at(r, step)
                out = r.dispatch("ex", "1", wait=True)
                run_id = out["run_id"]
                ended_first = r.store.run(run_id)["ended_at"] is not None
                self.assertEqual(ended_first, step == "end")                           # the thread stopped where it was told to
                if step != "end":
                    self.assertEqual(r.store.run(run_id)["phase"], "finishing")
                r2 = self.reopen(r, run_id)
                run = r2.store.run(run_id)
                self.assertEqual((run["outcome"], run["phase"]), ("review_ready", "done"))
                self.assertEqual(self.counts(r2, run_id), {"pull requests": 1, "summaries": 1, "pr_created": 1, "audits": 1})
                self.assertEqual(self.task_state("1"), "Review")

    def test_a_death_inside_the_summary_repeats_it_and_says_so(self):
        r = self.make()
        self.die_at(r, "summary", before_record=True)               # the comment was posted, the record was not
        run_id = r.dispatch("ex", "1", wait=True)["run_id"]
        r2 = self.reopen(r, run_id)
        summaries = [c for c in self.comments("1") if "ended review_ready" in c]
        self.assertEqual(len(summaries), 2)                         # at-least-once (Q2): a repeat, never a gap
        self.assertNotIn("Repeated after a restart", summaries[0])
        self.assertIn("Repeated after a restart", summaries[1])
        self.assertEqual(r2.store.run(run_id)["outcome"], "review_ready")
        self.assertEqual(self.counts(r2, run_id)["pull requests"], 1)

    def test_a_pull_request_that_exists_is_reused_not_made_again(self):
        r = self.make()
        self.die_at(r, "publish", before_record=True)                # the pull request was made, the step was not recorded
        run_id = r.dispatch("ex", "1", wait=True)["run_id"]
        self.assertEqual(len(r.store.events(run_id, "pr_created")), 1)
        r2 = self.reopen(r, run_id)
        self.assertEqual(self.counts(r2, run_id)["pull requests"], 1)      # this run's own pr_created event is the record
        self.assertEqual(r2.store.step_data(run_id, "publish")["pr_url"], "https://github.com/example/repo/pull/7")

    def test_an_open_pull_request_of_the_branch_is_used_instead_of_a_new_one(self):
        r = self.make()
        self.die_at(r, "publish", before_record=True)
        run_id = r.dispatch("ex", "1", wait=True)["run_id"]
        r.store.db.execute("DELETE FROM events WHERE run_id = ? AND kind = 'pr_created'", (run_id,))          # the event was not written either
        with open(os.path.join(self.bin, "prs.json"), "w") as f:
            json.dump([{"number": 9, "state": "OPEN", "url": "https://github.com/example/repo/pull/9"}], f)
        before = len([c for c in self.gh_calls() if c["argv"][:2] == ["pr", "create"]])
        r2 = self.reopen(r, run_id)
        self.assertEqual(len([c for c in self.gh_calls() if c["argv"][:2] == ["pr", "create"]]), before)       # none made by the recovery
        self.assertEqual(r2.store.step_data(run_id, "publish")["pr_url"], "https://github.com/example/repo/pull/9")

    def test_a_run_that_stopped_before_its_end_ends_as_it_was_going_to(self):
        r = self.make()
        self.behavior({"review": {"text": PASS, "sleep": 30}})
        run_id = r.dispatch("ex", "1")["run_id"]
        for _ in range(200):
            if any(s["name"] == "review" and s["status"] == "running" for s in r.store.stages(run_id)):
                break
            time.sleep(0.05)
        self.die_at(r, "publish")
        r.stop(run_id)
        r.join(run_id, 30)
        self.assertEqual(r.store.run(run_id)["phase"], "finishing")
        self.assertEqual(json.loads(r.store.run(run_id)["pending_outcome"])["outcome"], "stopped")
        r2 = self.reopen(r, run_id)
        self.assertEqual(r2.store.run(run_id)["outcome"], "stopped")            # not resumed into the stages it was stopped out of


class AnswerLoss(Dying):
    """The owner's answer is stored before its stage has a row (R9): a server that dies in between loses nothing."""

    def asked(self):
        self.behavior({"author": {"text": "## Questions for the owner\nWhich?\n"}})
        r = self.make()
        run_id = r.dispatch("ex", "1", wait=True)["run_id"]
        self.assertEqual(r.store.run(run_id)["phase"], "waiting")
        self.behavior({"author": {"text": "done"}, "answer": {"text": "done"}, "review": {"text": PASS}})
        return r, run_id

    def die_before_the_answer_stage(self, r):
        original = r.store.add_stage

        def add(run_id, seq, name, *args, **kw):
            if name.startswith("answer:"):
                r.finish = lambda *a, **k: None                          # a killed process runs no `finally`
                r.store.set_position = lambda *a, **k: None
                raise Died()
            return original(run_id, seq, name, *args, **kw)
        r.store.add_stage = add

    def test_an_answer_lost_before_its_stage_started_is_used_after_the_restart(self):
        r, run_id = self.asked()
        self.die_before_the_answer_stage(r)
        self.assertEqual(r.answer(run_id, "take the second one", wait=True), {"run_id": run_id})
        dead = r.store.run(run_id)
        self.assertEqual((dead["ended_at"], dead["phase"], dead["pending_answer"]), (None, "stages", "take the second one"))
        self.assertEqual(self.records("answer"), [])                                  # the stage never started
        r2 = self.reopen(r, run_id)
        run = r2.store.run(run_id)
        self.assertEqual((run["outcome"], run["pending_answer"]), ("review_ready", None))
        answer = self.records("answer")
        self.assertEqual(len(answer), 1)
        self.assertEqual(answer[0]["prompt"], "take the second one")                  # the owner's own words reached the agent
        self.assertEqual(len(self.records("author")), 1)                              # the asking stage did not run again
        self.assertEqual([e["data"].get("answer") for e in r2.store.events(run_id, "run_resumed")], [True])

    def test_an_answer_that_cannot_be_used_puts_the_run_back_to_waiting(self):
        r, run_id = self.asked()
        self.die_before_the_answer_stage(r)
        r.answer(run_id, "take the second one", wait=True)
        r2 = self.reopen(r, run_id, marker=False)                                     # the selftest marker is stale: no stage may start
        run = r2.store.run(run_id)
        self.assertEqual((run["ended_at"], run["phase"], run["pending_answer"]), (None, "waiting", None))
        self.assertIsNotNone(r2.waiting_run(run_id))                                  # the owner can answer again
        self.assertEqual(self.records("answer"), [])

    def test_an_answer_that_has_its_stage_leaves_no_text_behind(self):
        r, run_id = self.asked()
        r.answer(run_id, "take the second one", wait=True)
        run = r.store.run(run_id)
        self.assertEqual((run["outcome"], run["pending_answer"]), ("review_ready", None))

    def test_a_run_that_waits_cannot_be_answered_twice(self):
        r, run_id = self.asked()
        self.die_before_the_answer_stage(r)
        r.answer(run_id, "first", wait=True)
        self.assertIn("not waiting", r.answer(run_id, "second", wait=True)["error"])          # the first answer is on its way


class AtTheGate(Dying):
    """A stage that waits at the usage gate when the server stops or dies is gone on with by the next one (docs/designs/usage-limit.md U8, section 5)."""

    asked = AnswerLoss.asked

    def refuse(self, r):
        """The gate refuses the stages of `r`, not the dispatch, which this thread makes. `self.dies`: the server dies at the next check."""
        caller, self.dies = threading.current_thread(), False

        def gate(agent):
            if threading.current_thread() is caller:
                return None
            if self.dies:
                r.finish = lambda *a, **k: None                          # a killed process runs no `finally`
                r.store.set_position = lambda *a, **k: None
                raise Died()
            return "over the ceiling"
        r.usage_gate = gate

    def held(self, r, run_id):
        deadline = time.monotonic() + 20
        while not (run_id in r.active and r.active[run_id].at_gate):
            self.assertLess(time.monotonic(), deadline, r.store.stages(run_id))
            time.sleep(0.02)

    def rows(self, r, run_id):
        return [(s["name"], s["status"]) for s in r.store.stages(run_id)]

    def answered(self):
        """A run whose owner's answer waits at the gate."""
        r, run_id = self.asked()
        self.refuse(r)
        r.answer(run_id, "take the second one")
        self.held(r, run_id)
        run = r.store.run(run_id)
        self.assertEqual((run["ended_at"], run["pending_answer"]), (None, "take the second one"))           # it has its row, and the text is still stored
        self.assertEqual(self.rows(r, run_id), [("author", "needs_input"), ("answer:author", "queued")])
        return r, run_id

    def goes_on_with_the_answer(self, r, run_id):
        self.assertIsNone(r.store.run(run_id)["ended_at"])
        self.assertEqual(r.store.run(run_id)["pending_answer"], "take the second one")
        self.assertEqual(self.records("answer"), [])
        session = r.store.stages(run_id)[0]["session_id"]
        r2 = self.reopen(r, run_id)
        run = r2.store.run(run_id)
        self.assertEqual((run["outcome"], run["pending_answer"]), ("review_ready", None))
        self.assertEqual(self.rows(r2, run_id), [("author", "needs_input"), ("answer:author", "succeeded"), ("review", "succeeded")])
        answers = self.records("answer")
        self.assertEqual([a["prompt"] for a in answers], ["take the second one"])                          # once, in the owner's words
        self.assertEqual(answers[0]["argv"][answers[0]["argv"].index("--resume") + 1], session)
        self.assertEqual(len(self.records("author")), 1)

    def test_a_server_that_dies_while_an_answer_waits_leaves_a_run_that_the_next_one_continues(self):
        r, run_id = self.answered()
        self.dies = True
        r.join(run_id, 15)
        self.goes_on_with_the_answer(r, run_id)

    def test_an_orderly_stop_while_an_answer_waits_leaves_a_run_that_the_next_server_continues(self):
        r, run_id = self.answered()
        r.shutdown()
        r.join(run_id, 15)
        self.assertNotIn(run_id, r.active)
        self.goes_on_with_the_answer(r, run_id)

    def test_a_run_that_asked_and_was_answered_goes_on_when_the_server_stops_at_a_later_stage(self):
        r, run_id = self.asked()
        r.usage_gate = lambda agent: "over the ceiling" if r.store.stages(run_id)[-1]["name"] == "review" else None
        r.answer(run_id, "take the second one")
        self.wait_for_row(r, run_id, ("review", "queued"))
        self.held(r, run_id)
        with mock.patch.object(selftest, "marker_current", return_value=True):
            self.assertIsNone(r.stranded(r.store.run(run_id), r.config))              # the page's restart is possible too
        r.shutdown()
        r.join(run_id, 15)
        self.assertIsNone(r.store.run(run_id)["ended_at"])
        r2 = self.reopen(r, run_id)
        self.assertEqual(r2.store.run(run_id)["outcome"], "review_ready")
        self.assertEqual(self.rows(r2, run_id), [("author", "needs_input"), ("answer:author", "succeeded"), ("review", "succeeded")])
        self.assertEqual((len(self.records("author")), len(self.records("answer"))), (1, 1))

    def wait_for_row(self, r, run_id, row):
        deadline = time.monotonic() + 20
        while self.rows(r, run_id)[-1] != row:
            self.assertLess(time.monotonic(), deadline, self.rows(r, run_id))
            time.sleep(0.02)

    def test_an_orderly_stop_while_an_ordinary_stage_waits_ends_no_run(self):
        r = self.make()
        self.refuse(r)
        run_id = r.dispatch("ex", "1")["run_id"]
        self.held(r, run_id)
        r.shutdown()
        r.join(run_id, 15)
        run = r.store.run(run_id)
        self.assertEqual((run["ended_at"], run["phase"], run["pending_outcome"]), (None, "stages", None))
        self.assertEqual(self.rows(r, run_id), [("author", "queued")])
        self.assertEqual(len(self.comments("1")), 1)                                  # the start comment: nothing told the ticket of an end
        r2 = self.reopen(r, run_id)
        self.assertEqual(r2.store.run(run_id)["outcome"], "review_ready")
        self.assertEqual(self.rows(r2, run_id), [("author", "succeeded"), ("review", "succeeded")])
        self.assertEqual(len(self.records("author")), 1)
        self.assertEqual([e["data"]["stage"] for e in r2.store.events(run_id, "run_resumed")], ["author"])

    def test_the_text_of_an_answer_goes_when_its_process_has_started(self):
        r, run_id = self.asked()
        self.behavior({"answer": {"text": "done", "sleep": 30}})
        r.answer(run_id, "take the second one")
        deadline = time.monotonic() + 20
        while r.store.stages(run_id)[-1]["status"] != "running":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        self.assertIsNone(r.store.run(run_id)["pending_answer"])
        r.stop(run_id)
        r.join(run_id, 20)

    def test_an_answer_that_waited_and_cannot_be_used_after_the_restart_is_asked_for_again(self):
        r, run_id = self.answered()
        r.shutdown()
        r.join(run_id, 15)
        r2 = self.reopen(r, run_id, marker=False)                                     # the selftest marker is stale: no stage may start
        run = r2.store.run(run_id)
        self.assertEqual((run["ended_at"], run["phase"], run["pending_answer"]), (None, "waiting", None))
        self.assertEqual(self.rows(r2, run_id), [("author", "needs_input")])
        self.assertIsNotNone(r2.waiting_run(run_id))

    def test_the_owners_stop_ends_a_waiting_run_even_when_the_server_stops_right_after(self):
        r, run_id = self.answered()
        self.assertEqual(r.stop(run_id), {"stopping": run_id})
        r.shutdown()
        r.join(run_id, 20)
        run = r.store.run(run_id)
        self.assertEqual((run["outcome"], run["pending_answer"]), ("stopped", None))
        self.assertEqual(self.rows(r, run_id), [("author", "needs_input"), ("answer:author", "stopped")])
        self.assertEqual(self.records("answer"), [])

    def test_a_stop_after_the_server_has_begun_to_stop_is_refused_and_the_run_is_kept(self):
        r, run_id = self.asked()
        self.refuse(r)
        original, go = r.start_stage_process, threading.Event()

        def slow(*args):                                                             # woken by the shutdown, the thread has not left yet
            proc = original(*args)
            go.wait(20)
            return proc
        r.start_stage_process = slow
        r.answer(run_id, "take the second one")
        self.held(r, run_id)
        r.shutdown()
        try:
            self.assertFalse(r.restarting)                                           # a plain stop of the server, not a restart
            self.assertIn("stopping or restarting", r.stop(run_id).get("error", ""))
            self.assertEqual([e["data"] for e in r.store.events(run_id, "owner_action") if e["data"]["action"] == "stop"], [])
        finally:
            go.set()
        r.join(run_id, 15)
        self.goes_on_with_the_answer(r, run_id)

    def dies_before_the_record(self, r, leave):
        """The server dies when the answer's process has started and its row does not say so yet; `leave(proc)` is what becomes of the process."""
        original = r.start_stage_process

        def start(*args):
            leave(original(*args))
            r.finish = lambda *a, **k: None                              # a killed process runs no `finally`
            r.store.set_position = lambda *a, **k: None
            raise Died()
        r.start_stage_process = start

    @staticmethod
    def end(proc):
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(10)
        proc.stdin.close()
        proc.stdout.close()

    def test_an_answer_whose_process_started_but_was_not_recorded_is_given_once(self):
        r, run_id = self.asked()
        self.dies_before_the_record(r, self.end)
        r.answer(run_id, "take the second one", wait=True)
        self.assertEqual(self.rows(r, run_id), [("author", "needs_input"), ("answer:author", "queued")])
        self.goes_on_with_the_answer(r, run_id)                                       # the first process had not been given the text: it is written after the record

    def test_no_answer_starts_beside_a_process_of_the_session_that_was_not_recorded(self):
        r, run_id = self.asked()
        left = []
        self.dies_before_the_record(r, left.append)
        r.answer(run_id, "take the second one", wait=True)
        (proc,) = left
        try:
            r2 = self.reopen(r, run_id)
            self.assertIsNone(proc.poll())
            self.assertIsNotNone(r2.waiting_run(run_id))                              # its worktree is in use: the run waits for the owner again
            self.assertIn("still runs", r2.answer(run_id, "take the second one").get("error", ""))
            self.assertIsNotNone(r2.waiting_run(run_id))
        finally:
            self.end(proc)
        self.assertEqual(self.records("answer"), [])
        shell = subprocess.Popen(["sleep", "60"], cwd=r2.store.run(run_id)["worktree"])          # the owner's own shell does not keep the answer back
        self.addCleanup(lambda: (shell.kill(), shell.wait()))
        self.assertEqual(r2.answer(run_id, "take the second one", wait=True), {"run_id": run_id})
        self.assertEqual(r2.store.run(run_id)["outcome"], "review_ready")
        self.assertEqual([a["prompt"] for a in self.records("answer")], ["take the second one"])

    def test_the_owners_stop_ends_an_ordinary_waiting_run(self):
        r = self.make()
        self.refuse(r)
        run_id = r.dispatch("ex", "1")["run_id"]
        self.held(r, run_id)
        r.stop(run_id)
        r.join(run_id, 20)
        self.assertEqual(r.store.run(run_id)["outcome"], "stopped")
        self.assertEqual((self.rows(r, run_id), self.records()), ([("author", "stopped")], []))


class SetupSteps(Dying):
    """The setup of a run is steps too (R4): a server that dies in the middle of it goes on at the first step with no record."""

    def starts(self):
        return [c for c in self.comments("1") if "started on branch" in c]

    def test_a_death_after_any_setup_step_goes_on_with_the_next_and_runs_the_stages_once(self):
        for step in runner.SETUP_STEPS:
            with self.subTest(died_after=step):
                for name in ("gh.jsonl", "record.jsonl"):
                    if os.path.exists(os.path.join(self.bin, name)):
                        os.unlink(os.path.join(self.bin, name))
                data = self.tracker_data()
                data.get("comments", {}).pop("1", None)
                for t in data["tasks"]:
                    if t["ref"] == "1":
                        t["state"] = "Todo"
                with open(self.tracker_file, "w") as f:
                    json.dump(data, f)
                r = self.make()
                self.die_at(r, step)
                run_id = r.dispatch("ex", "1", wait=True)["run_id"]
                dead = r.store.run(run_id)
                self.assertEqual((dead["ended_at"], dead["phase"]), (None, "setup"))
                self.assertEqual(self.records("author"), [])                       # no stage had started
                r2 = self.reopen(r, run_id)
                run = r2.store.run(run_id)
                self.assertEqual((run["outcome"], run["phase"]), ("review_ready", "done"))
                self.assertEqual(len(self.starts()), 1)                            # one start comment
                self.assertEqual(len(self.records("author")), 1)                   # the author ran once
                self.assertEqual([e["data"]["setup"] for e in r2.store.events(run_id, "run_resumed")], [True])
                self.assertEqual(self.task_state("1"), "Review")

    def test_a_death_inside_the_start_comment_does_not_post_it_again(self):
        r = self.make()
        self.die_at(r, "start_comment", before_record=True)           # the comment was posted, the record was not
        run_id = r.dispatch("ex", "1", wait=True)["run_id"]
        self.assertEqual(len(self.starts()), 1)
        r2 = self.reopen(r, run_id)
        self.assertEqual(len(self.starts()), 1)                       # at-most-once (Q2)
        self.assertEqual(r2.store.run(run_id)["outcome"], "review_ready")

    def test_a_worktree_that_is_already_there_is_used_not_made_again(self):
        r = self.make()
        self.die_at(r, "worktree")
        run_id = r.dispatch("ex", "1", wait=True)["run_id"]
        worktree = r.store.run(run_id)["worktree"]
        self.assertTrue(os.path.isdir(worktree))
        r2 = self.reopen(r, run_id)
        self.assertEqual(r2.store.run(run_id)["outcome"], "review_ready")
        self.assertEqual(r2.store.run(run_id)["worktree"], worktree)

    def test_a_setup_command_runs_once_when_its_step_is_recorded(self):
        def with_setup(raw):
            raw["projects"][0]["worktree_setup"] = [["sh", "-c", "echo ran >> setup.log"]]
        r = self.make(with_setup)
        self.die_at(r, "worktree_setup")
        run_id = r.dispatch("ex", "1", wait=True)["run_id"]
        r2 = self.reopen(r, run_id)
        with open(os.path.join(r2.store.run(run_id)["worktree"], "setup.log")) as f:
            self.assertEqual(f.read().count("ran"), 1)


class Position(Base):
    """The run's stored position (docs/designs/durable-runs.md R1): where it is, kept in step with the stage rows."""

    def position(self, r, run_id):
        run = r.store.run(run_id)
        return run["phase"], run["next_stage"]

    def test_a_run_stores_where_it_is_from_its_claim_to_its_end(self):
        self.behavior({"author": {"sleep": 1.5}, "review": {"text": PASS}})
        r = self.make()
        run_id = r.dispatch("ex", "1")["run_id"]
        self.assertEqual(self.position(r, run_id)[0], "setup")                      # the claim: nothing has run yet
        seen = []
        deadline = time.monotonic() + 30
        while r.store.run(run_id)["ended_at"] is None and time.monotonic() < deadline:
            seen.append((self.position(r, run_id), [s["status"] for s in r.store.stages(run_id)]))
            time.sleep(0.02)
        self.assertIn((("stages", 0), ["running"]), seen)                           # the author runs: the next stage is still its own
        self.assertTrue(any(position == ("stages", 1) and statuses[:1] == ["succeeded"] for position, statuses in seen))        # it ended: the position moved with its row
        self.assertEqual(self.position(r, run_id), ("done", len(r.config.pipelines["deliver"].stages)))
        for position, statuses in seen:                                             # never a position that the rows do not agree with:
            if position[0] == "stages" and position[1]:                              # past the stage at index i means that stage's row succeeded
                self.assertEqual(statuses[min(position[1], len(statuses)) - 1], "succeeded", (position, statuses))          # (a stage that does not apply has no row)

    def test_a_stage_that_asks_leaves_the_run_waiting_and_the_answer_moves_it_on(self):
        self.behavior({"author": {"text": "## Questions for the owner\nWhich?\n"}})
        r = self.make()
        run_id = r.dispatch("ex", "1", wait=True)["run_id"]
        self.assertEqual(self.position(r, run_id)[0], "waiting")
        self.behavior({"answer": {"text": "done"}, "review": {"text": PASS}})
        r.answer(run_id, "this one", wait=True)
        self.assertEqual(self.position(r, run_id)[0], "done")

    def test_a_stage_that_does_not_apply_is_passed_in_the_position(self):
        r = self.make()
        run_id = r.dispatch("ex", "1", wait=True)["run_id"]                          # the fix stage has when = on_findings and there are none
        pipeline = r.config.pipelines["deliver"]
        self.assertEqual(self.position(r, run_id), ("done", len(pipeline.stages)))


class Audit(Base):
    def finished_run(self, r):
        self.behavior({"review": {"text": PASS}})
        run, run_id = self.run_to_end(r)
        return run, r.context(run)

    def test_a_merged_pr_a_completed_task_or_a_head_in_the_default_branch_is_a_crossing(self):
        r = self.make()
        run, (project, task_, _) = self.finished_run(r)
        self.assertFalse(self.audit_of(r, run, project, task_)["crossing"])
        with open(os.path.join(self.bin, "prs.json"), "w") as f:
            json.dump([{"number": 7, "state": "MERGED", "mergedAt": "2026-01-01T00:00:00Z"}], f)
        self.assertIn("a pull request of the branch is merged", self.audit_of(r, run, project, task_)["reasons"])
        os.unlink(os.path.join(self.bin, "prs.json"))
        data = self.tracker_data()
        data["tasks"][0]["state"] = "Shipped"
        with open(self.tracker_file, "w") as f:
            json.dump(data, f)
        self.assertIn("the task is in a completed state", self.audit_of(r, run, project, task_)["reasons"])
        head = subprocess.run(["git", "-C", self.repo, "rev-parse", f"refs/heads/{run['branch']}"], capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "-C", self.remote, "update-ref", "refs/heads/main", head], check=True)
        subprocess.run(["git", "-C", self.repo, "fetch", "-q", "origin"], check=True)
        self.assertIn("the branch head is reachable from the default branch", self.audit_of(r, run, project, task_)["reasons"])

    def audit_of(self, r, run, project, task_):
        r.audit(run, project, task_)
        return r.store.events(run["id"], "run_audit")[-1]["data"]


class Api(Base):
    TOKEN = "test-token-0123456789"

    def serve(self, r):
        cfg = r.config
        server = web.Server(0, collector.Collector(cfg, sources={}), token=self.TOKEN, runner=r)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        return server.server_address[1]

    def post(self, port, path, body=None, token=TOKEN, host=None, origin=None, raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        headers = {"Host": host or f"127.0.0.1:{port}", "Content-Type": "application/json"}
        if token:
            headers[web.TOKEN_HEADER] = token
        if origin:
            headers["Origin"] = origin
        data = raw if raw is not None else json.dumps(body if body is not None else {})
        conn.request("POST", path, body=data, headers=headers)
        res = conn.getresponse()
        out = res.read()
        conn.close()
        try:
            return res.status, json.loads(out)
        except ValueError:
            return res.status, out

    def test_the_run_endpoints_check_token_host_and_origin_like_every_post(self):
        port = self.serve(self.make())
        for path in ("/api/runs", "/api/runs/x/stop", "/api/runs/x/answer", "/api/worktrees/x/remove"):
            with self.subTest(path=path):
                self.assertEqual(self.post(port, path, {}, token=None)[0], 401)
                self.assertEqual(self.post(port, path, {}, token="wrong")[0], 401)
                self.assertEqual(self.post(port, path, {}, host="example.test")[0], 403)
                self.assertEqual(self.post(port, path, {}, origin="http://evil.test")[0], 403)

    def test_start_refusal_stop_answer_and_remove_over_http(self):
        self.behavior({"author": {"texts": ["## Questions for the owner\nWhich?\n", "done"]}, "review": {"text": PASS}})
        r = self.make()
        port = self.serve(r)
        self.assertEqual(self.post(port, "/api/runs", raw="not json")[0], 400)
        self.assertEqual(self.post(port, "/api/runs", {"project": "ex"})[0], 400)
        status, out = self.post(port, "/api/runs", {"project": "ex", "task_ref": "nope"})
        self.assertEqual((status, out["refused"]), (409, "is_ready"))
        status, out = self.post(port, "/api/runs", {"project": "ex", "task_ref": "1"})
        self.assertEqual(status, 200)
        run_id = out["run_id"]
        r.join(run_id, 30)                                                         # it asks and waits
        self.assertEqual(self.post(port, "/api/runs/nope/stop")[0], 404)
        self.assertEqual(self.post(port, f"/api/runs/{run_id}/answer", {"text": 5})[0], 400)
        self.assertEqual(self.post(port, f"/api/worktrees/{run_id}/remove")[0], 409)          # still active
        self.assertEqual(self.post(port, f"/api/runs/{run_id}/answer", {"text": "this"})[0], 200)
        r.join(run_id, 30)
        self.assertEqual(r.store.run(run_id)["outcome"], "review_ready")
        self.assertEqual(self.post(port, f"/api/runs/{run_id}/stop")[0], 409)                  # nothing active any more
        status, out = self.post(port, f"/api/worktrees/{run_id}/remove")
        self.assertEqual(status, 200)
        self.assertFalse(os.path.isdir(out["removed"]))

    def test_without_pipelines_the_endpoints_say_runs_are_not_configured(self):
        cfg = config.parse(dict(raw_config(self.repo), pipelines={}, server={"state_dir": os.path.join(self.dir, "st")}))
        server = web.Server(0, collector.Collector(cfg, sources={}), token=self.TOKEN)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        self.assertEqual(self.post(server.server_address[1], "/api/runs", {"project": "ex", "task_ref": "1"})[0], 404)
        self.assertIsNone(web.make_runner(cfg, None))


class MarkDone(Base):
    """Workflow.md 5D.7 and 5D.5: the owner's Mark done after a merge, and the pilot measures of a run."""
    TOKEN, serve, post = Api.TOKEN, Api.serve, Api.post
    PR = [{"number": 7, "state": "MERGED", "mergedAt": "2026-01-02T00:00:00Z", "closedAt": "2026-01-02T00:00:00Z", "baseRefName": "main"}]

    def setup_run(self, with_pr=True, done="Shipped", prs=None, trigger="owner"):
        r = self.make(lambda raw: raw["projects"][0].update(state_done=done) if done else None)
        r.store.start_run("r1", "ex", "1", asdict_task(), "claude", "/w", "agent/L-1", "base", trigger)
        if with_pr:
            r.store.event("pr_created", {"url": "https://github.com/example/repo/pull/7"}, "r1")
        r.store.end_run("r1", "review_ready")
        with open(os.path.join(self.bin, "prs.json"), "w") as f:
            json.dump(self.PR if prs is None else prs, f)
        return r

    def test_it_sets_the_done_state_comments_and_records_the_owners_action(self):
        r = self.setup_run()
        out = r.mark_done("ex", "1")
        self.assertEqual(out, {"done": "1", "pr": 7})
        self.assertEqual(next(t for t in self.tracker_data()["tasks"] if t["ref"] == "1")["state"], "Shipped")
        self.assertIn("Marked done by the owner: PR #7 merged.", self.comments("1"))
        self.assertEqual([e["data"]["action"] for e in r.store.events("r1", "owner_action")], ["mark done"])
        self.assertEqual(r.store.run("r1")["outcome"], "review_ready")             # the run is left as it was

    def test_it_refuses_without_a_state_done_a_pr_a_merge_or_when_closed_already(self):
        cases = [("no state_done", dict(done=None), "no state_done"), ("no PR run", dict(with_pr=False), "ended with a pull request"),
                 ("not merged", dict(prs=[{"number": 7, "state": "OPEN", "mergedAt": None, "closedAt": None}]), "is merged")]
        for name, kw, text in cases:
            with self.subTest(name):
                r = self.setup_run(**kw)
                out = r.mark_done("ex", "1")
                self.assertEqual(out["code"], 409)
                self.assertIn(text, out["error"])
                self.assertEqual(next(t for t in self.tracker_data()["tasks"] if t["ref"] == "1")["state"], "Todo")
        data = self.tracker_data()
        data["tasks"][0]["state"] = "Shipped"
        with open(self.tracker_file, "w") as f:
            json.dump(data, f)
        self.assertIn("already closed", self.setup_run().mark_done("ex", "1")["error"])

    def test_each_failure_of_mark_done_is_an_event(self):
        cases = [(tracker, "fetch_task", tracker.TrackerError, "tracker_error"), (githost, "prs_of_branch", githost.GitHostError, "git_error"),
                 (tracker, "set_state", tracker.TrackerError, "tracker_error")]
        for module, name, error, kind in cases:
            with self.subTest(name):
                r = self.setup_run()
                with mock.patch.object(module, name, side_effect=error("boom")):
                    self.assertEqual(r.mark_done("ex", "1")["code"], 502)
                self.assertEqual([(e["data"]["what"], e["data"]["error"]) for e in r.store.events("r1", kind)], [("mark done", "boom")])

    def test_a_worktree_that_cannot_be_removed_is_a_git_error(self):
        r = self.make()
        r.store.start_run("r1", "ex", "1", asdict_task(), "claude", self.dir, "agent/L-1", "base")
        r.store.end_run("r1", "review_ready")
        with mock.patch.object(githost, "remove_worktree", side_effect=githost.GitHostError("boom")):
            self.assertEqual(r.remove_worktree("r1"), {"error": "boom"})
        self.assertEqual([(e["data"]["what"], e["data"]["error"]) for e in r.store.events("r1", "git_error")], [("remove worktree", "boom")])

    def test_a_pr_merged_into_another_branch_is_not_a_merge(self):
        r = self.setup_run(prs=[dict(self.PR[0], baseRefName="elsewhere")])
        self.assertIn("merged into main", r.mark_done("ex", "1")["error"])
        self.assertEqual(next(t for t in self.tracker_data()["tasks"] if t["ref"] == "1")["state"], "Todo")

    def test_the_review_time_is_the_prs_own_time_when_written(self):
        r = self.setup_run()
        run = r.store.run("r1")
        merged_at = run["ended_at"] + 90
        iso = __import__("datetime").datetime.fromtimestamp(merged_at, __import__("datetime").timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        r.store.event("pr_closed", {"state": "MERGED", "at": iso}, "r1")
        self.assertEqual(r.run_detail("r1")["pilot"]["review_seconds"], 90)

    def test_a_task_already_in_the_done_state_is_refused_so_a_double_click_writes_once(self):
        r = self.setup_run(done="Backlog")          # a non-closed state: the closed check cannot save a second click
        self.assertEqual(r.mark_done("ex", "1")["done"], "1")
        self.assertIn("already closed", r.mark_done("ex", "1")["error"])
        self.assertEqual(self.comments("1").count("Marked done by the owner: PR #7 merged."), 1)

    def test_only_this_route_may_send_a_closed_state(self):
        r = self.setup_run()
        with self.assertRaisesRegex(tracker.TrackerError, "never closes"):
            tracker.set_state(r.config.trackers["t"], "P", "1", "Shipped")
        proc = subprocess.run([sys.executable, "-m", "switchyard.adapters.local", self.tracker_file], input=json.dumps(
            {"op": "set_state", "project": "P", "ref": "1", "state": "Shipped", "allow_closed": "yes"}), capture_output=True, text=True, cwd=ROOT)
        self.assertNotEqual(proc.returncode, 0)                                  # only the boolean true counts

    def test_the_route_is_the_pages_and_checks_everything_the_other_owner_routes_do(self):
        r = self.setup_run()
        port = self.serve(r)
        path = "/api/tasks/ex/1/done"
        self.assertEqual(self.post(port, path, token="")[0], 401)
        self.assertEqual(self.post(port, path, host="evil.example")[0], 403)
        self.assertEqual(self.post(port, path, origin="http://evil.example")[0], 403)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)          # a model's request makes a card and closes nothing
        conn.request("POST", path, body="{}", headers={"Host": f"127.0.0.1:{port}", web.TOKEN_HEADER: self.TOKEN, "X-Switchyard-Origin": "mcp"})
        self.assertIn("pending", json.loads(conn.getresponse().read()))
        conn.close()
        self.assertEqual(next(t for t in self.tracker_data()["tasks"] if t["ref"] == "1")["state"], "Todo")
        self.assertEqual(self.post(port, path)[0], 200)

    def test_a_merge_of_a_pull_request_switchyard_did_not_open_can_be_marked_done(self):
        r = self.setup_run(with_pr=False)
        r.store.event("pr_closed", {"state": "MERGED", "at": "x", "base": "main"}, "r1")
        self.assertEqual(r.merged_tasks(), {"ex/1": True})
        self.assertEqual(r.mark_done("ex", "1"), {"done": "1", "pr": 7})

    def test_a_newer_run_of_an_ordinary_task_does_not_bring_back_the_older_merged_one(self):
        r = self.setup_run()
        r.store.event("pr_closed", {"state": "MERGED", "at": "x", "base": "main"}, "r1")
        r.store.start_run("r2", "ex", "1", asdict_task(), "claude", "/w2", "agent/L-1-again", "base")
        r.store.end_run("r2", "failed")
        self.assertEqual({v["id"]: v["merged"] for v in r.runs_of_task("ex", "1")}, {"r1": True, "r2": False})
        self.assertEqual(r.merged_tasks(), {})                  # the newer run hides Mark done

    def test_newer_is_the_order_the_runs_were_made_although_the_clock_was_set_back(self):
        r = self.setup_run()
        r.store.event("pr_closed", {"state": "MERGED", "at": "x", "base": "main"}, "r1")
        r.store.start_run("r2", "ex", "1", asdict_task(), "claude", "/w2", "agent/L-1-again", "base")
        r.store.end_run("r2", "failed")
        r.store.db.execute("UPDATE runs SET started_at = started_at - 3600 WHERE id = 'r2'")
        self.assertEqual(r.covered_run_ids(), {"r1"})
        self.assertEqual(r.merged_tasks(), {})
        self.assertEqual(r.mark_done("ex", "1")["code"], 409)

    def test_the_wait_for_a_merge_of_a_branch_without_pr_created_is_counted_on_one_run(self):
        r = self.setup_run(with_pr=False)
        r.store.start_run("r2", "ex", "1", asdict_task(), "claude", "/w2", r.store.run("r1")["branch"], "base")
        r.store.end_run("r2", "failed")
        for run_id in ("r1", "r2"):
            r.store.event("pr_closed", {"state": "MERGED", "at": "x", "base": "main"}, run_id)
        waits = [r.run_detail(run_id)["pilot"]["review_seconds"] for run_id in ("r1", "r2")]
        self.assertEqual((waits[0], waits[1] is None), (None, False))

    def test_a_run_left_out_of_a_later_merge_hides_no_mark_done_and_has_no_review_time(self):
        r = self.setup_run()
        r.store.start_run("r2", "ex", "1", asdict_task(), "claude", "/w2", r.store.run("r1")["branch"], "base")
        r.store.event("pr_created", {"url": "u"}, "r2")
        r.store.end_run("r2", "failed")
        for run_id in ("r1", "r2"):             # the pull request was closed unmerged, then the owner merged another without r2's commits
            r.store.event("pr_closed", {"state": "CLOSED", "at": "x", "base": None}, run_id)
        r.store.event("pr_closed", {"state": "MERGED", "at": "x", "base": "main"}, "r1")
        r.store.event("pr_closed", {"state": "CLOSED", "at": "x", "base": None, "left_out": True}, "r2")
        waits = [r.run_detail(run_id)["pilot"]["review_seconds"] for run_id in ("r1", "r2")]
        self.assertEqual((waits[0] is None, waits[1]), (False, None))
        self.assertEqual(r.merged_tasks(), {"ex/1": True})
        self.assertEqual(r.mark_done("ex", "1"), {"done": "1", "pr": 7})

    def test_the_page_state_lists_merged_tasks_and_the_pilot_totals(self):
        r = self.setup_run()
        self.assertEqual(r.merged_tasks(), {})
        r.store.event("pr_closed", {"state": "MERGED", "at": "x"}, "r1")
        self.assertEqual(r.merged_tasks(), {"ex/1": True})
        r.store.start_run("r2", "ex", "1", asdict_task(), "claude", "/w2", "agent/L-1b", "base")    # a newer run is working on the task
        self.assertEqual(r.merged_tasks(), {})
        self.assertIn("has not ended with a pull request", r.mark_done("ex", "1")["error"])           # and the click is refused too
        self.assertEqual(next(t for t in self.tracker_data()["tasks"] if t["ref"] == "1")["state"], "Todo")
        r.store.event("pr_created", {"url": "u"}, "r2")
        r.store.end_run("r2", "review_ready")
        self.assertEqual(r.merged_tasks(), {})                                               # its PR is not closed yet
        r.store.event("run_audit", {"crossing": True, "reasons": ["x"]}, "r1")
        self.assertEqual(r.pilot_totals(), {"runs": 2, "review_ready": 2, "crossings": 1})
        r.store.event("run_audit", {"crossing": False, "reasons": []}, "r1")                 # the run's last audit decides, as in its Pilot block
        self.assertEqual(r.pilot_totals()["crossings"], 0)

    def test_the_pilot_block_of_the_run_detail(self):
        r = self.setup_run(trigger="auto")
        r.store.event("owner_action", {"action": "answer"}, "r1")
        r.store.event("owner_action", {"action": "reviewed"}, "r1")                  # not an intervention
        r.store.event("pr_closed", {"state": "MERGED", "at": "x"}, "r1")
        pilot = r.run_detail("r1")["pilot"]
        self.assertEqual((pilot["trigger"], pilot["interventions"], pilot["pr"], pilot["outcome"], pilot["crossing"]),
                         ("auto", 1, "MERGED", "review_ready", False))
        self.assertIsInstance(pilot["review_seconds"], int)

    def test_the_run_detail_carries_the_chain_of_the_runs_of_its_task(self):
        r = self.setup_run(with_pr=False)                                                    # r1: ended review_ready
        r.store.start_run("r2", "ex", "1", asdict_task(), "claude", "/w2", "agent/L-1b", "base", "auto")
        r.store.event("pr_created", {"url": "https://github.com/example/repo/pull/8"}, "r2")
        r.store.end_run("r2", "failed")
        r.store.start_run("r3", "ex", "2", dict(asdict_task(), ref="2", key="L-2"), "claude", "/w3", "agent/L-2", "base", "owner")      # another task
        chain = r.run_detail("r2")["chain"]
        self.assertEqual([(c["id"], c["outcome"], c["trigger"], c["pr_url"]) for c in chain],
                         [("r1", "review_ready", "owner", None), ("r2", "failed", "auto", "https://github.com/example/repo/pull/8")])
        self.assertEqual(r.run_detail("r1")["chain"], chain)                                 # the same chain from either end
        self.assertEqual([c["id"] for c in r.run_detail("r3")["chain"]], ["r3"])             # a task with one run has a chain of one


def asdict_task():
    return {"ref": "1", "key": "L-1", "title": "Task 1", "state": "Todo", "kind": "deliver"}


REFUSED = {"limit_status": "rejected", "window": "five_hour", "resets_at": 1, "util": 1, "is_error": True, "exit": 1, "turns": 4,   # as the logs of
           "text": "You've hit your limit", "usage": {"input_tokens": 6, "output_tokens": 2574}, "cost": 0.5}                             # real runs end


class UsageLimit(Dying):
    """A stage the plan's usage limit refuses is cut off, waits for the reset and goes on (docs/designs/usage-limit.md U1 to U3, U5). The runner's
    clock is `time.time() + self.ahead`, so no test waits for the margin."""

    def setUp(self):
        super().setUp()
        self.ahead = 0
        self.behavior({"review": REFUSED, "answer": {"text": PASS}})

    def clock(self):
        return time.time() + self.ahead

    def waits(self, r, run_id):
        """Until the run has a `stage_limited` event and its continuation waits at the usage gate."""
        deadline = time.monotonic() + 20
        while not (r.store.events(run_id, "stage_limited") and run_id in r.active and r.active[run_id].at_gate):
            self.assertLess(time.monotonic(), deadline, r.store.stages(run_id))
            time.sleep(0.02)

    def waiting(self, r):
        run_id = r.dispatch("ex", "1")["run_id"]
        self.waits(r, run_id)
        return run_id

    def goes_on(self, r, run_id):
        self.ahead = 10 ** 6
        r.join(run_id, 30)
        return r.store.run(run_id)

    def rows(self, r, run_id):
        return [(s["name"], s["status"]) for s in r.store.stages(run_id)]

    CONTINUED = [("author", "succeeded"), ("review", "failed"), ("answer:review", "succeeded")]

    def test_a_refused_stage_is_cut_off_waits_and_its_session_is_continued(self):
        r = self.make(clock=self.clock)
        run_id = self.waiting(r)
        run = r.store.run(run_id)
        self.assertEqual((run["ended_at"], run["phase"], run["next_stage"], run["pending_answer"]), (None, "stages", 1, recovery.LIMITED_PROMPT))
        self.assertEqual(self.rows(r, run_id), [("author", "succeeded"), ("review", "failed"), ("answer:review", "queued")])
        self.assertEqual(self.records("answer"), [])                                   # it waits
        self.assertIn("refused by the usage limit", r.store.events(run_id, "dispatch_refused")[0]["data"]["message"])
        self.assertEqual(self.goes_on(r, run_id)["outcome"], "review_ready")
        self.assertEqual(self.rows(r, run_id), self.CONTINUED)
        cut = r.store.stages(run_id)[1]
        self.assertEqual((cut["output"], cut["turns"], cut["input_tokens"], cut["output_tokens"], cut["cost_usd"]), (recovery.LIMITED, 4, 6, 2574, 0.5))
        argv = self.records("review")[0]["argv"]
        first = argv[argv.index("--session-id") + 1]
        resumed = self.records("answer")[0]
        self.assertEqual(resumed["argv"][resumed["argv"].index("--resume") + 1], first)
        self.assertEqual(resumed["prompt"], recovery.LIMITED_PROMPT)
        self.assertEqual([len(self.records(k)) for k in ("author", "review", "answer")], [1, 1, 1])
        self.assertEqual([e["data"]["status"] for e in r.store.events(run_id, "stage_ended")], ["succeeded", "failed", "succeeded"])
        pipeline = r.context(r.store.run(run_id))[2]
        self.assertEqual(r.resume_point(dict(r.store.run(run_id), phase="stages", next_stage=2), pipeline), 2)     # a later death of the server can resume

    def test_a_server_that_dies_inside_the_cut_off_stores_none_of_it_and_the_next_one_finalises_the_stage_from_its_log(self):
        r = self.make(clock=self.clock)
        write = r.store.event

        def event(kind, data, *args, **kw):
            if kind == "stage_limited":                  # inside the transaction: after the row and the position, before the commit
                r.finish = lambda *a, **k: None          # a killed process runs no `finally`
                r.store.set_position = lambda *a, **k: None
                raise Died()
            write(kind, data, *args, **kw)
        r.store.event = event
        run_id = r.dispatch("ex", "1", wait=True)["run_id"]
        run, review = r.store.run(run_id), r.store.stages(run_id)[1]
        self.assertEqual((review["status"], review["output"], review["turns"]), ("running", None, None))
        self.assertEqual((run["ended_at"], run["next_stage"], run["pending_answer"]), (None, 1, None))
        self.assertEqual(r.store.events(run_id, "stage_limited"), [])
        started = int(self.clock())
        r2 = self.reopen(r, run_id, wait=0, clock=self.clock)                                        # the reset (1) passed while the server was down
        self.waits(r2, run_id)
        run, review = r2.store.run(run_id), r2.store.stages(run_id)[1]
        self.assertEqual((review["status"], review["output"], review["turns"], review["cost_usd"]), ("failed", recovery.LIMITED, 4, 0.5))
        self.assertEqual((run["phase"], run["next_stage"], run["pending_answer"]), ("stages", 1, recovery.LIMITED_PROMPT))
        data = r2.store.events(run_id, "stage_limited")[0]["data"]
        self.assertEqual((data["seq"], data["name"], data["agent"], data["window"], data["resets_at"]), (2, "review", "claude", "five_hour", 1))
        self.assertTrue(started + recovery.LIMIT_MARGIN_S <= data["until"] <= int(self.clock()) + recovery.LIMIT_MARGIN_S, data)
        self.assertEqual(self.goes_on(r2, run_id)["outcome"], "review_ready")
        self.assertEqual(self.rows(r2, run_id), self.CONTINUED)
        self.assertEqual([len(self.records(k)) for k in ("author", "review", "answer")], [1, 1, 1])

    def test_a_refusal_in_an_unknown_window_waits_until_a_minute_after_its_reset(self):
        reset = int(time.time()) + 3600
        self.behavior({"review": dict(REFUSED, window="model_weekly", resets_at=reset), "answer": {"text": PASS}})
        r = self.make(clock=self.clock)
        run_id = self.waiting(r)
        data = r.store.events(run_id, "stage_limited")[0]["data"]
        self.assertEqual((data["window"], data["until"]), ("model_weekly", reset + recovery.LIMIT_MARGIN_S))
        self.assertEqual(self.goes_on(r, run_id)["outcome"], "review_ready")

    def test_a_refusal_with_no_reset_time_or_beside_a_turn_cap_is_capped(self):
        no_time = {k: v for k, v in REFUSED.items() if k != "resets_at"}
        for refused in (no_time, dict(REFUSED, subtype="error_max_turns")):
            with self.subTest(refused=refused):
                self.write_tracker([task("1", "Todo", plan_approved=True, criteria=["add a file", "test it"], brief="Add the file.")])
                self.behavior({"review": refused})
                r = self.make(clock=self.clock)
                run, run_id = self.run_to_end(r)
                self.assertEqual((run["outcome"], self.rows(r, run_id)[-1]), ("capped", ("review", "capped")))
                self.assertEqual(r.store.events(run_id, "stage_limited"), [])

    def test_the_fifth_cut_off_of_a_stage_is_capped(self):
        self.behavior({"review": REFUSED, "answer": REFUSED})
        r = self.make(clock=self.clock)
        run_id = r.dispatch("ex", "1")["run_id"]
        deadline = time.monotonic() + 40
        while r.store.run(run_id)["ended_at"] is None:
            self.assertLess(time.monotonic(), deadline, self.rows(r, run_id))
            self.ahead += 1000                             # past each wait, and past the age of the refused stage's own readings
            time.sleep(0.05)
        r.join(run_id, 20)
        self.assertEqual(r.store.run(run_id)["outcome"], "capped")
        self.assertEqual(self.rows(r, run_id), [("author", "succeeded"), ("review", "failed"), *[("answer:review", "failed")] * 3, ("answer:review", "capped")])
        self.assertEqual(len(r.store.events(run_id, "stage_limited")), recovery.CUT_OFFS_MAX - 1)

    def test_limited_holds_with_old_readings_and_ends_by_the_time_and_by_a_newer_reading(self):
        start = int(time.time())
        now = [start]
        r = self.make(clock=lambda: now[0])
        r.store.clock = lambda: now[0]

        def reading(window, pct):
            r.store.event("usage", {"agent": "claude", "window": window, "used_pct": pct, "resets_at": 2_000_000_000,
                                    "source": "claude_rate_limit_event", "observed_at": int(now[0])})

        def limited(window, until):
            r.store.event("stage_limited", {"seq": 1, "name": "author", "agent": "claude", "window": window, "resets_at": until - 60, "until": until})

        reading("five_hour", 100.0)
        limited("five_hour", start + 10000)
        now[0] = start + 5000                              # every reading is older than max_age_s
        self.assertEqual(r.limited("claude"), {"window": "five_hour", "until": start + 10000})
        self.assertIsNone(r.limited("codex"))
        self.assertIn("refused by the usage limit (five_hour window)", r.usage_gate("claude"))
        out = r.dispatch("ex", "1", wait=True)
        self.assertEqual(out["refused"], "usage", out)
        self.assertIn("refused by the usage limit", out["message"])
        reading("seven_day", 10.0)                         # another window says nothing about this one
        reading("five_hour", 100.0)
        self.assertIsNotNone(r.limited("claude"))
        now[0] += 1
        reading("five_hour", 40.0)                         # a reset the owner redeemed early
        self.assertIsNone(r.limited("claude"))
        self.assertIsNone(r.usage_gate("claude"))
        limited("model_weekly", now[0] + 100)
        now[0] += 99
        self.assertIsNotNone(r.usage_gate("claude"))
        now[0] += 1
        self.assertIsNone(r.limited("claude"))
        weekly, short = now[0] + 10000, now[0] + 100
        limited("seven_day", weekly)
        limited("five_hour", short)                        # a run beside it, refused later in a shorter window, does not shorten the wait
        self.assertEqual(r.limited("claude"), {"window": "seven_day", "until": weekly})
        now[0] += 1
        reading("seven_day", 40.0)                         # the weekly refusal ends early: the other one is still in force
        self.assertEqual(r.limited("claude"), {"window": "five_hour", "until": short})
        now[0] = short
        self.assertIsNone(r.limited("claude"))

    def test_a_figure_printed_before_the_refusal_and_stored_after_it_does_not_end_the_wait(self):
        start = int(time.time())
        now = [start]
        r = self.make(clock=lambda: now[0])
        r.store.clock = lambda: now[0]

        def reading(pct, printed):
            line = {"type": "rate_limit_event", "written_at": datetime.datetime.fromtimestamp(printed, datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
                    "rate_limit_info": {"status": "allowed", "unifiedWindows": {"five_hour": {"utilization": pct / 100, "resetsAt": 2_000_000_000}}}}
            for data in claude.read_stage([json.dumps(line)], observed_at=now[0]).readings:
                r.store.event("usage", data)
        reading(100, start)
        r.store.event("stage_limited", {"seq": 1, "name": "author", "agent": "claude", "window": "five_hour", "resets_at": start + 9940, "until": start + 10000})
        now[0] += 60
        reading(85, start - 300)                           # a stage beside it ends now: its figure is from before the refusal
        self.assertIsNotNone(r.limited("claude"))
        self.assertEqual(r.usage_readings("claude")["five_hour"]["used_pct"], 100)
        reading(5, start + 30)
        self.assertIsNone(r.limited("claude"))
        reading(85, start - 200)                           # an older one stored last does not hide it
        self.assertIsNone(r.limited("claude"))

    def test_a_status_line_figure_ends_the_wait_only_with_a_new_window(self):
        start = int(time.time())
        r = self.make(clock=lambda: start + 60)
        r.store.clock = lambda: start
        r.store.event("stage_limited", {"seq": 1, "name": "author", "agent": "claude", "window": "five_hour", "resets_at": start + 9940, "until": start + 10000})
        for resets_at, held in ((start + 9940, True), (start + 9940 + 18000, False)):
            with self.subTest(resets_at=resets_at):
                usage = [{"agent": "claude", "window": "five_hour", "used_pct": 99.0, "resets_at": resets_at, "source": "claude_statusline", "observed_at": start + 30}]
                r.collector = mock.Mock(snapshot=lambda usage=usage: (1, {"usage": usage}))
                self.assertEqual(r.limited("claude") is not None, held)

    def test_a_refusal_the_same_stage_recovered_from_is_no_refusal(self):
        def event(status, window, **windows):
            return json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": status, "rateLimitType": window, "resetsAt": 2_000_000_000,
                                                                               "unifiedWindows": {w: {"utilization": 0.5, "resetsAt": 2_000_000_000, "status": s} for w, s in windows.items()}}})
        error = json.dumps({"type": "result", "subtype": "success", "is_error": True, "result": "API Error"})
        refused = event("rejected", "seven_day", seven_day="rejected")
        for later, limited in (([], True), ([event("allowed", "seven_day")], False), ([event("allowed_warning", "five_hour", seven_day="allowed")], False),
                               ([event("allowed", "five_hour", seven_day="rejected")], True), ([event("allowed", "seven_day"), refused], True)):
            with self.subTest(later=later):
                read = claude.read_stage([refused, *later, error])
                self.assertEqual((read.limited, read.limited_window, read.limited_until), (True, "seven_day", 2_000_000_000) if limited else (False, None, None))

    def test_a_server_that_dies_after_the_cut_off_is_stored_continues_the_session_once(self):
        r = self.make(clock=self.clock)
        write = r.store.event

        def event(kind, data, *args, **kw):
            write(kind, data, *args, **kw)
            if kind == "stage_ended" and data["name"] == "review":        # the cut-off is committed, the continuation has no row
                r.finish = lambda *a, **k: None          # a killed process runs no `finally`
                r.store.set_position = lambda *a, **k: None
                raise Died()
        r.store.event = event
        run_id = r.dispatch("ex", "1", wait=True)["run_id"]
        self.assertEqual(self.rows(r, run_id), [("author", "succeeded"), ("review", "failed")])
        self.assertEqual(r.store.run(run_id)["pending_answer"], recovery.LIMITED_PROMPT)
        self.restarted(r, run_id)

    def test_a_server_that_stops_while_the_continuation_waits_continues_the_session_once(self):
        r = self.make(clock=self.clock)
        run_id = self.waiting(r)
        r.shutdown()
        r.join(run_id, 10)
        self.assertEqual(self.rows(r, run_id), [("author", "succeeded"), ("review", "failed"), ("answer:review", "queued")])
        self.assertEqual((r.store.run(run_id)["ended_at"], r.store.run(run_id)["pending_answer"]), (None, recovery.LIMITED_PROMPT))
        self.restarted(r, run_id)

    def restarted(self, r, run_id):
        """The next server takes up a run with a stored cut-off: it waits, then continues the session once."""
        r2 = self.reopen(r, run_id, wait=0, clock=self.clock)
        self.waits(r2, run_id)
        self.assertIsNone(r2.store.run(run_id)["ended_at"])
        self.assertEqual(self.records("answer"), [])
        self.assertEqual(self.goes_on(r2, run_id)["outcome"], "review_ready")
        self.assertEqual(self.rows(r2, run_id), self.CONTINUED)
        self.assertEqual([len(self.records(k)) for k in ("author", "review", "answer")], [1, 1, 1])
        self.assertEqual(self.records("answer")[0]["prompt"], recovery.LIMITED_PROMPT)

    def test_a_refused_stage_killed_at_its_time_cap_is_capped(self):
        self.behavior({"review": dict(REFUSED, linger=30)})          # the refusal and the error result are in the log, the process stays
        r = self.make(lambda raw: raw["pipelines"]["deliver"]["stages"][1]["caps"].update(seconds=3), clock=self.clock)
        run, run_id = self.run_to_end(r)
        self.assertEqual((run["outcome"], self.rows(r, run_id)[-1]), ("capped", ("review", "capped")))
        self.assertEqual(r.store.stages(run_id)[-1]["turns"], 4)                     # the result line was read
        self.assertEqual(r.store.events(run_id, "stage_limited"), [])


    # --- what a waiting run says, and Try now (usage-limit.md U4, U7) ---

    def waits_told(self, ref="1"):
        return [c for c in self.comments(ref) if "waits for the" in str(c)]

    def told(self, r, run_id):
        deadline = time.monotonic() + 20
        while not r.store.events(run_id, "limit_wait"):
            self.assertLess(time.monotonic(), deadline, r.store.events(run_id))
            time.sleep(0.02)

    def test_the_run_view_and_its_detail_say_what_the_run_waits_for(self):
        reset = int(time.time()) + 3600
        self.behavior({"review": dict(REFUSED, window="seven_day", resets_at=reset), "answer": {"text": PASS}})
        r = self.make(clock=self.clock)
        run_id = self.waiting(r)
        expected = {"agent": "claude", "window": "seven_day", "until": reset + recovery.LIMIT_MARGIN_S, "text": "waits for the claude weekly limit"}
        view = next(v for v in r.runs_state() if v["id"] == run_id)
        self.assertEqual((view["waits"], view["stage"]["status"], view["stage"]["last_output_at"]), (expected, "queued", None))      # no output: never stalled
        self.assertEqual(r.run_detail(run_id)["waits"], expected)
        self.assertEqual(self.goes_on(r, run_id)["outcome"], "review_ready")
        self.assertIsNone(r.run_detail(run_id)["waits"])

    def test_the_public_text_of_a_usage_limit_wait_says_paused(self):
        self.behavior({"review": dict(REFUSED, resets_at=int(time.time()) + 3600), "answer": {"text": PASS}})
        with self.said() as said:
            r = self.make(clock=self.clock)
            run_id = self.waiting(r)
            self.told(r, run_id)
        self.assertEqual([public for body, public in said if "waits for the" in body], [f"Switchyard: run {run_id[:8]} paused."])

    def test_one_ticket_comment_for_a_wait_that_spans_a_restart(self):
        reset = int(time.time()) + 3600
        self.behavior({"review": dict(REFUSED, resets_at=reset), "answer": {"text": PASS}})
        r = self.make(clock=self.clock)
        run_id = self.waiting(r)
        self.told(r, run_id)
        until = time.strftime("%Y-%m-%d %H:%M", time.localtime(reset + recovery.LIMIT_MARGIN_S))
        (comment,) = self.waits_told()
        self.assertIn(f"run {run_id[:8]} waits for the claude five-hour limit, until {until}.", str(comment))
        r.shutdown()
        r.join(run_id, 10)
        r2 = self.reopen(r, run_id, wait=0, clock=self.clock)
        self.waits(r2, run_id)
        time.sleep(0.3)                                      # several checks of the gate
        self.assertEqual(len(self.waits_told()), 1)
        self.assertEqual(self.goes_on(r2, run_id)["outcome"], "review_ready")
        self.assertEqual(len(self.waits_told()), 1)

    def test_a_refusal_after_try_now_does_not_count_toward_the_bound_of_any_waiting_run(self):
        self.behavior({"review": dict(REFUSED, resets_at=int(time.time()) + 3600), "answer": dict(REFUSED, resets_at=int(time.time()) + 3600)})
        r = self.make(clock=self.clock)
        run_id = self.waiting(r)
        for n in range(1, recovery.CUT_OFFS_MAX + 2):
            self.assertEqual(r.try_now(run_id).get("agent"), "claude")
            deadline = time.monotonic() + 20
            while len(r.store.events(run_id, "stage_limited")) <= n or not r.limit_wait(run_id, r.store.stages(run_id)[-1]):
                self.assertIsNone(r.store.run(run_id)["ended_at"], self.rows(r, run_id))
                self.assertLess(time.monotonic(), deadline, self.rows(r, run_id))
                time.sleep(0.02)
        self.assertIsNone(r.store.run(run_id)["ended_at"])

    def test_whatever_stops_the_wait_comment_the_stage_goes_on_waiting(self):
        self.behavior({"review": dict(REFUSED, resets_at=int(time.time()) + 3600), "answer": {"text": PASS}})
        post = tracker.comment

        def broken(command, project, ref, body, public_body=None):
            if "waits for the" in body:
                raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
            post(command, project, ref, body)
        with mock.patch.object(tracker, "comment", broken):
            r = self.make(clock=self.clock)
            run_id = self.waiting(r)
            deadline = time.monotonic() + 20
            while not r.store.events(run_id, "background_error"):
                self.assertIsNone(r.store.run(run_id)["ended_at"], self.rows(r, run_id))
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            time.sleep(0.3)                                  # several checks of the gate
            self.assertEqual(len(r.store.events(run_id, "background_error")), 1)
            self.assertEqual(self.goes_on(r, run_id)["outcome"], "review_ready")

    def test_try_now_sets_a_full_reading_aside_when_the_refusal_named_no_window_we_read(self):
        start = int(time.time())
        for window in (None, "seven_day_opus"):
            with self.subTest(window=window):
                r = self.make(clock=lambda: start)
                r.store.clock = lambda: start

                def reading(printed):
                    r.store.event("usage", {"agent": "claude", "window": "seven_day", "used_pct": 100.0, "resets_at": start + 9000,
                                            "source": "claude_rate_limit_event", "observed_at": printed, "printed_at": printed})
                reading(start)
                r.store.event("stage_limited", {"seq": 1, "name": "author", "agent": "claude", "window": window, "resets_at": start + 9000, "until": start + 9060})
                r.store.event("owner_action", {"action": "try_now", "agent": "claude"})
                self.assertIsNone(r.usage_gate("claude"))
                reading(start + 10)                          # printed after the press
                self.assertIn("at or over the ceiling", r.usage_gate("claude"))

    def test_a_clock_set_back_does_not_make_an_old_reading_news(self):
        """Seen 2026-12-24: the clock of the machine was set back 2.9 s between the refusal and Try now, and the press did nothing."""
        start, now = int(time.time()), [int(time.time())]
        for printed in ({}, {"printed_at": start}):
            for pct in (100.0, 20.0):
                with self.subTest(printed=printed, pct=pct):
                    now[0] = start
                    r = self.make(clock=lambda: now[0])
                    r.store.clock = lambda: now[0]
                    r.store.event("usage", {"agent": "claude", "window": "five_hour", "used_pct": pct, "resets_at": start + 18000,
                                            "source": "claude_rate_limit_event", "observed_at": start, **printed})
                    now[0] = start - 3
                    r.store.event("stage_limited", {"seq": 1, "name": "author", "agent": "claude", "window": "five_hour", "resets_at": start + 9000, "until": start + 9060})
                    self.assertIsNotNone(r.limited("claude"))              # a reading stored before the refusal does not lift it
                    r.store.event("owner_action", {"action": "try_now", "agent": "claude"})
                    self.assertIsNone(r.usage_gate("claude"))              # nor does one stored before the press hold the stage

    def test_the_output_of_a_stage_that_waited_is_not_older_than_its_start(self):
        r = self.make()
        folder = os.path.join(r.config.server.state_dir, "logs", "r")
        os.makedirs(folder)
        path = os.path.join(folder, "1.jsonl")
        open(path, "w").close()
        os.utime(path, (1000, 1000))                         # made before the wait
        stage = {"seq": 1, "status": "running", "started_at": 5000}
        self.assertEqual(r.last_output_at("r", stage), 5000)
        os.utime(path, (6000, 6000))
        self.assertEqual(r.last_output_at("r", stage), 6000)

    def test_try_now_over_http_is_the_pages_only_and_the_stage_starts(self):
        reset = int(time.time()) + 3600
        self.behavior({"review": dict(REFUSED, resets_at=reset), "answer": {"text": PASS}})
        r = self.make(clock=self.clock)
        server = web.Server(0, collector.Collector(r.config, sources={}), token=Api.TOKEN, runner=r)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))

        def post(run_id, **headers):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=30)
            conn.request("POST", f"/api/runs/{run_id}/try_now", body="{}",
                         headers={"Content-Type": "application/json", web.TOKEN_HEADER: Api.TOKEN, **headers})
            res = conn.getresponse()
            res.read()
            conn.close()
            return res.status
        run_id = self.waiting(r)
        self.assertEqual(post(run_id, **{"X-Switchyard-Origin": "mcp"}), 403)
        self.assertEqual(post(run_id, Origin="http://evil.test"), 403)
        self.assertEqual(r.store.events(run_id, "owner_action"), [])
        self.assertEqual(post("nope"), 404)
        self.assertEqual(self.records("answer"), [])
        self.assertEqual(post(run_id), 200)                  # the clock stands: the reading of 100 % is fresh and the reset is an hour away
        r.join(run_id, 30)
        self.assertEqual(r.store.run(run_id)["outcome"], "review_ready")
        self.assertEqual(self.rows(r, run_id), self.CONTINUED)
        self.assertEqual([e["data"] for e in r.store.events(run_id, "owner_action")], [{"action": "try_now", "agent": "claude"}])
        self.assertEqual(post(run_id), 409)                  # it waits no more

    def test_a_restart_or_a_stop_does_not_come_between_the_wait_comment_and_its_mark(self):
        self.behavior({"review": dict(REFUSED, resets_at=int(time.time()) + 3600), "answer": {"text": PASS}})
        posting, release, post = threading.Event(), threading.Event(), tracker.comment
        self.addCleanup(release.set)

        def slow(command, project, ref, body, public_body=None):
            post(command, project, ref, body)                # the tracker has accepted it; the mark is not written yet
            if "waits for the" in body:
                posting.set()
                release.wait(20)
        with mock.patch.object(tracker, "comment", slow):
            r = self.make(clock=self.clock)
            run_id = self.waiting(r)
            self.assertTrue(posting.wait(20))
            self.assertTrue(r.busy())
            self.assertFalse(r.begin_restart())
            stopping = threading.Thread(target=r.shutdown, daemon=True)
            stopping.start()
            stopping.join(0.3)
            self.assertTrue(stopping.is_alive())             # it lets the comment be marked before the process goes
            self.assertEqual(r.store.events(run_id, "limit_wait"), [])
            release.set()
            stopping.join(20)
            self.assertFalse(stopping.is_alive())
        self.assertEqual(len(r.store.events(run_id, "limit_wait")), 1)
        r.join(run_id, 10)
        r2 = self.reopen(r, run_id, wait=0, clock=self.clock)
        self.waits(r2, run_id)
        self.assertEqual(self.goes_on(r2, run_id)["outcome"], "review_ready")
        self.assertEqual(len(self.waits_told()), 1)

    def test_a_refused_wait_comment_is_not_marked_and_the_next_start_tries_again(self):
        self.behavior({"review": dict(REFUSED, resets_at=int(time.time()) + 3600), "answer": {"text": PASS}})
        tried, post = [], tracker.comment

        def refuse(command, project, ref, body, public_body=None):
            if "waits for the" in body:
                tried.append(body)
                raise tracker.TrackerError("down")
            post(command, project, ref, body)
        with mock.patch.object(tracker, "comment", refuse):
            r = self.make(clock=self.clock)
            run_id = self.waiting(r)
            deadline = time.monotonic() + 20
            while not r.store.events(run_id, "tracker_error"):
                self.assertLess(time.monotonic(), deadline, r.store.events(run_id))
                time.sleep(0.02)
            time.sleep(0.3)                                  # several checks of the gate
            self.assertEqual(len(tried), 1)
            self.assertEqual(r.store.events(run_id, "limit_wait"), [])
            self.assertIsNone(r.store.run(run_id)["ended_at"])
            self.assertTrue(r.active[run_id].at_gate)
            r.shutdown()
            r.join(run_id, 10)
        r2 = self.reopen(r, run_id, wait=0, clock=self.clock)
        self.told(r2, run_id)
        self.assertEqual(len(self.waits_told()), 1)
        self.assertEqual(self.goes_on(r2, run_id)["outcome"], "review_ready")

    def test_after_try_now_only_news_of_a_full_window_or_a_new_refusal_holds_again(self):
        start = int(time.time())
        r = self.make(clock=lambda: start)
        r.store.clock = lambda: start
        reset = start + 9000

        def reading(printed):
            r.store.event("usage", {"agent": "claude", "window": "five_hour", "used_pct": 100.0, "resets_at": reset,
                                    "source": "claude_rate_limit_event", "observed_at": printed, "printed_at": printed})

        def limited():
            r.store.event("stage_limited", {"seq": 1, "name": "author", "agent": "claude", "window": "five_hour", "resets_at": reset, "until": reset + 60})

        reading(start)
        limited()
        r.store.event("owner_action", {"action": "try_now", "agent": "claude"})
        self.assertEqual((r.limited("claude"), r.fresh_readings("claude"), r.usage_gate("claude")), (None, {}, None))
        for resets_at, held in ((reset, False), (reset + 18000, True)):          # a status line: only a new window is news
            with self.subTest(resets_at=resets_at):
                line = {"agent": "claude", "window": "five_hour", "used_pct": 100.0, "resets_at": resets_at, "source": "claude_statusline",
                        "observed_at": start + 5}
                r.collector = mock.Mock(snapshot=lambda line=line: (1, {"usage": [line]}))
                self.assertEqual(r.usage_gate("claude") is not None, held)
        r.collector = None
        reading(start + 10)                                                      # printed after the press
        self.assertIn("at or over the ceiling", r.usage_gate("claude"))
        limited()                                                                # the stage was refused again
        self.assertEqual(r.limited("claude"), {"window": "five_hour", "until": reset + 60})


PR_URL = "https://github.com/example/repo/pull/7"
FOUND = "Handle the empty file"


class SendBack(Dying):
    """A finished run sent back with findings (docs/designs/send-back.md): a new run on the same branch, with both reviews after its fix."""

    TOKEN = Api.TOKEN
    serve, post = Api.serve, Api.post
    waits, clock = UsageLimit.waits, UsageLimit.clock

    def setUp(self):
        super().setUp()
        self.ahead = 0
        deliver = self.raw["pipelines"]["deliver"]
        author, review, fix, final = deliver["stages"]
        deliver["stages"] = [author, dict(review, name="defect_review"), dict(review, name="criteria_check", prompt="prompts/criteria.md"), fix, final]
        self.passing = {"review": {"text": PASS}, "criteria": {"text": PASS}}
        self.behavior(self.passing)

    # --- helpers ---

    def pr(self, state):
        with open(os.path.join(self.bin, "prs.json"), "w") as f:
            json.dump([{"number": 7, "state": state, "url": PR_URL}], f)

    def finished(self, r):
        """A run that ended review_ready, whose pull request is open."""
        run, _ = self.run_to_end(r)
        self.assertEqual(run["outcome"], "review_ready")
        self.pr("OPEN")
        return run

    def back(self, r, run_id, text=FOUND, keep_changes=False):
        out = r.send_back(run_id, text, keep_changes)
        self.assertIn("run_id", out, out)
        r.join(out["run_id"], 30)
        return r.store.run(out["run_id"])

    def refused(self, r, run_id, gate, text=FOUND, keep_changes=False):
        before = len(r.store.runs())
        out = r.send_back(run_id, text, keep_changes)
        self.assertEqual(out.get("refused"), gate, out)
        self.assertEqual(len(r.store.runs()), before)
        self.assertEqual(r.store.events(kind="dispatch_refused")[-1]["data"]["gate"], gate)
        return out

    def rows(self, r, run_id):
        return [(s["name"], s["status"]) for s in r.store.stages(run_id)]

    REVIEWED = [("findings_fix", "succeeded"), ("defect_review", "succeeded"), ("criteria_check", "succeeded")]

    def git(self, where, *args):
        return subprocess.run(["git", "-C", where, "-c", "user.name=o", "-c", "user.email=o@example.test", *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, where, name):
        with open(os.path.join(where, name), "w") as f:
            f.write("owner\n")
        self.git(where, "add", name)
        self.git(where, "commit", "-q", "-m", f"docs: {name}")
        return self.git(where, "rev-parse", "HEAD")

    def pushed_elsewhere(self, branch, name):
        clone = os.path.join(self.dir, "clone-" + name)
        subprocess.run(["git", "clone", "-q", self.remote, clone], check=True, capture_output=True)
        self.git(clone, "checkout", "-q", branch)
        head = self.commit(clone, name)
        self.git(clone, "push", "-q", "origin", branch)
        return head

    def die(self, r):
        r.finish = lambda *a, **k: None                      # a killed process runs no `finally`
        r.store.set_position = lambda *a, **k: None
        raise Died()

    def created(self):
        return len([c for c in self.gh_calls() if c["argv"][:2] == ["pr", "create"]])

    # --- the run ---

    def test_a_send_back_starts_a_new_run_on_the_same_branch_and_worktree(self):
        r = self.make()
        first = self.finished(r)
        tip = self.git(self.repo, "rev-parse", f"refs/heads/{first['branch']}")
        run = self.back(r, first["id"])
        self.assertEqual((run["sent_back_from"], run["start_commit"], run["branch"], run["worktree"], run["base_commit"]),
                         (first["id"], tip, first["branch"], first["worktree"], first["base_commit"]))
        self.assertEqual((run["outcome"], r.store.run(first["id"])["outcome"]), ("review_ready", "review_ready"))
        self.assertEqual([e["data"] for e in r.store.events(first["id"], "owner_action")],
                         [{"action": "send_back", "run": run["id"], "text": FOUND, "changes": []}])
        self.assertEqual([e["data"]["url"] for e in r.store.events(run["id"], "pr_created")], [PR_URL])
        self.assertEqual(r.trigger_of(run["id"]), "send_back")
        self.assertEqual(self.rows(r, run["id"]), self.REVIEWED)
        self.assertEqual(self.created(), 1)                                   # the pull request of the first run
        self.assertEqual(self.git(self.remote, "rev-parse", f"refs/heads/{run['branch']}"),
                         self.git(self.repo, "rev-parse", f"refs/heads/{run['branch']}"))
        self.assertIn(f"with these findings:\n{FOUND}", self.records("fix")[0]["prompt"])
        for kind in ("review", "criteria"):
            prompt = self.records(kind)[-1]["prompt"]
            self.assertIn(f"AC3: Every finding the owner sent back is fixed: {FOUND}", prompt)
            self.assertIn("author-0.txt", prompt)                             # the whole diff of the pull request
            self.assertIn("fix-0.txt", prompt)
        self.assertNotIn(FOUND, run["task_snapshot"])

    def test_findings_of_the_reviews_run_fix_and_the_final_check(self):
        self.behavior(dict(self.passing, criteria={"texts": [PASS, FAIL, PASS]}))
        r = self.make()
        run = self.back(r, self.finished(r)["id"])
        self.assertEqual([name for name, _ in self.rows(r, run["id"])], ["findings_fix", "defect_review", "criteria_check", "fix", "final_check"])
        self.assertEqual(run["outcome"], "review_ready")

    def test_the_owner_action_the_row_and_pr_created_are_one_transaction(self):
        r = self.make()
        first = self.finished(r)
        write = r.store.event

        def event(kind, data, *args, **kw):
            if kind == "pr_created":
                raise RuntimeError("boom")
            write(kind, data, *args, **kw)
        r.store.event = event
        with self.assertRaisesRegex(RuntimeError, "boom"):
            r.send_back(first["id"], FOUND)
        self.assertEqual([x["id"] for x in r.store.runs()], [first["id"]])
        self.assertEqual(r.store.events(first["id"], "owner_action"), [])
        self.assertEqual(r.active, {})

    def test_derive_drops_the_author_stage_and_needs_a_write_stage_on_findings(self):
        deliver = config.parse(copy.deepcopy(self.raw)).pipelines["deliver"]
        derived = runner.sent_back.derive(dataclasses.replace(deliver, proposals_from="author"))
        self.assertEqual([(s.name, s.role, s.when) for s in derived.stages],
                         [("findings_fix", "write", "always"), ("defect_review", "read", "always"), ("criteria_check", "read", "always"),
                          ("fix", "write", "on_findings"), ("final_check", "read", "after_fix")])
        self.assertEqual((derived.proposals_from, derived.run_caps), (None, deliver.run_caps))
        self.assertIsNone(runner.sent_back.derive(dataclasses.replace(deliver, stages=deliver.stages[:3])))
        self.assertIsNone(runner.sent_back.derive(dataclasses.replace(deliver, output="report")))

    def test_a_setup_that_fails_in_the_reused_worktree_says_it_must_work_a_second_time(self):
        r = self.make(lambda raw: raw["projects"][0].update(worktree_setup=[["mkdir", "once"]]))       # works once per directory
        run = self.back(r, self.finished(r)["id"])
        self.assertEqual((run["outcome"], self.rows(r, run["id"])), ("failed", []))
        for said in (r.store.events(run["id"], "run_error")[0]["data"]["error"], self.comments("1")[-1]):
            self.assertIn("worktree_setup mkdir once: exit 1", said)
            self.assertIn("reused the worktree", said)
            self.assertIn("must work a second time", said)
            self.assertIn("venv --clear", said)

    def test_a_setup_that_fails_in_a_worktree_made_again_does_not_say_it_was_reused(self):
        marker = os.path.join(self.dir, "once")          # outside the worktree: the second run of the command fails wherever it runs
        r = self.make(lambda raw: raw["projects"][0].update(worktree_setup=[["mkdir", marker]]))
        first = self.finished(r)
        self.assertIn("removed", r.remove_worktree(first["id"]))
        run = self.back(r, first["id"])
        self.assertEqual(run["outcome"], "failed")
        self.assertIn("exit 1", self.comments("1")[-1])
        self.assertNotIn("reused the worktree", self.comments("1")[-1])

    def test_a_restart_after_the_worktree_was_made_again_does_not_say_it_was_reused(self):
        marker = os.path.join(self.dir, "once")          # outside the worktree: the second run of the command fails wherever it runs
        self.raw["projects"][0]["worktree_setup"] = [["mkdir", marker]]          # in `self.raw`, which `reopen` reads: the next server runs it too
        r = self.make()
        first = self.finished(r)
        self.assertIn("removed", r.remove_worktree(first["id"]))
        add = githost.add_worktree

        def add_then_die(*args, **kw):
            add(*args, **kw)
            self.die(r)
        with mock.patch.object(githost, "add_worktree", add_then_die):
            run_id = r.send_back(first["id"], FOUND)["run_id"]
            r.join(run_id, 30)
        dead = r.store.run(run_id)
        self.assertEqual((dead["ended_at"], dead["phase"], os.path.isdir(dead["worktree"])), (None, "setup", True))
        r2 = self.reopen(r, run_id)
        self.assertEqual(r2.store.run(run_id)["outcome"], "failed")
        self.assertIn(f"worktree_setup mkdir {marker}: exit 1", self.comments("1")[-1])
        self.assertNotIn("reused the worktree", self.comments("1")[-1])

    def test_a_setup_that_fails_in_a_new_worktree_does_not_say_it_was_reused(self):
        r = self.make(lambda raw: raw["projects"][0].update(worktree_setup=[["false"]]))
        run, _ = self.run_to_end(r)
        self.assertEqual(run["outcome"], "failed")
        self.assertIn("worktree_setup false: exit 1", self.comments("1")[-1])
        self.assertNotIn("reused the worktree", self.comments("1")[-1])

    # --- the refusals (B5, B6, B7) ---

    def test_a_run_that_is_unknown_active_not_the_newest_or_given_no_text_is_refused(self):
        r = self.make()
        first = self.finished(r)
        self.refused(r, "nope", "run")
        self.refused(r, first["id"], "text", text="  \n")
        self.behavior({"author": {"sleep": 30}})
        other = r.dispatch("ex", "2")["run_id"]
        self.refused(r, other, "run")
        r.stop(other)
        r.join(other, 20)
        self.behavior(self.passing)
        self.back(r, first["id"])
        self.refused(r, first["id"], "newest")

    def test_only_some_outcomes_can_be_sent_back(self):
        r = self.make()
        first = self.finished(r)
        for outcome, way in (("failed", "failed"), ("stopped", "stopped"), ("design_change", "Send back to design")):
            with self.subTest(outcome):
                r.store.db.execute("UPDATE runs SET outcome = ? WHERE id = ?", (outcome, first["id"]))
                self.assertIn(way, self.refused(r, first["id"], "outcome")["message"])
        r.store.db.execute("UPDATE runs SET outcome = 'checks_failed', workflow_id = 'w' WHERE id = ?", (first["id"],))
        self.assertIn("Request changes", self.refused(r, first["id"], "pipeline")["message"])
        r.store.db.execute("UPDATE runs SET workflow_id = NULL WHERE id = ?", (first["id"],))
        self.assertEqual(self.back(r, first["id"])["outcome"], "review_ready")

    def test_a_sent_back_run_that_failed_can_be_sent_back_and_its_commits_are_then_pushed(self):
        r = self.make()
        first = self.finished(r)
        self.behavior(dict(self.passing, fix={"is_error": True, "exit": 1}))
        failed = self.back(r, first["id"])
        self.assertEqual(failed["outcome"], "failed")
        local = self.git(self.repo, "rev-parse", f"refs/heads/{first['branch']}")
        self.assertNotEqual(self.git(self.remote, "rev-parse", f"refs/heads/{first['branch']}"), local)
        self.behavior(dict(self.passing, fix={"commit": False}))
        again = self.back(r, failed["id"])
        self.assertEqual((again["sent_back_from"], again["start_commit"], again["outcome"]), (failed["id"], local, "checks_failed"))
        self.assertEqual(self.git(self.remote, "rev-parse", f"refs/heads/{first['branch']}"), local)

    def test_without_an_open_pull_request_it_is_refused(self):
        r = self.make()
        first = self.finished(r)
        for state in ("MERGED", "CLOSED"):
            with self.subTest(state):
                self.pr(state)
                self.refused(r, first["id"], "pr")
        with mock.patch.object(githost, "prs_of_branch", side_effect=githost.GitHostError("boom")):
            self.assertIn("boom", self.refused(r, first["id"], "pr")["message"])

    def test_the_gates_of_a_dispatch_hold_but_not_approval_or_the_tasks_state(self):
        r = self.make()
        first = self.finished(r)
        rid = first["id"]
        r.marker_current = lambda: False
        self.refused(r, rid, "selftest")
        r.marker_current = lambda: True
        r.hold = lambda: "a selftest is running"
        self.refused(r, rid, "selftest")
        r.hold = None
        r.restarting = True
        self.refused(r, rid, "restarting")
        r.restarting = False
        self.git(self.repo, "config", "--unset", "core.hooksPath")
        self.refused(r, rid, "hooks_path")
        self.git(self.repo, "config", "core.hooksPath", ".githooks")
        good = r.config
        raw = copy.deepcopy(self.raw)
        raw["pipelines"]["deliver"]["stages"] = raw["pipelines"]["deliver"]["stages"][:3]
        r.config = config.parse(raw)
        self.refused(r, rid, "pipeline")
        r.config = good
        self.write_tracker([task("1", "Review", criteria=[])])
        self.refused(r, rid, "criteria")
        self.write_tracker([task("1", "Shipped", plan_approved=False, criteria=["add a file", "test it"])])
        self.git(self.repo, "remote", "set-url", "origin", os.path.join(self.dir, "nowhere.git"))
        self.refused(r, rid, "fetch")
        self.git(self.repo, "remote", "set-url", "origin", self.remote)
        r.config = dataclasses.replace(good, limits=dataclasses.replace(good.limits, max_parallel=1))
        self.behavior({"author": {"sleep": 30}})
        self.write_tracker([task("1", "Shipped", plan_approved=False, criteria=["add a file", "test it"]),
                            task("2", "Todo", plan_approved=True, criteria=["x"])])
        other = r.dispatch("ex", "2")["run_id"]
        self.refused(r, rid, "concurrency")
        r.stop(other)
        r.join(other, 20)
        r.config = good
        self.behavior(self.passing)
        r.store.event("usage", {"agent": "claude", "window": "five_hour", "used_pct": 95.0, "resets_at": 2000000000,   # ahead of the stages' own: a clock
                                "source": "claude_rate_limit_event", "observed_at": int(time.time()) + 60})             # that steps back (WSL2) is no newer reading
        self.refused(r, rid, "usage")
        r.store.db.execute("DELETE FROM events WHERE kind = 'usage'")
        self.assertIn("run_id", r.send_back(rid, FOUND))                 # not approved and in a completed state

    def test_the_branch_is_used_as_it_is_and_a_remote_ahead_is_fast_forwarded(self):
        r = self.make()
        first = self.finished(r)
        theirs = self.pushed_elsewhere(first["branch"], "theirs.txt")
        run = self.back(r, first["id"])
        self.assertEqual((run["start_commit"], run["outcome"]), (theirs, "review_ready"))
        self.assertTrue(os.path.isfile(os.path.join(run["worktree"], "theirs.txt")))
        mine = self.commit(run["worktree"], "unpushed.txt")
        self.behavior(dict(self.passing, fix={"commit": False}))
        next_run = self.back(r, run["id"])
        self.assertEqual((next_run["start_commit"], next_run["outcome"]), (mine, "checks_failed"))          # no commit was made for the findings
        self.assertIn("no commit was made for the findings", self.comments("1")[-1])
        self.assertEqual(self.git(self.remote, "rev-parse", f"refs/heads/{run['branch']}"), mine)           # the owner's unpushed commit is pushed

    def test_a_diverged_branch_or_one_that_cannot_be_used_is_refused(self):
        r = self.make()
        first = self.finished(r)
        branch, worktree = first["branch"], first["worktree"]
        self.pushed_elsewhere(branch, "theirs.txt")
        mine = self.commit(worktree, "mine.txt")
        self.assertIn("diverged", self.refused(r, first["id"], "branch")["message"])
        self.assertEqual(self.git(worktree, "rev-parse", "HEAD"), mine)
        self.git(worktree, "checkout", "-q", "--detach")
        self.assertIn("is not on", self.refused(r, first["id"], "branch")["message"])
        self.assertEqual(r.remove_worktree(first["id"]), {"removed": worktree})
        elsewhere = os.path.join(self.dir, "elsewhere")
        self.git(self.repo, "worktree", "add", "-q", elsewhere, branch)
        self.assertIn("is checked out in", self.refused(r, first["id"], "branch")["message"])
        self.git(self.repo, "worktree", "remove", "--force", elsewhere)
        self.git(self.repo, "branch", "-q", "-D", branch)
        self.git(self.repo, "update-ref", "-d", f"refs/remotes/origin/{branch}")
        self.git(self.remote, "update-ref", "-d", f"refs/heads/{branch}")
        self.assertIn("is gone", self.refused(r, first["id"], "branch")["message"])

    def test_uncommitted_changes_refuse_and_are_listed_and_can_be_handed_to_the_agent(self):
        r = self.make()
        first = self.finished(r)
        r.store.db.execute("UPDATE runs SET outcome = 'capped' WHERE id = ?", (first["id"],))
        for name in ("author-0.txt", "notes.txt"):
            with open(os.path.join(first["worktree"], name), "w") as f:
                f.write("left\n")
        out = self.refused(r, first["id"], "uncommitted")
        self.assertEqual(sorted(out["changes"]), ["author-0.txt", "notes.txt"])
        self.assertIn("notes.txt", out["message"])
        run = self.back(r, first["id"], keep_changes=True)
        prompt = self.records("fix")[0]["prompt"]
        self.assertIn("- author-0.txt", prompt)
        self.assertIn("- notes.txt", prompt)
        self.assertIn("commit or undo", prompt)
        self.assertEqual(sorted(r.store.events(first["id"], "owner_action")[0]["data"]["changes"]), ["author-0.txt", "notes.txt"])
        self.assertEqual(run["outcome"], "review_ready")

    # --- both reviews run after findings_fix, whatever interrupts it (AC4) ---

    def test_an_answer_to_a_question_of_findings_fix_goes_on_with_the_reviews(self):
        r = self.make()
        first = self.finished(r)
        self.behavior(dict(self.passing, fix={"text": "## Questions for the owner\nWhich?\n"}, answer={"text": "done"}))
        run = self.back(r, first["id"])
        self.assertIsNone(run["outcome"])
        self.assertEqual(r.answer(run["id"], "the second", wait=True), {"run_id": run["id"]})
        self.assertEqual(self.rows(r, run["id"]), [("findings_fix", "needs_input"), ("answer:findings_fix", "succeeded"), *self.REVIEWED[1:]])
        self.assertEqual(r.store.run(run["id"])["outcome"], "review_ready")

    def test_a_usage_limit_cut_off_in_findings_fix_goes_on_with_the_reviews(self):
        r = self.make(clock=self.clock)
        first = self.finished(r)
        self.behavior(dict(self.passing, fix=REFUSED, answer={"text": "done"}))
        run_id = r.send_back(first["id"], FOUND)["run_id"]
        self.waits(r, run_id)
        self.ahead = 10 ** 6
        r.join(run_id, 30)
        self.assertEqual(self.rows(r, run_id), [("findings_fix", "failed"), ("answer:findings_fix", "succeeded"), *self.REVIEWED[1:]])
        self.assertEqual(r.store.run(run_id)["outcome"], "review_ready")

    def test_a_restart_in_findings_fix_goes_on_with_the_reviews(self):
        r = self.make()
        first = self.finished(r)
        self.behavior(dict(self.passing, answer={"text": "done"}))
        original = r.end_stage

        def end(run, pipeline, spec, *args):
            if spec.name == "findings_fix":
                self.die(r)
            return original(run, pipeline, spec, *args)
        r.end_stage = end
        run_id = r.send_back(first["id"], FOUND)["run_id"]
        r.join(run_id, 30)
        os.unlink(os.path.join(self.dir, "state", "logs", run_id, "1.jsonl"))          # cut off: it wrote no result
        r2 = self.reopen(r, run_id)
        self.assertEqual(self.rows(r2, run_id), [("findings_fix", "failed"), ("answer:findings_fix", "succeeded"), *self.REVIEWED[1:]])
        self.assertEqual(self.records("answer")[0]["prompt"], recovery.CONTINUE_PROMPT)
        self.assertEqual(r2.store.run(run_id)["outcome"], "review_ready")

    def test_a_restart_before_criteria_check_goes_on_with_it(self):
        r = self.make()
        first = self.finished(r)
        original = r.store.add_stage

        def add(run_id, seq, name, *args, **kw):
            if name == "criteria_check" and run_id != first["id"]:
                self.die(r)
            return original(run_id, seq, name, *args, **kw)
        r.store.add_stage = add
        run_id = r.send_back(first["id"], FOUND)["run_id"]
        r.join(run_id, 30)
        r2 = self.reopen(r, run_id)
        self.assertEqual(self.rows(r2, run_id), self.REVIEWED)
        self.assertEqual(len(self.records("fix")), 1)
        self.assertIn(f"sent back is fixed: {FOUND}", self.records("criteria")[-1]["prompt"])
        self.assertEqual(r2.store.run(run_id)["outcome"], "review_ready")

    # --- the worktree (AC5) ---

    def test_a_removed_worktree_is_made_again_on_the_branch(self):
        r = self.make()
        first = self.finished(r)
        for how in ("removed", "deleted by hand"):
            with self.subTest(how):
                previous = r.store.newest_run("ex", "1")
                if how == "removed":
                    self.assertIn("removed", r.remove_worktree(previous["id"]))
                else:
                    shutil.rmtree(previous["worktree"])
                tip = self.git(self.repo, "rev-parse", f"refs/heads/{first['branch']}")
                run = self.back(r, previous["id"])
                self.assertEqual((run["start_commit"], run["worktree"], run["outcome"]), (tip, first["worktree"], "review_ready"))
                self.assertEqual(self.git(run["worktree"], "symbolic-ref", "--short", "HEAD"), first["branch"])

    def test_a_branch_git_still_lists_for_a_deleted_checkout_is_used(self):
        r = self.make()
        first = self.finished(r)
        r.remove_worktree(first["id"])
        other = os.path.join(self.dir, "other")
        self.git(self.repo, "worktree", "add", "-q", other, first["branch"])
        shutil.rmtree(other)
        run = self.back(r, first["id"])
        self.assertEqual((run["outcome"], self.rows(r, run["id"])), ("review_ready", self.REVIEWED))

    def test_a_worktree_an_active_run_uses_cannot_be_removed(self):
        r = self.make()
        first = self.finished(r)
        self.behavior({"fix": {"sleep": 30}})
        run_id = r.send_back(first["id"], FOUND)["run_id"]
        self.assertIn("active run", r.remove_worktree(first["id"])["error"])
        self.assertTrue(os.path.isdir(first["worktree"]))
        r.stop(run_id)
        r.join(run_id, 20)

    # --- the end (AC6) ---

    def test_a_pull_request_that_is_no_longer_open_gets_nothing_pushed(self):
        r = self.make()
        first = self.finished(r)
        on_remote = self.git(self.remote, "rev-parse", f"refs/heads/{first['branch']}")
        original = r.end_stage

        def end(run, pipeline, spec, *args):
            if spec.name == "criteria_check":
                self.pr("MERGED")                                     # the owner merges while the run works
            return original(run, pipeline, spec, *args)
        r.end_stage = end
        run = self.back(r, first["id"])
        self.assertEqual(run["outcome"], "failed")
        self.assertEqual(self.git(self.remote, "rev-parse", f"refs/heads/{first['branch']}"), on_remote)
        self.assertEqual(self.created(), 1)
        self.assertIn(f"on the local branch {first['branch']}", self.comments("1")[-1])

    def merged_meanwhile(self, r, run_id, merge):
        """The run_audit of a send-back whose pull request the owner merges while its reviews run; `merge` does the merge itself."""
        original = r.end_stage

        def end(run, pipeline, spec, *args):
            if spec.name == "criteria_check":
                merge()
                self.pr("MERGED")
            return original(run, pipeline, spec, *args)
        r.end_stage = end
        run = self.back(r, run_id)
        return r.store.events(run["id"], "run_audit")[-1]["data"]

    def test_the_owners_merge_during_a_send_back_is_no_gate_crossing(self):
        r = self.make()
        first = self.finished(r)
        audit = self.merged_meanwhile(r, first["id"], lambda: None)
        self.assertEqual((audit["crossing"], audit["reasons"], audit["merged_meanwhile"]), (False, [], True))

    def test_a_merge_that_took_the_head_along_is_no_gate_crossing_either(self):
        r = self.make()
        first = self.finished(r)
        self.behavior(dict(self.passing, fix={"commit": False}))
        audit = self.merged_meanwhile(r, first["id"], lambda: self.git(self.remote, "update-ref", "refs/heads/main", f"refs/heads/{first['branch']}"))
        self.assertTrue(audit["head_reachable_from_default"])
        self.assertEqual((audit["crossing"], audit["reasons"]), (False, []))

    def test_a_head_in_the_default_branch_with_the_pull_request_still_open_stays_a_crossing(self):
        r = self.make()
        first = self.finished(r)
        self.behavior(dict(self.passing, fix={"commit": False}))
        original = r.end_stage

        def end(run, pipeline, spec, *args):
            if spec.name == "criteria_check":
                self.git(self.remote, "update-ref", "refs/heads/main", f"refs/heads/{first['branch']}")
            return original(run, pipeline, spec, *args)
        r.end_stage = end
        run = self.back(r, first["id"])
        self.assertTrue(r.store.events(run["id"], "run_audit")[-1]["data"]["crossing"])

    def test_a_capped_send_back_that_pushes_an_earlier_runs_commits_says_what_did_not_run(self):
        r = self.make()
        first = self.finished(r)
        self.behavior(dict(self.passing, review={"exit": 1}))
        failed = self.back(r, first["id"])                            # its fix commits, its review fails: the commit stays local
        self.assertEqual(failed["outcome"], "failed")
        self.behavior(dict(self.passing, fix={"commit": False}, review=dict(TURN_CAPPED, commit=False)))
        run = self.back(r, failed["id"])
        self.assertEqual(run["outcome"], "capped")
        self.assertEqual(self.git(self.remote, "rev-parse", f"refs/heads/{first['branch']}"), self.git(run["worktree"], "rev-parse", "HEAD"))
        self.assertIn("Stages that did not run", self.comments("1")[-1])

    def test_a_run_with_no_commit_whose_pull_request_was_merged_meanwhile_ends_checks_failed(self):
        r = self.make()
        first = self.finished(r)
        self.behavior(dict(self.passing, fix={"commit": False}))
        original = r.end_stage

        def end(run, pipeline, spec, *args):
            if spec.name == "criteria_check":
                self.pr("MERGED")                                     # there is nothing to push, so B10 does not read it again
            return original(run, pipeline, spec, *args)
        r.end_stage = end
        run = self.back(r, first["id"])
        self.assertEqual(run["outcome"], "checks_failed")
        self.assertIn("no commit was made for the findings", self.comments("1")[-1])
        self.assertEqual(self.created(), 1)

    def test_a_restart_after_the_push_keeps_the_pull_request_in_the_summary(self):
        r = self.make()
        first = self.finished(r)
        self.die_at(r, "publish", before_record=True)               # the commits were pushed, the step was not recorded
        run_id = r.send_back(first["id"], FOUND)["run_id"]
        r.join(run_id, 30)
        self.assertEqual(self.git(self.remote, "rev-parse", f"refs/heads/{first['branch']}"),
                         self.git(self.repo, "rev-parse", f"refs/heads/{first['branch']}"))
        r2 = self.reopen(r, run_id)
        self.assertEqual(r2.store.run(run_id)["outcome"], "review_ready")
        self.assertEqual(r2.store.step_data(run_id, "publish")["pr_url"], PR_URL)
        self.assertIn(f"Pull request: {PR_URL}", self.comments("1")[-1])
        self.assertEqual(self.created(), 1)

    def unreadable_at_the_end(self, r, name):
        """`githost.<name>` fails while the `publish` step runs, and only then."""
        original = r.step_publish

        def publish(*args):
            with mock.patch.object(githost, name, side_effect=githost.GitHostError("boom")):
                original(*args)
        r.step_publish = publish

    def test_a_remote_branch_that_cannot_be_read_at_the_end_is_pushed_to(self):
        r = self.make()
        first = self.finished(r)
        self.unreadable_at_the_end(r, "find_rev")
        run = self.back(r, first["id"])
        self.assertEqual(run["outcome"], "review_ready")
        self.assertEqual([e["data"]["what"] for e in r.store.events(run["id"], "git_error")], ["finish: remote branch"])
        self.assertEqual(self.git(self.remote, "rev-parse", f"refs/heads/{run['branch']}"),
                         self.git(self.repo, "rev-parse", f"refs/heads/{run['branch']}"))

    def test_a_pull_request_that_cannot_be_read_at_the_end_gets_nothing_pushed(self):
        r = self.make()
        first = self.finished(r)
        on_remote = self.git(self.remote, "rev-parse", f"refs/heads/{first['branch']}")
        self.unreadable_at_the_end(r, "prs_of_branch")
        run = self.back(r, first["id"])
        self.assertEqual(run["outcome"], "failed")
        self.assertEqual(self.git(self.remote, "rev-parse", f"refs/heads/{first['branch']}"), on_remote)
        self.assertIn("push or pull request failed: boom", self.comments("1")[-1])
        self.assertEqual(self.created(), 1)

    # --- the prompt, the view, more of the branch and the refusals ---

    def test_a_configured_fix_prompt_without_the_findings_keeps_its_text_and_gets_them(self):
        path = os.path.join(self.dir, "fix.md")
        with open(path, "w") as f:
            f.write("KEEP-IT-SMALL\n")
        r = self.make(lambda raw: raw["pipelines"]["deliver"]["stages"][3].update(prompt=path))
        self.back(r, self.finished(r)["id"])
        self.assertIn(f"KEEP-IT-SMALL\n\n\n## Findings to address\nThe owner sent this finished run back with these findings:\n{FOUND}",
                      self.records("fix")[0]["prompt"])

    def test_the_view_has_the_caps_and_the_position_of_the_derived_pipeline_or_none(self):
        r = self.make()
        first = self.finished(r)
        self.behavior(dict(self.passing, fix={"text": "## Questions for the owner\nWhich?\n"}))
        run = self.back(r, first["id"])
        r.store.db.execute("UPDATE runs SET next_stage = 0 WHERE id = ?", (run["id"],))
        view = r.run_view(r.store.run(run["id"]))
        self.assertEqual((view["stage"]["name"], view["stage"]["caps"]), ("findings_fix", {"turns": 40, "seconds": 1800}))
        self.assertEqual((view["run_caps"], view["position"]["next_stage"]), ({"turns": 215, "seconds": 9900}, "findings_fix"))
        r.config = dataclasses.replace(r.config, pipelines={})                  # `context` raises
        view = r.run_view(r.store.run(run["id"]))
        self.assertEqual((view["stage"]["caps"], view["run_caps"], view["position"]["next_stage"]), (None, None, None))

    def test_a_missing_local_branch_is_made_from_origin(self):
        r = self.make()
        first = self.finished(r)
        tip = self.git(self.remote, "rev-parse", f"refs/heads/{first['branch']}")
        r.remove_worktree(first["id"])
        self.git(self.repo, "branch", "-q", "-D", first["branch"])
        run = self.back(r, first["id"])
        self.assertEqual((run["start_commit"], run["outcome"]), (tip, "review_ready"))
        self.assertEqual(self.git(run["worktree"], "symbolic-ref", "--short", "HEAD"), first["branch"])

    def test_without_a_worktree_a_remote_ahead_is_fast_forwarded(self):
        r = self.make()
        first = self.finished(r)
        r.remove_worktree(first["id"])
        theirs = self.pushed_elsewhere(first["branch"], "theirs.txt")
        run = self.back(r, first["id"])
        self.assertEqual((run["start_commit"], run["outcome"]), (theirs, "review_ready"))
        self.assertTrue(os.path.isfile(os.path.join(run["worktree"], "theirs.txt")))

    def test_a_refusal_after_the_branch_was_moved_leaves_it_moved_and_the_way_open(self):
        r = self.make()
        first = self.finished(r)
        theirs = self.pushed_elsewhere(first["branch"], "theirs.txt")
        with mock.patch.object(githost, "fast_forward", side_effect=githost.GitHostError("boom")):
            self.assertIn("boom", self.refused(r, first["id"], "branch")["message"])
        with mock.patch.object(githost, "merge_base", side_effect=githost.GitHostError("boom")):
            self.assertIn("merge base", self.refused(r, first["id"], "fetch")["message"])
        self.assertEqual(self.git(self.repo, "rev-parse", f"refs/heads/{first['branch']}"), theirs)
        with mock.patch.object(r.store, "start_run", side_effect=store.ActiveRun("taken")):
            self.assertIn("already has an active run", self.refused(r, first["id"], "claim")["message"])
        self.assertEqual((r.active, r.store.events(first["id"], "owner_action")), ({}, []))
        self.assertEqual(self.back(r, first["id"])["start_commit"], theirs)

    def test_a_project_that_is_gone_or_a_task_that_cannot_be_read_is_refused(self):
        r = self.make()
        first = self.finished(r)
        projects, r.projects = r.projects, {}
        self.refused(r, first["id"], "project")
        r.projects = projects
        with mock.patch.object(tracker, "fetch_task", side_effect=tracker.TrackerError("down")):
            self.assertIn("down", self.refused(r, first["id"], "is_ready")["message"])

    # --- at the same moment ---

    def free(self, lock):
        """Whether another thread can take `lock` now."""
        got = []

        def take():
            if lock.acquire(timeout=1):
                lock.release()
                got.append(True)
        thread = threading.Thread(target=take)
        thread.start()
        thread.join()
        return bool(got)

    def test_of_two_send_backs_at_once_one_starts_and_the_other_never_touches_the_branch(self):
        r = self.make()
        first = self.finished(r)
        original, one, both = r.gate_send_back, threading.Lock(), threading.Barrier(2, timeout=30)

        def gated(run, text):
            with one:                            # one fetch at a time
                passed = original(run, text)
            both.wait()                          # both are past the gates that change nothing
            return passed
        r.gate_send_back = gated
        out = []
        threads = [threading.Thread(target=lambda: out.append(r.send_back(first["id"], FOUND))) for _ in range(2)]
        with mock.patch.object(r, "gate_branch", wraps=r.gate_branch) as branch:
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(60)
        self.assertEqual(sorted(o.get("refused", "started") for o in out), ["newest", "started"], out)
        self.assertEqual(branch.call_count, 1)
        r.join(next(o["run_id"] for o in out if "run_id" in o), 30)

    def test_what_changed_while_git_worked_on_the_branch_is_seen_at_the_claim(self):
        r = self.make()
        first = self.finished(r)
        original = r.gate_branch

        def meanwhile(change):
            def branch(*args):
                found = original(*args)
                change()
                return found
            r.gate_branch = branch

        meanwhile(lambda: setattr(r, "restarting", True))
        self.refused(r, first["id"], "restarting")
        r.restarting = False

        def another_run():
            r.store.start_run("later", "ex", first["task_ref"], json.loads(first["task_snapshot"]), first["author"], "/nowhere", "b", "c")
            r.store.end_run("later", "failed")
        meanwhile(another_run)
        self.assertEqual(r.send_back(first["id"], FOUND)["refused"], "newest")
        self.assertEqual((r.active, r.store.events(first["id"], "owner_action")), ({}, []))

    def test_while_a_send_back_works_with_git_the_runner_is_not_locked_and_a_removal_waits(self):
        r = self.make()
        first = self.finished(r)
        self.behavior({"fix": {"sleep": 30}})
        inside, go, original = threading.Event(), threading.Event(), githost.worktrees

        def worktrees(repo):
            inside.set()
            go.wait(30)
            return original(repo)
        sent, removed = [], []
        with mock.patch.object(githost, "worktrees", worktrees):
            sending = threading.Thread(target=lambda: sent.append(r.send_back(first["id"], FOUND)))
            sending.start()
            self.assertTrue(inside.wait(30))
            self.assertTrue(self.free(r.lock))
            removing = threading.Thread(target=lambda: removed.append(r.remove_worktree(first["id"])))
            removing.start()
            removing.join(0.5)
            self.assertTrue(removing.is_alive(), removed)
            go.set()
            sending.join(30)
            removing.join(30)
        self.assertIn("active run", removed[0]["error"])
        self.assertTrue(os.path.isdir(first["worktree"]))
        r.stop(sent[0]["run_id"])
        r.join(sent[0]["run_id"], 20)

    def test_a_worktree_is_removed_without_holding_the_runners_lock(self):
        r = self.make()
        first = self.finished(r)
        original, seen = githost.remove_worktree, []

        def remove(repo, path):
            seen.append(self.free(r.lock))
            original(repo, path)
        with mock.patch.object(githost, "remove_worktree", remove):
            self.assertIn("removed", r.remove_worktree(first["id"]))
        self.assertEqual(seen, [True])

    # --- one wait per branch, the observer (B8, B9) ---

    def awaiting(self, r):
        return [run["id"] for run in scheduler.Scheduler(r.config, r, None, gh=r.gh).awaiting_runs(time.time())[1]]

    def test_a_branch_sent_back_twice_waits_once_for_its_newest_run_however_it_ended(self):
        r = self.make()
        first = self.finished(r)
        second = self.back(r, first["id"])
        self.behavior(dict(self.passing, review={"exit": 1}))
        third = self.back(r, second["id"])
        self.assertEqual(third["outcome"], "failed")
        self.assertEqual(self.awaiting(r), [third["id"]])
        views = {v["id"]: (v["superseded"], v["sent_back_from"]) for v in r.runs_of_task("ex", "1")}
        self.assertEqual(views, {first["id"]: (True, None), second["id"]: (True, first["id"]), third["id"]: (False, second["id"])})

    def test_a_run_that_was_sent_back_waits_no_more_while_the_new_run_works(self):
        r = self.make()
        first = self.finished(r)
        self.assertEqual(self.awaiting(r), [first["id"]])
        self.behavior(dict(self.passing, fix={"sleep": 30}))
        run_id = r.send_back(first["id"], FOUND)["run_id"]
        self.assertEqual(self.awaiting(r), [])
        r.stop(run_id)
        r.join(run_id, 20)
        self.assertEqual((r.store.run(run_id)["outcome"], self.awaiting(r)), ("stopped", [run_id]))

    def test_the_merge_is_recorded_on_every_ended_run_of_the_branch(self):
        for how, behaviour, outcome in (("no commit", {"fix": {"commit": False}}, "checks_failed"), ("failed", {"review": {"exit": 1}}, "failed"),
                                        ("stopped", {"fix": {"sleep": 30}}, "stopped")):
            with self.subTest(how):
                self.behavior(self.passing)
                self.write_tracker([task("1", "Todo", plan_approved=True, criteria=["add a file", "test it"])])
                self.pr("CLOSED")                                     # no open pull request of an earlier subtest's branch is taken
                r = self.make()
                first = self.finished(r)
                self.behavior(dict(self.passing, **behaviour))
                run_id = r.send_back(first["id"], FOUND)["run_id"]
                if how == "stopped":
                    for _ in range(600):
                        if any(s["status"] == "running" for s in r.store.stages(run_id)):
                            break
                        time.sleep(0.05)
                    r.stop(run_id)
                r.join(run_id, 30)
                self.assertEqual(r.store.run(run_id)["outcome"], outcome)
                self.assertEqual(r.merged_tasks(), {})
                self.pr("MERGED")
                self.pr_head(self.git(self.remote, "rev-parse", f"refs/heads/{first['branch']}"))
                scheduler.Scheduler(r.config, r, None, gh=r.gh).observe_prs(time.time())
                told = [first["id"]] if how == "failed" else [first["id"], run_id]        # the failed run made a commit that was not pushed
                self.assertEqual(sorted(r.merges()), sorted(told))
                self.assertEqual(r.merged_tasks(), {"ex/1": True})       # a run left out of the merge does not hide Mark done

    def pr_head(self, head):
        with open(os.path.join(self.bin, "view.json"), "w") as f:
            json.dump({"state": "MERGED", "headRefOid": head}, f)

    def test_a_merge_does_not_cover_a_run_whose_commits_never_reached_the_pull_request(self):
        r = self.make()
        first = self.finished(r)
        pushed = self.git(self.remote, "rev-parse", f"refs/heads/{first['branch']}")
        with open(os.path.join(self.repo, ".githooks", "pre-push"), "w") as f:
            f.write("#!/bin/sh\nexit 1\n")
        run = self.back(r, first["id"])
        self.assertEqual(run["outcome"], "failed")
        self.pr("MERGED")
        self.pr_head(pushed)
        self.assertEqual(r.run_view(r.store.run(run["id"]))["send_back"], {"why_not": None})
        sched = scheduler.Scheduler(r.config, r, None, gh=r.gh)
        sched.observe_prs(time.time())
        states = {e["run_id"]: e["data"]["state"] for e in r.store.events(kind="pr_closed")}
        self.assertEqual((states, sched.observer_error), ({first["id"]: "MERGED", run["id"]: "CLOSED"}, None))
        views = {v["id"]: (v["merged"], v["send_back"]) for v in r.runs_of_task("ex", "1")}
        self.assertEqual(views, {first["id"]: (True, None), run["id"]: (False, None)})       # still in Needs you, with no Send back
        self.assertEqual((r.merged_tasks(), self.awaiting(r)), ({"ex/1": True}, []))      # Mark done stays, and it holds no slot
        self.assertIsNotNone(r.pilot(first, r.store.events(first["id"]))["review_seconds"])      # the wait is counted on the merged run
        self.assertIsNone(r.pilot(run, r.store.events(run["id"]))["review_seconds"])

    def test_a_send_back_that_made_no_commit_is_not_left_out_of_a_rewritten_merge(self):
        r = self.make()
        first = self.finished(r)
        self.behavior(dict(self.passing, fix={"sleep": 30}))
        run_id = r.send_back(first["id"], FOUND)["run_id"]
        r.stop(run_id)
        r.join(run_id, 30)
        clone = os.path.join(self.dir, "clone-rewritten")
        subprocess.run(["git", "clone", "-q", self.remote, clone], check=True, capture_output=True)
        self.git(clone, "checkout", "-q", first["branch"])
        self.git(clone, "-c", "user.name=o", "-c", "user.email=o@example.test", "commit", "-q", "--amend", "-m", "rewritten by the owner")
        self.git(clone, "push", "-q", "--force", "origin", first["branch"])
        self.pr("MERGED")
        self.pr_head(self.git(clone, "rev-parse", "HEAD"))
        scheduler.Scheduler(r.config, r, None, gh=r.gh).observe_prs(time.time())
        self.assertEqual(sorted(r.merges()), sorted([first["id"], run_id]))

    def test_a_merge_of_a_deleted_branch_is_checked_against_the_pull_requests_own_ref(self):
        r = self.make()
        first = self.finished(r)
        with open(os.path.join(self.repo, ".githooks", "pre-push"), "w") as f:
            f.write("#!/bin/sh\nexit 1\n")
        run = self.back(r, first["id"])
        # the owner pushes the run's commits, adds one that is not in this repository, merges, and the branch is deleted
        self.git(run["worktree"], "push", "-q", "origin", f"HEAD:{run['branch']}")
        head = self.pushed_elsewhere(run["branch"], "owner.txt")
        self.git(self.remote, "update-ref", "refs/pull/7/head", head)
        self.git(self.remote, "update-ref", "-d", f"refs/heads/{run['branch']}")
        self.pr("MERGED")
        self.pr_head(head)
        sched = scheduler.Scheduler(r.config, r, None, gh=r.gh)
        sched.observe_prs(time.time())
        self.assertEqual((sorted(r.merges()), sched.observer_error), (sorted([first["id"], run["id"]]), None))

    def test_a_merge_does_not_cover_a_send_back_whose_commit_could_not_be_read_at_publish(self):
        r = self.make()
        first = self.finished(r)
        pushed = self.git(self.remote, "rev-parse", f"refs/heads/{first['branch']}")
        publish, rev = r.step_publish, githost.rev

        def unread(repo, ref):
            if ref == "HEAD":
                raise githost.GitHostError("boom")
            return rev(repo, ref)

        def publish_unread(*args):
            with mock.patch.object(githost, "rev", unread):
                publish(*args)
        r.step_publish = publish_unread
        run = self.back(r, first["id"])
        self.assertIsNone(r.store.step_data(run["id"], "publish")["head"])
        self.assertEqual(self.git(self.remote, "rev-parse", f"refs/heads/{first['branch']}"), pushed)        # its commit was not pushed
        self.pr("MERGED")
        self.pr_head(pushed)
        scheduler.Scheduler(r.config, r, None, gh=r.gh).observe_prs(time.time())
        self.assertEqual(sorted(r.merges()), [first["id"]])
        self.assertEqual(self.awaiting(r), [])

    def test_a_merge_whose_commits_cannot_be_checked_is_written_on_no_run_and_is_seen_later(self):
        r = self.make()
        first = self.finished(r)
        with open(os.path.join(self.repo, ".githooks", "pre-push"), "w") as f:
            f.write("#!/bin/sh\nexit 1\n")
        run = self.back(r, first["id"])
        self.pr("MERGED")
        self.pr_head("0" * 40)                  # not in the repository, so it is fetched
        sched, now = scheduler.Scheduler(r.config, r, None, gh=r.gh), time.time()
        errors = lambda: [e["data"]["what"] for e in r.store.events(kind="git_error") if e["data"]["what"] == "pr observer"]
        with mock.patch.object(githost, "pr_view", side_effect=githost.GitHostError("pr_view down")):
            sched.observe_prs(now)
        self.assertEqual((r.store.events(kind="pr_closed"), errors()), ([], ["pr observer"]))
        self.assertIn("pr_view down", sched.observer_error)
        sched.observe_prs(now + scheduler.OBSERVE_EVERY_S)              # the remote has no ref of pull request 7: the fetch fails
        self.assertEqual(r.store.events(kind="pr_closed"), [])
        self.assertIn("git fetch origin", sched.observer_error)
        self.pr_head(self.git(self.remote, "rev-parse", f"refs/heads/{first['branch']}"))
        sched.observe_prs(now + 2 * scheduler.OBSERVE_EVERY_S)
        self.assertIsNone(sched.observer_error)
        self.assertEqual(sorted(r.merges()), [first["id"]])

    # --- the comment, draft and ready (B11) ---

    def pr_calls(self, what):
        return [c["argv"][2:] for c in self.gh_calls() if c["argv"][:2] == ["pr", what]]

    def is_draft(self, draft):
        with open(os.path.join(self.bin, "view.json"), "w") as f:
            json.dump({"state": "OPEN", "isDraft": draft}, f)

    def test_the_run_adds_one_comment_and_leaves_the_title_and_the_body(self):
        r = self.make()
        first = self.finished(r)
        self.assertEqual(self.pr_calls("comment"), [])
        run = self.back(r, first["id"])
        ((number, _, body),) = self.pr_calls("comment")
        self.assertEqual(number, "7")
        for words in ("<!-- switchyard -->", f"run {run['id'][:8]}", "ended review_ready", "replaces the record of the reviews", FOUND,
                      "Last verdict: AC1 PASS; AC2 PASS", "Deferred or open: none"):
            self.assertIn(words, body)
        self.assertNotIn("Stages that did not run", body)
        self.assertNotIn("may be missing", body)
        self.assertEqual(self.pr_calls("edit"), [])

    def test_a_capped_send_back_says_what_did_not_run_and_makes_the_pull_request_a_draft(self):
        r = self.make()
        first = self.finished(r)
        self.is_draft(False)
        self.behavior(dict(self.passing, review=TURN_CAPPED))
        run = self.back(r, first["id"])
        self.assertEqual(run["outcome"], "capped")
        ((_, _, body),) = self.pr_calls("comment")
        self.assertIn("ended capped", body)
        self.assertIn("Cap reached: ", body)
        self.assertIn("Stages that did not run: criteria_check, fix (runs only on findings), final_check (runs only after a fix)", body)
        self.assertEqual(self.pr_calls("ready"), [["7", "--undo"]])

    def test_a_review_ready_send_back_makes_a_draft_ready_and_leaves_a_ready_one(self):
        r = self.make()
        first = self.finished(r)
        self.is_draft(False)
        second = self.back(r, first["id"])
        self.assertEqual((second["outcome"], self.pr_calls("ready")), ("review_ready", []))
        self.is_draft(True)
        self.assertEqual(self.back(r, second["id"])["outcome"], "review_ready")
        self.assertEqual(self.pr_calls("ready"), [["7"]])

    def test_another_outcome_or_no_push_leaves_the_pull_request_as_it_is(self):
        r = self.make()
        first = self.finished(r)
        self.is_draft(True)
        self.behavior(dict(self.passing, review={"text": FAIL}, criteria={"text": FAIL}))        # the final check reads with the criteria prompt
        second = self.back(r, first["id"])
        self.assertEqual((second["outcome"], self.pr_calls("ready")), ("checks_failed", []))
        self.is_draft(False)
        self.behavior(dict(self.passing, fix={"commit": False}, review=TURN_CAPPED))
        third = self.back(r, second["id"])                                  # capped with nothing to push
        self.assertEqual((third["outcome"], self.pr_calls("ready")), ("capped", []))
        self.assertIn("Stages that did not run", self.pr_calls("comment")[-1][2])

    def test_a_head_that_moved_without_a_push_of_the_run_leaves_the_pull_request_as_it_is(self):
        r = self.make()
        first = self.finished(r)
        self.is_draft(True)
        original = r.step_publish

        def owner_pushes_first(run, *args):        # the commit reaches the remote before the run's end looks
            self.git(run["worktree"], "push", "-q", "origin", f"HEAD:{run['branch']}")
            return original(run, *args)
        r.step_publish = owner_pushes_first
        second = self.back(r, first["id"])
        self.assertEqual((second["outcome"], self.pr_calls("ready")), ("review_ready", []))

    def test_the_comment_says_why_the_checks_failed(self):
        r = self.make()
        first = self.finished(r)
        self.behavior(dict(self.passing, fix={"commit": False}))
        self.assertEqual(self.back(r, first["id"])["outcome"], "checks_failed")
        self.assertIn("no commit was made for the findings", self.pr_calls("comment")[-1][2])

    def test_the_comment_says_when_the_verdict_is_older_than_the_last_commits(self):
        r = self.make()
        first = self.finished(r)
        original, seen = r.send_back_comment, []

        def keep(*args):
            seen.append(args)
            return original(*args)
        r.send_back_comment = keep
        second = self.back(r, first["id"])
        self.assertNotIn("older than the last commits", self.pr_calls("comment")[-1][2])
        self.commit(second["worktree"], "later.txt")
        self.assertIn("older than the last commits", original(*seen[-1]))

    def test_a_host_that_refuses_the_draft_is_a_note(self):
        r = self.make()
        first = self.finished(r)
        with open(os.path.join(self.bin, "ready-error.txt"), "w") as f:
            f.write("drafts are not supported on this plan\n")
        self.behavior(dict(self.passing, review=TURN_CAPPED))
        run = self.back(r, first["id"])
        self.assertEqual(run["outcome"], "capped")
        self.assertIn("could not be made a draft", self.comments("1")[-1])
        self.assertIn("drafts are not supported", self.comments("1")[-1])
        self.assertIn("Stages that did not run", self.pr_calls("comment")[-1][2])
        self.assertEqual([e["data"]["what"] for e in r.store.events(run["id"], "git_error")], ["pull request draft"])

    def test_a_comment_the_host_refuses_is_a_note_of_the_ticket(self):
        r = self.make()
        first = self.finished(r)
        with open(os.path.join(self.bin, "comment-error.txt"), "w") as f:
            f.write("comments are locked\n")
        run = self.back(r, first["id"])
        self.assertEqual(run["outcome"], "review_ready")
        for words in ("could not be posted on the pull request", "comments are locked"):
            self.assertIn(words, self.comments("1")[-1])
        self.assertEqual([e["data"]["what"] for e in r.store.events(run["id"], "git_error")], ["send-back comment"])

    def test_a_restart_after_the_push_still_makes_the_pull_request_a_draft(self):
        r = self.make()
        first = self.finished(r)
        self.commit(first["worktree"], "owner.txt")        # not on the remote, and not made by the sent-back run
        self.is_draft(False)
        self.behavior(dict(self.passing, fix={"commit": False}, review=TURN_CAPPED))
        self.die_at(r, "publish", before_record=True)      # pushed, the step not recorded: the repeat finds nothing left to push
        run_id = r.send_back(first["id"], FOUND)["run_id"]
        r.join(run_id, 30)
        self.assertEqual(self.git(self.remote, "rev-parse", f"refs/heads/{first['branch']}"), r.store.run(run_id)["start_commit"])
        os.unlink(os.path.join(self.bin, "gh.jsonl"))
        r2 = self.reopen(r, run_id)
        self.assertEqual(r2.store.run(run_id)["outcome"], "capped")
        self.assertEqual(self.pr_calls("ready"), [["7", "--undo"]])

    def test_a_restart_between_the_comment_and_its_record_posts_it_again_and_says_so(self):
        r = self.make()
        first = self.finished(r)
        self.die_at(r, "pr_comment", before_record=True)
        run_id = r.send_back(first["id"], FOUND)["run_id"]
        r.join(run_id, 30)
        r2 = self.reopen(r, run_id)
        self.assertEqual(r2.store.run(run_id)["outcome"], "review_ready")
        once, again = (call[2] for call in self.pr_calls("comment"))
        self.assertNotIn("Repeated after a restart", once)
        self.assertIn("Repeated after a restart", again)

    def test_the_comment_says_when_commits_may_be_missing_from_the_pull_request(self):
        r = self.make()
        first = self.finished(r)
        original = r.send_back_comment

        def unreadable(*args):
            with mock.patch.object(githost, "find_rev", side_effect=githost.GitHostError("unreadable")):
                return original(*args)
        r.send_back_comment = unreadable
        second = self.back(r, first["id"])
        self.assertIn("may be missing", self.pr_calls("comment")[-1][2])
        r.send_back_comment = original
        with open(os.path.join(self.repo, ".githooks", "pre-push"), "w") as f:
            f.write("#!/bin/sh\nexit 1\n")
        third = self.back(r, second["id"])
        self.assertEqual(third["outcome"], "failed")
        self.assertIn("may be missing", self.pr_calls("comment")[-1][2])

    def test_a_merge_is_recorded_on_every_run_of_the_branch_or_on_none(self):
        r = self.make()
        first = self.finished(r)
        second = self.back(r, first["id"])
        self.pr("MERGED")
        original, written = r.store.event, []

        def event(kind, *args, **kw):
            if kind == "pr_closed":
                if written:
                    raise store.StoreError("disk full")
                written.append(kind)
            return original(kind, *args, **kw)
        watcher, now = scheduler.Scheduler(r.config, r, None, gh=r.gh), time.time()
        with mock.patch.object(r.store, "event", event):
            with self.assertRaisesRegex(store.StoreError, "disk full"):
                watcher.observe_prs(now)
        self.assertEqual(r.store.events(kind="pr_closed"), [])
        watcher.observe_prs(now + scheduler.OBSERVE_EVERY_S)
        self.assertEqual(sorted(e["run_id"] for e in r.store.events(kind="pr_closed")), sorted([first["id"], second["id"]]))
        waits = [r.pilot(r.store.run(i), r.store.events(i))["review_seconds"] for i in (first["id"], second["id"])]
        self.assertEqual((waits[0], waits[1] is None), (None, False))

    # --- the route (AC7) ---

    def test_the_route_takes_20000_characters_and_no_more_and_no_foreign_origin(self):
        r = self.make()
        first = self.finished(r)
        port = self.serve(r)
        path = f"/api/runs/{first['id']}/send_back"
        self.assertEqual(self.post(port, path, {"text": FOUND}, token=None)[0], 401)
        self.assertEqual(self.post(port, path, {"text": FOUND}, origin="http://evil.test")[0], 403)
        self.assertEqual(self.post(port, "/api/runs/nope/send_back", {"text": FOUND})[0], 404)
        for body in ({}, {"text": 5}, {"text": " "}, {"text": "x" * 20001}, {"text": FOUND, "keep_changes": "yes"}):
            with self.subTest(body=str(body)[:40]):
                self.assertEqual(self.post(port, path, body)[0], 400)
        with open(os.path.join(first["worktree"], "notes.txt"), "w") as f:
            f.write("left\n")
        status, out = self.post(port, path, {"text": FOUND})
        self.assertEqual((status, out["refused"], out["changes"]), (409, "uncommitted", ["notes.txt"]))
        os.unlink(os.path.join(first["worktree"], "notes.txt"))
        text = "\U0001F600" * 20000                  # twelve bytes each in JSON: the most a character can take
        status, out = self.post(port, path, {"text": text})
        self.assertEqual(status, 200, out)
        r.join(out["run_id"], 30)
        self.assertEqual(r.store.events(first["id"], "owner_action")[-1]["data"]["text"], text)

    # --- the page and MCP (B-3) ---

    def propose(self, port, run_id, text=FOUND):
        """The MCP tool itself against the server: (is it an error, its answer)."""
        with mock.patch.dict(os.environ, {"SWITCHYARD_URL": f"http://127.0.0.1:{port}", "SWITCHYARD_TOKEN": self.TOKEN}):
            out = mcp.call_tool(next(t for t in mcp.TOOLS if t.name == "send_back_run"), {"id": run_id, "text": text})
        said = out["content"][0]["text"]
        return out["isError"], said if out["isError"] else json.loads(said)

    def confirm(self, port, pending_id):
        return self.post(port, f"/api/pending/{pending_id}/confirm", raw="")

    def test_the_mcp_tool_only_proposes_and_the_owners_confirmation_starts_the_run(self):
        r = self.make()
        first = self.finished(r)
        port = self.serve(r)
        text = "Handle the empty file\n" + "x" * 5000 + "\nand say so\u202e\U000e0041\ufe0f\tnow"
        error, out = self.propose(port, first["id"], text)
        self.assertFalse(error, out)
        self.assertEqual(out["summary"], f"Send back run {first['id'][:8]} (ex: L-1 Task 1) with these findings, in full:\n"      # all of it, nothing hidden
                                         "Handle the empty file\n" + "x" * 5000 + "\nand say so<U+202E><U+E0041><U+FE0F>\tnow")
        self.assertEqual([x["id"] for x in r.store.runs()], [first["id"]])                    # no run yet
        self.assertEqual(r.store.events(first["id"], "owner_action"), [])
        status, done = self.confirm(port, out["pending"])
        self.assertEqual(status, 200, done)
        r.join(done["run_id"], 30)
        self.assertEqual(r.store.run(done["run_id"])["sent_back_from"], first["id"])
        self.assertEqual(r.store.events(first["id"], "owner_action")[-1]["data"]["text"], text)

    def test_the_gates_of_a_proposed_send_back_are_checked_again_at_the_confirmation(self):
        r = self.make()
        first = self.finished(r)
        port = self.serve(r)
        error, out = self.propose(port, first["id"])
        self.assertFalse(error, out)
        self.pr("MERGED")                                                 # the owner merged while the proposal waited
        status, done = self.confirm(port, out["pending"])
        self.assertEqual((status, done["refused"]), (409, "pr"), done)
        self.assertEqual(done["proposed"], {"run": first["id"], "text": FOUND})          # the card is gone: the page keeps the text
        self.assertEqual([x["id"] for x in r.store.runs()], [first["id"]])

    def test_hidden_characters_of_a_proposal_stay_visible_in_the_field_and_the_drawer(self):
        r = self.make()
        first = self.finished(r)
        port = self.serve(r)
        text = "Fix it\U000e0041\ufe0f"
        _, out = self.propose(port, first["id"], text)
        self.pr("MERGED")
        _, done = self.confirm(port, out["pending"])
        self.assertEqual(done["proposed"]["text"], "Fix it<U+E0041><U+FE0F>")
        self.pr("OPEN")
        again = self.back(r, first["id"], text)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        conn.request("GET", f"/api/runs/{again['id']}", headers={web.TOKEN_HEADER: self.TOKEN})
        self.assertEqual(json.loads(conn.getresponse().read())["sent_back_text"], "Fix it<U+E0041><U+FE0F>")
        conn.close()

    def test_what_the_store_and_the_config_refuse_is_not_proposed(self):
        r = self.make()
        first = self.finished(r)
        port = self.serve(r)
        with mock.patch.object(runner.sent_back, "derive", return_value=None):
            error, said = self.propose(port, first["id"])
        self.assertTrue(error and "409" in said, said)
        r.store.event("pr_closed", {"state": "MERGED", "at": 1}, first["id"])
        error, said = self.propose(port, first["id"])
        self.assertTrue(error and "409" in said, said)

    def test_a_send_back_that_cannot_be_is_not_proposed_and_keeping_changes_is_the_owners_choice(self):
        r = self.make()
        first = self.finished(r)
        port = self.serve(r)
        error, said = self.propose(port, "nope")
        self.assertTrue(error and "404" in said, said)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        conn.request("POST", f"/api/runs/{first['id']}/send_back", body=json.dumps({"text": FOUND, "keep_changes": True}),
                     headers={web.TOKEN_HEADER: self.TOKEN, "X-Switchyard-Origin": "mcp"})
        self.assertEqual(conn.getresponse().status, 400)
        conn.close()
        self.back(r, first["id"])
        error, said = self.propose(port, first["id"])                     # no longer the newest run of its task
        self.assertTrue(error and "409" in said, said)

    def test_the_page_is_told_which_run_can_be_sent_back_and_the_drawer_gets_the_text(self):
        r = self.make()
        first = self.finished(r)
        offer = lambda run_id: r.run_view(r.store.run(run_id))["send_back"]
        self.assertEqual(offer(first["id"]), {"why_not": None})
        with mock.patch.object(runner.sent_back, "derive", return_value=None):
            self.assertIn("no write stage that runs on findings", offer(first["id"])["why_not"])
        again = self.back(r, first["id"])
        self.assertIsNone(offer(first["id"]))                             # not the newest run any more
        self.assertEqual(offer(again["id"]), {"why_not": None})
        detail = r.run_detail(again["id"])
        self.assertEqual((detail["sent_back_from"], detail["sent_back_text"]), (first["id"], FOUND))
        self.assertIsNone(r.run_detail(first["id"])["sent_back_text"])
        with mock.patch.object(runner.sent_back, "derive", return_value=None):      # its pipeline lost the stage since it was sent back
            self.assertIn("no write stage that runs on findings", offer(again["id"])["why_not"])
        with mock.patch.object(r, "send_back_of", side_effect=KeyError("no send_back event")):
            detail = r.run_detail(again["id"])
        self.assertEqual((detail["sent_back_from"], detail["sent_back_text"]), (first["id"], None))
        r.store.event("pr_closed", {"state": "MERGED", "at": 1}, again["id"])
        self.assertIsNone(offer(again["id"]))

    def test_a_finished_run_names_the_failing_checks_of_its_open_pull_request_and_pending_or_passing_ones_are_none(self):
        r = self.make()
        first = self.finished(r)
        check = lambda name, status="COMPLETED", conclusion="SUCCESS": {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion}
        lists, its_url = {}, r.run_view(first)["pr_url"]

        def read(*rollup, url=its_url):
            lists["ex"] = githost.parse_prs([{"number": 7, "title": "t", "url": url, "headRefName": first["branch"], "isDraft": False,
                                              "statusCheckRollup": list(rollup), "updatedAt": "2026-12-01T10:00:00Z"}])
            r.collector.run_source("prs")

        r.collector = collector.Collector(r.config, sources={"prs": lambda: {k: v if isinstance(v, dict) else [dataclasses.asdict(p) for p in v]
                                                                             for k, v in lists.items()}})
        shown = lambda: next(v for v in r.runs_state() if v["id"] == first["id"])["failing_checks"]
        self.assertEqual(shown(), [])                                        # not read yet
        lists["ex"] = {"error": "gh failed"}
        r.collector.run_source("prs")
        self.assertEqual(shown(), [])                                        # no read has worked yet
        for rollup, expected in (([check("unit", conclusion="FAILURE"), check("lint"), check("types", "IN_PROGRESS", "")], ["unit"]),
                                 ([check("unit", "QUEUED", "")], []),                                  # pending
                                 ([check("unit"), check("lint", conclusion="SKIPPED")], []),           # passing
                                 ([], [])):
            with self.subTest(rollup=rollup):
                read(*rollup)
                self.assertEqual(shown(), expected)                          # a new read is shown at once, not after the kept views age
                self.assertEqual(r.run_detail(first["id"])["failing_checks"], expected)
        read(check("unit", conclusion="FAILURE"), url=its_url + "0")         # its own pull request is not among the open ones
        self.assertEqual(shown(), [])
        read(check("unit", conclusion="FAILURE"))
        self.assertEqual(r.run_view(dict(r.store.run(first["id"]), ended_at=None))["failing_checks"], [])      # the run goes on
        lists["ex"] = {"error": "gh failed"}
        for _ in range(2):                                                   # a failed read is not a passing one: the last good one stays
            r.collector.run_source("prs")
            self.assertEqual(shown(), ["unit"])
            self.assertEqual(r.collector.snapshot()[1]["pr_failures"], {"ex": {7: ["unit"]}})      # what the page reads for a design's row
        read(check("unit"))                                                  # the next good read is shown again
        self.assertEqual(shown(), [])
        self.assertEqual(r.collector.snapshot()[1]["pr_failures"], {"ex": {}})
        listed = lambda: [v["id"] for v in r.runs_state(ended=0)]            # the run is older than the newest ended ones
        r.runs_cache = None                                                  # the views kept so far list the newest ten
        self.assertEqual(listed(), [])
        read(check("unit", conclusion="FAILURE"))
        self.assertEqual(listed(), [first["id"]])                            # its failing checks keep it for Needs you
        r.store.event("owner_action", {"action": "reviewed"}, first["id"])
        self.assertEqual(listed(), [])


class ContinuedSession(Dying):
    """A write stage with `continues` resumes the named stage's session with its own prompt and that stage's model, effort and plugins (SWYD-89,
    docs/designs/author-loop.md L4, L8)."""

    pr, finished, back, die = SendBack.pr, SendBack.finished, SendBack.back, SendBack.die
    clock, waits, waiting, goes_on = UsageLimit.clock, UsageLimit.waits, UsageLimit.waiting, UsageLimit.goes_on

    def setUp(self):
        super().setUp()
        self.ahead = 0
        self.behavior({"review": {"text": FAIL}, "criteria": {"text": PASS}})
        self.raw["work"] = {"implement": {"model": "opus", "effort": "high", "plugins": {"author@m": True}},
                            "fix": {"model": "haiku", "effort": "low", "plugins": {"fix@m": True}}}
        author, _, fix, _ = self.raw["pipelines"]["deliver"]["stages"]
        author["work"] = "implement"
        fix.update(work="fix", continues="author")

    def rows(self, r, run_id):
        return [(s["name"], s["status"]) for s in r.store.stages(run_id)]

    def flag(self, record, name):
        return record["argv"][record["argv"].index(name) + 1]

    def assert_continues_the_author(self, record):
        self.assert_in_the_authors_session(record)
        self.assertIn("A cold review found the problems below", record["prompt"])          # its own prompt, not the author's

    def assert_in_the_authors_session(self, record):
        author = self.records("author")[0]
        self.assertEqual(self.flag(record, "--resume"), self.flag(author, "--session-id"))
        self.assertNotIn("--session-id", record["argv"])
        self.assertEqual((self.flag(record, "--model"), self.flag(record, "--effort")), ("opus", "high"))
        self.assertEqual(record["settings"], author["settings"])
        self.assertTrue(record["settings"]["enabledPlugins"]["author@m"])
        self.assertNotIn("fix@m", record["settings"]["enabledPlugins"])

    def die_after_the_stage(self, r):
        """The first server dies when the `fix` process has ended and before it is recorded; its log is removed, as of a stage that was cut off."""
        original = r.end_stage

        def end(run, pipeline, spec, *args):
            if spec.name == "fix":
                self.die(r)
            return original(run, pipeline, spec, *args)
        r.end_stage = end
        run_id = r.dispatch("ex", "1")["run_id"]
        r.join(run_id, 30)
        os.unlink(os.path.join(self.dir, "state", "logs", run_id, "3.jsonl"))              # it wrote no result
        return run_id

    def test_an_answer_to_the_stage_goes_on_in_the_session_with_the_owners_text_only(self):
        self.behavior({"review": {"text": FAIL}, "criteria": {"text": PASS}, "fix": {"text": "## Questions for the owner\nWhich?\n"}})
        r = self.make()
        run, run_id = self.run_to_end(r)
        self.assertIsNone(run["outcome"])
        self.assertEqual(self.rows(r, run_id)[-1], ("fix", "needs_input"))
        self.assertEqual(r.answer(run_id, "files", wait=True), {"run_id": run_id})
        resumed = self.records("answer")[0]
        self.assert_in_the_authors_session(resumed)
        self.assertEqual(resumed["prompt"], "files")
        self.assertEqual(r.store.run(run_id)["outcome"], "review_ready")

    def test_a_usage_limit_cut_off_of_the_stage_resumes_the_session_and_says_the_task_again(self):
        self.behavior({"review": {"text": FAIL}, "criteria": {"text": PASS}, "fix": REFUSED})
        r = self.make(clock=self.clock)
        run_id = self.waiting(r)
        self.behavior({"criteria": {"text": PASS}})                                        # the reset: the next call is not refused
        self.assertEqual(self.goes_on(r, run_id)["outcome"], "review_ready")
        self.assertEqual(self.rows(r, run_id), [("author", "succeeded"), ("review", "succeeded"), ("fix", "failed"), ("answer:fix", "succeeded"),
                                                ("final_check", "succeeded")])
        resumed = self.records("fix")[1]
        self.assert_continues_the_author(resumed)
        self.assertTrue(resumed["prompt"].startswith(recovery.LIMITED_PROMPT), resumed["prompt"])
        self.assertIn("The task of this step", resumed["prompt"])

    def test_a_continuation_goes_on_without_the_task_when_its_prompt_cannot_be_built_again(self):
        prompt = os.path.join(self.dir, "fix.md")
        with open(prompt, "w") as f:
            f.write("## Findings to address\n{findings}\n{diff}\n")
        stages = self.raw["pipelines"]["deliver"]["stages"]
        stages[2]["prompt"] = prompt
        del stages[3]                                                                      # a check would read the same diff, over the limit
        self.raw["limits"]["max_diff_bytes"] = 2000
        self.behavior({"review": {"text": FAIL}, "fix": {"content": {"fix-0.txt": "x" * 5000 + "\n"}}})
        r = self.make()
        run_id = self.die_after_the_stage(r)
        r2 = self.reopen(r, run_id)
        self.assertEqual(self.rows(r2, run_id), [("author", "succeeded"), ("review", "succeeded"), ("fix", "failed"), ("answer:fix", "succeeded")])
        resumed = self.records("answer")[0]                                                # the text alone holds no marker of the stage
        self.assert_in_the_authors_session(resumed)
        self.assertEqual(resumed["prompt"], recovery.CONTINUE_PROMPT)

    def test_the_stage_resumes_the_named_session_with_its_own_prompt(self):
        r = self.make()
        run, run_id = self.run_to_end(r)
        self.assertEqual(run["outcome"], "review_ready")
        self.assertEqual(self.rows(r, run_id), [("author", "succeeded"), ("review", "succeeded"), ("fix", "succeeded"), ("final_check", "succeeded")])
        fix = self.records("fix")[0]
        self.assert_continues_the_author(fix)
        self.assertNotIn("The task of this step", fix["prompt"])
        stages = r.store.stages(run_id)
        self.assertEqual(stages[2]["session_id"], stages[0]["session_id"])
        self.assertEqual((stages[2]["model"], stages[2]["effort"], stages[2]["plugins"]), (stages[0]["model"], stages[0]["effort"], stages[0]["plugins"]))
        self.assertNotIn("--resume", self.records("review")[0]["argv"])                    # a review stays cold

    def test_a_sent_back_run_has_no_stage_to_continue_and_starts_a_new_session(self):
        self.behavior({"review": {"text": PASS}})
        r = self.make()
        first = self.finished(r)
        run = self.back(r, first["id"])
        self.assertEqual(run["outcome"], "review_ready")
        record = self.records("fix")[0]                                                     # findings_fix, a copy of `fix`
        self.assertNotIn("--resume", record["argv"])
        self.assertNotEqual(self.flag(record, "--session-id"), self.flag(self.records("author")[0], "--session-id"))
        self.assertEqual((self.flag(record, "--model"), self.flag(record, "--effort")), ("haiku", "low"))          # its own

    def test_a_cut_off_stage_of_a_sent_back_run_has_its_own_session_and_is_not_told_the_task_again(self):
        self.behavior({"review": {"text": PASS}})
        r = self.make(clock=self.clock)
        first = self.finished(r)
        self.behavior({"review": {"text": PASS}, "fix": REFUSED})
        run_id = r.send_back(first["id"], FOUND)["run_id"]
        self.waits(r, run_id)
        self.behavior({"review": {"text": PASS}})
        self.goes_on(r, run_id)
        self.assertEqual(self.records("answer")[0]["prompt"], recovery.LIMITED_PROMPT)          # no task in it, so the fake knows no stage

    def test_a_restart_in_the_stage_resumes_the_session_and_says_the_task_again(self):
        r = self.make()
        run_id = self.die_after_the_stage(r)
        r2 = self.reopen(r, run_id)
        self.assertEqual(self.rows(r2, run_id), [("author", "succeeded"), ("review", "succeeded"), ("fix", "failed"), ("answer:fix", "succeeded"),
                                                 ("final_check", "succeeded")])
        resumed = self.records("fix")[1]
        self.assert_continues_the_author(resumed)
        self.assertTrue(resumed["prompt"].startswith(recovery.CONTINUE_PROMPT), resumed["prompt"])
        self.assertEqual(r2.store.run(run_id)["outcome"], "review_ready")

    def test_a_restart_before_the_stage_started_still_continues_the_session(self):
        r = self.make()
        original = r.start_stage_process

        def start(agent_name, argv, run, spec, *args):
            if spec.name == "fix":
                self.die(r)
            return original(agent_name, argv, run, spec, *args)
        r.start_stage_process = start
        run_id = r.dispatch("ex", "1")["run_id"]
        r.join(run_id, 30)
        self.assertEqual(self.rows(r, run_id)[-1], ("fix", "queued"))
        r2 = self.reopen(r, run_id)
        self.assertEqual(self.rows(r2, run_id), [("author", "succeeded"), ("review", "succeeded"), ("fix", "succeeded"), ("final_check", "succeeded")])
        self.assert_continues_the_author(self.records("fix")[0])
        self.assertEqual(r2.store.run(run_id)["outcome"], "review_ready")


class SecondReview(Base):
    """The standard pipeline's second defect review (docs/designs/automation.md section 7), with the stages as they are shipped."""

    FIRST = PASS + "FIRST-FINDING in file.txt\n"
    SECOND = PASS + "SECOND-FINDING in file.txt\n"
    ROUND_ONE = ["author", "defect_review", "criteria_check", "fix", "final_check"]
    ROUND_TWO = ["second_review", "second_fix", "second_final_check"]

    def setUp(self):
        super().setUp()
        self.raw["pipelines"]["deliver"] = copy.deepcopy(defaults.PIPELINES["deliver"])

    def reviews(self, first, second, checks=(PASS,)):
        """`review` answers defect_review then second_review; `criteria` answers criteria_check, final_check and second_final_check in the order they run."""
        self.behavior({"review": {"texts": [first, second]}, "criteria": {"texts": list(checks)}})
        r = self.make()
        run, run_id = self.run_to_end(r)
        return r, run, [s["name"] for s in r.store.stages(run_id)]

    def summary(self, r, run):
        return r.store.events(run["id"], "run_summary")[-1]["data"]["body"]

    def test_the_second_review_follows_the_fix_of_the_first_and_its_findings_are_fixed_and_checked(self):
        r, run, names = self.reviews(self.FIRST, self.SECOND)
        self.assertEqual(names, self.ROUND_ONE + self.ROUND_TWO)
        self.assertEqual(run["outcome"], "review_ready")
        fix = self.records("fix")[1]["prompt"]
        self.assertIn("SECOND-FINDING", fix)
        self.assertNotIn("FIRST-FINDING", fix)                                  # fixed and checked in the first round

    def test_the_second_review_is_cold_and_is_given_the_diff_and_the_criteria(self):
        self.reviews(self.FIRST, self.SECOND)
        first, second = self.records("review")
        self.assertIn("AC1: add a file\nAC2: test it", second["prompt"])
        self.assertIn("fix-0.txt", second["prompt"])                            # the diff with the first fix in it
        self.assertNotIn("FIRST-FINDING", second["prompt"])
        self.assertNotIn("--resume", second["argv"])
        sessions = [rec["argv"][rec["argv"].index("--session-id") + 1] for rec in self.records() if "--session-id" in rec["argv"]]
        self.assertEqual(sessions.count(second["argv"][second["argv"].index("--session-id") + 1]), 1)      # no other stage's session

    def test_a_design_change_the_author_noted_is_not_settled_by_the_second_fix(self):
        r = self.make()
        pipeline = r.config.pipelines["deliver"]
        note = "## Design change needed\nSection 2 is wrong."

        def rows(*stages):
            return [{"name": name, "status": "succeeded", "output": output} for name, output in stages]
        for stages, kept in ((rows(("author", note), ("second_fix", "done")), True),
                             (rows(("author", note), ("fix", "done"), ("second_fix", "done")), False),
                             (rows(("author", "done"), ("second_fix", note)), True),
                             (rows(("author", note), ("second_review", "clean")), True)):
            with self.subTest(stages=[s["name"] for s in stages]):
                self.assertEqual("Section 2" in r.open_design_change(pipeline, stages), kept)

    def test_a_capped_first_fix_leaves_the_defect_review_s_findings_listed(self):
        r = self.make()
        pipeline = r.config.pipelines["deliver"]
        stages = [{"seq": n, "name": name, "status": status, "output": output} for n, (name, status, output) in enumerate(
            (("defect_review", "succeeded", self.FIRST), ("criteria_check", "succeeded", PASS), ("fix", "capped", "")), 1)]
        self.assertIn("FIRST-FINDING in file.txt (from defect_review: not fixed and checked)", r.open_items(pipeline, stages))

    def test_an_after_fix_stage_that_could_never_run_is_refused(self):
        stages = self.raw["pipelines"]["deliver"]["stages"]
        stages.append(dict(stages[-1], name="recheck", since="second_final_check"))
        with self.assertRaisesRegex(config.ConfigError, "would never run"):
            self.make()

    def test_a_clean_second_review_ends_the_run(self):
        _, run, names = self.reviews(PASS, PASS)
        self.assertEqual(names, ["author", "defect_review", "criteria_check", "second_review"])
        self.assertEqual(run["outcome"], "review_ready")

    def test_the_second_review_can_find_what_the_first_round_did_not(self):
        _, run, names = self.reviews(PASS, self.SECOND)
        self.assertEqual(names, ["author", "defect_review", "criteria_check", *self.ROUND_TWO])
        self.assertEqual(run["outcome"], "review_ready")

    def test_a_finding_the_first_check_left_open_is_fixed_in_the_second_round(self):
        left = "AC1: PASS file.txt:1\nAC2: FAIL LEFT-OPEN\n## Findings\n"
        _, run, names = self.reviews(self.FIRST, PASS, checks=(PASS, left, PASS))
        self.assertEqual(names, self.ROUND_ONE + self.ROUND_TWO)
        fix = self.records("fix")[1]["prompt"]
        self.assertIn("LEFT-OPEN", fix)
        self.assertNotIn("FIRST-FINDING", fix)
        self.assertEqual(run["outcome"], "review_ready")

    def test_an_open_finding_is_in_the_summary_and_no_third_round_runs(self):
        still = "AC1: PASS file.txt:1\nAC2: FAIL STILL-OPEN\n## Findings\nSTILL-OPEN-TOO\n"
        r, run, names = self.reviews(PASS, self.SECOND, checks=(PASS, still))
        self.assertEqual(names, ["author", "defect_review", "criteria_check", *self.ROUND_TWO])
        self.assertEqual(run["outcome"], "checks_failed")
        open_items = self.summary(r, run).split("Open items:\n")[1]
        self.assertIn("AC2 FAIL: STILL-OPEN", open_items)
        self.assertIn("STILL-OPEN-TOO", open_items)

    def test_a_second_fix_that_is_capped_leaves_the_second_reviews_finding_in_the_summary(self):
        self.behavior({"review": {"texts": [PASS, self.SECOND]}, "criteria": {"text": PASS}, "fix": TURN_CAPPED})
        r = self.make()
        run, _ = self.run_to_end(r)
        self.assertEqual(run["outcome"], "capped")
        self.assertIn("SECOND-FINDING", self.summary(r, run).split("Open items:\n")[1])

    def test_the_first_reviews_findings_do_not_start_the_second_fix_after_a_clean_second_review(self):
        r, run, names = self.reviews(self.FIRST, PASS)
        self.assertEqual(names, self.ROUND_ONE + ["second_review"])             # no second_fix, no second_final_check
        self.assertEqual(run["outcome"], "review_ready")
        self.assertNotIn("Open items", self.summary(r, run))

    def test_a_finding_the_check_of_the_second_fix_does_not_report_is_still_in_the_summary(self):
        r, run, _ = self.reviews(PASS, self.SECOND)                            # the last check is clean and was not given the finding
        self.assertEqual(run["outcome"], "review_ready")
        self.assertIn("SECOND-FINDING in file.txt (from second_review: given to second_fix, not checked one by one)", self.summary(r, run))

    def test_a_fail_of_the_first_check_stays_open_when_the_second_fix_does_not_run(self):
        left = "AC1: PASS file.txt:1\nAC2: FAIL LEFT-OPEN\n## Findings\n"
        self.raw["pipelines"]["deliver"]["run_caps"]["turns"] = 18             # six stages of 3 turns: the cap is reached before second_fix
        r, run, names = self.reviews(self.FIRST, PASS, checks=(PASS, left))
        self.assertEqual(names, self.ROUND_ONE + ["second_review"])
        self.assertEqual(run["outcome"], "capped")
        item = "AC2 FAIL: LEFT-OPEN (from final_check: not fixed and checked)"  # second_review, the last verdict, passed AC2
        self.assertIn(item, self.summary(r, run).split("Open items:\n")[1])
        created = next(c["argv"] for c in self.jsonl(os.path.join(self.bin, "gh.jsonl")) if c["argv"][:2] == ["pr", "create"])
        self.assertIn(f"- Deferred or open: {item}", "\n".join(created))

    def test_a_stage_judged_from_a_stage_the_pipeline_lacks_is_judged_on_the_whole_run(self):
        r, run, _ = self.reviews(self.FIRST, PASS)
        pipeline = r.config.pipelines["deliver"]
        spec = next(s for s in pipeline.stages if s.name == "second_fix")
        project = r.projects["ex"]
        self.assertFalse(r.stage_applies(pipeline, spec, run["id"], project))  # from final_check on: nothing found
        gone = dataclasses.replace(spec, since="gone")
        self.assertEqual(len(r.judged_rows(pipeline, gone, run["id"])), len(r.store.stages(run["id"])))
        self.assertTrue(r.stage_applies(pipeline, gone, run["id"], project))   # the first review's finding counts

    def test_a_sent_back_run_keeps_the_second_round(self):
        derived = runner.sent_back.derive(config.parse(self.raw).pipelines["deliver"])
        self.assertEqual([s.name for s in derived.stages], ["findings_fix", *self.ROUND_ONE[1:], *self.ROUND_TWO])

    def test_the_run_caps_leave_room_for_the_second_round(self):
        deliver = config.parse(self.raw).pipelines["deliver"]
        self.assertEqual(deliver.run_caps.turns, 600)                             # measured runs, not the stage caps (switchyard.md 14.2)
        self.assertEqual(deliver.run_caps.seconds, sum(s.caps.seconds for s in deliver.stages) + deliver.stages[0].caps.seconds)


class Units(unittest.TestCase):
    def test_render_fills_placeholders_once_and_leaves_task_text_alone(self):
        out = runner.render("{task.title} / {diff} / {nope} / {", {"task.title": "has {diff} in it", "diff": "D"})
        self.assertEqual(out, "has {diff} in it / D / {nope} / {")

    def test_the_review_prompt_asks_about_shared_state_and_failure_paths_in_general_words(self):
        with open(os.path.join(ROOT, "switchyard", "prompts", "review.md"), encoding="utf-8") as f:
            text = f.read()
        for words in ("shared state, a cache, a lock, a thread, a timer, a file written by several callers or a handler of an error",
                      "another caller see while it is updated or rebuilt", "if it fails, or if the refresh or the read of its state fails partway",
                      "a second caller do at the same moment", "Does a test cover", "A question that cannot arise for that item is not a defect",
                      "`Shared state and failure paths:`", "`nothing of the kind`"):
            self.assertIn(words, text)
        self.assertIn("a defect written on this line is not counted", text)
        self.assertNotIn("\n## Shared state", text)                  # a heading the reviewer could echo under its findings
        self.assertIsNone(NAMES.search(text))

    def test_verdict_parsing(self):
        v = verdict.parse("AC1: PASS ok\n- AC2: FAIL no\nAC3: UNVERIFIABLE x\n## Findings\nsomething\n")
        self.assertEqual([(c, s) for c, s, _ in v.lines], [("AC1", "PASS"), ("AC2", "FAIL"), ("AC3", "UNVERIFIABLE")])
        self.assertTrue(v.has_findings)
        self.assertFalse(verdict.parse("AC1: PASS\n## Findings\n\n").has_findings)
        self.assertTrue(verdict.parse("AC1: PASS\n## Findings\nan item\n").has_findings)
        self.assertTrue(verdict.parse("AC1: FAIL x\n").has_findings)
        self.assertFalse(verdict.parse("AC1: PASS x\n").has_findings)
        self.assertEqual(verdict.parse("## Findings\nAC9: FAIL in findings\n").lines, ())
        self.assertTrue(verdict.asks_questions("x\n## Questions for the owner\nWhy?\n"))
        self.assertFalse(verdict.asks_questions("## Questions for the owner\n\n## Findings\nx"))

    def test_verdict_parsing_survives_what_models_write(self):
        v = verdict.parse("**AC1**: PASS ok\n**AC2**: **FAIL** broken\n`AC3`: PASS\n")
        self.assertEqual([(c, s) for c, s, _ in v.lines], [("AC1", "PASS"), ("AC2", "FAIL"), ("AC3", "PASS")])
        v = verdict.parse("AC1: PASS ok, see ## Findings below\nAC2: FAIL broken\n")           # a mention is not the heading
        self.assertEqual([(c, s) for c, s, _ in v.lines], [("AC1", "PASS"), ("AC2", "FAIL")])
        for nothing in ("none", "(none)", "None.", "- none", "N/A", "No findings", "* (none)"):
            self.assertFalse(verdict.parse(f"AC1: PASS\n## Findings\n{nothing}\n").has_findings, nothing)
        self.assertTrue(verdict.parse("AC1: PASS\n### Findings:\nnone of the tests cover X\n").has_findings)

    def test_the_real_stream_fixture_is_read(self):
        with open(os.path.join(ROOT, "tests", "fixtures", "claude", "2.1.349", "stage_ok.jsonl")) as f:
            read = claude.read_stage(f, observed_at=1000)
        self.assertTrue(read.saw_init and read.saw_result and not read.is_error)
        self.assertEqual((read.cli_version, read.turns, read.text, read.limited), ("2.1.349", 1, "ok", False))
        self.assertIn("eng-laws@eng-laws", read.plugins)
        self.assertEqual({r["window"]: r["used_pct"] for r in read.readings}, {"five_hour": 43.0, "seven_day": 93.0})
        self.assertEqual(read.readings[0]["observed_at"], 1000)

    def test_usage_gate(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = config.parse(dict(raw_config(d), server={"state_dir": d}))
            r = runner.Runner(cfg, store.Store(os.path.join(d, "s.db")))
            now = int(time.time())
            reading = lambda pct, at: {"agent": "claude", "window": "five_hour", "used_pct": pct, "resets_at": now + 100,
                                       "source": "claude_rate_limit_event", "observed_at": at}
            self.assertIsNone(r.usage_gate("claude"))                              # no reading, no running stage: one may start
            r.store.event("usage", reading(85, now - 5000))
            self.assertIsNone(r.usage_gate("claude"))                              # an old reading counts as unknown
            r.store.event("usage", reading(85, now))
            self.assertIn("at or over the ceiling 80%", r.usage_gate("claude"))
            r.store.event("usage", reading(10, now + 1))
            self.assertIsNone(r.usage_gate("claude"))                              # the newest reading wins


if __name__ == "__main__":
    unittest.main()
