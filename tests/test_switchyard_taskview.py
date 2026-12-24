"""Tests for the task view (design workflow.md section 5A): key matching, the endpoint, the cache.
Run: python3 -m unittest discover -s tests -v
"""
import http.client
import json
import os
import sys
import tempfile
import textwrap
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from switchyard.runs import collector, store
from switchyard.configuration import config
from switchyard.web import taskview
from switchyard.integrations import tracker
from switchyard import web  # noqa: E402

TOKEN = "test-token-0123456789"


def task(ref, key, **kw):
    return dict({"ref": ref, "key": key, "title": "T " + key, "url": "https://t.example/" + key, "state": "Todo",
                 "category": "unstarted", "kind": None, "brief": "", "criteria": [], "plan_approved": False}, **kw)


class Matches(unittest.TestCase):
    def test_matches(self):
        for text in ("agent/SWYD-1-ab12cd34", "swyd-1 fix list", "SWYD-1", "fix SWYD-1.", "(SWYD-1)", "a/SWYD-1/b"):
            self.assertTrue(taskview.matches("SWYD-1", text), text)

    def test_does_not_match(self):
        for text in ("SWYD-13", "XSWYD-1", "SWYD-1x", "_SWYD-1", "SWYD-1_2", "SWYD-10-a", "swyd1", "", None):
            self.assertFalse(taskview.matches("SWYD-1", text), text)

    def test_empty_key_matches_nothing(self):
        self.assertFalse(taskview.matches("", "anything"))


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


