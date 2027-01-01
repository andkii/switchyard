"""Tests for setup mode, the draft and the tracker ops (docs/designs/workflow.md 5C.3, P2m-3 AC1 to AC3, AC8)."""
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(__file__))

from switchyard.runs import collector, records
from switchyard.runs.store import Store
from switchyard.configuration import config, setup
from switchyard.core import credentials
from switchyard.integrations import tracker
from switchyard import web  # noqa: E402
from switchyard.adapters import local  # noqa: E402

TOKEN = "test-token-0123456789"
TASKS = {"states": [{"name": "Todo", "category": "unstarted"}, {"name": "Doing", "category": "started"}], "tasks": []}


def run_main(home, *args):
    """`python -m switchyard` with HOME set to a scratch directory, so the default state_dir is not the owner's."""
    env = {**os.environ, "HOME": home}
    return subprocess.run([sys.executable, "-m", "switchyard", *args, "--config", os.path.join(home, "none.toml")], cwd=ROOT,
                          capture_output=True, text=True, timeout=30, env=env)


class Missing(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_missing_file_is_an_empty_config_and_a_file_that_does_not_parse_is_an_error(self):
        path = os.path.join(self.dir, "c.toml")
        self.assertEqual(config.load_layers(path)[0], {})
        with open(path, "w") as f:
            f.write("[servr\n")
        with self.assertRaises(config.ConfigError):
            config.load_layers(path)

    def test_a_wrong_type_is_not_incomplete_and_an_overlay_does_not_turn_incomplete_into_an_error(self):
        for raw in ({"agents": "claude"}, {"agents": {"claude": {"command": "c"}}, "projects": {"id": "x"}}):
            with self.subTest(raw=raw):
                with self.assertRaises(config.ConfigError) as caught:
                    config.parse(raw)
                self.assertNotIsInstance(caught.exception, config.Incomplete)
                with self.assertRaises(config.ConfigError) as caught:
                    config.parse_partial(raw)
                self.assertNotIsInstance(caught.exception, config.Incomplete)
        path = os.path.join(self.dir, "c.toml")
        with open(path, "w") as f:
            f.write(f'[server]\nstate_dir = "{self.dir}/state"\n')
        os.makedirs(os.path.join(self.dir, "state"), mode=0o700)
        with open(os.path.join(self.dir, "state", "settings.json"), "w") as f:
            json.dump({"limits": {"max_parallel": 3}}, f)
        with self.assertRaises(config.Incomplete):
            config.load(path)

    def test_a_part_that_is_not_set_is_incomplete_and_a_wrong_value_is_not(self):
        with self.assertRaises(config.Incomplete):
            config.parse({})
        with self.assertRaises(config.ConfigError) as caught:
            config.parse({"agents": {"claude": {"command": "claude", "roles": 5}}})
        self.assertNotIsInstance(caught.exception, config.Incomplete)

    def test_the_partial_config_holds_what_is_set_and_refuses_what_is_wrong(self):
        state = os.path.join(self.dir, "state")
        got = config.parse_partial({"server": {"state_dir": state}, "trackers": {"plane": {
            "command": ["x"], "env": ["PLANE_BASE_URL"], "secrets": ["PLANE_API_KEY"]}}})
        self.assertEqual((got.agents, got.projects, sorted(got.trackers)), ({}, (), ["plane"]))
        with self.assertRaises(config.ConfigError):
            config.parse_partial({"server": {"state_dir": state}, "trackers": {"plane": {"command": ["x"], "env": ["OTHER_X"]}}})

    def test_every_command_but_serve_and_url_says_not_set_up_and_exits_1(self):
        for command in ("doctor", "selftest"):
            with self.subTest(command=command):
                proc = run_main(self.dir, command)
                self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
                self.assertIn("not set up yet", proc.stderr + proc.stdout)
        proc = run_main(self.dir, "url")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("no endpoint file", proc.stderr)           # url got as far as the state directory

    def test_the_mcp_client_says_not_set_up_when_it_looks_for_a_server(self):
        from unittest import mock
        from switchyard.agents import mcp
        with mock.patch.dict(os.environ, {"SWITCHYARD_URL": "", "SWITCHYARD_TOKEN": ""}), \
                mock.patch.object(mcp, "config_path", os.path.join(self.dir, "none.toml")), \
                mock.patch.dict(os.environ, {"HOME": self.dir}):
            with self.assertRaisesRegex(mcp.ApiError, "not set up yet"):
                mcp.locate()

    def test_a_file_that_exists_and_does_not_parse_still_exits_2(self):
        with open(os.path.join(self.dir, "none.toml"), "w") as f:
            f.write("[servr]\n")
        proc = run_main(self.dir, "serve")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("invalid config", proc.stderr)


class ServeInSetupMode(unittest.TestCase):
    def test_serve_with_only_a_server_table_starts_and_says_it_is_in_setup_mode_and_stops_on_sigterm(self):
        import signal
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "c.toml")
            with open(path, "w") as f:
                f.write(f'[server]\nport = 0\nstate_dir = "{d}/state"\n')
            proc = subprocess.Popen([sys.executable, "-m", "switchyard", "serve", "--config", path], cwd=ROOT, text=True,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            try:
                port = int(proc.stdout.readline().rsplit(":", 1)[1])
                from switchyard.core import endpoint
                token = endpoint.read(os.path.join(d, "state"))["token"]
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request("GET", "/api/state", headers={web.TOKEN_HEADER: token})
                state = json.loads(conn.getresponse().read())
                conn.close()
                self.assertTrue(state["setup"])
            finally:
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=10)

    def serve_with(self, service_actions):
        """`serve` in a process of its own, with `service_actions` run as the serve loop's; `original` is the real one."""
        script = """
import signal, sys
from switchyard import __main__, web

class Finalized:
    def __del__(self):
        signal.raise_signal(signal.SIGTERM)

original, seen = web.Server.service_actions, []
web.Server.exec_self = lambda server: print("restarted", flush=True)
""" + service_actions + """
web.Server.service_actions = service_actions
sys.exit(__main__.main(sys.argv[1:]))
"""
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "c.toml")
            with open(path, "w") as f:
                f.write(f'[server]\nport = 0\nstate_dir = "{d}/state"\n')
            done = subprocess.run([sys.executable, "-c", script, "serve", "--config", path], cwd=ROOT, text=True,
                                  capture_output=True, timeout=30)
            self.assertEqual(done.returncode, 0, done.stderr)
            return done.stdout

    def test_a_sigterm_that_arrives_inside_a_finalizer_still_stops_the_server(self):
        # SWYD-81: an exception raised by the signal handler there is ignored by Python, so the stop was lost.
        self.serve_with("""
def service_actions(server):
    if not seen:
        seen.append(Finalized())
        seen[0] = None          # the last reference goes: the signal is handled inside __del__
    original(server)
""")

    def test_a_sigterm_during_a_restart_stops_the_server_instead_of_restarting_it(self):
        out = self.serve_with("""
def service_actions(server):
    server.restart_requested = True
    signal.raise_signal(signal.SIGTERM)
    original(server)
""")
        self.assertNotIn("restarted", out)


