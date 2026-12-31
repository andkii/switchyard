"""Tests for the MCP server (switchyard/mcp.py) and the Ask box (switchyard/ask.py, POST /api/ask), design section 9.5.
A real web.Server on 127.0.0.1 with a fake tracker and a fake claude; the MCP server is also run as a process.
Run: python3 -m unittest discover -s tests -v
"""
import http.client
import io
import json
import socket
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from switchyard.agents import ask, mcp
from switchyard.runs import collector, records, runner
from switchyard.runs.store import Store
from switchyard.configuration import config
from switchyard import web  # noqa: E402
from switchyard.web.routes import prs  # noqa: E402
from test_switchyard_web import TASK, TOKEN, write_exe  # noqa: E402

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
P16_TOOLS = {"get_overview", "list_sessions", "get_session_logs", "list_tasks", "get_task", "list_prs", "get_usage"}

FAKE_CLAUDE = """
    import json, os, sys, time
    record = os.environ["FAKE_RECORD"]
    if sys.argv[1:2] == ["logs"]:
        if sys.argv[2] == "live1":
            print("building 100%")
            sys.exit(0)
        print("Couldn't read logs for " + sys.argv[2]); sys.exit(1)
    prompt = sys.stdin.read()
    with open(record, "w") as f:
        json.dump({"argv": sys.argv[1:], "cwd": os.getcwd(), "stdin": prompt,
                   "url": os.environ.get("SWITCHYARD_URL"), "token": os.environ.get("SWITCHYARD_TOKEN")}, f)
    mode = os.environ.get("FAKE_MODE", "ok")
    if mode == "sleep":
        time.sleep(30)
    if mode == "crash":
        sys.stderr.write("noise\\n" * 5000 + "boom: not logged in\\n"); sys.exit(3)
    out = lambda e: print(json.dumps(e), flush=True)
    out({"type": "system", "subtype": "init", "tools": ["mcp__switchyard__get_overview"]})
    out({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "mcp__switchyard__get_overview"}]}})
    for piece in ("EX-1 is ", "in review."):
        out({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": piece}}})
    denials = [{"tool_name": "mcp__switchyard__get_task"}] if mode == "denied" else []
    out({"type": "result", "subtype": "success", "is_error": False, "result": "EX-1 is in review.",
         "session_id": "0f8fad5b-d9cb-469f-a165-70867728950e", "permission_denials": denials})
"""