class View(unittest.TestCase):
    """A fake tracker command that counts its calls, fixture PRs and sessions of two projects."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        os.makedirs(os.path.join(d, "ex"))
        os.makedirs(os.path.join(d, "other"))
        self.calls = os.path.join(d, "calls")
        self.fail = os.path.join(d, "fail")        # a file named like an op makes that op fail
        script = os.path.join(d, "tracker")
        with open(script, "w") as f:
            f.write(f"#!{sys.executable}\n" + textwrap.dedent(f"""
                import json, os, sys
                req = json.load(sys.stdin)
                with open({self.calls!r}, "a") as log:
                    log.write(req["op"] + "\\n")
                if os.path.exists({self.fail!r} + "." + req["op"]):
                    sys.stderr.write(req["op"] + " is down")
                    sys.exit(1)
                if req["op"] == "fetch":
                    found = {task("r1", "EX-1", brief="Do one.", criteria=["AC1"])!r}
                    print(json.dumps(dict(found, ref="r9", key="EX-9") if req["ref"] == "r9" else found))
                else:
                    print(json.dumps({{"tasks": [{task("r2", "EX-2")!r}, {task("r3", "EX-3")!r}]}}))
                """))
        os.chmod(script, 0o755)
        cfg = config.parse({
            "usage": {"ceiling_pct": {"five_hour": 80, "seven_day": 85}, "max_age_s": 900},
            "agents": {"claude": {"command": "claude"}},
            "trackers": {"t": {"command": [script]}},
            "projects": [{"id": "ex", "repo": os.path.realpath(os.path.join(d, "ex")), "default_branch": "main", "tracker": "t", "tracker_project": "P"},
                         {"id": "other", "repo": os.path.realpath(os.path.join(d, "other")), "default_branch": "main", "tracker": "t", "tracker_project": "Q"}]})

        def pr(number, branch):
            return {"number": number, "title": "pr", "url": "u", "branch": branch, "draft": False, "review": "",
                    "checks": "passing", "updated_at": ""}
        sessions = [{"session_id": "s1", "name": "EX-1 fix the list", "project": "ex", "status": "busy", "activity": "editing a.py"},
                    {"session_id": "s2", "name": "EX-13 other", "project": "ex"},
                    {"session_id": "s3", "name": "EX-1 in another project", "project": "other"},
                    {"session_id": "s4", "name": "EX-1 no project", "project": None},
                    {"session_id": "s5", "name": None, "project": "ex"}]
        prs = {"ex": [pr(9, "agent/EX-1-ab12cd34"), pr(10, "agent/EX-13-ab12cd34"), pr(11, "feature/x"),
                      dict(pr(12, "feat/task-view"), title="feat(page): task view [EX-1]"),
                      dict(pr(13, "feat/other"), title="fix: EX-13 only")],
               "other": [pr(5, "agent/EX-1-aaaa")]}
        self.c = collector.Collector(cfg, sources={"hand_sessions": lambda: sessions, "prs": lambda: prs})
        self.c.run_source("hand_sessions")
        self.c.run_source("prs")
        self.clock = Clock()
        self.views = taskview.TaskViews(self.c, clock=self.clock)

    def tearDown(self):
        self.tmp.cleanup()

    def count(self, op):
        with open(self.calls) as f:
            return f.read().split().count(op)

    def test_view_joins_task_children_prs_and_sessions_of_the_project(self):
        v = self.views.view("ex", "r1")
        self.assertEqual(v["task"]["key"], "EX-1")
        self.assertEqual([t["key"] for t in v["children"]], ["EX-2", "EX-3"])
        self.assertIsNone(v["children_error"])
        self.assertEqual([p["number"] for p in v["prs"]], [9, 12])      # by branch, and by title
        self.assertEqual([s["session_id"] for s in v["sessions"]], ["s1"])
        self.assertEqual(v["sessions"][0]["activity"], "editing a.py")

    def test_unknown_project(self):
        with self.assertRaises(taskview.UnknownProject):
            self.views.view("nope", "r1")

    def test_failing_fetch_raises(self):
        open(self.fail + ".fetch", "w").close()
        with self.assertRaises(tracker.TrackerError):
            self.views.view("ex", "r1")

    def test_failing_list_children_keeps_the_rest(self):
        open(self.fail + ".list_children", "w").close()
        v = self.views.view("ex", "r1")
        self.assertIsNone(v["children"])
        self.assertIn("list_children is down", v["children_error"])
        self.assertEqual(v["task"]["key"], "EX-1")
        self.assertEqual([p["number"] for p in v["prs"]], [9, 12])

    def test_failing_list_children_is_one_tracker_error_per_task_in_300_seconds(self):
        db = store.Store(os.path.join(self.tmp.name, "s.db"))
        views = taskview.TaskViews(self.c, clock=self.clock, store=db)
        open(self.fail + ".list_children", "w").close()
        for ref in ("r1", "r1", "r9", "r9"):
            views.view("ex", ref)
        self.assertEqual(self.count("list_children"), 4)             # each was asked: only the event is held back
        errors = db.events(kind="tracker_error")
        self.assertEqual([(e["data"]["what"], e["data"]["project"], e["task"]) for e in errors],
                         [("task view: children", "ex", "EX-1"), ("task view: children", "ex", "EX-9")])

    def test_the_server_gives_the_views_the_runners_store(self):
        runs = mock.Mock()
        server = web.Server(0, self.c, token=TOKEN, runner=runs)
        self.addCleanup(server.server_close)
        self.assertIs(server.task_views.store, runs.store)

    def test_cache_30_seconds_with_injected_clock(self):
        self.views.view("ex", "r1")
        self.clock.now += 29
        self.views.view("ex", "r1")
        self.assertEqual((self.count("fetch"), self.count("list_children")), (1, 1))
        self.clock.now += 2
        self.views.view("ex", "r1")
        self.assertEqual((self.count("fetch"), self.count("list_children")), (2, 2))

    def test_errors_are_not_cached(self):
        open(self.fail + ".list_children", "w").close()
        self.views.view("ex", "r1")
        os.remove(self.fail + ".list_children")
        v = self.views.view("ex", "r1")
        self.assertIsNone(v["children_error"])
        self.assertEqual(len(v["children"]), 2)

    def test_failing_list_children_does_not_repeat_fetch(self):
        open(self.fail + ".list_children", "w").close()
        self.views.view("ex", "r1")
        self.views.view("ex", "r1")
        self.assertEqual((self.count("fetch"), self.count("list_children")), (1, 2))

    def test_concurrent_requests_read_the_tracker_once(self):
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.views.view("ex", "r1"))) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual((len(results), self.count("fetch"), self.count("list_children")), (6, 1, 1))

    def test_task_is_fetched_once_for_the_drawer_and_the_view(self):
        project = self.c.config.projects[0]
        self.views.task(project, "r1")              # the drawer
        self.views.view("ex", "r1")                 # the view
        self.assertEqual((self.count("fetch"), self.count("list_children")), (1, 1))

    def test_drop_forgets_the_entry(self):
        self.views.view("ex", "r1")
        self.views.drop("ex", "r1")
        self.views.view("ex", "r1")
        self.assertEqual(self.count("fetch"), 2)

    def test_prs_source_error_is_reported(self):
        self.c.values["prs"] = {"ex": {"error": "gh failed"}}
        v = self.views.view("ex", "r1")
        self.assertEqual((v["prs"], v["prs_error"]), ([], "gh failed"))


class Endpoint(View):
    def setUp(self):
        super().setUp()
        self.server = web.Server(0, self.c, token=TOKEN)
        self.server.task_views = self.views
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def get(self, path, token=TOKEN):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", path, headers={web.TOKEN_HEADER: token} if token else {})
        res = conn.getresponse()
        body = res.read()
        headers = dict(res.getheaders())
        conn.close()
        return res.status, (json.loads(body) if headers.get("Content-Type") == "application/json" else body), headers

    def test_view(self):
        status, body, _ = self.get("/api/tasks/ex/r1/view")
        self.assertEqual(status, 200)
        self.assertEqual(body["task"]["ref"], "r1")
        self.assertEqual([p["number"] for p in body["prs"]], [9, 12])

    def test_needs_token(self):
        self.assertEqual(self.get("/api/tasks/ex/r1/view", token=None)[0], 401)

    def test_unknown_project_404_fetch_failure_502_children_failure_200(self):
        self.assertEqual(self.get("/api/tasks/nope/r1/view")[0], 404)
        open(self.fail + ".list_children", "w").close()
        status, body, _ = self.get("/api/tasks/ex/r1/view")
        self.assertEqual((status, body["children"]), (200, None))
        self.assertIn("is down", body["children_error"])
        open(self.fail + ".fetch", "w").close()
        self.views.drop("ex", "r1")
        status, body, _ = self.get("/api/tasks/ex/r1/view")
        self.assertEqual(status, 502)
        self.assertIn("fetch is down", body["error"])

    def test_drawer_task_uses_the_cache_and_fresh_skips_it(self):
        self.assertEqual(self.get("/api/tasks/ex/r1")[0], 200)
        self.assertEqual(self.get("/api/tasks/ex/r1")[0], 200)
        self.assertEqual(self.get("/api/tasks/ex/r1/view")[0], 200)
        self.assertEqual(self.count("fetch"), 1)
        self.assertEqual(self.get("/api/tasks/ex/r1?fresh=1")[0], 200)
        self.assertEqual(self.count("fetch"), 2)

    def test_page_is_served_for_a_task_query(self):
        status, body, headers = self.get("/?task=ex/r1")
        plain_status, plain_body, plain_headers = self.get("/")
        self.assertEqual((status, body), (plain_status, plain_body))
        self.assertEqual(headers["Content-Security-Policy"], plain_headers["Content-Security-Policy"])
        self.assertEqual(headers["Content-Security-Policy"], "default-src 'self'")


if __name__ == "__main__":
    unittest.main()
