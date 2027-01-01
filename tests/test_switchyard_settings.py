"""Tests for the settings overlay and the restart (docs/designs/workflow.md section 5C.2, P2m-2 AC1 to AC6)."""
import copy
import dataclasses
import http.client
import io
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from switchyard import __main__ as cli  # noqa: E402
from switchyard.runs import collector, records, runner, store
from switchyard.configuration import config, schema, settings
from switchyard.cli import doctor
from switchyard.core import credentials, logs
from switchyard.agents import mcp, selftest
from switchyard import web  # noqa: E402
from test_switchyard_runner import PASS, Base  # noqa: E402

TOKEN = "test-token-0123456789"


def scalar(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        return "[" + ", ".join(scalar(x) for x in v) + "]"
    return json.dumps(v)


def toml(raw):
    """A TOML document for a raw config of tables, arrays of tables and scalars (the standard library only reads TOML)."""
    out = []

    def is_array_of_tables(v):
        return isinstance(v, list) and v and all(isinstance(e, dict) for e in v)

    def body(prefix, table):
        for k, v in table.items():
            if not isinstance(v, dict) and not is_array_of_tables(v):
                out.append(f"{json.dumps(k)} = {scalar(v)}")
        for k, v in table.items():
            name = f"{prefix}.{json.dumps(k)}" if prefix else json.dumps(k)
            if isinstance(v, dict):
                out.append(f"\n[{name}]")
                body(name, v)
            elif is_array_of_tables(v):
                for element in v:
                    out.append(f"\n[[{name}]]")
                    body(name, element)

    body("", raw)
    return "\n".join(out) + "\n"


class Merge(unittest.TestCase):
    FILE = {"usage": {"ceiling_pct": {"five_hour": 80}, "max_age_s": 900},
            "agents": {"claude": {"command": "claude", "roles": {"read": {"allow": ["Read"]}}}},
            "projects": [{"id": "a", "repo": "/a", "tracker_project": "X", "worktree_setup": [["npm", "ci"]]}, {"id": "b", "repo": "/b"}],
            "pipelines": {"deliver": {"output": "pr", "stages": [{"name": "author", "role": "write", "caps": {"turns": 5}},
                                                                 {"name": "review", "role": "read"}]}}}

    def merged(self, overlay):
        before = copy.deepcopy(self.FILE)
        out = settings.merge(self.FILE, overlay)
        self.assertEqual(self.FILE, before)                                    # neither argument is changed
        return out

    def test_tables_merge_key_by_key_and_other_values_lists_included_are_replaced(self):
        out = self.merged({"usage": {"ceiling_pct": {"seven_day": 90}},
                           "agents": {"claude": {"roles": {"read": {"allow": ["Grep", "Glob"]}}}}})
        self.assertEqual(out["usage"], {"ceiling_pct": {"five_hour": 80, "seven_day": 90}, "max_age_s": 900})
        self.assertEqual(out["agents"]["claude"]["roles"]["read"]["allow"], ["Grep", "Glob"])        # a list is replaced, not merged
        self.assertEqual(out["agents"]["claude"]["command"], "claude")

    def test_projects_merge_by_id_and_stages_by_name_new_ones_are_appended(self):
        out = self.merged({"projects": [{"id": "b", "tracker_project": "Y"}, {"id": "c", "repo": "/c"}],
                           "pipelines": {"deliver": {"stages": [{"name": "review", "role": "write"}, {"name": "fix", "role": "write"}]}}})
        self.assertEqual([p["id"] for p in out["projects"]], ["a", "b", "c"])
        self.assertEqual(out["projects"][1], {"id": "b", "repo": "/b", "tracker_project": "Y"})
        self.assertEqual([(s["name"], s["role"]) for s in out["pipelines"]["deliver"]["stages"]],
                         [("author", "write"), ("review", "write"), ("fix", "write")])
        self.assertEqual(out["pipelines"]["deliver"]["stages"][0]["caps"], {"turns": 5})            # untouched

    def test_remove_marker_removes_an_element_and_a_new_element_does_not_keep_it(self):
        out = self.merged({"projects": [{"id": "a", "_remove": True}, {"id": "n", "repo": "/n", "_remove": False}],
                           "pipelines": {"deliver": {"stages": [{"name": "author", "_remove": True}]}}})
        self.assertEqual([p["id"] for p in out["projects"]], ["b", "n"])
        self.assertNotIn("_remove", out["projects"][1])
        self.assertEqual([s["name"] for s in out["pipelines"]["deliver"]["stages"]], ["review"])

    def test_an_element_without_its_key_or_with_a_repeated_one_is_a_config_error(self):
        for overlay in ({"projects": [{"repo": "/x"}]}, {"projects": [{"id": ""}]}, {"projects": ["a"]},
                        {"projects": [{"id": "a"}, {"id": "a"}]},
                        {"pipelines": {"deliver": {"stages": [{"role": "read"}]}}},
                        {"pipelines": {"deliver": {"stages": [{"name": "x"}, {"name": "x"}]}}}):
            with self.subTest(overlay=overlay), self.assertRaises(config.ConfigError):
                settings.merge(self.FILE, overlay)

    def test_server_is_file_only_and_the_overlay_must_be_an_object(self):
        for overlay in ({"server": {"port": 1}}, {"server": {}}, [], "x", {"server": None}, {"server": {"state_dir": "/x"}},
                        {"server": {"public_origin": "https://box.tailnet.example", "port": 1}}):
            with self.subTest(overlay=overlay), self.assertRaises(config.ConfigError):
                settings.merge(self.FILE, overlay)
        self.assertEqual(self.merged({"server": {"public_origin": "https://box.tailnet.example"}})["server"],          # the one exception
                         {"public_origin": "https://box.tailnet.example"})
        self.assertTrue(settings.is_guarded(("server", "public_origin")))

    def test_null_removes_a_key_and_a_null_in_a_new_table_is_absent(self):
        out = self.merged({"usage": {"max_age_s": None}, "agents": {"codex": {"command": "codex", "roles": None}}})
        self.assertNotIn("max_age_s", out["usage"])
        self.assertEqual(out["agents"]["codex"], {"command": "codex"})

    def test_composed_changes_keep_a_removal_and_a_null_and_give_an_element_again(self):
        overlay = {"usage": {"max_age_s": 60}, "projects": [{"id": "c", "repo": "/c"}],
                   "pipelines": {"deliver": {"stages": [{"name": "review", "_remove": True}]}}}
        before = copy.deepcopy(overlay)

        def composed(changes):
            return settings.compose(overlay, changes)

        self.assertEqual(composed({"projects": [{"id": "c", "_remove": True}]})["projects"], [{"id": "c", "_remove": True}])
        self.assertEqual(composed({"projects": [{"id": "a", "_remove": True}]})["projects"],
                         [{"id": "c", "repo": "/c"}, {"id": "a", "_remove": True}])
        self.assertEqual(composed({"usage": {"max_age_s": None}})["usage"], {"max_age_s": None})
        again = composed({"pipelines": {"deliver": {"stages": [{"name": "review", "role": "write"}, {"name": "fix", "role": "write"}]}}})
        self.assertEqual(again["pipelines"]["deliver"]["stages"], [{"name": "review", "role": "write"}, {"name": "fix", "role": "write"}])
        self.assertEqual([(s["name"], s["role"]) for s in settings.merge(self.FILE, again)["pipelines"]["deliver"]["stages"]],
                         [("author", "write"), ("review", "write"), ("fix", "write")])
        self.assertEqual(overlay, before)
        for changes in ({"projects": [{"id": "a"}, {"id": "a"}]}, {"projects": [{"repo": "/x"}]},
                        {"pipelines": {"deliver": {"stages": [{"name": "x"}, {"name": "x"}]}}}):
            with self.subTest(changes=changes), self.assertRaises(config.ConfigError):
                composed(changes)

    def test_what_alters_nothing_is_not_needed(self):
        changes = {"usage": {"max_age_s": 900, "ceiling_pct": {"five_hour": 70}},
                   "projects": [{"id": "a", "repo": "/a"}, {"id": "gone", "_remove": True}, {"id": "b", "repo": "/other"},
                                {"id": "n", "repo": "/n", "tracker_project": None}],
                   "pipelines": {"deliver": {"stages": [{"name": "review", "role": "read"}]}}}
        given = copy.deepcopy(changes)
        self.assertEqual(settings.needed(self.FILE, {}, changes),
                         {"usage": {"ceiling_pct": {"five_hour": 70}}, "projects": [{"id": "b", "repo": "/other"}, {"id": "n", "repo": "/n"}]})
        self.assertEqual(changes, given)
        # over an overlay: a null and a removal that do alter the result stay
        overlay = {"usage": {"max_age_s": 60}, "projects": [{"id": "c", "repo": "/c"}]}
        changes = {"usage": {"max_age_s": None}, "projects": [{"id": "c", "_remove": True}]}
        self.assertEqual(settings.needed(self.FILE, overlay, changes), changes)

    def test_changes_are_by_path_and_free_ones_are_the_listed_ones_only(self):
        new = self.merged({"usage": {"max_age_s": 60}, "projects": [{"id": "a", "tracker_project": "Z", "repo": "/other", "default_kind": "deliver"}],
                           "agents": {"claude": {"command": "other"}}, "term": {"max_open": 5}, "laws": {"repo": "x"}})
        found = {".".join(c["path"]): c["guarded"] for c in settings.changes(self.FILE, new)}
        self.assertEqual(found, {"usage.max_age_s": False, "projects.a.tracker_project": False, "projects.a.default_kind": False,
                                 "projects.a.repo": True, "agents.claude.command": True, "term.max_open": False, "laws.repo": True})

    def test_the_tracker_project_is_guarded_while_trust_tracker_is_on(self):
        def guarded(before, over):
            old = self.merged({"projects": [{"id": "a", "trust_tracker": before}]})
            new = settings.merge(old, {"projects": [{"id": "a"} | over]})
            return {".".join(c["path"]): c["guarded"] for c in settings.changes(old, new)}
        moved = {"tracker_project": "Z"}
        self.assertEqual(guarded(True, moved), {"projects.a.tracker_project": True})
        self.assertEqual(guarded(False, moved), {"projects.a.tracker_project": False})
        self.assertEqual(guarded(False, moved | {"trust_tracker": True}), {"projects.a.tracker_project": True, "projects.a.trust_tracker": True})
        self.assertEqual(guarded(True, moved | {"trust_tracker": False}), {"projects.a.tracker_project": False, "projects.a.trust_tracker": True})
        # one project's statement says nothing of another's
        old = self.merged({"projects": [{"id": "a", "trust_tracker": True}]})
        new = settings.merge(old, {"projects": [{"id": "b", "tracker_project": "Y"}]})
        self.assertEqual([c["guarded"] for c in settings.changes(old, new)], [False])

    def test_removing_a_project_or_a_stage_is_guarded_and_the_digest_follows_the_values(self):
        new = self.merged({"projects": [{"id": "b", "_remove": True}], "pipelines": {"deliver": {"stages": [{"name": "review", "_remove": True}]}}})
        guarded = [c for c in settings.changes(self.FILE, new) if c["guarded"]]
        self.assertEqual({".".join(c["path"]) for c in guarded},
                         {"projects.b.id", "projects.b.repo", "pipelines.deliver.stages.review.name", "pipelines.deliver.stages.review.role"})
        first = settings.digest(guarded)
        self.assertEqual(first, settings.digest(copy.deepcopy(guarded)))
        guarded[0]["new"] = "something else"
        self.assertNotEqual(first, settings.digest(guarded))

    def test_the_digest_covers_the_path_not_only_the_values(self):
        a = [{"path": ["projects", "a", "repo"], "old": "x", "new": "y"}]
        b = [{"path": ["projects", "b", "repo"], "old": "x", "new": "y"}]
        self.assertNotEqual(settings.digest(a), settings.digest(b))

    def test_a_path_the_server_reads_is_guarded_even_under_a_free_section(self):
        self.assertTrue(settings.is_guarded(("usage", "claude_snapshot")))
        self.assertFalse(settings.is_guarded(("usage", "max_age_s")))

    def test_a_bad_overlay_file_is_a_config_error(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(settings.read(d), {})
            for text in ("not json", "[]", '{"server": {}}'):
                with open(settings.path(d), "w") as f:
                    f.write(text)
                with self.subTest(text=text), self.assertRaises(config.ConfigError):
                    settings.read(d)


class Fixture(Base):
    """The runner tests' scratch repo, with its config written as a TOML file, behind a real server."""

    def setUp(self):
        super().setUp()
        self.path = os.path.join(self.dir, "switchyard.toml")
        with open(self.path, "w") as f:
            f.write(toml(self.raw))
        self.state_dir = self.raw["server"]["state_dir"]
        os.makedirs(self.state_dir, exist_ok=True)

    def file_bytes(self):
        with open(self.path, "rb") as f:
            return f.read()

    def overlay_on_disk(self):
        return settings.read(self.state_dir)

    def serve(self, port0=False, marker=True):
        if port0:
            self.raw["server"]["port"] = 0
            with open(self.path, "w") as f:
                f.write(toml(self.raw))
        file_raw, overlay, merged = config.load_layers(self.path)
        cfg = config.parse(merged)
        db = store.Store(os.path.join(self.dir, "serve.db"))
        self.runner = runner.Runner(cfg, db, gh=os.path.join(self.bin, "gh"), marker_current=lambda: marker, usage_wait_s=0.05, poll_s=0.02)
        self.runners.append(self.runner)
        self.collector = collector.Collector(cfg, sources={"hand_sessions": lambda: []})
        self.exec_calls = []
        self.server = web.Server(0, self.collector, token=TOKEN, runner=self.runner, config_path=self.path, running=merged,
                                 execv=lambda *a: self.exec_calls.append(a))
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close()))
        self.port = self.server.server_address[1]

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

    def save(self, overlay, confirm=None):
        body = {"overlay": overlay}
        if confirm:
            body["confirm"] = confirm
        return self.call("POST", "/api/settings", body)