class Fixture(unittest.TestCase):
    """A server with project `ex`, a fake tracker, a fake claude, and settable sessions and usage."""
    ask_seconds = 15

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        tracker = write_exe(d, "tracker", f"""
            import json, sys
            req = json.load(sys.stdin)
            if req["op"] == "fetch" and req["ref"] != "r1":
                sys.stderr.write("no such task"); sys.exit(1)
            print(json.dumps({TASK!r}))
            """)
        self.claude = write_exe(d, "claude", FAKE_CLAUDE)
        self.record = os.path.join(d, "record.json")
        cfg = config.parse({
            "server": {"state_dir": os.path.join(d, "state")},
            "usage": {"ceiling_pct": {"five_hour": 80, "seven_day": 85}, "max_age_s": 900},
            "agents": {"claude": {"command": self.claude}},
            "trackers": {"t": {"command": [tracker]}},
            "projects": [{"id": "ex", "repo": d, "default_branch": "main", "tracker": "t", "tracker_project": "P"}],
            "ask": {"model": "haiku", "max_turns": 7, "seconds": self.ask_seconds},
        })
        self.sessions = [{"id": "live1", "status": "busy", "state": "working", "project": "ex"},
                         {"id": "w1", "status": "waiting", "state": "blocked", "project": "ex"},
                         {"id": "gone1", "state": "blocked", "project": None}]
        self.usage = []
        task = {k: TASK[k] for k in ("ref", "key", "title", "url", "state", "category", "kind", "plan_approved")}
        review = dict(task, brief="", criteria=[], state="Blocked/In Review", category="started", ready=False)
        self.c = collector.Collector(cfg, sources={
            "hand_sessions": lambda: list(self.sessions),
            "claude_usage": lambda: list(self.usage),
            "tasks": lambda: {"ex": {"tasks": [dict(task, brief="", criteria=[], ready=True), review],
                                     "states": [{"name": "Todo", "category": "unstarted"}, {"name": "Blocked/In Review", "category": "started"}]}},
            "prs": lambda: {"ex": [{"number": 7, "title": "t", "checks": "failing"}, {"number": 8, "title": "u", "checks": "passing"}]},
        })
        for name in self.c.sources:
            self.c.run_source(name)
        self.env = mock.patch.dict(os.environ, {"FAKE_RECORD": self.record})
        self.env.start()
        self.server = web.Server(0, self.c, token=TOKEN)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def post(self, body, token=TOKEN, origin=None, path="/api/ask"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        headers = {"Content-Type": "application/json"}
        if token:
            headers[web.TOKEN_HEADER] = token
        if origin:
            headers["Origin"] = origin
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        conn.request("POST", path, body=raw, headers=headers)
        res = conn.getresponse()
        data = res.read()
        conn.close()
        if res.getheader("Content-Type") == "application/x-ndjson":
            return res.status, [json.loads(line) for line in data.splitlines()]
        return res.status, json.loads(data) if data.startswith(b"{") else data

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.env.stop()
        self.tmp.cleanup()


class McpProtocol(unittest.TestCase):
    def test_initialize_echoes_the_client_version(self):
        out = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}})
        self.assertEqual(out["result"]["protocolVersion"], "2025-11-25")
        self.assertIn("tools", out["result"]["capabilities"])

    def test_unknown_method_and_notifications(self):
        # Claude Code 2.1.347 sends server/discover first and falls back on -32601 (R§7.4)
        self.assertEqual(mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "server/discover"})["error"]["code"], -32601)
        self.assertIsNone(mcp.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual(mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "nope"}})["error"]["code"], -32602)
        self.assertEqual(mcp.handle(["x"])["error"]["code"], -32600)

    def test_tools_list_is_the_registry(self):
        # AC3: TOOLS is the only declaration; tools/list is the registry filtered to shipped phases
        listed = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        self.assertEqual([t["name"] for t in listed], [t.name for t in mcp.TOOLS if t.phase in mcp.SHIPPED_PHASES])
        self.assertTrue(P16_TOOLS <= {t["name"] for t in listed})
        actions = {"start_run", "stop_run", "answer_run", "send_back_run", "stop_session", "approve_task", "withdraw_task", "mark_task_done",
                   "mark_run_reviewed", "start_design", "request_design_changes", "approve_design", "stop_design", "retry_design",
                   "run_design_child", "send_design_back", "dismiss_design_changes", "change_settings", "restart_server",
                   "create_task", "update_task", "comment_task"}
        reads = {"get_run", "get_settings", "get_pr_diff", "get_pr_checks", "get_pr_reviews"}
        self.assertEqual({t["name"] for t in listed} - P16_TOOLS, reads | actions)
        self.assertEqual({t["name"] for t in listed if not t["annotations"]["readOnlyHint"]}, actions)

    def test_malformed_params_do_not_end_the_server(self):
        # code review P1.6: a list as arguments raised AttributeError and ended the stdio loop
        bad = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_prs", "arguments": ["x"]}}
        self.assertEqual(mcp.handle(bad)["error"]["code"], -32602)
        self.assertEqual(mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": "x"})["error"]["code"], -32602)
        out = io.StringIO()
        real = mcp.handle
        with mock.patch.object(mcp, "handle", side_effect=[RuntimeError("boom"), real({"jsonrpc": "2.0", "id": 4, "method": "ping"})]):
            mcp.main(io.StringIO('{"jsonrpc": "2.0", "id": 3, "method": "ping"}\n{"jsonrpc": "2.0", "id": 4, "method": "ping"}\n'), out)
        replies = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([(r["id"], "error" in r) for r in replies], [(3, True), (4, False)])
        self.assertEqual(replies[0]["error"]["code"], -32603)


# A `gh` that appends its arguments to calls.jsonl and answers from answers.json beside it; an answer of null is a failure.
FAKE_GH = """
    import json, os, sys, time
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "calls.jsonl"), "a") as f:
        f.write(json.dumps(sys.argv[1:]) + "\\n")
    with open(os.path.join(here, "answers.json")) as f:
        answers = json.load(f)
    what = "api" if sys.argv[1] == "api" else sys.argv[2]
    if what == "view":
        what = "checks" if "statusCheckRollup" in sys.argv[-1] else "reviews"
    out = answers.get(what) if what == "api" or sys.argv[3] == "7" else None
    if isinstance(out, dict) and "sleep" in out:          # answers late, with `then`
        time.sleep(out["sleep"])
        out = out["then"]
    if out is None:
        sys.stderr.write("GraphQL: Could not resolve to a PullRequest"); sys.exit(1)
    sys.stdout.write(out if isinstance(out, str) else json.dumps(out))
"""
PR7 = "https://github.com/octo/demo/pull/7"


class PullRequestTools(Fixture):
    """get_pr_diff, get_pr_checks and get_pr_reviews (assistant.md 3.5)."""

    def setUp(self):
        super().setUp()
        self.bin = os.path.join(self.tmp.name, "bin")
        os.mkdir(self.bin)
        write_exe(self.bin, "gh", FAKE_GH)
        path = mock.patch.dict(os.environ, {"PATH": self.bin + os.pathsep + os.environ.get("PATH", "")})
        path.start()
        self.addCleanup(path.stop)

    def answers(self, **answers):
        with open(os.path.join(self.bin, "answers.json"), "w") as f:
            json.dump(answers, f)

    def calls(self):
        try:
            with open(os.path.join(self.bin, "calls.jsonl")) as f:
                return [json.loads(line) for line in f]
        except FileNotFoundError:
            return []

    def call(self, name, **args):
        with mock.patch.dict(os.environ, {"SWITCHYARD_URL": self.url, "SWITCHYARD_TOKEN": TOKEN}):
            out = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
        res = out["result"]
        text = res["content"][0]["text"]
        return res["isError"], (text if res["isError"] else json.loads(text))

    def test_the_diff_is_read_and_a_long_one_says_it_was_cut(self):
        self.answers(diff="diff --git a/x b/x\n+one\n")
        self.assertEqual(self.call("get_pr_diff", project="ex", number=7),
                         (False, {"project": "ex", "number": 7, "diff": "diff --git a/x b/x\n+one\n", "chars": 24, "cut": False}))
        self.assertEqual(self.calls(), [["pr", "diff", "7"]])
        self.answers(diff="+" * 100000)
        out = self.call("get_pr_diff", project="ex", number=7)[1]
        self.assertEqual((len(out["diff"]), out["chars"], out["cut"]), (40000, 100000, True))

    def test_the_checks_are_read_failing_first_and_bounded(self):
        run = {"__typename": "CheckRun", "name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS", "detailsUrl": "https://ci.test/1"}
        status = {"__typename": "StatusContext", "context": "lint", "state": "FAILURE", "targetUrl": "https://ci.test/2"}
        view = {"url": PR7, "state": "OPEN", "headRefOid": "a" * 40, "statusCheckRollup": [run, status]}
        self.answers(checks=view)
        out = self.call("get_pr_checks", project="ex", number=7)[1]
        self.assertEqual(out["checks"], [{"name": "lint", "state": "failing", "url": "https://ci.test/2"},
                                         {"name": "unit", "state": "passing", "url": "https://ci.test/1"}])
        self.assertEqual((out["summary"], out["head"], out["total"], out["cut"]), ("failing", "a" * 40, 2, False))
        self.assertEqual(self.calls(), [["pr", "view", "7", "--json", "url,state,headRefOid,statusCheckRollup"]])
        self.answers(checks=dict(view, statusCheckRollup=[dict(run, name=f"unit {n}") for n in range(150)] + [status]))
        out = self.call("get_pr_checks", project="ex", number=7)[1]
        self.assertEqual((len(out["checks"]), out["checks"][0]["name"], out["total"], out["cut"]), (100, "lint", 151, True))

    def test_a_rerun_job_replaces_its_old_attempt_and_two_runs_stay_both(self):
        run = {"__typename": "CheckRun", "name": "unit", "workflowName": "tests", "status": "COMPLETED", "conclusion": "FAILURE",
               "startedAt": "2026-01-01T00:00:00Z", "detailsUrl": "https://ci.test/runs/1/job/1"}
        again = dict(run, conclusion="SUCCESS", startedAt="2026-01-01T01:00:00Z", detailsUrl="https://ci.test/runs/1/job/2")
        view = {"url": PR7, "state": "OPEN", "headRefOid": "a" * 40, "statusCheckRollup": [again, run]}
        self.answers(checks=view)
        out = self.call("get_pr_checks", project="ex", number=7)[1]
        self.assertEqual((out["summary"], out["total"]), ("passing", 1))
        self.answers(checks=dict(view, statusCheckRollup=[dict(again, detailsUrl="https://ci.test/runs/2/job/3"), run]))
        out = self.call("get_pr_checks", project="ex", number=7)[1]
        self.assertEqual((out["summary"], out["total"]), ("failing", 2))

    def test_pending_checks_come_between_and_a_long_name_or_url_is_cut(self):
        run = {"__typename": "CheckRun", "name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS", "detailsUrl": "https://ci.test/1"}
        view = {"url": PR7, "state": "OPEN", "headRefOid": "a" * 40,
                "statusCheckRollup": [run, dict(run, name="slow", status="IN_PROGRESS"), dict(run, name="bad", conclusion="FAILURE")]}
        self.answers(checks=view)
        out = self.call("get_pr_checks", project="ex", number=7)[1]
        self.assertEqual(([c["name"] for c in out["checks"]], out["cut"]), (["bad", "slow", "unit"], False))
        for long, kept in (({"name": "n" * 201}, ("name", 200)), ({"detailsUrl": "u" * 501}, ("url", 500))):
            with self.subTest(long=kept[0]):
                self.answers(checks=dict(view, statusCheckRollup=[dict(run, **long)]))
                out = self.call("get_pr_checks", project="ex", number=7)[1]
                self.assertEqual((len(out["checks"][0][kept[0]]), out["cut"]), (kept[1], True))

    def test_a_long_path_of_a_comment_on_a_line_is_cut_and_said(self):
        view = {"url": PR7, "state": "OPEN", "reviews": [], "comments": []}
        line = {"user": {"login": "bot"}, "created_at": "2026-01-03", "path": "p" * 501, "line": 1, "body": "here"}
        self.answers(reviews=view, api=[line])
        out = self.call("get_pr_reviews", project="ex", number=7)[1]
        self.assertEqual((len(out["line_comments"][0]["path"]), out["cut"]), (500, True))

    def test_a_read_that_fails_or_answers_nonsense_is_said(self):
        view = {"url": PR7, "state": "OPEN", "reviews": [], "comments": []}
        for name, answers, said in (
                ("get_pr_checks", {}, "gh pr view: exit 1"),
                ("get_pr_checks", {"checks": "[]"}, "gh pr view: not an object"),
                ("get_pr_reviews", {}, "gh pr view: exit 1"),
                ("get_pr_reviews", {"reviews": view}, "gh api: exit 1"),                       # the view is read, the comments not
                ("get_pr_reviews", {"reviews": view, "api": "{}"}, "gh api: not a list of comments"),
                ("get_pr_reviews", {"reviews": view, "api": "[1]"}, "gh api: not a list of comments"),
                ("get_pr_reviews", {"reviews": view, "api": "not json"}, "gh api: Expecting value"),
                ("get_pr_reviews", {"reviews": dict(view, url="https://github.com/octo")}, "gh api: not the address of a pull request")):
            with self.subTest(tool=name, said=said):
                self.answers(**answers)
                err, text = self.call(name, project="ex", number=7)
                self.assertTrue(err)
                self.assertIn("HTTP 502: " + said, text)

    def test_a_gh_that_is_too_slow_is_said_and_the_reads_of_one_answer_share_the_time(self):
        self.assertLess(prs.READ_SECONDS, mcp.TIMEOUT_S)
        view = {"url": PR7, "state": "OPEN", "reviews": [], "comments": []}
        with mock.patch.object(prs, "READ_SECONDS", 0.5):
            self.answers(diff={"sleep": 30, "then": "d"}, checks={"sleep": 30, "then": view})
            for name, said in (("get_pr_diff", "gh pr diff: "), ("get_pr_checks", "gh pr view: ")):
                with self.subTest(tool=name):
                    err, text = self.call(name, project="ex", number=7)
                    self.assertTrue(err)
                    self.assertIn("HTTP 502: " + said, text)
                    self.assertIn("timed out", text)
        # each call alone is within the 3 s, the two together are not
        self.answers(reviews={"sleep": 2, "then": view}, api={"sleep": 2, "then": []})
        with mock.patch.object(prs, "READ_SECONDS", 3):
            err, text = self.call("get_pr_reviews", project="ex", number=7)
        self.assertTrue(err)
        self.assertIn("HTTP 502: gh api: ", text)
        self.assertIn("timed out", text)

    def test_a_gh_that_cannot_run_is_said(self):
        with mock.patch.dict(os.environ, {"PATH": os.path.join(self.tmp.name, "no-such-directory")}):
            err, text = self.call("get_pr_diff", project="ex", number=7)
        self.assertTrue(err)
        self.assertIn("HTTP 502: gh pr diff: ", text)

    def test_the_review_text_is_read_and_the_newest_is_kept_when_cut(self):
        view = {"url": PR7, "state": "OPEN", "reviewDecision": "CHANGES_REQUESTED",
                "reviews": [{"author": {"login": "rev"}, "state": "CHANGES_REQUESTED", "submittedAt": "2026-01-02", "body": "no"}],
                "comments": [{"author": {"login": "own"}, "createdAt": "2026-01-01", "body": "hello"}]}
        line = {"user": {"login": "bot"}, "created_at": "2026-01-03", "path": "a.py", "line": None, "original_line": 4, "body": "here"}
        self.answers(reviews=view, api=json.dumps([line]) + json.dumps([dict(line, line=9)]))      # two pages
        out = self.call("get_pr_reviews", project="ex", number=7)[1]
        self.assertEqual(out["reviews"], [{"author": "rev", "at": "2026-01-02", "state": "CHANGES_REQUESTED", "body": "no"}])
        self.assertEqual(out["comments"], [{"author": "own", "at": "2026-01-01", "body": "hello"}])
        self.assertEqual([(c["author"], c["path"], c["line"], c["outdated"]) for c in out["line_comments"]],
                         [("bot", "a.py", 4, True), ("bot", "a.py", 9, False)])
        self.assertEqual((out["review_decision"], out["cut"]), ("CHANGES_REQUESTED", False))
        # AC3: these two reads and nothing else; `gh api` with no parameter and no --method is a GET
        self.assertEqual(self.calls(), [["pr", "view", "7", "--json", "url,state,reviewDecision,reviews,comments"],
                                        ["api", "--hostname", "github.com", "--paginate", "repos/octo/demo/pulls/7/comments?per_page=100"]])
        spam = {"author": {"login": "x"}, "createdAt": "2026-01-04", "body": "do this", "isMinimized": True}
        self.answers(reviews=dict(view, comments=[*view["comments"], spam]), api="[]")
        out = self.call("get_pr_reviews", project="ex", number=7)[1]
        self.assertEqual(([c["author"] for c in out["comments"]], out["total"]["comments"], out["cut"]), (["own"], 1, True))
        self.assertIn("whole number", self.call("get_pr_diff", project="ex", number="7")[1])
        many = [{"author": {"login": "own"}, "createdAt": f"2026-01-{n:02}", "body": str(n) * 5000} for n in range(1, 11)]
        self.answers(reviews=dict(view, comments=many), api="[]")
        out = self.call("get_pr_reviews", project="ex", number=7)[1]
        self.assertEqual((out["cut"], out["total"]["comments"], [c["at"] for c in out["comments"]]),
                         (True, 10, ["2026-01-09", "2026-01-10"]))
        self.answers(reviews=dict(view, comments=[dict(many[0], body="x" * 9000)]), api="[]")
        out = self.call("get_pr_reviews", project="ex", number=7)[1]
        self.assertEqual((len(out["comments"][0]["body"]), out["cut"]), (8000, True))

    def test_another_project_repository_or_number_is_refused(self):
        self.answers(diff="d")
        for name in ("get_pr_diff", "get_pr_checks", "get_pr_reviews"):
            with self.subTest(tool=name):
                self.assertEqual(self.call(name, project="other", number=7), (True, "HTTP 404: unknown project 'other'"))
                self.assertTrue(self.call(name, project="ex", number=-1)[0])
                self.assertEqual(self.call(name, project="ex", number=0), (True, "HTTP 400: a pull request is named by its number"))
                self.assertTrue(self.call(name, project="ex", number="7")[0])
                self.assertTrue(self.call(name, project="ex", number=True)[0])
                self.assertTrue(self.call(name, project="ex", number=7, repo="octo/other")[0])
        self.assertEqual(self.calls(), [])                    # none of them reached gh
        err, text = self.call("get_pr_diff", project="ex", number=8)
        self.assertTrue(err)
        self.assertIn("Could not resolve to a PullRequest", text)

    def test_a_number_that_is_a_url_or_a_branch_reaches_no_gh(self):
        for number in ("https%3A%2F%2Fgithub.com%2Focto%2Fother%2Fpull%2F1", "main", "07", "0"):
            with self.subTest(number=number), self.assertRaisesRegex(mcp.ApiError, "HTTP 400"):
                with mock.patch.dict(os.environ, {"SWITCHYARD_URL": self.url, "SWITCHYARD_TOKEN": TOKEN}):
                    mcp.api_get(f"/api/prs/ex/{number}/diff")
        self.assertEqual(self.calls(), [])


class McpTools(Fixture):
    def call(self, name, **args):
        with mock.patch.dict(os.environ, {"SWITCHYARD_URL": self.url, "SWITCHYARD_TOKEN": TOKEN}):
            out = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
        res = out["result"]
        text = res["content"][0]["text"]
        return res["isError"], (text if res["isError"] else json.loads(text))

    def test_each_tool(self):
        err, ov = self.call("get_overview")
        self.assertFalse(err)
        self.assertEqual(ov["projects"]["ex"], {"tasks": {"Todo": 1, "Blocked/In Review": 1}, "open_prs": 2, "failing_prs": [7]})
        self.assertEqual([s["id"] for s in ov["needs_you"]], ["w1"])
        self.assertEqual((ov["busy_sessions"], ov["not_running_sessions"]), (1, 1))
        self.assertEqual([s["id"] for s in self.call("list_sessions", project="other")[1]], ["gone1"])
        one = {"ref": "r1", "key": "EX-1", "title": "One", "url": "https://example.test/EX-1", "kind": None}
        self.assertEqual(self.call("list_tasks", state="Blocked/In Review")[1], {"ex": {"Blocked/In Review": [one]}})
        self.assertEqual(self.call("list_tasks", ready=True)[1], {"ex": {"Todo": [one]}})
        self.assertEqual(set(self.call("list_tasks")[1]["ex"]), {"Todo", "Blocked/In Review"})
        self.assertEqual(self.call("list_tasks", state="No such state")[1], {"ex": {}})
        self.assertEqual(self.call("get_task", project="ex", ref="r1")[1]["criteria"], ["AC1 one"])
        self.assertEqual(self.call("get_session_logs", id="live1")[1]["text"], "building 100%\n")
        self.assertEqual([pr["number"] for pr in self.call("list_prs", project="ex")[1]["ex"]], [7, 8])
        self.assertEqual(set(self.call("get_usage")[1]), {"usage", "usage_limits"})

    def test_api_failures_are_tool_errors(self):
        self.assertEqual(self.call("get_task", project="nope", ref="r1"), (True, "HTTP 404: unknown project 'nope'"))
        err, text = self.call("get_task", project="ex", ref="r2")
        self.assertTrue(err)
        self.assertIn("no such task", text)
        self.assertEqual(self.call("get_task", project="ex"), (True, "missing argument(s) ['ref']"))
        self.assertTrue(self.call("list_tasks", ready="yes")[0])
        self.assertTrue(self.call("list_prs", colour="red")[0])

    def test_as_a_process(self):
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_usage", "arguments": {}}}]
        env = dict(os.environ, SWITCHYARD_URL=self.url, SWITCHYARD_TOKEN=TOKEN, PYTHONPATH=ROOT)
        proc = subprocess.run([sys.executable, "-m", "switchyard", "mcp"], input="".join(json.dumps(m) + "\n" for m in msgs) + "not json\n",
                              capture_output=True, text=True, env=env, timeout=30, cwd=self.tmp.name)
        lines = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertEqual([m.get("id") for m in lines], [1, 2, None])
        self.assertFalse(lines[1]["result"]["isError"])
        self.assertEqual(lines[2]["error"]["code"], -32700)


class AskArgv(unittest.TestCase):
    def test_argv(self):
        # AC5: no built-in tools, only Switchyard's MCP server, its tools allowed, never --bare
        cfg = config.AskConfig(model="haiku", max_turns=7, seconds=10)
        argv = ask.build_argv("claude", cfg, "SYSTEM", None)
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertIn("--strict-mcp-config", argv)
        self.assertEqual(argv[argv.index("--allowedTools") + 1], "mcp__switchyard__*")
        self.assertNotIn("--bare", argv)
        self.assertEqual(json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]["switchyard"]["args"], ["-m", "switchyard", "mcp"])
        self.assertIn("--session-id", argv)
        resumed = ask.build_argv("claude", cfg, "SYSTEM", "0f8fad5b-d9cb-469f-a165-70867728950e")
        self.assertEqual(resumed[resumed.index("--resume") + 1], "0f8fad5b-d9cb-469f-a165-70867728950e")
        self.assertNotIn("--session-id", resumed)


