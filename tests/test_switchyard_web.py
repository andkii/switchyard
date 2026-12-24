"""Tests for switchyard/web/ over a real socket on 127.0.0.1: token, Host check, static map, event stream.
Run: python3 -m unittest discover -s tests -v
"""
import contextlib
import http.client
import io
import json
import os
import sys
import tempfile
import textwrap
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from switchyard.runs import collector, records, store
from switchyard.runs.store import Store
from switchyard.configuration import config
from switchyard.core import logs
from switchyard import web  # noqa: E402
from switchyard.web.routes.base import RouteBase  # noqa: E402

TOKEN = "test-token-0123456789"
STATE_KEYS = {"projects", "hand_sessions", "tasks", "prs", "usage"}


class Web(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = config.parse({
            "usage": {"ceiling_pct": {"five_hour": 80, "seven_day": 85}, "max_age_s": 900},
            "agents": {"claude": {"command": "claude"}},
            "trackers": {"t": {"command": ["true"]}},
            "projects": [{"id": "ex", "repo": self.tmp.name, "default_branch": "main", "tracker": "t",
                          "tracker_project": "P"}],
        })
        self.sessions = []
        self.collector = collector.Collector(cfg, sources={"hand_sessions": lambda: list(self.sessions)})
        self.server = web.Server(0, self.collector, token=TOKEN)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def request(self, path, host=None, token=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Host": host or f"127.0.0.1:{self.port}"}
        if token is not None:
            headers[web.TOKEN_HEADER] = token
        conn.request("GET", path, headers=headers)
        res = conn.getresponse()
        body = res.read()
        conn.close()
        return res, body

    def test_binds_loopback_only(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")

    def test_state_needs_token(self):
        self.assertEqual(self.request("/api/state")[0].status, 401)
        self.assertEqual(self.request("/api/state", token="wrong")[0].status, 401)
        res, body = self.request("/api/state", token=TOKEN)
        self.assertEqual(res.status, 200)
        self.assertTrue(STATE_KEYS <= set(json.loads(body)))

    def test_events_need_token(self):
        self.assertEqual(self.request("/api/events")[0].status, 401)

    def test_host_checked(self):
        for host in ("example.test", f"example.test:{self.port}", "127.0.0.1:1", "127.0.0.1"):
            with self.subTest(host=host):
                self.assertEqual(self.request("/api/state", host=host, token=TOKEN)[0].status, 403)
                self.assertEqual(self.request("/", host=host)[0].status, 403)
        self.assertEqual(self.request("/api/state", host=f"localhost:{self.port}", token=TOKEN)[0].status, 200)

    def test_static_from_fixed_map(self):
        res, body = self.request("/")
        self.assertEqual(res.status, 200)
        self.assertIn(b'type="module" src="/js/main.js"', body)
        self.assertEqual(res.getheader("Content-Security-Policy"), "default-src 'self'")
        self.assertTrue(self.request("/js/main.js")[0].getheader("Content-Type").startswith("text/javascript"))
        self.assertTrue(self.request("/app.css")[0].getheader("Content-Type").startswith("text/css"))
        res, body = self.request("/logo.png")
        self.assertEqual((res.status, res.getheader("Content-Type")), (200, "image/png"))
        self.assertTrue(body.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertIn(b'rel="icon"', self.request("/")[1])
        for path in ("/index.html", "/../web/__init__.py", "/static/app.js", "/app.js", "/js/../web/__init__.py", "/js/nothing.js", "/js/", "/api/nothing"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path, token=TOKEN)[0].status, 404)

    def test_event_stream(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", "/api/events", headers={web.TOKEN_HEADER: TOKEN})
        res = conn.getresponse()
        self.assertEqual(res.status, 200)
        self.assertEqual(res.getheader("Content-Type"), "text/event-stream")
        self.assertEqual(res.getheader("X-Content-Type-Options"), "nosniff")

        def next_event():
            lines = []
            while (line := res.fp.readline().decode()) != "\n":
                lines.append(line.rstrip("\n"))
            return lines

        first = next_event()
        self.assertEqual(first[0], "event: state")
        self.assertEqual(json.loads(first[1][len("data: "):])["hand_sessions"], [])
        self.sessions.append({"session_id": "s1", "state": "blocked"})
        self.collector.run_source("hand_sessions")
        second = next_event()
        self.assertEqual(json.loads(second[1][len("data: "):])["hand_sessions"][0]["state"], "blocked")
        conn.close()


TASK = {"ref": "r1", "key": "EX-1", "title": "One", "url": "https://example.test/EX-1", "state": "Todo",
        "category": "unstarted", "parent_ref": None, "kind": None, "brief": "Do one.", "criteria": ["AC1 one"],
        "plan_approved": True}


def write_exe(directory, name, body):
    path = os.path.join(directory, name)
    with open(path, "w") as f:
        f.write(f"#!{sys.executable}\n" + textwrap.dedent(body))
    os.chmod(path, 0o755)
    return path


class TrackerStates(unittest.TestCase):
    """GET /api/state and GET /api/closed/<project> with two projects whose trackers have different states (design 5B.4)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.log = os.path.join(d, "requests")

        def tracker(name, states, closed):
            return write_exe(d, name, f"""
                import json, sys
                req = json.load(sys.stdin)
                open({self.log!r}, "a").write(json.dumps([{name!r}, req]) + "\\n")
                if req["op"] == "list" and req["categories"] == ["completed", "cancelled"]:
                    print(json.dumps({{"tasks": {closed!r}, "states": {states!r}}}))
                elif req["op"] == "list":
                    print(json.dumps({{"tasks": [{TASK!r}], "states": {states!r}}}))
                else:
                    sys.exit(1)
                """)
        states_a = [{"name": "Todo", "category": "unstarted"}, {"name": "Done", "category": "completed"}]
        states_b = [{"name": "Triage", "category": "started"}, {"name": "QA", "category": "started"},
                    {"name": "Shipped", "category": "completed"}]
        old = dict(TASK, ref="r9", key="EX-9", state="Done", category="completed")
        cfg = config.parse({
            "usage": {"ceiling_pct": {"five_hour": 80, "seven_day": 85}, "max_age_s": 900},
            "agents": {"claude": {"command": "claude"}},
            "trackers": {"a": {"command": [tracker("a", states_a, [old])]}, "b": {"command": [tracker("b", states_b, [])]},
                         "broken": {"command": ["false"]}},
            "projects": [{"id": "one", "repo": d, "default_branch": "main", "tracker": "a", "tracker_project": "P1"},
                         {"id": "two", "repo": d, "default_branch": "main", "tracker": "b", "tracker_project": "P2",
                          "state_in_progress": "Triage", "state_in_review": "QA"},
                         {"id": "bad", "repo": d, "default_branch": "main", "tracker": "broken", "tracker_project": "P3"}],
        })
        c = collector.Collector(cfg)
        c.run_source("tasks")
        self.server = web.Server(0, c, token=TOKEN)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def get(self, path, token=TOKEN):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", path, headers={web.TOKEN_HEADER: token} if token else {})
        res = conn.getresponse()
        body = res.read()
        conn.close()
        return res.status, (json.loads(body) if res.getheader("Content-Type") == "application/json" else body)

    def test_state_carries_each_projects_states_and_open_tasks(self):
        status, state = self.get("/api/state")
        self.assertEqual(status, 200)
        self.assertEqual({p: [s["name"] for s in v] for p, v in state["task_states"].items()},
                         {"one": ["Todo", "Done"], "two": ["Triage", "QA", "Shipped"]})
        self.assertEqual([(t["key"], t["state"], t["category"], t["ready"]) for t in state["tasks"]["one"]],
                         [("EX-1", "Todo", "unstarted", True)])
        self.assertIn("error", state["tasks"]["bad"])                  # one failing tracker does not take the others
        self.assertNotIn("bad", state["task_states"])
        self.assertEqual([(p["id"], p["state_in_progress"], p["state_in_review"]) for p in state["projects"]],
                         [("one", None, None), ("two", "Triage", "QA"), ("bad", None, None)])

    def test_open_tasks_are_listed_by_open_categories_once_per_project(self):
        with open(self.log) as f:
            sent = [json.loads(line) for line in f]
        self.assertEqual(sorted(name for name, _ in sent if name != "false"), ["a", "b"])
        for _, req in sent:
            self.assertEqual(req, {"op": "list", "project": req["project"], "categories": ["backlog", "unstarted", "started"]})

    def test_closed_tasks_are_read_when_asked_not_by_the_collector(self):
        status, body = self.get("/api/closed/one")
        self.assertEqual(status, 200)
        self.assertEqual([t["key"] for t in body["tasks"]], ["EX-9"])
        with open(self.log) as f:
            last = json.loads(f.readlines()[-1])
        self.assertEqual(last, ["a", {"op": "list", "project": "P1", "categories": ["completed", "cancelled"], "limit": 50}])

    def test_closed_errors(self):
        self.assertEqual(self.get("/api/closed/one", token=None)[0], 401)
        self.assertEqual(self.get("/api/closed/nope"), (404, {"error": "unknown project 'nope'"}))
        self.assertEqual(self.get("/api/closed/bad")[0], 502)


class RouteFailure(unittest.TestCase):
    """A web route whose tool call fails leaves an event (observability.md 5.2 row A83, the one test for the routes that call a tool)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        cfg = config.parse({
            "server": {"state_dir": d},
            "usage": {"ceiling_pct": {"five_hour": 80, "seven_day": 85}, "max_age_s": 900},
            "agents": {"claude": {"command": "claude"}},
            "trackers": {"t": {"command": ["false"]}},
            "projects": [{"id": "ex", "repo": d, "default_branch": "main", "tracker": "t", "tracker_project": "P"}],
        })
        c = collector.Collector(cfg, sources={})
        self.store = Store(os.path.join(d, "switchyard.sqlite3"))
        self.server = web.Server(0, c, token=TOKEN, runner=web.Runner(cfg, self.store, c))
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.store.close()
        self.tmp.cleanup()

    def get(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", path, headers={web.TOKEN_HEADER: TOKEN})
        res = conn.getresponse()
        res.read()
        conn.close()
        return res.status

    def test_a_failed_task_read_is_one_tracker_error_event_in_the_window(self):
        self.assertEqual(self.get("/api/tasks/ex/r1"), 502)
        events = records.query(self.store, kind="tracker_error")
        self.assertEqual([(e["data"]["what"], e["task"], e["level"]) for e in events], [("task view", "r1", "error")])
        self.assertEqual(self.get("/api/tasks/ex/r1"), 502)
        self.assertEqual(len(records.query(self.store, kind="tracker_error")), 1)


class RouteFailureKeys(unittest.TestCase):
    """The task column and the throttle of a failed task read, with a last read that has the task (row A83)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        cfg = config.parse({
            "server": {"state_dir": d},
            "usage": {"ceiling_pct": {"five_hour": 80, "seven_day": 85}, "max_age_s": 900},
            "agents": {"claude": {"command": "claude"}},
            "trackers": {"t": {"command": ["false"]}},
            "projects": [{"id": p, "repo": d, "default_branch": "main", "tracker": "t", "tracker_project": p} for p in ("a", "b")],
        })
        c = collector.Collector(cfg, sources={"tasks": lambda: {"a": {"tasks": [dict(TASK)], "states": []}}})
        c.run_source("tasks")
        self.store = Store(os.path.join(d, "switchyard.sqlite3"))
        self.server = web.Server(0, c, token=TOKEN, runner=web.Runner(cfg, self.store, c))
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.store.close()
        self.tmp.cleanup()

    get = RouteFailure.get

    def events(self):
        return sorted((e["data"]["project"], e["task"]) for e in records.query(self.store, kind="tracker_error"))

    def test_the_task_column_has_the_key_when_the_last_read_has_the_task(self):
        self.assertEqual(self.get("/api/tasks/a/r1"), 502)
        self.assertEqual(self.events(), [("a", "EX-1")])

    def test_the_same_ref_in_another_project_is_another_failure(self):
        self.assertEqual(self.get("/api/tasks/a/r2"), 502)
        self.assertEqual(self.get("/api/tasks/b/r2"), 502)
        self.assertEqual(self.events(), [("a", "r2"), ("b", "r2")])


class RouteFailureWithoutAStore(unittest.TestCase):
    """With no runner there is no store: the route still answers, and the failure is a log line."""

    setUp = TrackerStates.setUp
    tearDown = TrackerStates.tearDown
    get = TrackerStates.get

    def test_the_route_answers_and_writes_a_log_line(self):
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            self.assertEqual(self.get("/api/closed/bad")[0], 502)
        self.assertRegex(log.getvalue(), r"ERROR web tracker_error: what=closed tasks:bad error=")

    def test_the_line_is_scrubbed_before_it_is_cut(self):
        secret = "sk-live-0123456789abcdef"
        logs.set_secrets(lambda: [secret])
        self.addCleanup(logs.set_secrets, None)
        log = io.StringIO()
        with contextlib.redirect_stderr(log):       # "what=w error=" and 277 characters put the secret across the cut at 300
            RouteBase.failure(SimpleNamespace(server=SimpleNamespace(runner=None)), "tracker_error",
                              {"what": "w", "error": "x" * 277 + secret})
        self.assertIn("x***", log.getvalue())
        self.assertNotIn(secret[:6], log.getvalue())


class Detail(unittest.TestCase):
    """GET /api/tasks/<project>/<ref> and GET /api/sessions/<id>/logs, with a fake tracker and a fake claude."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        tracker = write_exe(d, "tracker", f"""
            import json, sys
            req = json.load(sys.stdin)
            if req["ref"] != "r1":
                sys.stderr.write("no such task")
                sys.exit(1)
            print(json.dumps({TASK!r}))
            """)
        claude = write_exe(d, "claude", """
            import sys
            if sys.argv[1:] == ["logs", "live1"]:
                sys.stdout.write("\\x1b[1mbuilding\\x1b[0m 10%\\rbuilding 100%\\n")
            elif sys.argv[1:] == ["stop", "live1"]:
                print("Stopped live1")
            elif sys.argv[1] == "stop":
                sys.stderr.write("No session " + sys.argv[2])
                sys.exit(1)
            else:
                print("Couldn't read logs for " + sys.argv[2])
                sys.exit(1)
            """)
        cfg = config.parse({
            "usage": {"ceiling_pct": {"five_hour": 80, "seven_day": 85}, "max_age_s": 900},
            "agents": {"claude": {"command": claude}},
            "trackers": {"t": {"command": [tracker]}},
            "projects": [{"id": "ex", "repo": d, "default_branch": "main", "tracker": "t", "tracker_project": "P"}],
        })
        sessions = [{"id": "live1", "status": "busy"}, {"id": "gone1", "state": "blocked"}, {"id": "gone2", "state": "blocked"}]
        c = collector.Collector(cfg, sources={"hand_sessions": lambda: sessions})
        c.run_source("hand_sessions")
        self.store = Store(os.path.join(d, "switchyard.sqlite3"))
        self.addCleanup(self.store.close)
        self.server = web.Server(0, c, token=TOKEN)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def get(self, path, token=TOKEN):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", path, headers={web.TOKEN_HEADER: token} if token else {})
        res = conn.getresponse()
        body = res.read()
        conn.close()
        return res.status, (json.loads(body) if res.getheader("Content-Type") == "application/json" else body)

    def test_task(self):
        status, task = self.get("/api/tasks/ex/r1")
        self.assertEqual(status, 200)
        self.assertEqual((task["brief"], task["criteria"]), ("Do one.", ["AC1 one"]))

    def test_task_errors(self):
        self.assertEqual(self.get("/api/tasks/ex/r1", token=None)[0], 401)
        self.assertEqual(self.get("/api/tasks/nope/r1"), (404, {"error": "unknown project 'nope'"}))
        status, body = self.get("/api/tasks/ex/r2")
        self.assertEqual(status, 502)
        self.assertIn("no such task", body["error"])
        self.assertEqual(self.get("/api/tasks/ex")[0], 404)

    def test_logs(self):
        self.assertEqual(self.get("/api/sessions/live1/logs"), (200, {"id": "live1", "text": "building 100%\n"}))

    def test_logs_errors(self):
        self.assertEqual(self.get("/api/sessions/live1/logs", token=None)[0], 401)
        self.assertEqual(self.get("/api/sessions/--help/logs")[0], 404)     # never reaches the CLI's argv
        self.assertEqual(self.get("/api/sessions/nope/logs")[0], 404)
        status, body = self.get("/api/sessions/gone1/logs")
        self.assertEqual(status, 502)
        self.assertIn("Couldn't read logs for gone1", body["error"])

    def post(self, path, token=TOKEN, origin=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {web.TOKEN_HEADER: token} if token else {}
        if origin:
            headers["Origin"] = origin
        conn.request("POST", path, headers=headers)
        res = conn.getresponse()
        body = res.read()
        conn.close()
        return res.status, (json.loads(body) if res.getheader("Content-Type") == "application/json" else body)

    def test_stop(self):
        self.assertEqual(self.post("/api/sessions/live1/stop"), (200, {"id": "live1", "stopped": True}))

    def test_stop_errors(self):
        self.assertEqual(self.post("/api/sessions/live1/stop", token=None)[0], 401)
        self.assertEqual(self.post("/api/sessions/live1/stop", origin="http://example.test")[0], 403)
        self.assertEqual(self.post("/api/sessions/--help/stop")[0], 404)     # never reaches the CLI's argv
        status, body = self.post("/api/sessions/gone1/stop")
        self.assertEqual(status, 502)
        self.assertIn("No session gone1", body["error"])

    def run_errors(self):
        return sorted(e["data"]["what"] for e in records.query(self.store, kind="run_error"))

    def test_a_failed_stop_is_an_event_each_time(self):
        self.server.runner = SimpleNamespace(store=self.store)
        self.assertEqual(self.post("/api/sessions/gone1/stop")[0], 502)
        self.assertEqual(self.post("/api/sessions/gone1/stop")[0], 502)
        self.assertEqual(self.run_errors(), ["stop session", "stop session"])

    def test_failed_logs_are_one_event_per_session_in_the_window(self):
        self.server.runner = SimpleNamespace(store=self.store)
        for session in ("gone1", "gone1", "gone2"):
            self.assertEqual(self.get(f"/api/sessions/{session}/logs")[0], 502)
        self.assertEqual(self.run_errors(), ["session logs:gone1", "session logs:gone2"])


class Serve(unittest.TestCase):
    def test_serve_keeps_the_collectors_failures_as_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = config.parse({
                "server": {"state_dir": os.path.join(tmp, "state")},
                "usage": {"ceiling_pct": {"five_hour": 80, "seven_day": 85}, "max_age_s": 900},
                "agents": {"claude": {"command": "claude"}},
                "trackers": {"t": {"command": ["true"]}},
                "projects": [{"id": "ex", "repo": tmp, "default_branch": "main", "tracker": "t", "tracker_project": "P"}],
            })
            events = store.Store(os.path.join(tmp, "s.sqlite3"))
            self.addCleanup(events.close)
            self.addCleanup(setattr, threading, "excepthook", threading.excepthook)     # `serve` sets these for the whole process
            self.addCleanup(setattr, sys, "excepthook", sys.excepthook)
            self.addCleanup(logs.set_secrets, None)
            page = collector.Collector(cfg, sources={})
            server = mock.Mock(restart_requested=False, server_address=("127.0.0.1", 1), token=TOKEN)    # serve_forever returns at once
            server.runner.store = events
            with mock.patch.object(web, "Server", return_value=server), mock.patch.object(web, "make_runner"), \
                    mock.patch.object(web, "make_scheduler", return_value=None), mock.patch.object(web.signal, "signal"), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                web.serve(cfg, page)
                page.note("hand_sessions", "probe failed")
                page.note("hand_sessions", "another")              # inside 300 s: the report `serve` sets is throttled
            self.assertEqual([e["data"]["error"] for e in events.events(kind="source_error")], ["probe failed"])


if __name__ == "__main__":
    unittest.main()