class SettingsRoutes(Fixture):
    def test_get_shows_the_file_the_overlay_the_merge_and_where_each_value_comes_from(self):
        self.serve()
        self.assertEqual(self.save({"usage": {"max_age_s": 60}})[0], 200)
        status, out = self.call("GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertEqual(out["file"]["usage"]["max_age_s"], 900)
        self.assertEqual(out["overlay"], {"usage": {"max_age_s": 60}})
        self.assertEqual(out["merged"]["usage"]["max_age_s"], 60)
        self.assertEqual(out["from_overlay"], [["usage", "max_age_s"]])
        self.assertFalse(out["restart_pending"])                            # the usage gate's settings apply at the save
        self.assertTrue(out["restart_possible"])
        self.assertEqual(out["schema"], schema.json_schema())               # the page draws the modelled tables from it
        self.assertEqual(out["schema"]["properties"]["server"]["properties"]["port"]["maximum"], 65535)

    def test_a_free_change_is_saved_without_confirmation_and_the_owners_file_is_byte_identical(self):
        self.serve()
        before = self.file_bytes()
        status, out = self.save({"usage": {"ceiling_pct": {"five_hour": 70, "seven_day": 75}}})
        self.assertEqual((status, out["saved"], out["changed"]), (200, True, ["usage.ceiling_pct.five_hour", "usage.ceiling_pct.seven_day"]))
        self.assertEqual(self.file_bytes(), before)
        self.assertEqual(self.overlay_on_disk(), {"usage": {"ceiling_pct": {"five_hour": 70, "seven_day": 75}}})
        self.assertEqual(os.stat(settings.path(self.state_dir)).st_mode & 0o777, 0o600)
        self.assertEqual(config.load(self.path).usage.ceiling_pct["five_hour"], 70)
        self.assertIn("settings_changed", self.kinds(self.runner))
        status, back = self.save({})                                         # back to the file's values
        self.assertEqual((status, back["restart_pending"]), (200, False))
        self.assertEqual(config.load(self.path).usage.ceiling_pct["five_hour"], 80)

    def test_a_save_that_fails_the_parser_writes_nothing_and_says_why(self):
        self.serve()
        for overlay, words in (({"usage": {"ceiling_pct": "high"}}, "ceiling_pct"), ({"projects": [{"id": "ex", "repo": None}]}, "repo"),
                               ({"nope": 1}, "nope"), ({"server": {"port": 1}}, "server"), ({"projects": [{"repo": "/x"}]}, "id")):
            with self.subTest(overlay=overlay):
                status, out = self.save(overlay)
                self.assertEqual(status, 400, out)
                self.assertIn(words, out["error"])
        self.assertFalse(os.path.exists(settings.path(self.state_dir)))
        for body in ({}, {"overlay": []}, {"overlay": "x"}):
            self.assertEqual(self.call("POST", "/api/settings", body)[0], 400)

    def test_a_save_that_cannot_be_written_is_a_background_error(self):
        self.serve()
        with mock.patch.object(settings, "write", side_effect=OSError("disk full")):
            self.assertEqual(self.save({"usage": {"max_age_s": 60}})[0], 500)
        self.assertEqual([(e["data"]["where"], e["data"]["error"]) for e in records.query(self.runner.store, kind="background_error")],
                         [("settings write", "disk full")])

    def test_a_refused_save_lists_the_settings_that_are_wrong_by_path(self):
        self.serve()
        status, out = self.save({"usage": {"ceiling_pct": {"five_hour": 101}}})
        self.assertEqual((status, out["problems"]), (400, [{"path": ["usage", "ceiling_pct", "five_hour"], "message": "Input should be less than or equal to 100"}]))
        status, out = self.save({"limits": {"max_parallel": 0}})
        self.assertEqual((status, out["problems"]), (400, [{"path": ["limits", "max_parallel"], "message": "Input should be greater than 0"}]))
        status, out = self.save({"projects": [{"id": "ex", "tracker": "missing"}]})
        self.assertEqual((status, out["problems"]), (400, []))                       # a rule across tables has the text only
        self.assertFalse(os.path.exists(settings.path(self.state_dir)))

    def test_null_restores_a_default_and_a_required_key_refuses(self):
        self.serve()
        self.assertEqual(self.save({"term": {"max_open": 5}})[0], 200)
        self.assertEqual(config.load(self.path).term_max_open, 5)
        self.assertEqual(self.save({"term": {"max_open": None}})[0], 200)
        self.assertEqual(config.load(self.path).term_max_open, schema.Term().max_open)         # the default applies again
        for overlay in ({"usage": {"max_age_s": None}}, {"projects": [{"id": "ex", "tracker": None}]}):
            status, out = self.save(overlay)
            self.assertEqual(status, 400, out)                                                      # required: the parser refuses
        self.assertEqual(self.overlay_on_disk(), {"term": {"max_open": None}})

    def test_a_guarded_change_answers_409_with_the_paths_values_and_a_digest_and_needs_it_back(self):
        self.serve()
        overlay = {"projects": [{"id": "ex", "worktree_setup": [["make", "setup"]]}]}
        status, out = self.save(overlay)
        self.assertEqual(status, 409, out)
        self.assertEqual([(c["path"], c["old"], c["new"]) for c in out["guarded"]],
                         [(["projects", "ex", "worktree_setup"], [], [["make", "setup"]])])
        self.assertFalse(os.path.exists(settings.path(self.state_dir)))
        for confirm in (None, "", "true", True, "0" * 64):
            body = {"overlay": overlay} if confirm is None else {"overlay": overlay, "confirm": confirm}
            self.assertEqual(self.call("POST", "/api/settings", body)[0], 409, confirm)
        self.assertFalse(os.path.exists(settings.path(self.state_dir)))
        status, saved = self.save(overlay, out["digest"])
        self.assertEqual((status, saved["changed"]), (200, ["projects.ex.worktree_setup"]))
        self.assertEqual(self.overlay_on_disk(), overlay)

    def test_the_public_origin_is_a_guarded_change_to_set_and_to_take_away(self):
        self.serve()
        before = self.file_bytes()
        origin = "https://box.tailnet.example"
        overlay = {"server": {"public_origin": origin}}
        status, out = self.save(overlay)
        self.assertEqual(status, 409, out)
        self.assertEqual([(c["path"], c["old"], c["new"]) for c in out["guarded"]], [(["server", "public_origin"], None, origin)])
        self.assertFalse(os.path.exists(settings.path(self.state_dir)))
        status, saved = self.save(overlay, out["digest"])
        self.assertEqual((status, saved["changed"], saved["restart_pending"]), (200, ["server.public_origin"], False))
        self.assertEqual(config.load(self.path).server.public_origin, origin)
        self.assertEqual(self.file_bytes(), before)
        status, out = self.save({})                                                       # taking it away is confirmed too
        self.assertEqual(status, 409, out)
        self.assertEqual([(c["old"], c["new"]) for c in out["guarded"]], [(origin, None)])
        status, out = self.save({"server": {"public_origin": "http://box.tailnet.example"}})
        self.assertEqual((status, [p["path"] for p in out["problems"]]), (400, [["server", "public_origin"]]))
        self.assertEqual(self.overlay_on_disk(), overlay)

    def test_the_local_network_switch_is_a_guarded_setting_of_the_page(self):
        self.serve()
        overlay = {"server": {"local_network": True}}
        status, out = self.save(overlay)
        self.assertEqual(status, 409, out)
        self.assertEqual([(c["path"], c["old"], c["new"]) for c in out["guarded"]], [(["server", "local_network"], None, True)])
        status, saved = self.save(overlay, out["digest"])
        self.assertEqual((status, saved["restart_pending"]), (200, False))
        self.assertTrue(config.load(self.path).server.local_network)

    def test_a_new_agent_and_a_new_tracker_are_guarded_with_their_commands_shown_and_saved_once_confirmed(self):
        self.serve()
        overlay = {"agents": {"codex": {"command": "/usr/bin/codex"}}, "trackers": {"extra": {"command": ["/usr/bin/adapter", "--flag"]}}}
        status, out = self.save(overlay)
        self.assertEqual(status, 409, out)
        shown = {".".join(c["path"]): c["new"] for c in out["guarded"]}
        self.assertEqual(shown["agents.codex.command"], "/usr/bin/codex")                  # what the owner is asked to confirm is the command itself
        self.assertEqual(shown["trackers.extra.command"], ["/usr/bin/adapter", "--flag"])
        self.assertFalse(os.path.exists(settings.path(self.state_dir)))
        status, saved = self.save(overlay, out["digest"])
        self.assertEqual(status, 200, saved)
        self.assertEqual(self.overlay_on_disk(), overlay)

    def test_an_agent_or_a_tracker_removed_by_a_null_is_guarded_and_one_a_project_names_is_refused(self):
        self.serve()
        added = {"trackers": {"extra": {"command": ["x"]}}}
        self.assertEqual(self.save(added, self.save(added)[1]["digest"])[0], 200)
        status, out = self.save({"trackers": {"extra": None}})                              # taking it out is shown as well: its command goes
        self.assertEqual(status, 409, out)
        self.assertEqual([(c["path"], c["old"], c["new"]) for c in out["guarded"]], [(["trackers", "extra", "command"], ["x"], None)])
        status, saved = self.save({"trackers": {"extra": None}}, out["digest"])
        self.assertEqual(status, 200, saved)
        tracker = self.raw["projects"][0]["tracker"]
        status, out = self.save({"trackers": {tracker: None}})
        if status == 409:
            status, out = self.save({"trackers": {tracker: None}}, out["digest"])
        self.assertEqual(status, 400, out)                                                  # a project still names it
        self.assertIn(tracker, json.dumps(out))

    def test_a_new_pipeline_with_its_first_stage_a_rubric_and_a_workflow_are_saved_and_one_a_workflow_names_is_refused(self):
        self.serve()
        stage = {"name": "write", "role": "write", "agent": "author", "prompt": "Do {task}", "caps": {"turns": 10, "seconds": 100}}
        overlay = {"pipelines": {"docs": {"output": "design", "run_caps": {"turns": 30, "seconds": 300}, "stages": [stage]}},
                   "rubrics": {"fit": {"dimensions": [{"id": "fit", "question": "Fits?", "high_means": "every part maps"}]}},
                   "workflows": {"flow": {"phases": [{"name": "design", "pipeline": "docs", "rubric": "fit"}]}}}
        status, out = self.save(overlay)
        self.assertEqual(status, 409, out)
        status, saved = self.save(overlay, out["digest"])
        self.assertEqual(status, 200, saved)
        self.assertEqual(self.overlay_on_disk(), overlay)
        without = {**overlay, "pipelines": {"docs": None}}                                  # the save carries the whole overlay: the workflow's phase still names the pipeline
        status, out = self.save(without)
        if status == 409:
            status, out = self.save(without, out["digest"])
        self.assertEqual(status, 400, out)
        self.assertIn("docs", json.dumps(out))

    def test_the_digest_belongs_to_the_change_it_was_shown_for(self):
        self.serve()
        shown = self.save({"projects": [{"id": "ex", "worktree_setup": [["make"]]}]})[1]["digest"]
        status, out = self.save({"projects": [{"id": "ex", "worktree_setup": [["rm", "-rf", "x"]]}]}, shown)
        self.assertEqual(status, 409)
        self.assertNotEqual(out["digest"], shown)

    def test_mixed_free_and_guarded_changes_ask_only_about_the_guarded_ones(self):
        self.serve()
        status, out = self.save({"usage": {"max_age_s": 5}, "agents": {"claude": {"command": "other"}}})
        self.assertEqual((status, [c["path"] for c in out["guarded"]]), (409, [["agents", "claude", "command"]]))

    def test_guarded_includes_commands_roles_plugins_pipelines_credentials_and_removals(self):
        self.serve()
        for overlay in ({"usage": {"claude_snapshot": "/tmp/somewhere"}}, {"agents": {"claude": {"command": "x"}}},
                        {"agents": {"claude": {"roles": {"write": {"allow": ["Read", "Bash(rm:*)"]}}}}},
                        {"agents": {"claude": {"guard_plugin": "third@x"}}},
                        {"agents": {"claude": {"plugins": {"p@x": True}}}},
                        {"trackers": {"t": {"command": ["false"]}}},
                        {"trackers": {"t": {"command": ["true"], "env": ["T_URL"]}}},
                        {"projects": [{"id": "ex", "repo": self.dir}]},
                        {"projects": [{"id": "ex", "auto_dispatch": False}]},
                        {"projects": [{"id": "ex", "branch": "x/{key}-{run8}"}]},
                        {"pipelines": {"deliver": {"stages": [{"name": "review", "prompt": "prompts/other.md"}]}}},
                        {"pipelines": {"deliver": {"stages": [{"name": "fix", "_remove": True}]}}},
                        {"laws": {"repo": "x"}}):
            with self.subTest(overlay=overlay):
                self.assertEqual(self.save(overlay)[0], 409)
        self.assertFalse(os.path.exists(settings.path(self.state_dir)))

    def test_what_the_marker_covers_a_role_list_change_makes_dispatch_refuse_and_a_worktree_setup_change_does_not(self):
        with mock.patch.object(selftest, "versions", return_value=("1.0", "plugin")):
            self.serve()
            before = config.load(self.path)
            with open(selftest.marker_path(before), "w") as f:
                json.dump({"key": selftest.marker_key(before, "1.0", "plugin")}, f)
            self.assertTrue(selftest.marker_current(before))
            # a usage ceiling: no confirmation, marker current
            self.assertEqual(self.save({"usage": {"max_age_s": 10}})[0], 200)
            self.assertTrue(selftest.marker_current(config.load(self.path)))
            # worktree_setup: needs the digest, the marker stays current
            overlay = {"projects": [{"id": "ex", "worktree_setup": [["make"]]}]}
            digest = self.save(overlay)[1]["digest"]
            status, out = self.save(overlay, digest)
            self.assertEqual((status, out["selftest_needed"]), (200, False))
            self.assertTrue(selftest.marker_current(config.load(self.path)))
            # a role list: needs the digest and the merged config's marker is no longer current
            overlay = {"agents": {"claude": {"roles": {"write": {"allow": ["Read", "Edit", "Glob"]}}}}}
            digest = self.save(overlay)[1]["digest"]
            status, out = self.save(overlay, digest)
            self.assertEqual((status, out["selftest_needed"]), (200, True))
            merged = config.load(self.path)
            self.assertFalse(selftest.marker_current(merged))
            fresh = runner.Runner(merged, store.Store(os.path.join(self.dir, "after.db")), gh=os.path.join(self.bin, "gh"),
                                  usage_wait_s=0.05, poll_s=0.02)
            self.runners.append(fresh)
            out = fresh.dispatch("ex", "1", wait=True)
            self.assertEqual(out["refused"], "selftest", out)


class LiveUsage(Fixture):
    """The usage gate's settings apply at the save, without a restart (S§6.1), also to a run that is going."""

    def reading(self, pct=85.0, age=0):
        now = int(time.time())
        self.runner.store.event("usage", {"agent": "claude", "window": "five_hour", "used_pct": pct, "resets_at": now + 600,
                                          "source": "claude_rate_limit_event", "observed_at": now - age})

    def wait_for(self, found):
        deadline = time.time() + 20
        while not found():
            self.assertLess(time.time(), deadline)
            time.sleep(0.02)

    def test_a_stage_waiting_at_the_gate_starts_once_a_higher_ceiling_is_saved(self):
        self.raw["projects"][0]["worktree_setup"] = [["sleep", "1"]]          # time for the reading to arrive between the dispatch and the stage
        with open(self.path, "w") as f:
            f.write(toml(self.raw))
        self.serve()
        run_id = self.runner.dispatch("ex", "1")["run_id"]
        self.reading(85)
        self.wait_for(lambda: self.runner.store.events(run_id, "dispatch_refused"))
        self.assertFalse(self.runner.store.events(run_id, "stage_started"))
        status, out = self.save({"usage": {"ceiling_pct": {"five_hour": 90}}})
        self.assertEqual((status, out["restart_pending"]), (200, False), out)
        self.wait_for(lambda: self.runner.store.events(run_id, "stage_started"))
        self.runner.join(run_id, 30)
        self.assertFalse(self.call("GET", "/api/settings")[1]["restart_pending"])
        self.assertEqual(self.call("GET", "/api/state")[1]["usage_limits"]["ceiling_pct"]["five_hour"], 90)

    def test_a_saved_max_age_is_used_by_the_next_gate_check(self):
        self.serve()
        self.reading(85, age=100)
        self.assertIsNotNone(self.runner.usage_gate("claude"))
        self.assertEqual(self.save({"usage": {"max_age_s": 60}})[0], 200)
        self.assertIsNone(self.runner.usage_gate("claude"))                    # the reading is now too old to count
        self.assertEqual(self.save({})[0], 200)                                # back to the file's value, live as well
        self.assertIsNotNone(self.runner.usage_gate("claude"))

    def test_a_ceiling_edited_in_the_file_applies_at_the_next_save(self):
        self.serve()
        self.reading(85)
        self.raw["usage"]["ceiling_pct"]["five_hour"] = 90
        with open(self.path, "w") as f:
            f.write(toml(self.raw))
        self.assertTrue(self.call("GET", "/api/settings")[1]["restart_pending"])
        self.assertIsNotNone(self.runner.usage_gate("claude"))                 # nothing is read from the file until a save
        status, out = self.save({})
        self.assertEqual((status, out["restart_pending"]), (200, False), out)
        self.assertIsNone(self.runner.usage_gate("claude"))
        self.assertEqual(out["changed"], ["usage.ceiling_pct.five_hour"])      # so the page does not say "Nothing changed."
        self.assertEqual(self.runner.store.events(kind="settings_changed")[-1]["data"]["paths"], out["changed"])

    def test_a_value_that_is_not_valid_is_refused_and_the_gate_keeps_the_last_valid_one(self):
        self.serve()
        self.reading(85)
        self.assertEqual(self.save({"usage": {"ceiling_pct": {"five_hour": 90}}})[0], 200)
        for overlay in ({"usage": {"ceiling_pct": {"five_hour": 101}}}, {"usage": {"ceiling_pct": {"five_hour": 70}, "max_age_s": 0}}):
            with self.subTest(overlay=overlay):
                self.assertEqual(self.save(overlay)[0], 400)
                self.assertIsNone(self.runner.usage_gate("claude"))
                self.assertEqual((self.runner.config.usage.ceiling_pct["five_hour"], self.runner.config.usage.max_age_s), (90, 900))

    def test_a_save_that_waits_for_confirmation_applies_nothing_until_confirmed(self):
        self.serve()
        overlay = {"usage": {"ceiling_pct": {"five_hour": 70}}, "agents": {"claude": {"command": "other"}}}
        status, out = self.save(overlay)
        self.assertEqual(status, 409, out)
        self.assertEqual(self.runner.config.usage.ceiling_pct["five_hour"], 80)
        status, saved = self.save(overlay, out["digest"])
        self.assertEqual((status, saved["restart_pending"]), (200, False), saved)
        self.assertEqual(self.runner.config.usage.ceiling_pct["five_hour"], 70)
        self.assertEqual(self.runner.config.agents["claude"].command, "other")

    def test_the_usage_snapshot_path_applies_at_the_save(self):
        self.serve()
        overlay = {"usage": {"ceiling_pct": {"five_hour": 70}, "claude_snapshot": os.path.join(self.dir, "snapshot.json")}}
        status, out = self.save(overlay)
        self.assertEqual(status, 409, out)
        status, saved = self.save(overlay, out["digest"])
        self.assertEqual((status, saved["restart_pending"]), (200, False), saved)
        for holder in (self.runner, self.collector):
            self.assertEqual((holder.config.usage.ceiling_pct["five_hour"], holder.config.usage.claude_snapshot),
                             (70, os.path.join(self.dir, "snapshot.json")))
        self.assertFalse(self.call("GET", "/api/settings")[1]["restart_pending"])

    def test_a_save_whose_write_fails_applies_nothing(self):
        self.serve()
        self.reading(85)
        with mock.patch.object(settings, "write", side_effect=OSError("no space left")):
            status, out = self.save({"usage": {"ceiling_pct": {"five_hour": 90}, "max_age_s": 60}})
        self.assertEqual(status, 500, out)
        self.assertIsNotNone(self.runner.usage_gate("claude"))
        self.assertEqual((self.runner.config.usage.ceiling_pct["five_hour"], self.runner.config.usage.max_age_s), (80, 900))
        self.assertFalse(self.call("GET", "/api/settings")[1]["restart_pending"])

    def test_of_two_saves_at_once_the_gate_keeps_the_one_on_disk(self):
        self.serve()
        real, inside, release, results = self.server.apply_live, threading.Event(), threading.Event(), []

        def held(*args):                       # the first save stops between its write and its apply
            if not inside.is_set():
                inside.set()
                release.wait(20)
            return real(*args)

        def start(ceiling):
            thread = threading.Thread(target=lambda: results.append(self.save({"usage": {"ceiling_pct": {"five_hour": ceiling}}})[0]))
            thread.start()
            return thread

        with mock.patch.object(self.server, "apply_live", side_effect=held):
            first = start(70)
            self.assertTrue(inside.wait(20))
            second = start(90)
            second.join(1)                     # it waits for the first: were the apply outside the lock, it would finish here
            release.set()
            first.join(20)
            second.join(20)
        self.assertEqual(results, [200, 200])
        self.assertEqual(self.overlay_on_disk()["usage"]["ceiling_pct"]["five_hour"], 90)
        self.assertEqual(self.runner.config.usage.ceiling_pct["five_hour"], 90)

    def test_a_save_during_a_gate_check_does_not_mix_the_old_ceiling_with_the_new_age(self):
        self.serve()
        self.assertEqual(self.save({"usage": {"ceiling_pct": {"five_hour": 90}, "max_age_s": 60}})[0], 200)
        self.reading(85, age=100)              # too old for the first config, over the ceiling of the second
        real = self.runner.fresh_readings

        def saved_meanwhile(*args):
            self.assertEqual(self.save({"usage": {"ceiling_pct": {"five_hour": 70}, "max_age_s": 900}})[0], 200)
            return real(*args)

        with mock.patch.object(self.runner, "running_stages", return_value=1):
            with mock.patch.object(self.runner, "fresh_readings", side_effect=saved_meanwhile):
                self.assertIn("no fresh usage reading", self.runner.usage_gate("claude") or "")        # all of the old config
            self.assertIn("at or over the ceiling 70%", self.runner.usage_gate("claude") or "")        # and then all of the new


class AppliedAtTheSave(Fixture):
    """Every setting a running server can take is in use once the save has answered (S§6.1)."""

    def apply(self, overlay):
        status, out = self.save(overlay)
        if status == 409:
            status, out = self.save(overlay, out["digest"])
        self.assertEqual((status, out["restart_pending"]), (200, False), out)
        return out

    def test_local_network_is_turned_on_and_off_on_the_same_port(self):
        self.serve()
        port = self.server.server_address[1]
        for wanted in (True, False):
            self.apply({"server": {"local_network": wanted}})
            self.assertEqual(self.server.lan_names is not None, wanted)
            self.assertEqual(self.server.server_address[1], port)
            self.assertEqual(self.call("GET", "/api/settings")[0], 200)

    def test_local_network_that_cannot_be_opened_waits_and_says_why(self):
        self.serve()
        real = self.server.open_socket

        def refused(local, port):
            if local:
                raise OSError("address in use")
            real(local, port)

        overlay = {"server": {"local_network": True}}
        digest = self.save(overlay)[1]["digest"]
        with mock.patch.object(self.server, "open_socket", side_effect=refused):
            status, out = self.save(overlay, digest)
        self.assertEqual((status, out["restart_pending"]), (200, True), out)
        self.assertIsNone(self.server.lan_names)
        self.assertFalse(self.collector.config.server.local_network)
        self.assertIn("Local network", self.call("GET", "/api/settings")[1]["restart_why"])

    def test_the_public_origin_is_accepted_as_the_host(self):
        self.serve()
        host = "box.tailnet.example"
        self.assertNotEqual(self.call("GET", "/api/settings", host=host)[0], 200)
        self.apply({"server": {"public_origin": "https://" + host}})
        self.assertEqual(self.call("GET", "/api/settings", host=host)[0], 200)

    def test_limits_and_retention(self):
        self.serve()
        self.apply({"limits": {"max_parallel": 7}, "retention": {"run_files_days": 3}})
        for holder in (self.runner, self.collector):
            self.assertEqual((holder.config.limits.max_parallel, holder.config.retention.run_files_days), (7, 3))

    def test_agents_and_trackers(self):
        self.serve()
        self.apply({"agents": {"codex": {"command": "codex-new"}}, "trackers": {"extra": {"command": ["x"]}}})
        for holder in (self.runner, self.collector):
            self.assertEqual(holder.config.agents["codex"].command, "codex-new")
            self.assertIn("extra", holder.config.trackers)

    def test_project_settings(self):
        self.serve()
        self.apply({"projects": [{"id": "ex", "worktree_setup": [["make"]], "auto_dispatch": False}]})
        for projects in (self.runner.projects, self.runner.approvals.projects, self.runner.proposals.projects):
            self.assertEqual((projects["ex"].worktree_setup, projects["ex"].auto_dispatch), ((("make",),), False))

    def test_every_other_project_setting(self):
        self.serve()
        changes = {"default_branch": "trunk", "branch": "task/{key}-{run8}", "worktree_dir": ".trees", "default_kind": "deliver",
                   "state_in_progress": "Doing", "state_in_review": "Reviewing", "state_done": "Shipped", "assistant_may": ["done"],
                   "extra_allow": {"write": ["Bash(make test:*)"]}, "tests": {"command": ["make"], "sandbox": "none"}}
        self.apply({"projects": [dict(changes, id="ex")]})
        project = self.runner.projects["ex"]
        for name in ("default_branch", "branch", "worktree_dir", "default_kind", "state_in_progress", "state_in_review", "state_done"):
            self.assertEqual(getattr(project, name), changes[name], name)
        self.assertEqual((tuple(project.assistant_may), tuple(project.extra_allow["write"]), tuple(project.tests.command)),
                         (("done",), ("Bash(make test:*)",), ("make",)))

    def test_a_save_reaches_the_scheduler(self):
        self.serve()
        self.server.scheduler = mock.Mock()
        self.apply({"limits": {"max_parallel": 7}})
        self.assertEqual(self.server.scheduler.reconfigure.call_args[0][0].limits.max_parallel, 7)

    def test_pipelines_work_rubrics_and_workflows(self):
        self.serve()
        stage = {"name": "write", "role": "write", "agent": "author", "prompt": "Do {task}", "caps": {"turns": 10, "seconds": 100}}
        self.apply({"pipelines": {"docs": {"output": "design", "run_caps": {"turns": 30, "seconds": 300}, "stages": [stage]}},
                    "rubrics": {"fit": {"dimensions": [{"id": "fit", "question": "Fits?", "high_means": "every part maps"}]}},
                    "workflows": {"flow": {"phases": [{"name": "design", "pipeline": "docs", "rubric": "fit"}]}},
                    "work": {"implement": {"model": "opus", "effort": "high"}}})
        config_now = self.runner.config
        self.assertIn("docs", config_now.pipelines)
        self.assertIn("docs", self.runner.proposals.kinds())
        self.assertIn("fit", config_now.rubrics)
        self.assertIn("flow", config_now.workflows)
        self.assertEqual(config_now.work["implement"].model, "opus")

    def test_the_assistant_model_and_the_open_terminals(self):
        self.serve()
        self.apply({"assistant": {"model": "opus"}, "term": {"max_open": 9}})
        self.assertEqual(self.collector.config.assistant_model, "opus")
        self.assertEqual(self.server.terminals.max_open, 9)

    def test_a_run_that_is_going_keeps_the_settings_it_started_with(self):
        self.serve()
        before = self.runner.config.limits.max_diff_bytes
        saved, seen = threading.Event(), []

        def advance(runner_, *args):             # in the run's own thread, after the save has answered
            saved.wait(20)
            seen.append(runner_.config.limits.max_diff_bytes)
            return "failed", {}

        with mock.patch.object(runner.Runner, "advance", advance):
            run_id = self.runner.dispatch("ex", "1")["run_id"]
            self.apply({"limits": {"max_diff_bytes": before + 1}})
            self.assertEqual(self.runner.config.limits.max_diff_bytes, before + 1)
            saved.set()
            self.runner.join(run_id, 15)
        self.assertEqual(seen, [before])

    def test_the_follow_ups_of_a_run_are_checked_against_the_kinds_it_started_with(self):
        self.serve()
        stage = {"name": "write", "role": "write", "agent": "author", "prompt": "Do {task}", "caps": {"turns": 10, "seconds": 100}}
        docs = {"output": "design", "run_caps": {"turns": 30, "seconds": 300}, "stages": [stage]}
        with self.runner.pinned():               # as the run's thread
            self.apply({"pipelines": {"docs": docs}})
            with mock.patch.object(self.runner, "published", return_value={"outcome": "review_ready"}), \
                    mock.patch.object(self.runner.proposals, "record") as record, mock.patch.object(self.runner.store, "done_step"):
                self.runner.step_proposals({"id": "r"}, None, None, None, "review_ready", {})
        self.assertIn("docs", self.runner.proposals.kinds())
        self.assertNotIn("docs", record.call_args.args[3])

    def test_a_going_run_shows_its_own_caps(self):
        self.behavior({"author": {"sleep": 60}})
        self.serve()
        run_id = self.runner.dispatch("ex", "1")["run_id"]
        deadline = time.time() + 20
        while not self.runner.store.stages(run_id):
            self.assertLess(time.time(), deadline)
            time.sleep(0.05)
        before = self.runner.run_view(self.runner.store.run(run_id))
        self.apply({"pipelines": {"deliver": {"run_caps": {"turns": before["run_caps"]["turns"] + 1}}},
                    "limits": {"stall_seconds": before["stage"]["stall_after"] + 1}})
        after = self.runner.run_view(self.runner.store.run(run_id))
        self.assertEqual((after["run_caps"], after["stage"]["stall_after"]), (before["run_caps"], before["stage"]["stall_after"]))
        self.runner.stop(run_id)
        self.runner.join(run_id, 15)

    def test_a_save_that_would_strand_a_going_run_that_may_ask_waits_for_it_and_then_applies(self):
        self.behavior({"author": {"sleep": 60}})
        self.serve()
        run_id = self.runner.dispatch("ex", "1")["run_id"]
        self.raw["projects"][0]["id"] = "renamed"
        with open(self.path, "w") as f:
            f.write(toml(self.raw))
        status, out = self.save({})
        self.assertEqual(status, 409, out)                  # what is applied later is confirmed now
        self.assertIn(["projects", "renamed", "repo"], [c["path"] for c in out["guarded"]])
        status, out = self.save({}, out["digest"])
        self.assertEqual((status, out["restart_pending"]), (200, True), out)
        self.assertEqual(list(self.runner.projects), ["ex"])
        self.assertIn(run_id[:8], self.call("GET", "/api/settings")[1]["restart_why"])
        self.runner.stop(run_id)
        self.runner.join(run_id, 15)
        deadline = time.time() + 20
        while self.server.kept_why is not None:
            self.assertLess(time.time(), deadline)
            time.sleep(0.05)
        self.assertEqual(list(self.runner.projects), ["renamed"])
        out = self.call("GET", "/api/settings")[1]
        self.assertEqual((out["restart_pending"], out["restart_why"]), (False, None))

    def test_what_is_applied_is_what_was_confirmed_when_the_run_is_stopped_meanwhile(self):
        self.behavior({"author": {"sleep": 60}})
        self.serve()
        run_id = self.runner.dispatch("ex", "1")["run_id"]
        self.raw["projects"][0]["id"] = "renamed"
        with open(self.path, "w") as f:
            f.write(toml(self.raw))
        digest = self.save({})[1]["digest"]
        real = settings.write

        def stopped_meanwhile(*args):                       # between the plan and the apply
            self.runner.stop(run_id)
            self.runner.join(run_id, 15)
            real(*args)

        with mock.patch.object(web, "IDLE_POLL_S", 60), mock.patch.object(settings, "write", side_effect=stopped_meanwhile):
            status, out = self.save({}, digest)
        self.assertEqual((status, out["restart_pending"]), (200, True), out)
        self.assertEqual(list(self.runner.projects), ["ex"])

    def test_the_secret_names_are_forgotten_after_the_config_is_swapped(self):
        self.serve()
        seen = []
        with mock.patch.object(logs, "forget_secrets", side_effect=lambda: seen.append(sorted(self.collector.config.trackers))):
            self.apply({"trackers": {"extra": {"command": ["x"]}}})
        self.assertIn("extra", seen[-1])

    def test_the_terminals_take_a_new_claude_command(self):
        self.serve()
        self.apply({"agents": {"claude": {"command": "claude-new"}}})
        self.assertEqual(self.server.terminals.command, "claude-new")

    def test_the_old_address_is_tried_until_it_opens(self):
        self.serve()
        port = self.server.server_address[1]
        real, tries = self.server.open_socket, []

        def taken(local, port_):
            tries.append(local)
            if len(tries) < 4:
                raise OSError("address in use")
            real(local, port_)

        with mock.patch.object(web, "RELISTEN_RETRY_S", 0.01), mock.patch.object(self.server, "open_socket", side_effect=taken):
            self.assertFalse(self.server.relisten(True))
        self.assertEqual(tries, [True, False, False, False])
        self.assertEqual(self.server.server_address[1], port)
        self.assertEqual(self.call("GET", "/api/settings")[0], 200)

    def test_turning_local_network_off_closes_the_other_devices_connections_but_the_one_answered(self):
        class Connection:
            def __init__(self, address):
                self.address, self.closed = address, False

            def getpeername(self):
                return (self.address, 1)

            def shutdown(self, how):
                self.closed = True

        self.serve()
        self.apply({"server": {"local_network": True}})
        remote, mapped = Connection("192.168.1.9"), Connection("::ffff:192.168.1.10")
        here, here_mapped, kept = Connection("127.0.0.1"), Connection("::ffff:127.0.0.1"), Connection("192.168.1.11")
        all_of_them = (remote, mapped, here, here_mapped, kept)
        self.server.connections.update(all_of_them)
        self.addCleanup(self.server.connections.difference_update, all_of_them)
        self.assertTrue(self.server.relisten(False, keep=kept))
        self.assertEqual([c.closed for c in all_of_them], [True, True, False, False, False])

    def test_a_guarded_edit_of_the_file_is_confirmed_before_a_save_puts_it_into_use(self):
        self.serve()
        self.raw["agents"]["claude"]["command"] = "edited"
        with open(self.path, "w") as f:
            f.write(toml(self.raw))
        status, out = self.save({})
        self.assertEqual((status, [c["path"] for c in out["guarded"]]), (409, [["agents", "claude", "command"]]))
        self.assertNotEqual(self.runner.config.agents["claude"].command, "edited")
        self.assertEqual(self.save({}, out["digest"])[0], 200)
        self.assertEqual(self.runner.config.agents["claude"].command, "edited")

    def test_a_waiting_run_the_save_would_strand_holds_back_what_runs_use_and_says_why(self):
        self.behavior({"author": {"texts": ["## Questions for the owner\nWhich?\n"]}})
        self.serve()
        run_id = self.runner.dispatch("ex", "1", wait=True)["run_id"]
        self.raw["projects"][0]["id"] = "renamed"
        with open(self.path, "w") as f:
            f.write(toml(self.raw))
        status, out = self.save({})
        self.assertEqual(status, 409, out)
        status, out = self.save({}, out["digest"])
        self.assertEqual((status, out["restart_pending"]), (200, True), out)
        self.assertEqual(list(self.runner.projects), ["ex"])
        self.assertIn(run_id[:8], self.call("GET", "/api/settings")[1]["restart_why"])


class SaveBesideTheRuns(Fixture):
    """A save that meets a claim, a failure or a port that stays taken (S§6.1)."""

    ASKS = {"author": {"texts": ["## Questions for the owner\nWhich?\n"]}}

    def rename_the_project(self):
        self.raw["projects"][0]["id"] = "renamed"
        with open(self.path, "w") as f:
            f.write(toml(self.raw))

    def test_turning_asks_off_on_the_stage_a_run_waits_at_is_not_applied(self):
        self.behavior(self.ASKS)
        self.serve()
        run_id = self.runner.dispatch("ex", "1")["run_id"]
        self.runner.join(run_id, 30)
        out = self.confirmed({"pipelines": {"deliver": {"stages": [{"name": "author", "asks": False}]}}})
        self.assertTrue(out["restart_pending"], out)
        self.assertIn("no longer asks", self.call("GET", "/api/settings")[1]["restart_why"])

    def confirmed(self, overlay):
        status, out = self.save(overlay)
        if status == 409:
            status, out = self.save(overlay, out["digest"])
        self.assertEqual(status, 200, out)
        return out

    def wait_for(self, found):
        deadline = time.time() + 20
        while not found():
            self.assertLess(time.time(), deadline)
            time.sleep(0.05)

    def shown(self):
        return self.call("GET", "/api/settings")[1]

    def test_a_run_claimed_between_the_plan_and_the_apply_holds_the_save_back(self):
        self.behavior({"author": {"sleep": 60}})
        self.serve()
        self.rename_the_project()
        digest = self.save({})[1]["digest"]
        real, claimed = settings.write, []

        def claimed_meanwhile(*args):
            claimed.append(self.runner.dispatch("ex", "1")["run_id"])
            real(*args)

        with mock.patch.object(settings, "write", side_effect=claimed_meanwhile):
            status, out = self.save({}, digest)
        self.assertEqual((status, out["restart_pending"]), (200, True), out)
        self.assertEqual(list(self.runner.projects), ["ex"])
        self.assertIn(claimed[0][:8], self.shown()["restart_why"])
        self.runner.stop(claimed[0])
        self.runner.join(claimed[0], 15)
        self.wait_for(lambda: self.server.kept_why is None)
        self.assertEqual(list(self.runner.projects), ["renamed"])

    def test_a_start_whose_gates_ran_across_a_save_that_would_strand_it_is_refused(self):
        self.serve()
        self.rename_the_project()
        real = self.runner.gate_task

        def saved_meanwhile(*args, **kwargs):
            task = real(*args, **kwargs)
            self.confirmed({})
            return task

        with mock.patch.object(self.runner, "gate_task", side_effect=saved_meanwhile):
            out = self.runner.dispatch("ex", "1")
        self.assertEqual(out.get("refused"), "settings", out)
        self.assertEqual((self.runner.store.runs(), self.runner.active), ([], {}))

    def test_an_answer_taken_with_the_config_of_before_a_save_is_refused_when_a_later_question_would_be_lost(self):
        self.behavior(self.ASKS)
        self.serve()
        run_id = self.runner.dispatch("ex", "1", wait=True)["run_id"]
        with self.runner.pinned():               # as `answer`, whose config is read before the save
            self.confirmed({"pipelines": {"deliver": {"stages": [{"name": "fix", "asks": False}]}}})
            out = runner.Runner.answer.__wrapped__(self.runner, run_id, "the second")
        self.assertIn("answer again", out.get("error", ""), out)
        self.assertNotIn(run_id, self.runner.active)

    def test_a_thread_never_reads_the_config_of_one_save_with_the_projects_of_another(self):
        self.serve()
        seen = []

        def read():
            with self.runner.pinned():
                seen.append((self.runner.config.projects, self.runner.projects))

        thread = threading.Thread(target=read, daemon=True)
        with self.runner.lock:                   # as `reconfigure`, between its two assignments
            self.runner.projects = {}
            thread.start()
            thread.join(0.3)
            self.runner.config = dataclasses.replace(self.runner.config, projects=())
        thread.join(10)
        self.assertEqual(seen, [((), {})])

    def test_an_apply_that_fails_is_answered_recorded_and_leaves_the_previous_config(self):
        self.serve()
        before = self.runner.config.limits.max_parallel
        with mock.patch.object(self.server.task_views, "clear", side_effect=[KeyError("boom"), None]):
            status, out = self.save({"limits": {"max_parallel": before + 1}})
        self.assertEqual((status, out["saved"], out["restart_pending"]), (200, True, True), out)
        for holder in (self.runner, self.collector):
            self.assertEqual(holder.config.limits.max_parallel, before)
        self.assertIn("KeyError", self.shown()["restart_why"])
        self.assertEqual([e["data"]["where"] for e in self.runner.store.events(None, "background_error")], ["settings apply"])
        self.assertEqual(self.runner.store.events(kind="settings_changed")[-1]["data"]["paths"], ["limits.max_parallel"])

    def test_a_held_save_that_cannot_be_applied_no_longer_says_that_it_waits_for_the_run(self):
        self.behavior(self.ASKS)
        self.serve()
        run_id = self.runner.dispatch("ex", "1", wait=True)["run_id"]
        self.rename_the_project()
        self.confirmed({})
        self.assertIn(run_id[:8], self.shown()["restart_why"])
        with mock.patch.object(self.server, "apply_live", side_effect=RuntimeError("boom")):
            self.runner.stop(run_id)
            self.wait_for(lambda: self.server.held is None)
            self.wait_for(lambda: "could not be applied" in (self.server.kept_why or ""))
        self.assertNotIn(run_id[:8], self.shown()["restart_why"])
        self.assertIn("held settings", [e["data"]["where"] for e in self.runner.store.events(None, "background_error")])

    def test_a_second_change_leaves_the_socket_alone_while_the_port_is_still_tried(self):
        self.serve()
        real, free = self.server.open_socket, threading.Event()

        def taken(local, port):
            if not free.is_set():
                raise OSError("address in use")
            real(local, port)

        with mock.patch.object(web, "RELISTEN_WAIT_S", 0.05), mock.patch.object(web, "RELISTEN_RETRY_S", 0.01), \
                mock.patch.object(self.server, "open_socket", side_effect=taken):
            self.assertFalse(self.server.relisten(True))
            with mock.patch.object(self.server, "listen") as listen:
                self.assertFalse(self.server.relisten(True))
            listen.assert_not_called()
            free.set()
            self.assertTrue(self.server.relistened.wait(10))
        self.assertEqual(self.call("GET", "/api/settings")[0], 200)

    def test_a_check_of_the_waiting_runs_that_fails_is_said_at_the_buttons(self):
        self.serve()
        with mock.patch.object(self.server, "orphaned_runs", side_effect=KeyError("claude")):
            out = self.shown()
        self.assertFalse(out["restart_possible"])
        self.assertIn("KeyError", out["restart_blocker"])


class WithoutARunner(Fixture):
    """A server that started without a pipeline has no runner: the first one waits for a restart (S§6.1)."""

    def serve_without_pipelines(self):
        del self.raw["pipelines"]
        self.raw["projects"][0]["default_kind"] = "docs"          # not `deliver`: with that one the built-in workflow would come too
        with open(self.path, "w") as f:
            f.write(toml(self.raw))
        _, _, merged = config.load_layers(self.path)
        cfg = config.parse(merged)
        self.collector = collector.Collector(cfg, sources={"hand_sessions": lambda: []})
        self.server = web.Server(0, self.collector, token=TOKEN, config_path=self.path, running=merged)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close()))
        self.port = self.server.server_address[1]

    def pipeline(self, output="report", role="read"):
        stage = {"name": "look", "role": role, "agent": "author", "prompt": "Do {task}", "caps": {"turns": 10, "seconds": 100}}
        return {"output": output, "run_caps": {"turns": 30, "seconds": 300}, "stages": [stage]}

    def confirmed(self, overlay):
        status, out = self.save(overlay)
        if status == 409:
            status, out = self.save(overlay, out["digest"])
        self.assertEqual(status, 200, out)
        return out

    def test_the_first_pipeline_waits_for_a_restart_and_the_rest_applies(self):
        self.serve_without_pipelines()
        out = self.confirmed({"pipelines": {"docs": self.pipeline()}, "limits": {"max_parallel": 7}})
        self.assertTrue(out["restart_pending"])
        self.assertEqual((self.collector.config.pipelines, self.collector.config.limits.max_parallel), ({}, 7))
        self.assertIn("no runner", self.call("GET", "/api/settings")[1]["restart_why"])

    def test_what_does_not_parse_without_the_pipeline_leaves_only_the_usage_values(self):
        self.serve_without_pipelines()
        before = self.collector.config.limits.max_parallel
        out = self.confirmed({"pipelines": {"docs": self.pipeline(), "plan": self.pipeline("design", "write")},
                              "limits": {"max_parallel": before + 1}, "usage": {"max_age_s": 60},
                              "rubrics": {"fit": {"dimensions": [{"id": "fit", "question": "Fits?", "high_means": "every part maps"}]}},
                              "workflows": {"flow": {"phases": [{"name": "design", "pipeline": "plan", "rubric": "fit"}]}}})
        self.assertTrue(out["restart_pending"])
        self.assertEqual((self.collector.config.limits.max_parallel, self.collector.config.usage.max_age_s), (before, 60))
        why = self.call("GET", "/api/settings")[1]["restart_why"]
        self.assertIn("no runner", why)
        self.assertIn("'plan' is not a pipeline", why)