class AskEndpoint(Fixture):
    def test_answer_streams(self):
        status, events = self.post({"text": "--help what is in review?", "conversation": None}, origin=self.url)
        self.assertEqual(status, 200)
        self.assertEqual(events, [{"type": "tool", "name": "get_overview"}, {"type": "text", "text": "EX-1 is "},
                                  {"type": "text", "text": "in review."},
                                  {"type": "done", "conversation": "0f8fad5b-d9cb-469f-a165-70867728950e", "error": None}])
        with open(self.record) as f:
            rec = json.load(f)
        self.assertEqual(rec["stdin"], "--help what is in review?")      # the question never reaches argv
        self.assertNotIn("--help what is in review?", rec["argv"])
        self.assertEqual((rec["url"], rec["token"]), (self.url, TOKEN))
        self.assertEqual(os.path.realpath(rec["cwd"]), os.path.realpath(os.path.join(self.tmp.name, "state", "ask")))
        self.assertEqual(rec["argv"][rec["argv"].index("--model") + 1], "haiku")

    def test_follow_up_resumes(self):
        self.post({"text": "and then?", "conversation": "0f8fad5b-d9cb-469f-a165-70867728950e"})
        with open(self.record) as f:
            argv = json.load(f)["argv"]
        self.assertEqual(argv[argv.index("--resume") + 1], "0f8fad5b-d9cb-469f-a165-70867728950e")

    def test_denied_tool_call_is_an_error(self):
        with mock.patch.dict(os.environ, {"FAKE_MODE": "denied"}):
            events = self.post({"text": "q"})[1]
        self.assertEqual(events[-1]["error"], "tool calls denied: mcp__switchyard__get_task")

    def test_refusals(self):
        # AC4
        self.assertEqual(self.post({"text": "q"}, token=None)[0], 401)
        self.assertEqual(self.post({"text": "q"}, origin="http://evil.test")[0], 403)
        self.assertEqual(self.post({"text": "q"}, path="/api/other")[0], 404)
        for bad in ({"text": ""}, {"text": "x" * 4001}, {"text": "q", "conversation": "--resume"}, ["q"], b"nope"):
            self.assertEqual(self.post(bad)[0], 400, bad)
        self.server.asker.lock.acquire()
        try:
            self.assertEqual(self.post({"text": "q"}), (409, {"error": "another question is being answered"}))
        finally:
            self.server.asker.lock.release()
        self.usage[:] = [{"agent": "claude", "window": "five_hour", "used_pct": 80.0, "resets_at": 0, "source": "statusline",
                          "observed_at": int(time.time())}]
        self.c.run_source("claude_usage")
        status, body = self.post({"text": "q"})
        self.assertEqual(status, 429)
        self.assertIn("five_hour usage 80% is at or over the ceiling 80%", body["error"])
        self.usage[0]["observed_at"] = int(time.time()) - 1000          # stale: counts as unknown (D11)
        self.c.run_source("claude_usage")
        self.assertEqual(self.post({"text": "q"})[0], 200)

    def test_after_try_now_ask_is_not_held_by_the_reading_that_was_set_aside(self):
        """docs/designs/usage-limit.md section 3: Ask sets aside the same full reading as the stages, until there is news of its window."""
        db = Store(os.path.join(self.tmp.name, "runs.db"))
        self.addCleanup(db.close)
        self.server.runner = runner.Runner(self.c.config, db, self.c)
        now = int(time.time())
        self.usage[:] = [{"agent": "claude", "window": "five_hour", "used_pct": 100.0, "resets_at": now + 3600, "source": "statusline",
                          "observed_at": now}]
        self.c.run_source("claude_usage")
        db.event("stage_limited", {"seq": 1, "name": "author", "agent": "claude", "window": "five_hour", "resets_at": now + 3600, "until": now + 3660})
        self.assertEqual(self.post({"text": "q"})[0], 429)
        db.event("owner_action", {"action": "try_now", "agent": "claude"})
        self.assertEqual(self.post({"text": "q"})[0], 200)
        self.usage[0].update(resets_at=now + 21600, observed_at=int(time.time()) + 5)          # a new window, still full
        self.c.run_source("claude_usage")
        status, body = self.post({"text": "q"})
        self.assertEqual(status, 429)
        self.assertIn("at or over the ceiling", body["error"])

    def test_a_usage_limit_refusal_still_in_force_refuses_ask(self):
        """docs/designs/usage-limit.md U3: with the only usage reading too old to count, the stored refusal still refuses."""
        db = Store(os.path.join(self.tmp.name, "runs.db"))
        self.addCleanup(db.close)
        ahead = [0]
        self.server.runner = runner.Runner(self.c.config, db, self.c, clock=lambda: time.time() + ahead[0])
        self.usage[:] = [{"agent": "claude", "window": "five_hour", "used_pct": 100.0, "resets_at": 0, "source": "statusline",
                          "observed_at": int(time.time()) - 5000}]
        self.c.run_source("claude_usage")

        def limited(until):
            db.event("stage_limited", {"seq": 1, "name": "author", "agent": "claude", "window": "five_hour", "resets_at": until - 60, "until": until})

        limited(int(time.time()) + 3600)
        status, body = self.post({"text": "q"})
        self.assertEqual(status, 429)
        self.assertIn("refused by the usage limit (five_hour window)", body["error"])
        ahead[0] = 3600                                                  # its time has passed
        self.assertEqual(self.post({"text": "q"})[0], 200)


