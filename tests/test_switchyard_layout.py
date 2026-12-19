"""The page layout (SWYD-55): switchyard/layout.py and the two routes that keep it.
Run: python3 -m unittest tests.test_switchyard_layout
"""
import http.client
import json
import os
import stat
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from switchyard.runs import collector
from switchyard.configuration import config
from switchyard.web import layout
from switchyard import web  # noqa: E402

TOKEN = "test-token-0123456789"
MOVED = {"columns": [["tasks"], ["needs", "runs"], ["flows", "sessions", "prs"]], "widths": [2, 1, 1.5], "heights": {"runs": 320}}


class Module(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.join(self.tmp.name, "state")

    def tearDown(self):
        self.tmp.cleanup()

    def test_with_nothing_saved_the_default_loads_and_holds_every_panel_once(self):
        got = layout.load(self.dir)
        self.assertEqual(got, layout.DEFAULT)
        self.assertEqual(sorted(p for c in got["columns"] for p in c), sorted(layout.PANELS))

    def test_a_saved_layout_is_read_back_and_the_file_is_private(self):
        layout.save(self.dir, MOVED)
        self.assertEqual(layout.load(self.dir), {**MOVED, "widths": [2.0, 1.0, 1.5], "heights": {"runs": 320.0}})
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.dir, layout.FILE)).st_mode), 0o600)
        self.assertEqual([f for f in os.listdir(self.dir) if f.endswith(".tmp")], [])

    def test_a_layout_that_does_not_parse_is_refused_naming_why_and_the_stored_one_stays(self):
        layout.save(self.dir, MOVED)
        bad = {
            "not an object": [],
            "a panel twice": {**MOVED, "columns": [["tasks", "tasks"], ["needs", "runs"], ["flows", "sessions", "prs"]]},
            "a panel missing": {**MOVED, "columns": [["tasks"], ["needs", "runs"], ["flows", "sessions"]]},
            "an unknown panel": {**MOVED, "columns": [["tasks", "x"], ["needs", "runs"], ["flows", "sessions", "prs"]]},
            "five columns": {"columns": [[p] for p in layout.PANELS[:5]] + [[layout.PANELS[5]]], "widths": [1] * 6},
            "widths of the wrong count": {**MOVED, "widths": [1, 1]},
            "a width out of range": {**MOVED, "widths": [2, 1, 99]},
            "a boolean width": {**MOVED, "widths": [2, 1, True]},
            "a height for an unknown panel": {**MOVED, "heights": {"nope": 100}},
            "a height out of range": {**MOVED, "heights": {"runs": 5}},
        }
        for name, value in bad.items():
            with self.subTest(name), self.assertRaises(ValueError):
                layout.save(self.dir, value)
        self.assertEqual(layout.load(self.dir)["columns"], MOVED["columns"])

    def test_a_stored_layout_that_names_a_gone_panel_or_lacks_a_new_one_is_repaired(self):
        os.makedirs(self.dir)
        old = {"columns": [["needs", "gone", "runs"], ["tasks"]], "widths": [1, 1], "heights": {"gone": 100, "runs": 200}}
        with open(os.path.join(self.dir, layout.FILE), "w") as f:
            json.dump(old, f)
        got = layout.load(self.dir)
        self.assertEqual(sorted(p for c in got["columns"] for p in c), sorted(layout.PANELS))
        self.assertEqual(got["columns"][0][:2], ["needs", "runs"])                   # the gone one dropped, the others where they were
        self.assertIn("prs", got["columns"][1])                                      # the default has prs in the second column: the new panel goes to its home
        self.assertIn("sessions", got["columns"][0])
        self.assertEqual(got["heights"], {"runs": 200.0})
        self.assertEqual(len(got["widths"]), 2)

    def test_a_file_that_is_not_json_loads_as_the_default(self):
        os.makedirs(self.dir)
        with open(os.path.join(self.dir, layout.FILE), "w") as f:
            f.write("{not json")
        self.assertEqual(layout.load(self.dir), layout.DEFAULT)

    def test_reset_removes_the_file_and_returns_the_default(self):
        layout.save(self.dir, MOVED)
        self.assertEqual(layout.reset(self.dir), layout.DEFAULT)
        self.assertFalse(os.path.exists(os.path.join(self.dir, layout.FILE)))
        self.assertEqual(layout.reset(self.dir), layout.DEFAULT)                     # nothing there: still fine


class Routes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = os.path.join(self.tmp.name, "state")
        cfg = config.parse({
            "usage": {"ceiling_pct": {"five_hour": 80, "seven_day": 85}, "max_age_s": 900},
            "agents": {"claude": {"command": "claude"}},
            "trackers": {"t": {"command": ["true"]}},
            "projects": [{"id": "ex", "repo": self.tmp.name, "default_branch": "main", "tracker": "t", "tracker_project": "P"}],
            "server": {"state_dir": self.state},
        })
        self.collector = collector.Collector(cfg, sources={"hand_sessions": lambda: []})
        self.server = web.Server(0, self.collector, token=TOKEN)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def call(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        head = {"Host": f"127.0.0.1:{self.port}", web.TOKEN_HEADER: TOKEN, **(headers or {})}
        data = json.dumps(body) if body is not None else None
        if data is not None:
            head["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=head)
        res = conn.getresponse()
        out = res.read()
        conn.close()
        try:
            return res.status, json.loads(out)
        except ValueError:                           # the 401 of the token check is an HTML error page
            return res.status, None

    def test_the_default_then_a_save_then_a_reload_shows_the_saved_layout(self):
        self.assertEqual(self.call("GET", "/api/layout"), (200, {"layout": layout.DEFAULT}))
        code, out = self.call("POST", "/api/layout", {"layout": MOVED})
        self.assertEqual(code, 200)
        code, out = self.call("GET", "/api/layout")
        self.assertEqual(out["layout"]["columns"], MOVED["columns"])

    def test_a_bad_layout_is_a_400_naming_why_and_stores_nothing(self):
        code, out = self.call("POST", "/api/layout", {"layout": {"columns": [["needs"]], "widths": [1]}})
        self.assertEqual(code, 400)
        self.assertIn("exactly once", out["error"])
        self.assertEqual(self.call("GET", "/api/layout")[1]["layout"], layout.DEFAULT)
        self.assertEqual(self.call("POST", "/api/layout", {"nothing": 1})[0], 400)

    def test_reset_goes_back_to_the_default(self):
        self.call("POST", "/api/layout", {"layout": MOVED})
        self.assertEqual(self.call("POST", "/api/layout/reset", {})[1], {"layout": layout.DEFAULT})
        self.assertEqual(self.call("GET", "/api/layout")[1]["layout"], layout.DEFAULT)

    def test_a_model_going_through_mcp_cannot_change_the_layout_and_the_token_is_needed(self):
        self.assertEqual(self.call("POST", "/api/layout", {"layout": MOVED}, {"X-Switchyard-Origin": "mcp"})[0], 403)
        self.assertEqual(self.call("POST", "/api/layout", {"layout": MOVED}, {"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.call("GET", "/api/layout")[1]["layout"], layout.DEFAULT)
        self.assertEqual(self.call("GET", "/api/layout", headers={web.TOKEN_HEADER: "wrong"})[0], 401)


if __name__ == "__main__":
    unittest.main()