class RestartWhenIdle(Fixture):
    """The restart the owner asks for while a run is active (workflow.md 5C.2)."""

    def active(self):
        self.behavior({"author": {"sleep": 60}})
        self.serve()
        run_id = self.runner.dispatch("ex", "1")["run_id"]
        deadline = time.time() + 20
        while not self.runner.store.stages(run_id):
            self.assertLess(time.time(), deadline)
            time.sleep(0.05)
        return run_id

    def stop(self, run_id):
        self.runner.stop(run_id)
        self.runner.join(run_id, 15)

    def test_it_waits_for_the_run_to_end_and_then_restarts(self):
        run_id = self.active()
        out = self.call("GET", "/api/settings")[1]
        self.assertEqual((out["restart_possible"], out["restart_can_wait"], out["restart_waiting"]), (False, True, False))
        self.assertEqual(self.call("POST", "/api/restart", {"when": "idle"}), (200, {"waiting": True}))
        self.assertTrue(self.call("GET", "/api/settings")[1]["restart_waiting"])
        self.assertFalse(self.server.restart_requested)
        self.stop(run_id)
        self.thread.join(10)
        self.assertFalse(self.thread.is_alive())
        self.assertTrue(self.server.restart_requested)

    def test_it_can_be_cancelled(self):
        run_id = self.active()
        self.call("POST", "/api/restart", {"when": "idle"})
        self.assertEqual(self.call("POST", "/api/restart", {"when": "cancel"}), (200, {"waiting": False}))
        self.stop(run_id)
        self.thread.join(1.5)
        self.assertTrue(self.thread.is_alive())
        self.assertFalse(self.server.restart_requested)

    def test_a_cancel_while_the_restart_is_being_decided_is_not_answered_as_cancelled(self):
        run_id = self.active()
        inside, release, answers = threading.Event(), threading.Event(), []

        def checking():
            inside.set()
            release.wait(20)

        with mock.patch.object(self.server, "orphaned_runs", side_effect=checking):
            self.call("POST", "/api/restart", {"when": "idle"})
            self.stop(run_id)
            self.assertTrue(inside.wait(20))
            cancel = threading.Thread(target=lambda: answers.append(self.server.restart_when_idle(False)))
            cancel.start()
            cancel.join(0.5)                                 # it waits for the decision
            self.assertEqual(answers, [])
            release.set()
            cancel.join(20)
        self.assertEqual(answers, [False])
        self.thread.join(10)
        self.assertTrue(self.server.restart_requested)

    def test_a_check_that_refuses_then_drops_it_and_says_why(self):
        run_id = self.active()
        self.call("POST", "/api/restart", {"when": "idle"})
        with open(self.path, "w") as f:
            f.write("not toml [")
        self.stop(run_id)
        deadline = time.time() + 20
        while self.server.restart_waiting:
            self.assertLess(time.time(), deadline)
            time.sleep(0.05)
        self.assertIn("not valid", self.server.restart_note)
        self.assertFalse(self.server.restart_requested)
        self.assertFalse(self.runner.restarting)

    def test_with_nothing_active_it_restarts_at_once_and_another_word_is_refused(self):
        self.serve()
        self.assertEqual(self.call("POST", "/api/restart", {"when": "later"})[0], 400)
        status, out = self.call("POST", "/api/restart", {"when": "idle"})
        self.assertEqual((status, out["restarting"]), (200, True), out)


