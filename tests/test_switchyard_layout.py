"""The page layout (SWYD-55): switchyard/web/layout.py and the two routes that keep it.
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
def panel(name):
    return {"panel": name}


# A top row with one panel and a bottom row with two: the arrangement that columns could not make.
MOVED = {"split": "column", "sizes": [2, 1], "children": [
    panel("tasks"), {"split": "row", "sizes": [1, 1.5], "children": [panel("work"), panel("prs")]}]}


def leaves(node):
    return [node["panel"]] if "panel" in node else [p for c in node["children"] for p in leaves(c)]


class Module(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.join(self.tmp.name, "state")

    def tearDown(self):
        self.tmp.cleanup()

    def stored(self, value):
        os.makedirs(self.dir, exist_ok=True)
        with open(os.path.join(self.dir, layout.FILE), "w") as f:
            json.dump(value, f)

    def test_with_nothing_saved_the_default_loads_and_holds_every_panel_once(self):
        got = layout.load(self.dir)
        self.assertEqual(got, layout.DEFAULT)
        self.assertEqual(sorted(leaves(got)), sorted(layout.PANELS))

    def test_a_saved_layout_is_read_back_and_the_file_is_private(self):
        layout.save(self.dir, MOVED)
        self.assertEqual(layout.load(self.dir), {**MOVED, "sizes": [2.0, 1.0], "children": [
            panel("tasks"), {"split": "row", "sizes": [1.0, 1.5], "children": [panel("work"), panel("prs")]}]})
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.dir, layout.FILE)).st_mode), 0o600)
        self.assertEqual([f for f in os.listdir(self.dir) if f.endswith(".tmp")], [])

    def test_a_layout_that_does_not_parse_is_refused_naming_why_and_the_stored_one_stays(self):
        layout.save(self.dir, MOVED)
        two = lambda a, b: {"split": "row", "sizes": [1, 1], "children": [a, b]}
        deep = panel("work")
        for _ in range(layout.MAX_DEPTH + 1):
            deep = {"split": "row", "sizes": [1, 1], "children": [deep, panel("prs")]}
        bad = {
            "not an object": [],
            "a node that is neither": {"nothing": 1},
            "a panel twice": two(panel("work"), {"split": "row", "sizes": [1, 1], "children": [panel("work"), panel("prs")]}),
            "a panel missing": two(panel("work"), panel("prs")),
            "an unknown panel": two(panel("work"), {"split": "row", "sizes": [1, 1], "children": [panel("prs"), panel("x")]}),
            "a split of one child": {"split": "row", "sizes": [1], "children": [panel("work")]},
            "an unknown kind of split": {**MOVED, "split": "diagonal"},
            "sizes of the wrong count": {**MOVED, "sizes": [1, 1, 1]},
            "a size out of range": {**MOVED, "sizes": [2, 99]},
            "a boolean size": {**MOVED, "sizes": [2, True]},
            "an extra key on a panel": two(panel("work"), {"panel": "prs", "x": 1}),
            "a tree nested too deep": deep,
        }
        for name, value in bad.items():
            with self.subTest(name), self.assertRaises(ValueError):
                layout.save(self.dir, value)
        self.assertEqual(layout.load(self.dir)["children"][0], panel("tasks"))

    def test_the_first_format_is_converted_with_the_four_old_panels_as_work(self):
        self.stored({"columns": [["needs", "runs", "flows", "sessions"], ["prs"], ["tasks"]], "widths": [1, 1.15, 1.6], "heights": {"runs": 200}})
        self.assertEqual(layout.load(self.dir), layout.DEFAULT)
        self.stored({"columns": [["tasks"], ["needs", "prs"], ["runs", "flows", "sessions"]], "widths": [2, 1, 1.5], "heights": {}})
        got = layout.load(self.dir)
        self.assertEqual(got, {"split": "row", "sizes": [2.0, 1.0], "children": [
            panel("tasks"), {"split": "column", "sizes": [1.0, 1.0], "children": [panel("work"), panel("prs")]}]})

    def test_a_stored_layout_that_names_a_gone_panel_or_lacks_a_new_one_is_repaired(self):
        self.stored({"columns": [["needs", "gone", "runs"], ["tasks"]], "widths": [1, 1]})
        got = layout.load(self.dir)
        self.assertEqual(sorted(leaves(got)), sorted(layout.PANELS))
        self.assertEqual(leaves(got)[:2], ["work", "tasks"])                         # the gone one dropped, the others where they were
        self.assertEqual(leaves(got)[-1], "prs")                                     # the one it lacked is at the end of the top level
        layout.parse(got)

    def test_a_file_that_is_not_json_or_not_a_layout_loads_as_the_default(self):
        os.makedirs(self.dir)
        with open(os.path.join(self.dir, layout.FILE), "w") as f:
            f.write("{not json")
        self.assertEqual(layout.load(self.dir), layout.DEFAULT)
        for value in ([], {"columns": "x"}, {"split": "row"}, {"columns": [[]], "widths": [1]}):
            self.stored(value)
            self.assertEqual(layout.load(self.dir), layout.DEFAULT, value)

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
        self.assertEqual(leaves(out["layout"]), leaves(MOVED))
        self.assertEqual(out["layout"]["split"], "column")

    def test_a_bad_layout_is_a_400_naming_why_and_stores_nothing(self):
        code, out = self.call("POST", "/api/layout", {"layout": panel("work")})
        self.assertEqual(code, 400)
        self.assertIn("each of work, prs, tasks exactly once", out["error"])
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
