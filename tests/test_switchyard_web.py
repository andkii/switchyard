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
sys.path.insert(0, os.path.dirname(__file__))

from switchyard.runs import collector, records, store
from switchyard.runs.store import Store
from switchyard.configuration import config
from switchyard.core import logs
from switchyard import web  # noqa: E402
from test_switchyard_runner import Base as RunnerBase  # noqa: E402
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

    def test_without_a_runner_there_are_no_events(self):
        _, body = self.request("/api/state", token=TOKEN)
        self.assertEqual(json.loads(body)["events"], {"count": 0, "events": []})
        self.assertEqual(self.request("/api/eventlog", token=TOKEN)[0].status, 404)

    def test_the_page_has_the_events_button_and_view(self):
        self.assertIn(b'id="events-open"', self.request("/")[1])
        script = self.request("/js/events.js")[1]                       # the page's script is one module for each part
        self.assertIn(b"export function openEvents(", script)
        self.assertIn(b"/api/eventlog", script)
        self.assertIn(b'from "./events.js"', self.request("/js/main.js")[1])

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


class EventLog(RunnerBase):
    """GET /api/eventlog, POST /api/eventlog/seen and state.events (observability.md 4.8)."""

    RUN_A = "aaaa1111-0000-4000-8000-000000000001"
    RUN_B = "aaaa2222-0000-4000-8000-000000000002"

    def setUp(self):
        super().setUp()
        self.quiet = contextlib.redirect_stderr(io.StringIO())          # warn and error events and every request are logged
        self.quiet.__enter__()
        self.addCleanup(self.quiet.__exit__, None, None, None)
        self.r = self.make()
        self.server = web.Server(0, collector.Collector(self.r.config, sources={}), token=TOKEN, runner=self.r)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def call(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(method, path, body=None if body is None else json.dumps(body), headers={web.TOKEN_HEADER: TOKEN, **(headers or {})})
        res = conn.getresponse()
        data = res.read()
        conn.close()
        return res.status, (json.loads(data) if res.getheader("Content-Type") == "application/json" else data)

    def test_each_filter_answers_what_records_query_does(self):
        now, s = [1000], self.r.store
        s.clock = lambda: now[0]
        s.start_run(self.RUN_A, "ex", "r1", {"key": "L-1"}, "claude", "/w", "a", "c0")
        now[0] = 2000
        s.event("tracker_error", {"what": "comment", "error": "boom"}, self.RUN_A)
        now[0] = 3000
        s.start_run(self.RUN_B, "ex", "r2", {"key": "L-2"}, "claude", "/w", "b", "c0")
        now[0] = 4000
        s.event("dispatch_refused", {"gate": "g", "message": "no"}, task="L-2")
        now[0] = 5000
        s.event("git_error", {"what": "push", "error": "denied"}, self.RUN_B)
        for query, arguments in (("", {}),
                                 (f"run={self.RUN_A}", {"run": self.RUN_A}),
                                 ("run=aaaa2", {"run": "aaaa2"}),
                                 ("task=l-2", {"task": "l-2"}),
                                 ("kind=git_error", {"kind": ("git_error",)}),
                                 ("kind=git_error&kind=tracker_error", {"kind": ("git_error", "tracker_error")}),
                                 ("since=3000", {"since": 3000}),
                                 ("errors=1", {"errors": True}),
                                 ("errors=0", {"errors": False}),
                                 ("limit=2", {"limit": 2}),
                                 ("run=aaaa&task=L-1&kind=tracker_error&since=1500&errors=1&limit=5",
                                  {"run": "aaaa", "task": "L-1", "kind": ("tracker_error",), "since": 1500, "errors": True, "limit": 5})):
            with self.subTest(query=query):
                status, body = self.call("GET", "/api/eventlog?" + query)
                self.assertEqual(status, 200, body)
                self.assertTrue(body["events"])
                self.assertEqual(body["events"], records.query(s, **arguments))
                self.assertIn("git_error", body["kinds"])

    def test_a_filter_that_is_not_one_is_a_400_and_the_token_is_needed(self):
        for query in ("run=xy", "since=yesterday", "limit=0", "limit=x", "errors=yes"):
            with self.subTest(query=query):
                status, body = self.call("GET", "/api/eventlog?" + query)
                self.assertEqual(status, 400, body)
                self.assertTrue(body["error"])
        self.assertEqual(self.call("GET", "/api/eventlog", headers={web.TOKEN_HEADER: "wrong"})[0], 401)

    def test_an_error_is_in_the_state_until_it_is_marked_seen(self):
        s = self.r.store
        for n in range(6):
            s.event("git_error", {"what": "push", "error": f"denied {n}"})
        s.event("dispatch_refused", {"gate": "g", "message": "no"})
        errors = [r["id"] for r in records.query(s, errors=True)]
        warning = records.query(s, kind="dispatch_refused")[0]["id"]
        state = self.call("GET", "/api/state")[1]["events"]
        self.assertEqual((state["count"], [r["id"] for r in state["events"]]), (6, errors[:5]))

        status, body = self.call("POST", "/api/eventlog/seen", {"ids": [errors[0], warning, 999999]})
        self.assertEqual((status, body), (200, {"seen": [errors[0]]}))
        state = self.call("GET", "/api/state")[1]["events"]
        self.assertEqual((state["count"], [r["id"] for r in state["events"]]), (5, errors[1:]))
        self.assertEqual([e["data"] for e in s.events(kind="owner_action")], [{"action": "seen", "events": [errors[0]]}])

        self.assertEqual(self.call("POST", "/api/eventlog/seen", {"ids": [warning]}), (200, {"seen": []}))
        self.assertEqual(len(s.events(kind="owner_action")), 1)        # nothing to mark, nothing written

    def test_the_seen_mark_is_for_the_page_only(self):
        self.r.store.event("git_error", {"what": "push", "error": "denied"})
        body = {"ids": [records.query(self.r.store)[0]["id"]]}
        for headers, status in (({"X-Switchyard-Origin": "mcp"}, 403), ({"Origin": "http://example.test"}, 403), ({web.TOKEN_HEADER: "wrong"}, 401)):
            with self.subTest(headers=headers):
                self.assertEqual(self.call("POST", "/api/eventlog/seen", body, headers)[0], status)
        for bad in ({}, {"ids": 1}, {"ids": ["1"]}, {"ids": [True]}, {"ids": [0]}, {"ids": list(range(1, 502))}, [1]):
            with self.subTest(body=bad):
                self.assertEqual(self.call("POST", "/api/eventlog/seen", bad)[0], 400)
        self.assertEqual(self.r.store.events(kind="owner_action"), [])
        self.assertEqual(records.unseen_errors(self.r.store)["count"], 1)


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

    def test_the_hooks_are_in_place_before_the_server_is_made(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = config.parse({
                "server": {"state_dir": os.path.join(tmp, "state")},
                "usage": {"ceiling_pct": {"five_hour": 80, "seven_day": 85}, "max_age_s": 900},
                "agents": {"claude": {"command": "claude"}},
                "trackers": {"t": {"command": ["true"]}},
                "projects": [{"id": "ex", "repo": tmp, "default_branch": "main", "tracker": "t", "tracker_project": "P"}],
            })
            self.addCleanup(setattr, threading, "excepthook", threading.excepthook)
            self.addCleanup(setattr, sys, "excepthook", sys.excepthook)
            self.addCleanup(logs.set_secrets, None)
            sys.excepthook = sys.__excepthook__
            seen = []

            def fails(*args, **kwargs):
                seen.append(sys.excepthook)
                raise RuntimeError("no runner")
            with mock.patch.object(web, "Server", side_effect=fails), mock.patch.object(web, "make_runner"), self.assertRaises(RuntimeError):
                web.serve(cfg, collector.Collector(cfg, sources={}))
            self.assertIsNot(seen[0], sys.__excepthook__)


if __name__ == "__main__":
    unittest.main()