class RemoveEntry(Fixture):
    """The page removes a project or a stage with `_remove` in the overlay (design S12); what still names it makes the save fail."""

    def test_a_stage_that_the_pipeline_names_cannot_be_removed(self):
        raw = copy.deepcopy(self.raw)
        name = next(iter(raw["pipelines"]))
        last = raw["pipelines"][name]["stages"][-1]["name"]
        raw["pipelines"][name]["proposals_from"] = last
        merged = settings.merge(raw, {"pipelines": {name: {"stages": [{"name": last, "_remove": True}]}}})
        with self.assertRaises(config.ConfigError) as caught:
            config.parse(merged)
        self.assertEqual(caught.exception.problems[0]["path"], ["pipelines", name])
        self.assertIn("proposals_from", caught.exception.problems[0]["message"])

    def test_a_stage_nothing_names_is_removed_and_a_new_one_is_added(self):
        raw = copy.deepcopy(self.raw)
        name = next(iter(raw["pipelines"]))
        stages = [s["name"] for s in raw["pipelines"][name]["stages"]]
        new = {"name": "extra", "role": "read", "agent": "author", "prompt": raw["pipelines"][name]["stages"][-1]["prompt"], "caps": {"turns": 5, "seconds": 60}}
        merged = settings.merge(raw, {"pipelines": {name: {"stages": [{"name": stages[-1], "_remove": True}, new]}}})
        self.assertEqual([s.name for s in config.parse(merged).pipelines[name].stages], [*stages[:-1], "extra"])