class Agents(unittest.TestCase):
    def test_the_agents_found_on_path_with_their_versions_and_the_standard_pipelines_parse(self):
        from switchyard.configuration import defaults, settings
        found = setup.found_agents(which=lambda n: "/bin/claude" if n == "claude" else None, version=lambda c: "9.9 (Claude Code)")
        self.assertEqual({a["name"]: (a["command"], a["version"]) for a in found},
                         {"claude": ("/bin/claude", "9.9 (Claude Code)"), "codex": (None, None)})
        raw = {"agents": {"claude": {"command": "claude"}}, "trackers": {"t": {"command": ["x"]}}, "usage": config.USAGE_DEFAULTS,
               "projects": [{"id": "a", "repo": ROOT, "default_branch": "main", "tracker": "t", "tracker_project": "P"}]}
        full = config.parse(settings.merge(raw, defaults.standard()))
        self.assertEqual((sorted(full.pipelines), full.pipelines["investigate"].proposals_from), (["deliver", "investigate"], "investigate"))


class Adapters(unittest.TestCase):
    def test_the_shipped_adapters_describe_themselves_without_being_imported(self):
        code = ("import sys; sys.path.insert(0, %r)\nfrom switchyard.configuration import setup\n"
                "print([d['name'] for d in setup.shipped()], 'switchyard.adapters.plane' in sys.modules)" % ROOT)
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.stdout.strip(), "['github', 'local', 'plane'] False", out.stderr)

    def test_the_github_adapter_is_offered_and_asks_for_no_key(self):
        github = next(d for d in setup.shipped() if d["name"] == "github")
        self.assertEqual(github, {"name": "github", "env": [], "secrets": [], "arguments": []})
        with tempfile.TemporaryDirectory() as d:
            table = setup.tracker_table("github", {})
            self.assertEqual(table, {"command": [sys.executable, "-m", "switchyard.adapters.github"]})
            self.assertIn("github", config.parse_trackers({"github": table}, d))

    def test_a_table_is_the_adapters_command_and_declared_names_and_passes_the_config_checks(self):
        with tempfile.TemporaryDirectory() as d:
            table = setup.tracker_table("plane", {})
            self.assertEqual(table["command"], [sys.executable, "-m", "switchyard.adapters.plane"])
            self.assertEqual((table["env"], table["secrets"]), (["PLANE_BASE_URL", "PLANE_WORKSPACE_SLUG"], ["PLANE_API_KEY"]))
            self.assertIn("plane", config.parse_trackers({"plane": table}, d))
            path = os.path.join(d, "tasks.json")
            with open(path, "w") as f:
                json.dump(TASKS, f)
            self.assertEqual(setup.tracker_table("local", {"file": path})["command"][-1], path)

    def test_arguments_are_checked(self):
        with tempfile.TemporaryDirectory() as d:
            for adapter, values in (("nope", {}), ("local", {}), ("local", {"file": "relative.json"}),
                                    ("local", {"file": os.path.join(d, "missing.json")}), ("plane", {"x": "y"})):
                with self.subTest(adapter=adapter, values=values), self.assertRaises(config.ConfigError):
                    setup.tracker_table(adapter, values)

    def test_an_adapter_whose_description_cannot_be_read_is_skipped_not_fatal(self):
        for source in ("DESCRIPTION = dict(name='x')\n", "DESCRIPTION = {'name': 1, 'env': [], 'secrets': []}\n", "def (\n"):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as d:
                with open(os.path.join(d, "bad.py"), "w") as f:
                    f.write(source)
                from unittest import mock
                with mock.patch.object(setup.importlib.util, "find_spec", lambda name: type("S", (), {"origin": os.path.join(d, "bad.py")})()):
                    self.assertIsNone(setup.description_of("bad"))

    def test_the_local_adapter_has_one_project_and_the_op_wrapper_checks_the_shape(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "tasks.json")
            with open(path, "w") as f:
                json.dump(TASKS, f)
            self.assertEqual(local.handle({"op": "projects"}, path), {"projects": [{"id": "local", "name": "tasks.json"}]})
            self.assertEqual(tracker.list_projects(setup.tracker_table("local", {"file": path})["command"]),
                             [{"id": "local", "name": "tasks.json"}])
            fake = os.path.join(d, "fake.py")
            with open(fake, "w") as f:
                f.write("import json,sys\nprint(json.dumps({'projects': [{'id': 1}]}))\n")
            with self.assertRaises(tracker.TrackerError):
                tracker.list_projects([sys.executable, fake])