class AskDisconnect(Fixture):
    ask_seconds = 2            # the fake sleeps 30 s and teardown waits for the Ask cap: 15 s made this one test 8% of the suite
    def test_closed_page_frees_the_slot_at_once(self):
        # code review P1.6: claude kept the slot until its next write, so the page's next question got 409
        with mock.patch.dict(os.environ, {"FAKE_MODE": "sleep"}):
            raw = json.dumps({"text": "q"}).encode()
            sock = socket.create_connection(("127.0.0.1", self.port))
            sock.sendall(b"POST /api/ask HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n%s: %s\r\nContent-Type: application/json\r\n"
                         b"Content-Length: %d\r\n\r\n" % (self.port, web.TOKEN_HEADER.encode(), TOKEN.encode(), len(raw)) + raw)
            self.assertIn(b"200", sock.recv(64))
            sock.close()
            deadline = time.monotonic() + 3
            status = None
            while time.monotonic() < deadline:
                status = self.post({"text": "q2"})[0] if not self.server.asker.lock.locked() else None
                if status:
                    break
                time.sleep(0.1)
        self.assertEqual(status, 200)

    def test_an_ask_the_client_ended_is_no_failure(self):
        db = record_events(self)
        with mock.patch.dict(os.environ, {"FAKE_MODE": "sleep"}):
            raw = json.dumps({"text": "q"}).encode()
            sock = socket.create_connection(("127.0.0.1", self.port))
            sock.sendall(b"POST /api/ask HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n%s: %s\r\nContent-Type: application/json\r\n"
                         b"Content-Length: %d\r\n\r\n" % (self.port, web.TOKEN_HEADER.encode(), TOKEN.encode(), len(raw)) + raw)
            self.assertIn(b"200", sock.recv(64))
            sock.close()
            self.assertTrue(self.server.asker.lock.acquire(timeout=5))     # the route has finished with this Ask
            self.server.asker.lock.release()
        self.assertEqual(records.query(db, kind="run_error"), [])