class Startup(Fixture):
    def test_an_overlay_that_stops_the_config_parsing_is_named_with_the_way_out(self):
        with open(settings.path(self.state_dir), "w") as f:
            json.dump({"projects": [{"id": "gone", "tracker_project": "X"}]}, f)             # a partial project: no repo
        with self.assertRaises(config.ConfigError) as raised:
            config.load(self.path)
        message = str(raised.exception)
        self.assertIn(settings.path(self.state_dir), message)
        self.assertIn("alone is valid", message)
        self.assertIn("delete the overlay", message)

    def test_serve_gets_the_config_path_and_the_merged_config_from_main(self):
        with mock.patch.object(cli, "serve") as served:
            self.assertEqual(cli.main(["serve", "--config", self.path]), 0)
        args = served.call_args.args
        self.assertEqual(args[2], self.path)
        self.assertEqual(args[3], config.load_layers(self.path)[2])

    def test_serve_ends_in_the_exec_after_the_runner_is_shut_down_and_the_socket_is_closed(self):
        import socket
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.raw["server"]["port"] = port
        with open(self.path, "w") as f:
            f.write(toml(self.raw))
        cfg = config.load(self.path)
        merged = config.load_layers(self.path)[2]
        order = []
        built = []
        real_make = web.make_runner

        def make(c, col):
            r = real_make(c, col)
            self.runners.append(r)
            built.append(r)
            real_shutdown = r.shutdown
            r.shutdown = lambda: (order.append("runner.shutdown"), real_shutdown())[1]
            return r

        def execv(*args):
            order.append(("execv", args))
            raise SystemExit                                       # stands in for the process being replaced

        self.addCleanup(setattr, threading, "excepthook", threading.excepthook)     # `serve` sets these for the whole process
        self.addCleanup(setattr, sys, "excepthook", sys.excepthook)
        self.addCleanup(logs.set_secrets, None)
        done = threading.Thread(target=lambda: web.serve(cfg, collector.Collector(cfg, sources={}), self.path, merged, execv=execv), daemon=True)
        with mock.patch.object(web, "make_runner", make):
            done.start()
            kept = None
            deadline = time.time() + 20
            while time.time() < deadline and not kept:
                from switchyard.core import endpoint
                kept = endpoint.read(self.state_dir)
                time.sleep(0.05)
            self.assertTrue(kept)
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
            conn.request("POST", "/api/restart", headers={"Host": f"127.0.0.1:{port}", web.TOKEN_HEADER: kept["token"]})
            res = conn.getresponse()
            body = json.loads(res.read())
            conn.close()
            self.assertEqual((res.status, body["restarting"]), (200, True))
            done.join(20)
        self.assertFalse(done.is_alive())
        self.assertEqual(order, ["runner.shutdown", ("execv", (sys.executable, sys.orig_argv))])
        with socket.socket() as again:                              # the listening socket is closed before the exec
            again.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            again.bind(("127.0.0.1", port))


