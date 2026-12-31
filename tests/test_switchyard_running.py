"""Tests for the Running panel's server side, pending actions and the MCP action tools (P2c-4, docs/designs/workflow.md AC1 to AC4).

The runner, the fake `claude` and the fake `gh` are those of test_switchyard_runner; here they sit behind a real `web.Server`."""
import http.client
import json
import os
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from switchyard.runs import collector, pending
from switchyard.agents import mcp
from switchyard import web  # noqa: E402
from test_switchyard_runner import PASS, Base  # noqa: E402
from test_switchyard_runs import task  # noqa: E402

TOKEN = "test-token-0123456789"
ASKS = "## Questions for the owner\nWhich file name?\n"


class Fixture(Base):
    def serve(self, r=None, sessions=None, clock=None):
        r = r or self.make()
        self.runner = r
        self.collector = collector.Collector(r.config, sources={"hand_sessions": lambda: sessions or [], "tasks": None})
        self.collector.sources["tasks"] = self.collector.read_tasks
        for name in ("hand_sessions", "tasks"):
            self.collector.run_source(name)
        self.server = web.Server(0, self.collector, token=TOKEN, runner=r)
        if clock:
            self.server.pending.clock = clock
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close()))
        return r

    def call(self, method, path, body=None, token=TOKEN, host=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        h = {"Host": host or f"127.0.0.1:{self.port}", **(headers or {})}
        if token:
            h[web.TOKEN_HEADER] = token
        data = json.dumps(body).encode() if body is not None else None
        if data is not None:
            h["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=h)
        res = conn.getresponse()
        raw = res.read()
        conn.close()
        try:
            return res.status, json.loads(raw)
        except ValueError:
            return res.status, raw

    def state(self):
        return self.call("GET", "/api/state")[1]

    def wait_for(self, predicate, what, timeout=30):
        deadline = time.time() + timeout
        while time.time() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.05)
        self.fail(f"timed out waiting for {what}")

    def run_of(self, run_id):
        return next((r for r in self.state()["runs"] if r["id"] == run_id), None)

    def start_over_http(self, ref="1"):
        status, out = self.call("POST", "/api/runs", {"project": "ex", "task_ref": ref})
        self.assertEqual(status, 200, out)
        return out["run_id"]


class RunningPanel(Fixture):
    def test_state_carries_the_running_run_with_stage_elapsed_and_caps_and_stop_ends_it(self):
        self.behavior({"author": {"sleep": 60}})
        self.serve()
        run_id = self.start_over_http()
        run = self.wait_for(lambda: (r := self.run_of(run_id)) and r["stage"] and r["stage"]["status"] == "running" and r, "a running stage")
        self.assertEqual((run["status"], run["project"], run["key"], run["stage"]["name"], run["stage"]["agent"]), ("running", "ex", "L-1", "author", "claude"))
        self.assertEqual(run["stage"]["caps"], {"turns": 50, "seconds": 2700})
        self.assertEqual(run["run_caps"], {"turns": 215, "seconds": 9900})
        self.assertIsInstance(run["turns"], int)
        self.assertGreaterEqual(run["seconds"], 0)
        self.assertGreater(run["stage"]["started_at"], 0)
        self.assertIsNone(run["outcome"])
        self.assertTrue(self.state()["runner"])
        self.assertEqual(self.call("POST", f"/api/runs/{run_id}/stop")[0], 200)
        ended = self.wait_for(lambda: (r := self.run_of(run_id)) and r["status"] == "ended" and r, "the run to end")
        self.assertEqual(ended["outcome"], "stopped")
        self.runner.join(run_id, 15)

    def test_a_change_of_a_run_wakes_the_event_stream(self):
        self.behavior({"author": {"sleep": 60}})
        self.serve()
        version, _ = self.collector.state()
        run_id = self.start_over_http()
        new_version, state = self.collector.wait(version, 10)
        self.assertGreater(new_version, version)
        self.assertTrue(any(r["id"] == run_id for r in state["runs"]))
        self.call("POST", f"/api/runs/{run_id}/stop")
        self.runner.join(run_id, 15)

    def test_the_whole_pipeline_through_http_author_review_push_pr_and_the_detail(self):
        self.behavior({"review": {"text": PASS}})
        self.serve()
        run_id = self.start_over_http()
        self.runner.join(run_id, 60)
        run = self.run_of(run_id)
        self.assertEqual((run["status"], run["outcome"]), ("ended", "review_ready"))
        self.assertTrue(run["pr_url"].startswith("https://"))
        status, detail = self.call("GET", f"/api/runs/{run_id}")
        self.assertEqual(status, 200)
        self.assertEqual([s["name"] for s in detail["stages"]], ["author", "review"])
        self.assertTrue(all(s["status"] == "succeeded" for s in detail["stages"]))
        self.assertIn("AC1: PASS", detail["stages"][1]["output"])
        self.assertIn("Pull request:", detail["summary"])
        self.assertIn("run_summary", [e["kind"] for e in detail["events"]])
        self.assertNotIn("usage", [e["kind"] for e in detail["events"]])
        self.assertEqual(self.call("GET", "/api/runs/nope")[0], 404)

    def test_a_run_waiting_for_an_answer_shows_its_questions_and_the_answer_goes_through(self):
        self.behavior({"author": {"texts": [ASKS, "done"]}, "review": {"text": PASS}})
        self.serve()
        run_id = self.start_over_http()
        waiting = self.wait_for(lambda: (r := self.run_of(run_id)) and r["status"] == "waiting" and r, "a waiting run")
        self.assertIn("Which file name?", waiting["questions"])
        self.assertEqual(self.call("POST", f"/api/runs/{run_id}/answer", {"text": ""})[0], 400)
        self.assertEqual(self.call("POST", f"/api/runs/{run_id}/answer", {"text": "notes.txt"})[0], 200)
        ended = self.wait_for(lambda: (r := self.run_of(run_id)) and r["status"] == "ended" and r, "the run to end")
        self.assertEqual(ended["outcome"], "review_ready")
        self.assertEqual(self.call("POST", f"/api/runs/{run_id}/answer", {"text": "again"})[0], 409)       # no longer waiting
        self.runner.join(run_id, 15)

    def test_a_waiting_run_can_be_stopped(self):
        self.behavior({"author": {"texts": [ASKS]}})
        self.serve()
        run_id = self.start_over_http()
        self.wait_for(lambda: (r := self.run_of(run_id)) and r["status"] == "waiting", "a waiting run")
        self.assertEqual(self.call("POST", f"/api/runs/{run_id}/stop")[0], 200)
        self.assertEqual(self.run_of(run_id)["outcome"], "stopped")

    def test_a_task_with_an_active_run_is_refused_with_409_and_ended_runs_are_listed_newest_first(self):
        self.behavior({"author": {"sleep": 60}})
        self.serve()
        run_id = self.start_over_http()
        self.wait_for(lambda: self.run_of(run_id), "the run")
        status, out = self.call("POST", "/api/runs", {"project": "ex", "task_ref": "1"})
        self.assertEqual((status, out["refused"]), (409, "claim"))
        self.call("POST", f"/api/runs/{run_id}/stop")
        self.runner.join(run_id, 15)
        self.assertEqual([r["id"] for r in self.state()["runs"]], [run_id])

    def test_the_task_view_lists_the_runs_of_the_task(self):
        self.behavior({"review": {"text": PASS}})
        self.serve()
        run_id = self.start_over_http()
        self.runner.join(run_id, 60)
        status, view = self.call("GET", "/api/tasks/ex/1/view")
        self.assertEqual(status, 200, view)
        self.assertEqual([r["id"] for r in view["runs"]], [run_id])
        status, other = self.call("GET", "/api/tasks/ex/2/view")
        self.assertEqual(other["runs"], [])

    def test_a_server_without_runs_has_none_and_says_so(self):
        self.collector = collector.Collector(self.make().config, sources={})
        self.server = web.Server(0, self.collector, token=TOKEN)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close()))
        state = self.state()
        self.assertEqual((state["runs"], state["pending"], state["runner"]), ([], [], False))
        self.assertEqual(self.call("GET", "/api/runs/x")[0], 404)