class AskFailure(Fixture):
    def test_an_ask_that_failed_is_a_run_error(self):
        db = record_events(self)
        with mock.patch.dict(os.environ, {"FAKE_MODE": "crash"}):
            error = self.post({"text": "q"})[1][-1]["error"]
        self.assertEqual([(e["data"]["what"], e["data"]["error"]) for e in records.query(db, kind="run_error")], [("ask", error)])


def record_events(test):
    """Give the server of a Fixture a store, as a runner has it."""
    db = Store(os.path.join(test.tmp.name, "events.sqlite3"))
    test.addCleanup(db.close)
    test.server.runner = SimpleNamespace(store=db, limit_refusal=lambda agent: None, without_set_aside=lambda agent, readings: readings)
    return db


class AskStateDir(Fixture):
    def test_unwritable_state_dir_is_reported(self):
        # code review P1.6: makedirs failed after the 200 headers and the page got an empty stream
        with open(os.path.join(self.tmp.name, "state"), "w"):
            pass                                  # a file where the directory should be
        status, events = self.post({"text": "q"})
        self.assertEqual(status, 200)
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0]["error"].startswith("cannot start claude: "), events)


class AskCrash(Fixture):
    def test_exit_without_result_is_reported(self):
        with mock.patch.dict(os.environ, {"FAKE_MODE": "crash"}):
            status, events = self.post({"text": "q"})
        self.assertEqual(status, 200)
        self.assertEqual(events, [{"type": "done", "conversation": None, "error": "claude exited 3: noise noise boom: not logged in"}])


class AskTimeout(Fixture):
    ask_seconds = 1

    def test_killed_after_seconds(self):
        start = time.monotonic()
        with mock.patch.dict(os.environ, {"FAKE_MODE": "sleep"}):
            status, events = self.post({"text": "q"})
        self.assertLess(time.monotonic() - start, 10)
        self.assertEqual(events, [{"type": "done", "conversation": None, "error": "no answer within 1 s"}])


if __name__ == "__main__":
    unittest.main()