class Restart(Fixture):
    def test_a_restart_with_nothing_running_refuses_new_work_shuts_the_runner_down_and_execs_the_same_command(self):
        self.serve()
        with mock.patch.object(self.runner, "shutdown", wraps=self.runner.shutdown) as shutdown:
            status, out = self.call("POST", "/api/restart")
            self.assertEqual((status, out), (200, {"restarting": True, "started": self.server.started}))
            self.thread.join(10)
            self.assertFalse(self.thread.is_alive())                         # serve_forever ended
            self.assertTrue(self.server.restart_requested)
            self.assertEqual(self.runner.dispatch("ex", "1")["refused"], "restarting")
            self.assertIn("restarting", self.runner.answer("nope", "x")["error"])
            viewer = mock.Mock()
            self.server.terminals.open["s1"] = viewer
            self.server.exec_self()
            shutdown.assert_called_once()
            viewer.close.assert_called_once_with(1001, "the server restarts")
        self.assertEqual(self.exec_calls, [(sys.executable, sys.orig_argv)])

    def test_a_waiting_run_whose_project_is_gone_from_the_saved_config_blocks_the_restart(self):
        self.behavior({"author": {"texts": ["## Questions for the owner\nWhich?\n"]}})
        self.serve()
        run_id = self.runner.dispatch("ex", "1", wait=True)["run_id"]
        self.assertEqual(self.runner.store.run(run_id)["outcome"], None)
        other = copy.deepcopy(self.raw)
        other["projects"][0]["id"] = "renamed"
        with open(self.path, "w") as f:
            f.write(toml(other))
        status, out = self.call("POST", "/api/restart")
        self.assertEqual(status, 409, out)
        self.assertIn(run_id[:8], out["error"])
        self.assertFalse(self.runner.restarting)
        self.assertFalse(self.server.restarting)
        with open(self.path, "w") as f:
            f.write(toml(self.raw))
        self.assertEqual(self.call("POST", "/api/restart")[0], 200)

    def test_a_save_is_refused_during_a_restart_and_when_the_state_dir_moved_in_the_file(self):
        self.serve()
        moved = copy.deepcopy(self.raw)
        moved["server"]["state_dir"] = os.path.join(self.dir, "elsewhere")
        with open(self.path, "w") as f:
            f.write(toml(moved))
        status, out = self.save({"usage": {"max_age_s": 5}})
        self.assertEqual(status, 409, out)
        self.assertIn("state_dir", out["error"])
        self.assertFalse(os.path.exists(settings.path(self.state_dir)))
        self.assertFalse(os.path.exists(settings.path(os.path.join(self.dir, "elsewhere"))))
        with open(self.path, "w") as f:
            f.write(toml(self.raw))
        self.assertTrue(self.runner.begin_restart())
        self.server.restarting = True
        self.assertEqual(self.save({"usage": {"max_age_s": 5}})[0], 409)
        self.assertFalse(os.path.exists(settings.path(self.state_dir)))

    def test_the_state_carries_a_start_id_the_page_waits_to_change(self):
        self.serve()
        started = self.call("GET", "/api/state")[1]["started"]
        self.assertEqual(self.call("POST", "/api/restart")[1]["started"], started)
        self.assertTrue(started)

    def test_terminals_are_refused_once_a_restart_is_under_way(self):
        self.serve()
        self.server.restarting = True
        self.assertEqual(self.server.restart_blocker(), "already restarting")
        self.assertEqual(self.call("GET", "/api/sessions/x/term")[0], 409)

    def test_a_second_restart_is_refused(self):
        self.serve()
        self.assertTrue(self.runner.begin_restart())
        self.server.restarting = True
        self.assertEqual(self.call("POST", "/api/restart")[0], 409)

    def test_a_restart_is_refused_while_a_run_is_active_or_setting_up(self):
        self.behavior({"author": {"sleep": 60}})
        self.serve()
        run_id = self.runner.dispatch("ex", "1")["run_id"]
        deadline = time.time() + 20
        while time.time() < deadline and not self.runner.store.stages(run_id):
            time.sleep(0.05)
        status, out = self.call("POST", "/api/restart")
        self.assertEqual(status, 409, out)
        self.assertIn("run is active", out["error"])
        self.assertFalse(self.server.restarting)
        self.assertFalse(self.runner.restarting)
        self.assertTrue(self.thread.is_alive())
        self.runner.stop(run_id)
        self.runner.join(run_id, 15)
        self.assertEqual(self.call("POST", "/api/restart")[0], 200)

    def test_a_run_that_claims_just_before_the_check_blocks_the_restart_and_one_just_after_is_refused(self):
        self.serve()
        self.runner.active["claimed"] = runner.Active("claude")                           # a claim made under the lock, its thread not yet started
        self.assertFalse(self.runner.begin_restart())
        self.assertFalse(self.runner.restarting)
        del self.runner.active["claimed"]
        self.assertTrue(self.runner.begin_restart())
        self.assertEqual(self.runner.dispatch("ex", "1")["refused"], "restarting")

    def test_a_waiting_run_does_not_block_a_restart(self):
        self.behavior({"author": {"texts": ["## Questions for the owner\nWhich?\n"]}})
        self.serve()
        run_id = self.runner.dispatch("ex", "1", wait=True)["run_id"]
        self.assertIsNone(self.runner.store.run(run_id)["outcome"])
        self.assertEqual(self.call("POST", "/api/restart")[0], 200)

    def test_port_zero_refuses(self):
        self.serve(port0=True)
        status, out = self.call("POST", "/api/restart")
        self.assertEqual(status, 409, out)
        self.assertIn("port", out["error"])
        self.assertFalse(self.runner.restarting)

    def test_without_a_config_file_there_is_nothing_to_restart_or_save(self):
        self.serve()
        self.server.config_path = None
        for method, path, body in (("GET", "/api/settings", None), ("POST", "/api/settings", {"overlay": {}}), ("POST", "/api/restart", None)):
            self.assertIn(self.call(method, path, body)[0], (404, 409))


class RestartWhileWaiting(Fixture):
    """The page's restart while runs wait at the usage gate (docs/designs/usage-limit.md U8)."""

    def setUp(self):
        super().setUp()
        self.behavior({"review": {"text": PASS}})
        self.refusal = None
        marker = mock.patch.object(selftest, "marker_current", return_value=True)          # the saved config's marker; the runner has its own
        self.marker = marker.start()
        self.addCleanup(marker.stop)

    def serve_with_a_gate(self):
        """The server, whose gate answers `self.refusal` to a stage and lets every dispatch, made by this thread, through."""
        self.serve()
        caller = threading.current_thread()
        self.runner.usage_gate = lambda agent: None if threading.current_thread() is caller else self.refusal

    def wait_for(self, found):
        deadline = time.monotonic() + 20
        while not found():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)

    def waiting(self, ref="1"):
        """A run of task `ref` that waits at the gate."""
        self.refusal = "over the ceiling"
        run_id = self.runner.dispatch("ex", ref)["run_id"]
        self.wait_for(lambda: self.runner.active[run_id].at_gate)
        return run_id

    def leave(self, run_id):
        self.runner.shutdown()
        self.runner.join(run_id, 15)
        self.assertIsNone(self.runner.store.run(run_id)["ended_at"])

    def test_a_restart_while_every_run_waits_is_possible_and_the_next_server_goes_on(self):
        self.serve_with_a_gate()
        run_id = self.waiting()
        out = self.call("GET", "/api/settings")[1]
        self.assertEqual((out["restart_possible"], out["restart_blocker"]), (True, None))
        self.assertEqual(self.call("POST", "/api/restart")[0], 200)
        self.refusal = None                                                          # the gate would let the stage through now
        time.sleep(0.4)                                                              # several of its checks (every 0.05 s)
        self.assertTrue(self.runner.active[run_id].at_gate)
        self.assertEqual(self.runner.store.events(run_id, "stage_started"), [])
        self.assertEqual(self.runner.dispatch("ex", "2")["refused"], "restarting")
        self.assertIn("restarting", self.runner.stop(run_id)["error"])
        self.thread.join(10)
        self.server.exec_self()
        self.runner.join(run_id, 15)
        self.assertEqual(self.exec_calls, [(sys.executable, sys.orig_argv)])
        self.assertIsNone(self.runner.store.run(run_id)["ended_at"])
        after = runner.Runner(config.load(self.path), store.Store(os.path.join(self.dir, "serve.db")), gh=os.path.join(self.bin, "gh"),
                              marker_current=lambda: True, usage_wait_s=0.05, poll_s=0.02)
        self.runners.append(after)
        after.recover()
        after.join(run_id, 30)
        self.assertEqual(after.store.run(run_id)["outcome"], "review_ready")
        self.assertEqual(len(self.records("author")), 1)

    def test_a_browser_that_goes_away_does_not_cancel_the_restart(self):
        self.serve_with_a_gate()
        run_id = self.waiting()
        handler = self.server.RequestHandlerClass
        send = handler.send_json

        def gone(this, status, data, *args, **kwargs):
            if isinstance(data, dict) and data.get("restarting"):
                raise BrokenPipeError
            return send(this, status, data, *args, **kwargs)
        with mock.patch.object(handler, "send_json", gone), self.assertRaises((http.client.HTTPException, OSError)):
            self.call("POST", "/api/restart")
        self.thread.join(10)
        self.assertFalse(self.thread.is_alive())
        self.assertTrue(self.server.restart_requested)
        self.leave(run_id)

    def test_a_restart_is_refused_while_one_run_waits_and_another_does_not(self):
        self.behavior({"author": {"sleep": 60}})
        self.serve_with_a_gate()
        running = self.runner.dispatch("ex", "1")["run_id"]
        self.wait_for(lambda: self.runner.store.events(running, "stage_started"))
        waiting = self.waiting("2")
        status, out = self.call("POST", "/api/restart")
        self.assertEqual(status, 409, out)
        self.assertIn("run is active", out["error"])
        self.assertFalse(self.runner.restarting or self.server.restarting)
        self.runner.stop(running)
        self.runner.join(running, 15)
        self.assertEqual(self.call("POST", "/api/restart")[0], 200)
        self.leave(waiting)

    def test_no_stage_leaves_the_gate_between_the_check_and_the_restart(self):
        self.serve_with_a_gate()
        run_id = self.waiting()
        busy = self.runner.busy

        def slow():                              # the gate opens while the check is made
            answer, self.refusal = busy(), None
            time.sleep(0.4)
            self.assertEqual(self.runner.store.events(run_id, "stage_started"), [])
            return answer

        with mock.patch.object(self.runner, "busy", side_effect=slow):
            self.assertTrue(self.runner.begin_restart())
        time.sleep(0.4)
        self.assertEqual(self.runner.store.events(run_id, "stage_started"), [])
        self.leave(run_id)

    def test_a_run_the_owner_has_stopped_does_not_count_as_waiting(self):
        self.serve_with_a_gate()
        self.runner.active["x"] = active = runner.Active("claude")
        active.at_gate = True
        self.assertFalse(self.runner.busy())
        active.stop.set()                                                            # it is about to end: its push and comments are not to be cut off
        self.assertTrue(self.runner.busy())
        self.assertFalse(self.runner.begin_restart())
        del self.runner.active["x"]

    def test_a_saved_config_with_which_the_waiting_run_could_not_go_on_blocks_the_restart(self):
        self.serve_with_a_gate()
        run_id = self.waiting()
        other = copy.deepcopy(self.raw)
        other["pipelines"]["deliver"]["stages"][0]["name"] = "draft"
        for raw, marker, words in ((other, True, "stages"), (self.raw, False, "selftest")):
            with self.subTest(words=words):
                with open(self.path, "w") as f:
                    f.write(toml(raw))
                self.marker.return_value = marker
                status, out = self.call("POST", "/api/restart")
                self.assertEqual(status, 409, out)
                self.assertIn(run_id[:8], out["error"])
                self.assertIn(words, out["error"])
                self.assertFalse(self.runner.restarting or self.server.restarting)
                shown = self.call("GET", "/api/settings")[1]                          # said at the buttons, before any click
                self.assertEqual((shown["restart_possible"], shown["restart_can_wait"]), (False, False))
                self.assertIn(words, shown["restart_blocker"])
        self.refusal = None                                                          # the refused restart holds nothing back
        self.runner.join(run_id, 30)
        self.assertEqual(self.runner.store.run(run_id)["outcome"], "review_ready")

    def test_a_check_that_fails_partway_leaves_no_restart_behind(self):
        self.serve_with_a_gate()
        run_id = self.waiting()
        self.marker.side_effect = KeyError("claude")                                 # what a saved config with no such agent raises
        status, out = self.call("POST", "/api/restart")
        self.assertEqual(status, 500, out)
        self.assertIn("KeyError", out["error"])
        self.assertFalse(self.runner.restarting or self.server.restarting or self.server.restart_requested)
        self.assertEqual([e["data"]["where"] for e in self.runner.store.events(None, "background_error")], ["restart check"])
        self.refusal = None                                                          # the stage leaves the gate: nothing holds it
        self.runner.join(run_id, 30)
        self.assertEqual(self.runner.store.run(run_id)["outcome"], "review_ready")

    def test_a_worktree_in_which_the_waiting_run_could_not_go_on_blocks_the_restart(self):
        self.serve_with_a_gate()
        run_id = self.waiting()
        worktree = self.runner.store.run(run_id)["worktree"]

        def refused(words):
            status, out = self.call("POST", "/api/restart")
            self.assertEqual(status, 409, out)
            self.assertIn(run_id[:8], out["error"])
            self.assertIn(words, out["error"])
            self.assertFalse(self.runner.restarting or self.server.restarting)
        shell = subprocess.Popen(["sleep", "60"], cwd=worktree)                      # the owner's shell in the worktree
        try:
            refused("is open in its worktree")
        finally:
            shell.kill()
            shell.wait()
        os.rename(worktree, worktree + ".away")
        refused("its worktree is gone")
        os.rename(worktree + ".away", worktree)
        self.assertEqual(self.call("POST", "/api/restart")[0], 200)
        self.leave(run_id)

    def test_a_restart_while_an_answer_waits_is_possible_unless_its_stage_is_gone_from_the_saved_config(self):
        self.behavior({"author": {"text": "## Questions for the owner\nWhich?\n"}})
        self.serve_with_a_gate()
        run_id = self.runner.dispatch("ex", "1", wait=True)["run_id"]
        self.refusal = "over the ceiling"
        self.assertEqual(self.runner.answer(run_id, "take the second one"), {"run_id": run_id})
        self.wait_for(lambda: self.runner.active[run_id].at_gate)
        other = copy.deepcopy(self.raw)
        other["pipelines"]["deliver"]["stages"][0]["name"] = "draft"                 # the stage that asked
        with open(self.path, "w") as f:
            f.write(toml(other))
        status, out = self.call("POST", "/api/restart")
        self.assertEqual(status, 409, out)
        self.assertIn("stages of its pipeline changed", out["error"])
        self.assertFalse(self.runner.restarting or self.server.restarting)
        with open(self.path, "w") as f:
            f.write(toml(self.raw))
        self.assertEqual(self.call("POST", "/api/restart")[0], 200)
        self.leave(run_id)
        self.assertEqual(self.runner.store.run(run_id)["pending_answer"], "take the second one")