class Rejections(Fixture):
    def test_the_new_routes_refuse_a_missing_token_a_wrong_host_and_a_cross_origin(self):
        self.serve()
        routes = [("GET", "/api/runs/x", None), ("POST", "/api/runs/x/stop", None), ("POST", "/api/runs/x/answer", {"text": "a"}),
                  ("POST", "/api/sessions/x/stop", None), ("POST", "/api/pending/x/confirm", None), ("POST", "/api/pending/x/cancel", None),
                  ("POST", "/api/runs", {}), ("POST", "/api/worktrees/x/remove", None), ("GET", "/api/events", None)]
        for method, path, body in routes:
            with self.subTest(route=f"{method} {path}"):
                self.assertEqual(self.call(method, path, body, token=None)[0], 401)
                self.assertEqual(self.call(method, path, body, token="wrong")[0], 401)
                self.assertEqual(self.call(method, path, body, host="evil.example")[0], 403)
                if method == "POST":
                    self.assertEqual(self.call(method, path, body, headers={"Origin": "http://evil.example"})[0], 403)

    def test_confirm_and_cancel_are_for_the_page_only(self):
        self.serve()
        for how in ("confirm", "cancel"):
            self.assertEqual(self.call("POST", f"/api/pending/x/{how}", headers={"X-Switchyard-Origin": "mcp"})[0], 403)
        self.assertEqual(self.call("POST", "/api/worktrees/x/remove", headers={"X-Switchyard-Origin": "mcp"})[0], 403)
        self.assertEqual(self.call("POST", "/api/pending/nope/confirm")[0], 404)

    def test_a_pending_action_whose_path_names_no_action_is_answered_not_crashed(self):
        self.serve()
        action = self.server.pending.propose("start_run", "POST", "/api/nothing", {}, "x")
        status, out = self.call("POST", f"/api/pending/{action.id}/confirm")
        self.assertEqual(status, 404, out)
        self.assertIn("no action", out["error"])


