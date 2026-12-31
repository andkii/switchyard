"""Tests for switchyard/config.py. The example config in the design (section 6.1) must parse.
Run: python3 -m unittest discover -s tests -v
"""
import copy
import json
import os
import re
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)

from switchyard.configuration import config  # noqa: E402

DESIGN = os.path.join(ROOT, "docs", "designs", "switchyard.md")


class Config(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = self.tmp.name
        self.raw = {
            "usage": {"ceiling_pct": {"five_hour": 80, "seven_day": 85}, "max_age_s": 900},
            "agents": {"claude": {"command": "claude"}},
            "trackers": {"plane": {"command": ["python3", "adapter.py"]}},
            "projects": [{"id": "ex", "repo": self.repo, "default_branch": "main", "tracker": "plane",
                          "tracker_project": "P"}],
        }

    def tearDown(self):
        self.tmp.cleanup()

    def changed(self, edit):
        raw = copy.deepcopy(self.raw)
        edit(raw)
        return raw

    def test_minimal(self):
        cfg = config.parse(self.raw)
        self.assertEqual(cfg.server.port, 8790)
        self.assertEqual(cfg.usage.ceiling_pct, {"five_hour": 80.0, "seven_day": 85.0})
        self.assertIsNone(cfg.usage.claude_snapshot)
        self.assertEqual(cfg.trackers["plane"], ("python3", "adapter.py"))
        self.assertEqual((cfg.projects[0].id, cfg.projects[0].author), ("ex", "claude"))
        self.assertEqual(cfg.server.state_dir, os.path.expanduser("~/.local/state/switchyard"))

    def test_state_dir_is_expanded(self):
        cfg = config.parse(self.changed(lambda r: r.update(server={"state_dir": "~/sy"})))
        self.assertEqual(cfg.server.state_dir, os.path.expanduser("~/sy"))

    def test_an_ask_section_of_an_older_config_loads_is_ignored_and_warned_about(self):
        state = os.path.join(self.repo, "state")
        os.mkdir(state)
        path = os.path.join(self.repo, "switchyard.toml")
        text = f"""
[server]
state_dir = {json.dumps(state)}
[usage]
ceiling_pct = {{ five_hour = 80, seven_day = 85 }}
max_age_s = 900
[agents.claude]
command = "claude"
[trackers.plane]
command = ["python3", "adapter.py"]
[[projects]]
id = "ex"
repo = {json.dumps(self.repo)}
default_branch = "main"
tracker = "plane"
tracker_project = "P"
"""
        with open(path, "w") as f:
            f.write(text)
        with mock.patch.object(config.LOG, "warn") as warn:
            config.load(path)
        warn.assert_not_called()
        with open(path, "w") as f:
            f.write(text + '[ask]\nmodel = "haiku"\nturns = 3\n')          # not even an unknown key of it is refused
        with open(os.path.join(state, "settings.json"), "w") as f:
            json.dump({"ask": {"seconds": 5}}, f)                           # what the settings page saved of it
        with mock.patch.object(config.LOG, "warn") as warn:
            self.assertEqual(config.load(path).projects[0].id, "ex")
            self.assertEqual([("ask" in layer) for layer in config.load_layers(path)], [False, False, False])
        warn.assert_called_once()                                           # not again on each later read
        self.assertIn(f"[ask] is ignored (in {path}", warn.call_args[0][0])

    def test_design_example_parses(self):
        with open(DESIGN) as f:
            block = re.search(r"```toml\n(.*?)```", f.read(), re.S).group(1)
        raw = tomllib.loads(block.replace('"/abs/path/to/checkout"', f'"{self.repo}"'))
        cfg = config.parse(raw)
        self.assertEqual(set(cfg.agents), {"claude", "codex"})
        self.assertEqual(cfg.projects[0].repo, os.path.normpath(self.repo))

    def test_state_names_per_project(self):
        cfg = config.parse(self.raw)
        self.assertEqual((cfg.projects[0].state_in_progress, cfg.projects[0].state_in_review), (None, None))
        raw = self.changed(lambda r: r["projects"][0].update(state_in_progress="In Progress", state_in_review="Blocked/In Review"))
        project = config.parse(raw).projects[0]
        self.assertEqual((project.state_in_progress, project.state_in_review), ("In Progress", "Blocked/In Review"))

    def test_state_names_rejected(self):
        for key in ("state_in_progress", "state_in_review"):
            for value in ("", "  ", 3, ["Doing"]):
                with self.subTest(key=key, value=value), self.assertRaises(config.ConfigError):
                    config.parse(self.changed(lambda r: r["projects"][0].update({key: value})))

    def test_the_two_state_names_must_differ(self):
        raw = self.changed(lambda r: r["projects"][0].update(state_in_progress="Doing", state_in_review="Doing"))
        with self.assertRaisesRegex(config.ConfigError, "must be different"):
            config.parse(raw)

    def test_snapshot_path_expanded(self):
        raw = self.changed(lambda r: r["usage"].update(claude_snapshot="~/snap.json"))
        self.assertEqual(config.parse(raw).usage.claude_snapshot, os.path.expanduser("~/snap.json"))

    def test_public_origin_is_an_https_origin_without_a_path(self):
        self.assertIsNone(config.parse(self.raw).server.public_origin)
        for value in ("https://box.tailnet.example", "https://box.tailnet.example:8443", "https://[fd00::1]:8443"):
            with self.subTest(value=value):
                raw = self.changed(lambda r: r.update(server={"public_origin": value}))
                self.assertEqual(config.parse(raw).server.public_origin, value)
        for value in ("", "box.tailnet.example", "http://box.tailnet.example", "wss://box.tailnet.example", "https://",
                      "https://box.tailnet.example/", "https://box.tailnet.example/dashboard", "https://box.tailnet.example?a=1",
                      "https://box.tailnet.example#t", "https://user@box.tailnet.example", "https://Box.tailnet.example",
                      "https://box.tailnet.example:443", "https://box.tailnet.example:0", "https://box.tailnet.example:65536",
                      "https://*.tailnet.example", "https://box.tailnet.example\n", " https://box.tailnet.example",
                      "https://a.example,https://b.example", 8790, ["https://box.tailnet.example"],
                      "https://[:]", "https://[....]", "https://[fd00::1::2]", "https://[127.0.0.1]",          # not IPv6 addresses
                      "https://[fd00:0:0::1]", "https://[fd00::0001]", "https://[::0.0.0.1]",          # a browser writes these shorter
                      "https://[::ffff:127.0.0.1]",
                      "https://127.1", "https://010.0.0.1", "https://0x7f.0.0.1", "https://box.tailnet.7"):     # a browser rewrites or refuses these
            with self.subTest(value=value), self.assertRaisesRegex(config.ConfigError, r"\[server\]\.public_origin"):
                config.parse(self.changed(lambda r: r.update(server={"public_origin": value})))

    def test_the_local_network_switch_is_off_unless_it_is_a_true_boolean(self):
        self.assertFalse(config.parse(self.raw).server.local_network)
        self.assertTrue(config.parse(self.changed(lambda r: r.update(server={"local_network": True}))).server.local_network)
        for value in ("true", 1):
            with self.subTest(value=value), self.assertRaisesRegex(config.ConfigError, r"\[server\]\.local_network"):
                config.parse(self.changed(lambda r: r.update(server={"local_network": value})))

    def test_rejected(self):
        cases = {
            r"unknown key\(s\) servr": lambda r: r.update(servr={}),
            r"\[usage\]: unknown key": lambda r: r["usage"].update(ceiling=1),
            r"\[limits\]: unknown key": lambda r: r.update(limits={"max_paralel": 2}),
            r"\[laws\]: unknown key": lambda r: r.update(laws={"path": "x"}),
            "missing ceiling_pct": lambda r: r["usage"].pop("ceiling_pct"),
            "ceiling_pct.five_hour": lambda r: r["usage"]["ceiling_pct"].update(five_hour=0),
            "ceiling_pct.seven_day": lambda r: r["usage"]["ceiling_pct"].update(seven_day=101),
            r"\[usage\].max_age_s: Input should be greater than 0": lambda r: r["usage"].update(max_age_s=0),
            r"\[server\].port": lambda r: r.update(server={"port": True}),
            r"\[server\].state_dir": lambda r: r.update(server={"state_dir": ""}),
            "unknown agent": lambda r: r["agents"].update(gemini={"command": "g"}),
            r"\[agents.claude\]: missing command": lambda r: r["agents"]["claude"].pop("command"),
            "at least one agent": lambda r: r.update(agents={}),
            r"\[trackers.plane\].command: List should have at least 1 item": lambda r: r["trackers"]["plane"].update(command=[]),
            "at least one project": lambda r: r.update(projects=[]),
            "repo must be an absolute path": lambda r: r["projects"][0].update(repo="relative/dir"),
            "existing directory": lambda r: r["projects"][0].update(repo=os.path.join(self.repo, "missing")),
            "not defined in \\[trackers\\]": lambda r: r["projects"][0].update(tracker="jira"),
            "author 'codex' is not defined": lambda r: r["projects"][0].update(author="codex"),
            "duplicate id": lambda r: r["projects"].append(dict(r["projects"][0])),
            r"\[\[projects\]\] 'ex': unknown key": lambda r: r["projects"][0].update(tracker_projekt="P"),
        }
        for message, edit in cases.items():
            with self.subTest(message=message):
                with self.assertRaisesRegex(config.ConfigError, message):
                    config.parse(self.changed(edit))

    def test_load_errors(self):
        bad = os.path.join(self.repo, "bad.toml")
        with open(bad, "w") as f:
            f.write("port = = 1")
        with self.assertRaises(config.ConfigError):
            config.load(bad)
        with self.assertRaises(config.ConfigError):
            config.load(os.path.join(self.repo, "missing.toml"))


if __name__ == "__main__":
    unittest.main()