class UnsetProjectValues(Fixture):
    """The values a project does not have, set from the page: the overlay holds them, guarded ones are confirmed, and a config that refuses them saves nothing."""

    def setUp(self):
        super().setUp()
        for key in ("state_in_progress", "state_in_review", "worktree_setup", "auto_dispatch"):
            self.raw["projects"][0].pop(key, None)
        with open(self.path, "w") as f:
            f.write(toml(self.raw))

    def test_unattended_dispatch_without_the_two_states_is_refused_with_the_configs_message(self):
        self.serve()
        status, out = self.save({"projects": [{"id": "ex", "auto_dispatch": True}]})
        self.assertEqual(status, 400, out)
        self.assertIn("auto_dispatch needs state_in_progress and state_in_review", out["error"])
        self.assertFalse(os.path.exists(settings.path(self.state_dir)))

    def test_they_are_confirmed_as_guarded_and_stored_in_the_overlay(self):
        self.serve()
        overlay = {"projects": [{"id": "ex", "auto_dispatch": True, "state_in_progress": "Doing", "state_in_review": "Review",
                                 "worktree_setup": [["true"]], "tests": {"command": ["make", "test"]}}]}
        status, out = self.save(overlay)
        self.assertEqual(status, 409, out)
        guarded = {".".join(c["path"]) for c in out["guarded"]}
        self.assertEqual(guarded, {"projects.ex.auto_dispatch", "projects.ex.worktree_setup", "projects.ex.tests.command"})
        self.assertEqual(self.save(overlay, out["digest"])[0], 200)
        self.assertEqual(self.overlay_on_disk(), overlay)
        project = config.load(self.path).projects[0]
        self.assertEqual((project.auto_dispatch, project.tests.command), (True, ("make", "test")))


class PublicComments(Fixture):
    """Full ticket comments on a public repository are a guarded change (github-tracker.md section 6); limited is the default."""

    def test_setting_full_is_confirmed_on_the_page(self):
        self.serve()
        self.assertEqual(config.load(self.path).projects[0].public_comments, "limited")
        overlay = {"projects": [{"id": "ex", "public_comments": "full"}]}
        status, out = self.save(overlay)
        self.assertEqual(status, 409, out)
        self.assertEqual([".".join(c["path"]) for c in out["guarded"]], ["projects.ex.public_comments"])
        self.assertEqual(self.save(overlay, out["digest"])[0], 200)
        self.assertEqual(config.load(self.path).projects[0].public_comments, "full")


class Guards(Fixture):
    ROUTES = (("GET", "/api/settings", None), ("POST", "/api/settings", {"overlay": {}}), ("POST", "/api/restart", None))

    def test_settings_and_restart_check_token_host_and_origin(self):
        self.serve()
        for method, path, body in self.ROUTES:
            with self.subTest(route=f"{method} {path}"):
                self.assertEqual(self.call(method, path, body, token=None)[0], 401)
                self.assertEqual(self.call(method, path, body, token="wrong")[0], 401)
                self.assertEqual(self.call(method, path, body, host="evil.example")[0], 403)
                self.assertEqual(self.call(method, path, body, headers={"Origin": "http://evil.example"})[0], 403)
        self.assertFalse(self.server.restarting)
        self.assertFalse(os.path.exists(settings.path(self.state_dir)))

    def test_a_model_is_refused_the_pages_read_and_its_posts_change_nothing(self):
        self.serve()
        mcp_header = {"X-Switchyard-Origin": "mcp"}
        self.assertEqual(self.call("GET", "/api/settings", headers=mcp_header)[0], 403)
        # the page's own body is not a model's: a proposal names `changes`, so an overlay or a digest cannot be slipped in
        for body in ({"overlay": {}}, {"changes": {}}, {"changes": {"usage": {"max_age_s": 5}}, "confirm": "x"}):
            with self.subTest(body=body):
                self.assertEqual(self.call("POST", "/api/settings", body, headers=mcp_header)[0], 400)
        self.assertEqual(self.server.pending.listing(), [])
        self.assertFalse(os.path.exists(settings.path(self.state_dir)))


class SettingsCards(Fixture):
    """A model's settings changes and restart (docs/designs/assistant.md section 3.5): read, propose, confirm."""

    def tool(self, name, args):
        with mock.patch.dict(os.environ, {"SWITCHYARD_URL": f"http://127.0.0.1:{self.port}", "SWITCHYARD_TOKEN": TOKEN}):
            out = mcp.call_tool(next(t for t in mcp.TOOLS if t.name == name), args)
        said = out["content"][0]["text"]
        return out["isError"], said if out["isError"] else json.loads(said)

    def propose(self, name, args):
        error, out = self.tool(name, args)
        self.assertFalse(error, out)
        return out

    def confirm(self, card):
        return self.call("POST", f"/api/pending/{card['pending']}/confirm")

    def test_the_read_holds_no_secret_value(self):
        secret, typed = "stored-secret-value-42", "environment-secret-43"
        self.raw["trackers"]["vault"] = {"command": ["adapter", "--key", secret, "--other", typed, "https://me:pw@host.example/x", TOKEN],
                                         "secrets": ["VAULT_KEY", "VAULT_OTHER"]}
        with open(self.path, "w") as f:
            f.write(toml(self.raw))
        credentials.write_private(self.state_dir, credentials.FILE, {"VAULT_KEY": secret})
        self.serve()
        with mock.patch.dict(os.environ, {"VAULT_OTHER": typed}):
            out = self.propose("get_settings", {})
        said = json.dumps(out)
        for hidden in (secret, typed, "me:pw@", TOKEN):
            self.assertNotIn(hidden, said)
        self.assertEqual(out["settings"]["trackers"]["vault"]["command"], ["adapter", "--key", "***", "--other", "***", "https://***@host.example/x", "***"])
        self.assertEqual(out["settings"]["projects"][0]["id"], "ex")
        self.assertNotIn("schema", out)
        self.assertIn("properties", self.propose("get_settings", {"schema": True})["schema"])

    def test_a_change_to_a_value_that_holds_a_secret_makes_no_card(self):
        secret = "stored-secret-value-42"
        self.raw["trackers"]["vault"] = {"command": ["adapter", secret], "secrets": ["VAULT_KEY"]}
        with open(self.path, "w") as f:
            f.write(toml(self.raw))
        credentials.write_private(self.state_dir, credentials.FILE, {"VAULT_KEY": secret})
        self.serve()
        error, said = self.tool("change_settings", {"changes": {"trackers": {"vault": {"command": ["adapter", "***"]}}}})
        self.assertTrue(error and "holds a secret value" in said, said)
        self.assertNotIn(secret, said)
        # a right and a wrong guess at the hidden value get one answer
        answers = [self.tool("change_settings", {"changes": {"trackers": {"vault": {"command": ["adapter", guess]}}}})
                   for guess in (secret, "wrong-guess")]
        self.assertEqual(answers[0], answers[1])
        self.assertIn("holds a secret value", answers[0][1])
        error, said = self.tool("change_settings", {"changes": {"trackers": {"copy": {"command": ["adapter", "***"]}}}})
        self.assertTrue(error and "hidden value" in said, said)
        self.assertEqual(self.server.pending.listing(), [])

    def test_a_save_that_lands_after_the_pin_check_stops_a_confirmed_restart(self):
        self.serve()
        card = self.propose("restart_server", {})
        real = web.Handler.restart

        def saved_first(handler):
            self.assertEqual(self.save({"usage": {"max_age_s": 60}})[0], 200)
            return real(handler)

        with mock.patch.object(web.Handler, "restart", saved_first):
            status, done = self.confirm(card)
        self.assertEqual(status, 409, done)
        self.assertIn("changed since the card was made", done["error"])
        self.assertFalse(self.server.restarting or self.server.restart_requested)

    def test_a_change_is_a_card_with_old_and_new_until_confirmed(self):
        self.serve()
        before = self.file_bytes()
        card = self.propose("change_settings", {"changes": {"usage": {"max_age_s": 60}, "projects": [{"id": "ex", "public_comments": "full"}]}})
        self.assertIn("2 value(s), 1 of them guarded", card["summary"])
        self.assertIn(f'\n- usage.max_age_s: {self.raw["usage"]["max_age_s"]} → 60', card["summary"])
        self.assertIn('\n- [guarded] projects.ex.public_comments: (not set) → "full"', card["summary"])
        self.assertFalse(os.path.exists(settings.path(self.state_dir)))
        status, done = self.confirm(card)
        self.assertEqual((status, done["saved"]), (200, True), done)
        self.assertEqual(config.load(self.path).projects[0].public_comments, "full")
        self.assertEqual(self.file_bytes(), before)

    def test_a_card_lists_the_guarded_value_of_a_file_edit_that_its_save_puts_into_use(self):
        self.serve()
        self.raw["agents"]["claude"]["command"] = "edited"
        with open(self.path, "w") as f:
            f.write(toml(self.raw))
        card = self.propose("change_settings", {"changes": {"usage": {"max_age_s": 60}}})
        self.assertIn("2 value(s), 1 of them guarded", card["summary"])
        self.assertIn('\n- [guarded] agents.claude.command: ', card["summary"])
        self.assertIn('→ "edited"', card["summary"])
        self.assertEqual(self.confirm(card)[0], 200)
        self.assertEqual(self.runner.config.agents["claude"].command, "edited")

    def test_a_file_edit_with_a_secret_in_a_value_the_card_would_confirm_makes_no_card(self):
        secret = "stored-secret-value-42"
        self.serve()
        self.raw["trackers"]["vault"] = {"command": ["adapter", secret], "secrets": ["VAULT_KEY"]}
        with open(self.path, "w") as f:
            f.write(toml(self.raw))
        credentials.write_private(self.state_dir, credentials.FILE, {"VAULT_KEY": secret})
        error, said = self.tool("change_settings", {"changes": {"usage": {"max_age_s": 60}}})
        self.assertTrue(error and "holds a secret value" in said, said)
        self.assertNotIn(secret, said)
        self.assertEqual(self.server.pending.listing(), [])

    def test_a_project_is_added_and_the_overlay_keeps_what_it_held(self):
        self.serve()
        self.assertEqual(self.save({"usage": {"max_age_s": 60}})[0], 200)
        added = dict(self.raw["projects"][0], id="second")
        card = self.propose("change_settings", {"changes": {"projects": [added]}})
        self.assertIn(f'- [guarded] projects.second.repo: (not set) → {json.dumps(added["repo"])}', card["summary"])
        self.assertEqual([p.id for p in config.load(self.path).projects], ["ex"])
        status, done = self.confirm(card)
        self.assertEqual(status, 200, done)
        saved = config.load(self.path)
        self.assertEqual(([p.id for p in saved.projects], saved.usage.max_age_s), (["ex", "second"], 60))

    def test_an_invalid_change_is_refused_at_once_with_the_problems_and_makes_no_card(self):
        self.serve()
        for changes, words in (({"projects": [{"id": "new", "repo": "/nowhere"}]}, "projects.new"),
                               ({"usage": {"max_age_s": -1}}, "usage.max_age_s"),
                               ({"projects": [{"repo": "/x"}]}, "every element needs a `id`"),
                               ({"server": {"port": 1}}, "public_origin"),
                               ({"usage": {"max_age_s": self.raw["usage"]["max_age_s"]}}, "change nothing")):
            with self.subTest(changes=changes):
                error, said = self.tool("change_settings", {"changes": changes})
                self.assertTrue(error and words in said, said)
        self.assertEqual(self.server.pending.listing(), [])
        self.assertFalse(os.path.exists(settings.path(self.state_dir)))

    def test_a_file_or_overlay_that_changed_since_the_card_refuses_the_confirm(self):
        self.serve()
        changes = {"changes": {"projects": [{"id": "ex", "public_comments": "full"}]}}
        card = self.propose("change_settings", changes)
        self.assertEqual(self.save({"usage": {"max_age_s": 60}})[0], 200)
        status, done = self.confirm(card)
        self.assertEqual(status, 409, done)
        self.assertIn("changed since the card was made", done["error"])
        self.assertEqual(self.overlay_on_disk(), {"usage": {"max_age_s": 60}})
        card = self.propose("change_settings", changes)
        with open(self.path, "a") as f:
            f.write("\n[term]\nmax_open = 2\n")
        status, done = self.confirm(card)
        self.assertEqual(status, 409, done)
        self.assertIn("changed since the card was made", done["error"])
        self.assertEqual(self.overlay_on_disk(), {"usage": {"max_age_s": 60}})

    def test_the_base_is_compared_again_where_the_overlay_is_written(self):
        self.serve()
        status, out = self.call("POST", "/api/settings", {"overlay": {"usage": {"max_age_s": 5}}, "base": "not-this-one"})
        self.assertEqual(status, 409, out)
        self.assertFalse(os.path.exists(settings.path(self.state_dir)))

    def test_a_restart_is_a_card_until_confirmed(self):
        self.serve()
        card = self.propose("restart_server", {})
        self.assertIn("Restart the Switchyard server now", card["summary"])
        self.assertFalse(self.server.restarting)
        status, done = self.confirm(card)
        self.assertEqual((status, done["restarting"]), (200, True), done)
        self.thread.join(10)
        self.assertFalse(self.thread.is_alive())
        self.assertTrue(self.server.restart_requested)

    def test_a_restart_that_the_page_would_be_refused_makes_no_card_or_is_refused_at_confirm(self):
        self.serve()
        card = self.propose("restart_server", {})
        self.runner.active["claimed"] = runner.Active("claude")
        error, said = self.tool("restart_server", {})
        self.assertTrue(error and "run is active" in said, said)
        status, done = self.confirm(card)
        self.assertEqual(status, 409, done)
        self.assertFalse(self.server.restarting)
        del self.runner.active["claimed"]

    def test_a_value_that_is_already_so_is_not_saved_beside_a_change(self):
        self.serve()
        card = self.propose("change_settings", {"changes": {"usage": {"max_age_s": self.raw["usage"]["max_age_s"]},
                                                            "projects": [{"id": "ex", "public_comments": "full"}]}})
        self.assertIn("1 value(s)", card["summary"])
        self.assertNotIn("max_age_s", card["summary"])
        status, done = self.confirm(card)
        self.assertEqual(status, 200, done)
        self.assertEqual(self.overlay_on_disk(), {"projects": [{"id": "ex", "public_comments": "full"}]})

    def test_a_project_is_removed_and_given_again_and_a_value_is_unset(self):
        self.serve()
        added = dict(self.raw["projects"][0], id="second")

        def apply(changes):
            card = self.propose("change_settings", {"changes": changes})
            status, done = self.confirm(card)
            self.assertEqual(status, 200, done)
            return card["summary"]

        apply({"projects": [added], "term": {"max_open": 5}})
        summary = apply({"projects": [{"id": "second", "_remove": True}], "term": {"max_open": None}})
        self.assertIn(f'- [guarded] projects.second.repo: {json.dumps(added["repo"])} → (not set)', summary)
        self.assertIn("- term.max_open: 5 → (not set)", summary)
        self.assertEqual(self.overlay_on_disk()["projects"], [{"id": "second", "_remove": True}])
        self.assertEqual(([p.id for p in config.load(self.path).projects], config.load(self.path).term_max_open), (["ex"], schema.Term().max_open))
        apply({"projects": [added]})
        self.assertEqual([p.id for p in config.load(self.path).projects], ["ex", "second"])

    def test_a_stage_is_changed_and_a_repeated_element_makes_no_card(self):
        self.serve()
        error, said = self.tool("change_settings", {"changes": {"projects": [{"id": "ex"}, {"id": "ex"}]}})
        self.assertTrue(error and "two elements have the id" in said, said)
        self.assertEqual(self.server.pending.listing(), [])
        card = self.propose("change_settings", {"changes": {"pipelines": {"deliver": {"stages": [{"name": "review", "prompt": "prompts/other.md"}]}}}})
        self.assertIn("1 value(s), 1 of them guarded", card["summary"])
        self.assertIn('→ "prompts/other.md"', card["summary"])
        status, done = self.confirm(card)
        self.assertEqual(status, 200, done)
        self.assertEqual(self.overlay_on_disk(), {"pipelines": {"deliver": {"stages": [{"name": "review", "prompt": "prompts/other.md"}]}}})

    def test_a_page_that_loaded_its_settings_before_a_confirm_cannot_undo_it(self):
        self.serve()
        loaded = self.call("GET", "/api/settings")[1]["base"]
        card = self.propose("change_settings", {"changes": {"projects": [{"id": "ex", "public_comments": "full"}]}})
        self.assertEqual(self.confirm(card)[0], 200)
        status, out = self.call("POST", "/api/settings", {"overlay": {"usage": {"max_age_s": 60}}, "base": loaded})
        self.assertEqual(status, 409, out)
        self.assertIn("open Settings again", out["error"])
        self.assertEqual(self.overlay_on_disk(), {"projects": [{"id": "ex", "public_comments": "full"}]})
        reloaded = self.call("GET", "/api/settings")[1]
        status, out = self.call("POST", "/api/settings", {"overlay": dict(reloaded["overlay"], usage={"max_age_s": 60}), "base": reloaded["base"]})
        self.assertEqual(status, 200, out)

    def test_a_credentials_file_that_cannot_be_read_is_recorded_by_the_read_and_the_card(self):
        self.serve()
        with open(os.path.join(self.state_dir, credentials.FILE), "w") as f:
            f.write("[]")
        for name, args, where in (("get_settings", {}, "settings read"),
                                  ("change_settings", {"changes": {"usage": {"max_age_s": 5}}}, "settings card")):
            with self.subTest(tool=name):
                error, said = self.tool(name, args)
                self.assertTrue(error and "must be a JSON object" in said, said)
                self.assertIn(where, [e["data"]["where"] for e in self.runner.store.events(None, "background_error")])
        self.assertEqual(self.server.pending.listing(), [])

    def test_changes_of_the_wrong_shape_are_refused_with_a_hint(self):
        self.serve()
        error, said = self.tool("change_settings", {"changes": {"agents": {"claude": "not a table"}}})
        self.assertTrue(error and "do not have the shape of the config" in said, said)
        self.assertEqual(self.server.pending.listing(), [])

    def test_a_restart_check_that_fails_makes_no_card(self):
        self.serve()
        with mock.patch.object(web.Handler, "orphaned_runs", side_effect=RuntimeError("boom")):
            error, said = self.tool("restart_server", {})
        self.assertTrue(error and "the check of the waiting runs failed: RuntimeError: boom" in said, said)
        self.assertEqual([e["data"]["where"] for e in self.runner.store.events(None, "background_error")], ["restart check"])
        self.assertEqual(self.server.pending.listing(), [])

    def test_a_restart_card_is_refused_when_the_settings_changed_since_it_was_made(self):
        self.serve()
        card = self.propose("restart_server", {})
        self.assertIn("No saved setting is waiting for a restart", card["summary"])
        self.assertEqual(self.save({"usage": {"max_age_s": 60}})[0], 200)
        status, done = self.confirm(card)
        self.assertEqual(status, 409, done)
        self.assertIn("changed since the card was made", done["error"])
        self.assertFalse(self.server.restarting or self.server.restart_requested)

    def test_a_confirmed_restart_is_answered_before_the_server_shuts_down(self):
        self.serve()
        card = self.propose("restart_server", {})
        order = []
        send, shut_down = web.Handler.send_json, self.server.shutdown

        def sent(handler, code, value):
            send(handler, code, value)
            if handler.answered is None and value.get("restarting"):
                order.append("answered")

        def stopping():
            order.append("shutdown")
            shut_down()

        with mock.patch.object(web.Handler, "send_json", sent), mock.patch.object(self.server, "shutdown", stopping):
            self.assertEqual(self.confirm(card)[0], 200)
            self.thread.join(10)
        self.assertEqual(order, ["answered", "shutdown"])

    def test_a_confirmed_restart_still_shuts_down_when_the_answer_cannot_be_sent(self):
        self.serve()
        card = self.propose("restart_server", {})
        send = web.Handler.send_json

        def gone(handler, code, value):
            if handler.answered is None and value.get("restarting"):
                raise BrokenPipeError("the browser went away")
            send(handler, code, value)

        with mock.patch.object(web.Handler, "send_json", gone):
            with self.assertRaises((http.client.HTTPException, ConnectionError)):
                self.confirm(card)
            self.thread.join(10)
        self.assertFalse(self.thread.is_alive())
        self.assertTrue(self.server.restart_requested)

    def test_in_setup_mode_nothing_of_it_is_proposable(self):
        self.serve()
        self.server.setup = True
        for name, args in (("change_settings", {"changes": {"usage": {"max_age_s": 5}}}), ("restart_server", {})):
            with self.subTest(tool=name):
                error, said = self.tool(name, args)
                self.assertTrue(error and "setup mode" in said, said)
        self.assertEqual(self.server.pending.listing(), [])