class PendingActions(Fixture):
    MCP = {"X-Switchyard-Origin": "mcp"}

    def propose(self, path, body=None):
        status, out = self.call("POST", path, body, headers=self.MCP)
        self.assertEqual(status, 200, out)
        self.assertIn("pending", out)
        return out

    def test_a_proposed_start_changes_nothing_until_confirm_and_then_starts_the_run(self):
        self.behavior({"review": {"text": PASS}})
        r = self.serve()
        out = self.propose("/api/runs", {"project": "ex", "task_ref": "1"})
        self.assertEqual(out["summary"], "Start a run on ex: L-1 Task 1")
        self.assertEqual(r.store.runs(), [])                                            # nothing happened
        self.assertEqual(self.task_state("1"), "Todo")
        listed = self.state()["pending"]
        self.assertEqual([(p["id"], p["tool"], p["summary"]) for p in listed], [(out["pending"], "start_run", "Start a run on ex: L-1 Task 1")])
        self.assertNotIn("body", listed[0])
        status, done = self.call("POST", f"/api/pending/{out['pending']}/confirm")
        self.assertEqual(status, 200, done)
        self.assertEqual(done["confirmed"], out["pending"])
        r.join(done["run_id"], 60)
        self.assertEqual(r.store.run(done["run_id"])["outcome"], "review_ready")
        self.assertEqual(self.state()["pending"], [])
        self.assertEqual(self.call("POST", f"/api/pending/{out['pending']}/confirm")[0], 404)       # once
        kinds = self.kinds(r)
        self.assertIn("action_proposed", kinds)
        self.assertIn("action_confirmed", kinds)

    def test_a_pending_action_expires_after_ten_minutes_on_an_injected_clock(self):
        now = [1000.0]
        r = self.serve(clock=lambda: now[0])
        out = self.propose("/api/runs", {"project": "ex", "task_ref": "1"})
        now[0] += pending.TTL_S - 1
        self.assertEqual(len(self.state()["pending"]), 1)
        now[0] += 2
        self.assertEqual(self.state()["pending"], [])
        self.assertEqual(self.call("POST", f"/api/pending/{out['pending']}/confirm")[0], 404)
        self.assertEqual(r.store.runs(), [])
        self.assertIn("action_expired", self.kinds(r))
        self.assertEqual(pending.TTL_S, 600)

    def test_cancel_removes_it_and_changes_nothing(self):
        r = self.serve()
        out = self.propose("/api/runs", {"project": "ex", "task_ref": "1"})
        self.assertEqual(self.call("POST", f"/api/pending/{out['pending']}/cancel")[0], 200)
        self.assertEqual((self.state()["pending"], r.store.runs()), ([], []))
        self.assertIn("action_cancelled", self.kinds(r))

    def test_the_gates_are_checked_again_when_the_owner_confirms(self):
        r = self.serve()
        out = self.propose("/api/runs", {"project": "ex", "task_ref": "1"})
        data = self.tracker_data()
        next(t for t in data["tasks"] if t["ref"] == "1")["plan_approved"] = False          # the owner withdrew the plan meanwhile
        self.write_tracker(data["tasks"])
        status, done = self.call("POST", f"/api/pending/{out['pending']}/confirm")
        self.assertEqual((status, done["refused"]), (409, "is_ready"))
        self.assertEqual(r.store.runs(), [])

    def test_a_proposal_is_checked_like_the_pages_request(self):
        self.serve()
        for body, code in (({}, 400), ({"project": "nope", "task_ref": "1"}, 404), ({"project": "ex"}, 400)):
            self.assertEqual(self.call("POST", "/api/runs", body, headers=self.MCP)[0], code, body)
        self.assertEqual(self.call("POST", "/api/runs/none/stop", headers=self.MCP)[0], 404)
        self.assertEqual(self.call("POST", "/api/runs/none/answer", {"text": "x"}, headers=self.MCP)[0], 404)
        self.assertEqual(self.call("POST", "/api/sessions/none/stop", headers=self.MCP)[0], 404)
        self.assertEqual(self.state()["pending"], [])

    def test_a_proposal_for_a_task_that_already_has_a_run_is_refused_at_once(self):
        self.behavior({"author": {"sleep": 60}})
        self.serve()
        run_id = self.start_over_http()
        self.wait_for(lambda: self.run_of(run_id), "the run")
        self.assertEqual(self.call("POST", "/api/runs", {"project": "ex", "task_ref": "1"}, headers=self.MCP)[0], 409)
        self.call("POST", f"/api/runs/{run_id}/stop")
        self.runner.join(run_id, 15)

    def test_stop_and_answer_proposals_show_what_they_will_do_and_act_on_confirm(self):
        self.behavior({"author": {"texts": [ASKS, "done"]}, "review": {"text": PASS}})
        r = self.serve()
        run_id = self.start_over_http()
        self.wait_for(lambda: (x := self.run_of(run_id)) and x["status"] == "waiting", "a waiting run")
        answer = self.propose(f"/api/runs/{run_id}/answer", {"text": "notes.txt " + "x" * 300})
        self.assertEqual(answer["summary"], f"Answer run {run_id[:8]} (ex: L-1 Task 1), in full:\nnotes.txt " + "x" * 300)       # all of it, nothing hidden
        self.assertEqual(self.run_of(run_id)["status"], "waiting")                          # not answered yet
        stop = self.propose(f"/api/runs/{run_id}/stop")
        self.assertEqual(stop["summary"], f"Stop run {run_id[:8]} (ex: L-1 Task 1)")
        self.assertEqual(self.call("POST", f"/api/pending/{answer['pending']}/confirm")[0], 200)
        self.runner.join(run_id, 60)
        self.assertEqual(r.store.run(run_id)["outcome"], "review_ready")
        self.assertEqual(self.call("POST", f"/api/pending/{stop['pending']}/confirm")[0], 409)       # the run has ended since

    def test_a_model_cannot_flood_the_owner_with_proposals(self):
        self.serve()
        for _ in range(pending.MAX_PENDING):
            self.propose("/api/runs", {"project": "ex", "task_ref": "1"})
        status, out = self.call("POST", "/api/runs", {"project": "ex", "task_ref": "1"}, headers=self.MCP)
        self.assertEqual(status, 429, out)
        self.assertEqual(len(self.state()["pending"]), pending.MAX_PENDING)

    def test_a_proposal_names_a_real_task_by_its_title_and_has_no_hidden_text(self):
        self.serve()
        self.assertEqual(self.call("POST", "/api/runs", {"project": "ex", "task_ref": "nonexistent"}, headers=self.MCP)[0], 404)
        self.assertEqual(self.call("POST", "/api/runs", {"project": "ex", "task_ref": "x" * 5000}, headers=self.MCP)[0], 400)
        self.assertEqual(self.call("POST", "/api/runs", {"project": "ex", "task_ref": "1\nline"}, headers=self.MCP)[0], 400)
        self.assertEqual(self.call("POST", "/api/runs/none/answer", {"text": "x" * 4001}, headers=self.MCP)[0], 404)       # the run is looked up first
        self.behavior({"author": {"texts": [ASKS]}})
        run_id = self.start_over_http()
        self.wait_for(lambda: (x := self.run_of(run_id)) and x["status"] == "waiting", "a waiting run")
        self.assertEqual(self.call("POST", f"/api/runs/{run_id}/answer", {"text": "x" * 4001}, headers=self.MCP)[0], 400)
        out = self.propose(f"/api/runs/{run_id}/answer", {"text": "ok\u202e\x1b[2Jevil\nsecond line"})
        self.assertNotIn("\u202e", out["summary"])
        self.assertNotIn("\x1b", out["summary"])
        self.assertTrue(out["summary"].endswith("second line"))
        self.call("POST", f"/api/runs/{run_id}/stop")
        self.runner.join(run_id, 15)

    def test_the_audit_says_what_came_of_a_confirm_and_a_second_confirm_finds_nothing(self):
        r = self.serve()
        out = self.propose("/api/runs", {"project": "ex", "task_ref": "1"})
        data = self.tracker_data()
        next(t for t in data["tasks"] if t["ref"] == "1")["plan_approved"] = False
        self.write_tracker(data["tasks"])
        self.assertEqual(self.call("POST", f"/api/pending/{out['pending']}/confirm")[0], 409)
        self.assertEqual(self.call("POST", f"/api/pending/{out['pending']}/confirm")[0], 404)
        confirmed = [e for e in r.store.events() if e["kind"] == "action_confirmed"]
        self.assertEqual([e["data"]["status"] for e in confirmed], [409])

    def test_a_session_stop_proposal_names_the_session(self):
        self.serve(sessions=[{"id": "live1", "name": "refactor", "status": "busy"}])
        out = self.propose("/api/sessions/live1/stop")
        self.assertEqual(out["summary"], "Stop the session refactor")