class Api(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.state = os.path.join(self.dir, "state")
        self.running = {"server": {"state_dir": self.state}}
        self.tasks = os.path.join(self.dir, "tasks.json")
        with open(self.tasks, "w") as f:
            json.dump(TASKS, f)
        self.start(setup_mode=True)

    def start(self, setup_mode):
        self.collector = collector.Collector(config.parse_partial(self.running), sources={})
        self.server = web.Server(0, self.collector, token=TOKEN, running=self.running, setup=setup_mode)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def call(self, method, path, body=None, token=TOKEN, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": f"127.0.0.1:{self.port}", **(headers or {})}
        if token:
            h[web.TOKEN_HEADER] = token
        data = json.dumps(body).encode() if body is not None else None
        if data is not None:
            h["Content-Length"] = str(len(data))
        conn.request(method, path, body=data, headers=h)
        res = conn.getresponse()
        raw = res.read()
        conn.close()
        return res.status, (json.loads(raw) if res.getheader("Content-Type") == "application/json" else raw)

    def test_the_page_is_told_it_is_in_setup_mode_and_what_is_missing(self):
        self.assertTrue(self.call("GET", "/api/state")[1]["setup"])
        status, body = self.call("GET", "/api/setup")
        self.assertEqual(status, 200)
        self.assertEqual(body["missing"], ["a tracker", "the Claude agent", "a project", "the standard pipelines"])
        self.assertEqual([a["name"] for a in body["adapters"]], ["github", "local", "plane"])
        self.assertEqual(body["adapters"][0], {"name": "github", "env": [], "secrets": [], "arguments": []})

    def test_adding_github_declares_no_credential(self):
        status, body = self.call("POST", "/api/setup/tracker", {"adapter": "github"})
        self.assertEqual((status, body["declared"]), (200, []))
        self.assertEqual(self.call("GET", "/api/credentials")[1]["credentials"], [])

    def test_a_tracker_in_the_draft_declares_its_credentials_at_once_without_a_restart(self):
        self.assertEqual(self.call("POST", "/api/credentials", {"name": "PLANE_API_KEY", "value": "abcdefghijkl"})[0], 400)
        status, body = self.call("POST", "/api/setup/tracker", {"adapter": "plane"})
        self.assertEqual(status, 200, body)
        self.assertEqual([r["name"] for r in body["declared"]], ["PLANE_BASE_URL", "PLANE_WORKSPACE_SLUG", "PLANE_API_KEY"])
        self.assertEqual(self.call("POST", "/api/credentials", {"name": "PLANE_API_KEY", "value": "abcdefghijkl"})[0], 200)
        self.assertEqual(credentials.read(self.state), {"PLANE_API_KEY": "abcdefghijkl"})
        self.assertEqual(setup.read_draft(self.state)["trackers"]["plane"]["secrets"], ["PLANE_API_KEY"])
        self.assertEqual(oct(os.stat(setup.path(self.state)).st_mode & 0o777), "0o600")
        self.assertEqual(self.call("GET", "/api/setup")[1]["missing"], ["the Claude agent", "a project", "the standard pipelines"])

    def test_projects_and_states_come_from_the_tracker_through_its_own_ops(self):
        self.assertEqual(self.call("POST", "/api/setup/tracker", {"adapter": "local", "arguments": {"file": self.tasks}})[0], 200)
        status, body = self.call("POST", "/api/setup/projects", {"tracker": "local"})
        self.assertEqual((status, body["projects"]), (200, [{"id": "local", "name": "tasks.json"}]))
        status, body = self.call("POST", "/api/setup/states", {"tracker": "local", "project": "local"})
        self.assertEqual([s["name"] for s in body["states"]], ["Todo", "Doing"])
        self.assertEqual(self.call("POST", "/api/setup/projects", {"tracker": "plane"})[0], 404)
        os.unlink(self.tasks)
        self.assertFalse(self.call("POST", "/api/setup/projects", {"tracker": "local"})[1]["ok"])

    def test_a_tracker_the_whole_config_rejects_is_not_kept_in_the_draft(self):
        self.running["agents"] = {"claude": {"command": "claude"}}
        self.running["trackers"] = {"other": {"command": ["x"]}}
        self.running["projects"] = [{"id": "p", "repo": self.dir, "default_branch": "main", "tracker": "gone", "tracker_project": "P"}]   # wrong by itself
        status, body = self.call("POST", "/api/setup/tracker", {"adapter": "plane"})
        self.assertEqual(status, 400, body)
        self.assertEqual(setup.read_draft(self.state), {})

    def test_a_draft_that_cannot_be_read_does_not_stop_serve_the_page_says_so_and_can_discard_it(self):
        import signal
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "c.toml")
            with open(path, "w") as f:
                f.write(f'[server]\nport = 0\nstate_dir = "{d}/state"\n')
            os.makedirs(os.path.join(d, "state"), mode=0o700)
            with open(os.path.join(d, "state", "setup.json"), "w") as f:
                f.write("{not json")
            proc = subprocess.Popen([sys.executable, "-m", "switchyard", "serve", "--config", path], cwd=ROOT, text=True,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            try:
                port = int(proc.stdout.readline().rsplit(":", 1)[1])
                from switchyard.core import endpoint
                token = endpoint.read(os.path.join(d, "state"))["token"]

                def call(method, route, body=None):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    data = json.dumps(body).encode() if body is not None else None
                    conn.request(method, route, body=data, headers={web.TOKEN_HEADER: token, **({"Content-Length": str(len(data))} if data else {})})
                    res = conn.getresponse()
                    out = json.loads(res.read())
                    conn.close()
                    return res.status, out
                self.assertIn("setup.json", call("GET", "/api/setup")[1]["draft_error"])
                self.assertEqual(call("POST", "/api/setup/discard", {})[0], 200)
                self.assertIsNone(call("GET", "/api/setup")[1]["draft_error"])
                self.assertFalse(os.path.exists(os.path.join(d, "state", "setup.json")))
            finally:
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=10)

    def test_setup_mode_starts_no_runner_even_when_pipelines_and_claude_are_configured(self):
        import signal
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "c.toml")
            with open(path, "w") as f:
                f.write(f'''[server]
port = 0
state_dir = "{d}/state"
[usage]
ceiling_pct = {{ five_hour = 80, seven_day = 85 }}
max_age_s = 900
[agents.claude]
command = "claude"
roles.read = {{ allow = ["Read"] }}
[pipelines.investigate]
output = "report"
run_caps = {{ turns = 5, seconds = 60 }}
stages = [{{ name = "i", role = "read", agent = "claude", prompt = "prompts/investigate.md", caps = {{ turns = 5, seconds = 60 }} }}]
''')
            proc = subprocess.Popen([sys.executable, "-m", "switchyard", "serve", "--config", path], cwd=ROOT, text=True,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            try:
                port = int(proc.stdout.readline().rsplit(":", 1)[1])
                from switchyard.core import endpoint
                token = endpoint.read(os.path.join(d, "state"))["token"]
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request("GET", "/api/state", headers={web.TOKEN_HEADER: token})
                state = json.loads(conn.getresponse().read())
                conn.close()
                self.assertTrue(state["setup"])
                self.assertFalse(state["runner"])                                    # no Run buttons
                self.assertFalse(os.path.exists(os.path.join(d, "state", "switchyard.sqlite3")))
            finally:
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=10)

    def test_a_tracker_id_that_is_already_in_the_config_is_refused_and_a_bad_tracker_value_is_a_404(self):
        self.running["trackers"] = {"plane": {"command": ["mine"]}}
        status, body = self.call("POST", "/api/setup/tracker", {"adapter": "plane"})
        self.assertEqual(status, 400)
        self.assertIn("already", body["error"])
        self.assertEqual(self.call("POST", "/api/setup/projects", {"tracker": ["x"]})[0], 404)

    def test_a_bad_tracker_is_a_400_and_leaves_the_draft_alone(self):
        for body in ({"adapter": "nope"}, {"adapter": "local", "arguments": {"file": "relative"}}, {}):
            with self.subTest(body=body):
                self.assertEqual(self.call("POST", "/api/setup/tracker", body)[0], 400)
        self.assertEqual(setup.read_draft(self.state), {})

    def test_every_setup_route_needs_the_token_and_refuses_the_mcp_path_and_a_cross_origin(self):
        routes = [("GET", "/api/setup", None), ("POST", "/api/setup/tracker", {"adapter": "plane"}),
                  ("POST", "/api/setup/projects", {"tracker": "plane"}), ("POST", "/api/setup/states", {"tracker": "plane", "project": "x"})]
        for method, path, body in routes:
            with self.subTest(route=f"{method} {path}"):
                self.assertEqual(self.call(method, path, body, token=None)[0], 401)
                self.assertEqual(self.call(method, path, body, headers={"X-Switchyard-Origin": "mcp"})[0], 403)
                self.assertEqual(self.call(method, path, body, headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(setup.read_draft(self.state), {})

    def test_a_set_up_server_refuses_the_setup_writes(self):
        self.server.shutdown()
        self.server.server_close()
        self.start(setup_mode=False)
        self.assertEqual(self.call("POST", "/api/setup/tracker", {"adapter": "plane"})[0], 409)
        self.assertFalse(self.call("GET", "/api/setup")[1]["setup"])

    def test_no_mcp_tool_names_setup(self):
        from switchyard.agents import mcp
        self.assertFalse([t.name for t in mcp.TOOLS if "setup" in t.path.lower() or "setup" in t.name.lower()])


def make_repo(directory, name="repo", branch="main"):
    repo = os.path.join(directory, name)
    subprocess.run(["git", "init", "-q", "-b", branch, repo], check=True)
    return repo


class Finish(Api):
    """The rest of the steps and Finish (part 2: AC3, AC4)."""

    def setUp(self):
        super().setUp()
        self.config_path = os.path.join(self.dir, "c.toml")
        with open(self.config_path, "w") as f:                       # only the state directory: the test's own, not the owner's
            f.write(f'[server]\nstate_dir = "{self.state}"\n')
        self.server.config_path = self.config_path
        self.repo = make_repo(self.dir)
        from unittest import mock
        patch = mock.patch.object(setup.shutil, "which", lambda name: f"/usr/bin/{name}" if name == "claude" else None)
        patch.start()
        self.addCleanup(patch.stop)

    def steps(self):
        self.assertEqual(self.call("POST", "/api/setup/tracker", {"adapter": "local", "arguments": {"file": self.tasks}})[0], 200)
        self.assertEqual(self.call("POST", "/api/setup/agent", {"name": "claude"})[0], 200)
        status, body = self.call("POST", "/api/setup/project", {"id": "ex", "repo": self.repo, "tracker": "local",
                                                                  "tracker_project": "local", "default_branch": "main",
                                                                  "state_in_progress": "Doing"})
        self.assertEqual(status, 200, body)
        return self.call("POST", "/api/setup/defaults", {})

    def test_a_step_or_a_finish_that_cannot_be_written_is_a_background_error(self):
        db = Store(os.path.join(self.dir, "events.sqlite3"))
        self.addCleanup(db.close)
        self.steps()
        digest = self.call("POST", "/api/setup/finish", {})[1]["digest"]
        self.server.runner = SimpleNamespace(store=db)
        with mock.patch.object(setup, "add_defaults", side_effect=OSError("disk full")):
            self.assertEqual(self.call("POST", "/api/setup/defaults", {})[0], 500)
        with mock.patch.object(setup, "finish", side_effect=OSError("read only")):
            self.assertEqual(self.call("POST", "/api/setup/finish", {"confirm": digest})[0], 500)
        events = records.query(db, kind="background_error")
        self.assertEqual(sorted((e["data"]["where"], e["data"]["error"]) for e in events),
                         [("settings write", "disk full"), ("settings write", "read only")])

    def test_each_step_is_checked_with_the_others_and_a_wrong_one_leaves_the_draft_alone(self):
        self.assertEqual(self.call("POST", "/api/setup/tracker", {"adapter": "local", "arguments": {"file": self.tasks}})[0], 200)
        before = setup.read_draft(self.state)
        sub = os.path.join(self.repo, "src")
        os.makedirs(sub)
        good = {"id": "x", "repo": self.repo, "tracker": "local", "tracker_project": "p", "default_branch": "main"}
        for path, body in (("agent", {"name": "codex"}), ("agent", {"name": "nope"}),
                           ("project", good),                                                        # no agent yet: the author is not defined
                           ("project", dict(good, repo="relative")), ("project", dict(good, repo=self.dir)),
                           ("project", dict(good, repo=sub)),                                        # a folder inside a checkout, not its top
                           ("defaults", {})):                                                        # before the Claude agent
            with self.subTest(path=path, body=body):
                self.assertEqual(self.call("POST", f"/api/setup/{path}", body)[0], 400)
        self.assertEqual(setup.read_draft(self.state), before)

    def test_finish_without_the_standard_pipelines_is_refused_and_a_removed_project_can_be_set_up_again(self):
        from switchyard.configuration import settings
        settings.write(self.state, {"projects": [{"id": "ex", "_remove": True}]})
        self.assertEqual(self.call("POST", "/api/setup/tracker", {"adapter": "local", "arguments": {"file": self.tasks}})[0], 200)
        self.call("POST", "/api/setup/agent", {"name": "claude"})
        self.call("POST", "/api/setup/project", {"id": "ex", "repo": self.repo, "tracker": "local", "tracker_project": "local", "default_branch": "main"})
        status, body = self.call("POST", "/api/setup/finish", {})
        self.assertEqual(status, 400)
        self.assertIn("the standard pipelines", body["error"])
        self.call("POST", "/api/setup/defaults", {})
        digest = self.call("POST", "/api/setup/finish", {})[1]["digest"]
        self.assertEqual(self.call("POST", "/api/setup/finish", {"confirm": digest})[0], 200)
        self.assertEqual([p.id for p in config.load(self.config_path).projects], ["ex"])

    def test_the_branch_comes_from_origin_head_or_must_be_given(self):
        self.call("POST", "/api/setup/tracker", {"adapter": "local", "arguments": {"file": self.tasks}})
        self.call("POST", "/api/setup/agent", {"name": "claude"})
        status, body = self.call("POST", "/api/setup/project", {"id": "ex", "repo": self.repo, "tracker": "local", "tracker_project": "local"})
        self.assertEqual(status, 400)
        self.assertIn("default_branch", body["error"])

    def test_finish_lists_the_guarded_settings_then_writes_the_overlay_and_a_restart_starts_normally(self):
        self.steps()
        status, body = self.call("POST", "/api/setup/finish", {})
        self.assertEqual(status, 409, body)
        paths = {".".join(c["path"]) for c in body["guarded"]}
        self.assertIn("agents.claude.guard_plugin", paths)
        self.assertTrue(any(p.startswith("pipelines.deliver") for p in paths))
        self.assertFalse(os.path.exists(settings_path(self.state)))                  # nothing was written without the digest
        self.assertEqual(self.call("POST", "/api/setup/finish", {"confirm": "wrong"})[0], 409)
        status, body = self.call("POST", "/api/setup/finish", {"confirm": body["digest"]})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["saved"])
        self.assertFalse(os.path.exists(setup.path(self.state)))                     # the draft is gone
        full = config.load(self.config_path)                                         # the file with only a [server] table and the overlay: a complete config
        self.assertEqual((sorted(full.pipelines), sorted(full.trackers), [p.id for p in full.projects]),
                         (["deliver", "design", "investigate"], ["local"], ["ex"]))        # design is built in: it is not in the overlay that was written
        self.assertEqual((full.projects[0].state_in_progress, full.usage.ceiling_pct["five_hour"]), ("Doing", 80.0))

    def test_finish_says_why_the_server_cannot_restart(self):
        self.steps()
        digest = self.call("POST", "/api/setup/finish", {})[1]["digest"]
        with mock.patch.object(self.server, "restart_blocker", return_value="the port is 0"):
            status, body = self.call("POST", "/api/setup/finish", {"confirm": digest})
        self.assertEqual((status, body["restart_possible"], body["restart_blocker"]), (200, False, "the port is 0"), body)

    def test_finish_ignores_an_ask_section_left_in_the_overlay_and_saves_without_it(self):
        from switchyard.configuration import settings
        settings.write(self.state, {"ask": {"seconds": 5}})              # what the settings page saved for the removed Ask box
        self.steps()
        status, body = self.call("POST", "/api/setup/finish", {})
        self.assertEqual(status, 409, body)
        status, body = self.call("POST", "/api/setup/finish", {"confirm": body["digest"]})
        self.assertEqual(status, 200, body)
        self.assertNotIn("ask", settings.read(self.state))

    def test_finish_with_something_missing_is_a_400_that_names_it(self):
        self.call("POST", "/api/setup/tracker", {"adapter": "local", "arguments": {"file": self.tasks}})
        status, body = self.call("POST", "/api/setup/finish", {})
        self.assertEqual(status, 400)
        self.assertIn("agents", body["error"])
        self.assertIn("the Claude agent", body["missing"])

    def test_the_page_setup_and_init_make_the_same_config_for_the_same_answers(self):
        import tomllib
        from switchyard.configuration import init
        self.call("POST", "/api/setup/tracker", {"adapter": "plane"})
        self.call("POST", "/api/setup/agent", {"name": "claude"})
        self.call("POST", "/api/setup/project", {"id": "ex", "repo": self.repo, "tracker": "plane", "tracker_project": "PROJ",
                                                   "default_branch": "main", "state_in_progress": "Doing", "state_in_review": "Review"})
        self.call("POST", "/api/setup/defaults", {})
        digest = self.call("POST", "/api/setup/finish", {})[1]["digest"]
        self.assertEqual(self.call("POST", "/api/setup/finish", {"confirm": digest})[0], 200)
        page = config.load(self.config_path)
        text = init.render(8790, [{"id": "ex", "repo": self.repo, "default_branch": "main", "tracker_project": "PROJ",
                                   "state_in_progress": "Doing", "state_in_review": "Review"}], "/usr/bin/claude", None)
        made = config.parse(tomllib.loads(text))
        for field in ("projects", "usage", "trackers"):
            with self.subTest(field=field):
                self.assertEqual(getattr(page, field), getattr(made, field))
        self.assertEqual(page.agents["claude"].command, made.agents["claude"].command)


def settings_path(state_dir):
    from switchyard.configuration import settings
    return settings.path(state_dir)


if __name__ == "__main__":
    unittest.main()