class OneConfig(Fixture):
    """doctor, selftest, url and the MCP server read the merged config, as `serve` does (AC6)."""

    def bad_overlay(self):
        with open(settings.path(self.state_dir), "w") as f:
            json.dump({"usage": {"ceiling_pct": "high"}}, f)

    def test_each_command_sees_the_overlay(self):
        out = io.StringIO()
        doctor.run(self.path, out)
        self.assertNotIn("ceiling_pct", out.getvalue())
        self.bad_overlay()
        out = io.StringIO()
        doctor.run(self.path, out)
        self.assertIn("ceiling_pct", out.getvalue())
        for command in ("selftest", "url", "serve"):
            with self.subTest(command=command), mock.patch("sys.stderr", new=io.StringIO()) as err:
                self.assertEqual(cli.main([command, "--config", self.path]), 2)
                self.assertIn("ceiling_pct", err.getvalue())
        with mock.patch.dict(os.environ, {"SWITCHYARD_URL": "", "SWITCHYARD_TOKEN": ""}), \
                mock.patch.object(mcp, "config_path", self.path), self.assertRaises(mcp.ApiError) as raised:
            mcp.locate()
        self.assertIn("ceiling_pct", str(raised.exception))



class BuiltInPlan(Fixture):
    def test_saving_nothing_on_a_server_with_the_built_ins_changes_and_confirms_nothing(self):
        merged = config.load_layers(self.path)[2]
        self.assertIn("feature", merged.get("workflows", {}))                          # the fixture has the roles and a deliver pipeline
        plan = settings.plan(self.path, {})
        self.assertEqual((plan["changes"], plan["guarded"], plan["new_merged"] == merged), ([], [], True))


class BuiltIn(unittest.TestCase):
    """The design pipeline, its rubric and the workflow of the kind `feature` are built in: no setting turns them on (workflow.md 6.4)."""
    RAW = {"agents": {"claude": {"command": "claude"}}, "trackers": {"t": {"command": ["x"]}}, "usage": config.USAGE_DEFAULTS,
           "projects": [{"id": "a", "repo": os.path.join(os.path.dirname(__file__), ".."), "default_branch": "main", "tracker": "t", "tracker_project": "P"}]}

    def file(self, **more):
        from switchyard.configuration import defaults
        std = defaults.standard()
        return dict(self.RAW, agents={"claude": dict(self.RAW["agents"]["claude"], **std["agents"]["claude"])}, pipelines=std["pipelines"], **more)

    def test_a_config_with_deliver_and_the_roles_has_the_design_workflow_without_any_setting(self):
        file_raw = self.file()
        self.assertNotIn("workflows", file_raw)
        cfg = config.parse(settings.effective(file_raw, {}))
        self.assertEqual(sorted(cfg.pipelines), ["deliver", "design", "investigate"])
        self.assertEqual(cfg.pipelines["design"].output, "design")
        self.assertEqual(sorted(cfg.rubrics), ["design"])
        flow = cfg.workflows["feature"]
        self.assertEqual([(p.name, p.pipeline) for p in flow.phases], [("design", "design"), ("implement", "deliver")])
        self.assertEqual((flow.design_dir, flow.max_revisions), ("docs/designs", 3))

    def test_what_the_owner_sets_wins_and_a_null_switches_an_entry_off(self):
        file_raw = self.file()
        tuned = config.parse(settings.effective(file_raw, {"workflows": {"feature": {"max_revisions": 5}}}))
        self.assertEqual((tuned.workflows["feature"].max_revisions, len(tuned.workflows["feature"].phases)), (5, 2))   # over the built-in, not instead of it
        quicker = config.parse(settings.effective(file_raw, {"pipelines": {"design": {"run_caps": {"turns": 7}}}}))
        self.assertEqual(quicker.pipelines["design"].run_caps.turns, 7)
        off = config.parse(settings.effective(file_raw, {"workflows": {"feature": None}}))
        self.assertEqual(off.workflows, {})
        self.assertIn("design", off.pipelines)                                                  # only the workflow was switched off
        own = self.file(workflows={"feature": {"phases": [{"name": "implement", "pipeline": "deliver"}]}})
        self.assertEqual([p.name for p in config.parse(settings.effective(own, {})).workflows["feature"].phases], ["implement"])

    def test_nothing_is_added_when_the_install_cannot_run_it(self):
        from switchyard.configuration import defaults
        roles = {"agents": {"claude": {"roles": {"write": {}, "read": {}}}}}
        built = lambda raw: defaults.built_in(raw, raw)
        self.assertEqual(built({"pipelines": {"deliver": {}}}), {})                                          # no standard roles
        self.assertEqual(built(dict(roles, pipelines={})), {})                                               # no deliver pipeline
        self.assertEqual(built(dict(roles, pipelines={"deliver": {}, "feature": {}})), {})                   # tasks of kind feature run as a pipeline
        self.assertNotIn("workflows", built(dict(roles, pipelines={"deliver": {}, "design": {"output": "pr"}})))   # a pipeline named design that is not one
        keep = dict(roles, pipelines={"deliver": {}, "design": {"output": "design"}}, rubrics={"design": {"dimensions": []}})
        self.assertEqual(sorted(built(keep)), ["workflows"])                                                 # their pipeline and rubric stay

    def test_an_overlay_can_replace_the_phases_and_a_changed_design_pipeline_output_drops_the_built_in_workflow_without_breaking_the_config(self):
        file_raw = self.file()
        only = config.parse(settings.effective(file_raw, {"workflows": {"feature": {"phases": [{"name": "implement", "pipeline": "deliver"}]}}}))
        self.assertEqual([p.name for p in only.workflows["feature"].phases], ["implement"])                  # replaced whole: phases is not a keyed list
        odd = config.parse(settings.effective(file_raw, {"pipelines": {"design": {"output": "pr"}}}))
        self.assertEqual(odd.workflows, {})                                                                   # parses: no workflow points at a pipeline that is not a design one

    def test_a_built_in_only_install_saves_an_empty_overlay_with_no_change_and_no_guarded_review(self):
        file_raw = self.file()
        merged = settings.effective(file_raw, {})
        self.assertEqual([c for c in settings.changes(merged, settings.effective(file_raw, {})) if c["guarded"]], [])
        self.assertNotIn("design", merged.get("workflows", {}))
        self.assertIn("feature", merged["workflows"])                                                          # in the config the server runs and the page shows
        self.assertNotIn("workflows", file_raw)                                                                # and not in the file; the overlay a save writes starts from the overlay

    def test_the_effective_config_is_what_the_settings_plan_and_the_selftest_see(self):
        file_raw = self.file()
        merged = settings.effective(file_raw, {})
        self.assertEqual(settings.changes(merged, settings.effective(file_raw, {})), [])                   # saving nothing changes nothing
        base = config.parse(merged)
        without = config.parse(settings.merge(file_raw, {}))
        self.assertEqual(selftest.marker_material(base), selftest.marker_material(without))                # the selftest marker is not made stale by it


if __name__ == "__main__":
    unittest.main()