class McpTools(Fixture):
    """The five P2 tools, called through the MCP server's own code against the running server."""

    def setUp(self):
        super().setUp()
        self.env = mock.patch.dict(os.environ, {"SWITCHYARD_TOKEN": TOKEN})
        self.env.start()
        self.addCleanup(self.env.stop)

    def tool(self, name, args):
        os.environ["SWITCHYARD_URL"] = f"http://127.0.0.1:{self.port}"
        t = next(t for t in mcp.TOOLS if t.name == name)
        out = mcp.call_tool(t, args)
        return out["isError"], json.loads(out["content"][0]["text"]) if not out["isError"] else out["content"][0]["text"]

    def test_the_action_tools_create_pending_actions_and_change_nothing(self):
        self.behavior({"author": {"texts": [ASKS]}})
        r = self.serve(sessions=[{"id": "live1", "name": "refactor", "status": "busy"}])
        run_id = self.start_over_http()
        self.wait_for(lambda: (x := self.run_of(run_id)) and x["status"] == "waiting", "a waiting run")
        before = len(self.state()["pending"])
        for name, args, summary in (
                ("start_run", {"project": "ex", "task_ref": "2"}, "Start a run on ex: L-2 Task 2"),
                ("stop_run", {"id": run_id}, f"Stop run {run_id[:8]} (ex: L-1 Task 1)"),
                ("answer_run", {"id": run_id, "text": "notes.txt"}, f"Answer run {run_id[:8]} (ex: L-1 Task 1), in full:\nnotes.txt"),
                ("stop_session", {"id": "live1"}, "Stop the session refactor")):
            with self.subTest(tool=name):
                error, out = self.tool(name, args)
                self.assertFalse(error, out)
                self.assertEqual(out["summary"], summary)
                self.assertTrue(out["pending"])
        self.assertEqual(len(self.state()["pending"]), before + 4)
        self.assertEqual(self.run_of(run_id)["status"], "waiting")                          # still waiting: no answer, no stop
        self.assertEqual([x["task_ref"] for x in r.store.runs()], ["1"])                    # no run was started for task 2
        self.call("POST", f"/api/runs/{run_id}/stop")

    def test_get_run_reads_and_overview_counts_runs_and_pending(self):
        self.behavior({"author": {"texts": [ASKS]}})
        self.serve()
        run_id = self.start_over_http()
        self.wait_for(lambda: (x := self.run_of(run_id)) and x["status"] == "waiting", "a waiting run")
        error, detail = self.tool("get_run", {"id": run_id})
        self.assertFalse(error)
        self.assertEqual((detail["id"], detail["status"], detail["stages"][0]["name"]), (run_id, "waiting", "author"))
        self.assertIn("Which file name?", detail["questions"])
        self.tool("stop_run", {"id": run_id})
        error, overview = self.tool("get_overview", {})
        self.assertEqual((overview["pending_actions"], [(r["id"], r["status"], r["stage"]) for r in overview["runs"]]),
                         (1, [(run_id, "waiting", "author")]))
        self.assertTrue(self.tool("get_run", {"id": "nope"})[0])                            # a clear error, not a crash
        self.call("POST", f"/api/runs/{run_id}/stop")

    def test_tool_arguments_are_checked(self):
        self.serve()
        self.assertTrue(self.tool("start_run", {"project": "ex"})[0])
        self.assertTrue(self.tool("answer_run", {"id": "x"})[0])
        self.assertTrue(self.tool("stop_run", {"id": "x", "extra": "y"})[0])


class PendingUnit(unittest.TestCase):
    def test_listing_orders_by_age_prunes_and_records(self):
        now, seen = [0.0], []
        p = pending.Pending(clock=lambda: now[0], record=lambda kind, data: seen.append(kind))
        a = p.propose("stop_run", "POST", "/api/runs/1/stop", {}, "one")
        now[0] = 100
        b = p.propose("stop_run", "POST", "/api/runs/2/stop", {}, "two")
        self.assertEqual([x["summary"] for x in p.listing()], ["one", "two"])
        now[0] = 650
        self.assertEqual([x["summary"] for x in p.listing()], ["two"])
        self.assertIsNone(p.take(a.id))
        self.assertEqual(p.take(b.id).summary, "two")
        self.assertIsNone(p.take(b.id))
        self.assertEqual(seen, ["action_proposed", "action_proposed", "action_expired"])


if __name__ == "__main__":
    unittest.main()
