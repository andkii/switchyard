"""Tests for the checks as actions on the page (docs/designs/workflow.md 5C.3, P2m-3 AC5 to AC7)."""
import contextlib
import http.client
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(__file__))

from switchyard.runs import collector, records
from switchyard.runs.store import Store
from switchyard.configuration import config, defaults
from switchyard.cli import doctor, preflight
from switchyard import web  # noqa: E402

TOKEN = "test-token-0123456789"


def make_repo(directory, branch="main"):
    repo = os.path.join(directory, f"repo-{branch}")
    subprocess.run(["git", "init", "-q", "-b", branch, repo], check=True)
    return repo


def make_config(directory, repo, branch="main", agent_command="/bin/true"):
    raw = {"server": {"state_dir": os.path.join(directory, "state")}, "usage": config.USAGE_DEFAULTS,
           "agents": {"claude": {"command": agent_command, **defaults.standard()["agents"]["claude"]}},
           "trackers": {"t": {"command": ["x"]}}, "pipelines": defaults.standard()["pipelines"],
           "projects": [{"id": "ex", "repo": repo, "default_branch": branch, "tracker": "t", "tracker_project": "P"}]}
    return config.parse(raw)


def wait_for(done):
    deadline = time.time() + 5
    while time.time() < deadline and not done():
        time.sleep(0.01)


class Hooks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_hooks_of_a_project_name_its_own_default_branch_and_are_executable(self):
        for branch in ("main", "master", "develop"):
            with self.subTest(branch=branch):
                repo = make_repo(self.dir, branch)
                cfg = make_config(self.dir, repo, branch)
                target = preflight.write_hooks(cfg.server.state_dir, cfg.projects[0])
                for name in preflight.HOOK_NAMES:
                    self.assertEqual(oct(os.stat(os.path.join(target, name)).st_mode & 0o777), "0o755")
                self.assertIsNone(preflight.hooks_refuse(target, branch))
                self.assertIn("do not refuse a commit on other", preflight.hooks_refuse(target, "other"))      # hooks for one branch protect not another

    def test_the_shipped_main_only_hooks_do_not_protect_a_master_project(self):
        repo = make_repo(self.dir, "master")
        main_hooks = os.path.join(self.dir, "main-hooks")
        os.makedirs(main_hooks)
        for name in preflight.HOOK_NAMES:
            with open(os.path.join(preflight.TEMPLATES, name)) as f, open(os.path.join(main_hooks, name), "w") as out:
                out.write(f.read().replace(preflight.PLACEHOLDER, "main"))
            os.chmod(os.path.join(main_hooks, name), 0o755)
        self.assertIn("do not refuse a commit on master", preflight.hooks_refuse(main_hooks, "master"))

    def test_an_unsafe_branch_or_id_is_refused_before_it_is_written_into_a_script(self):
        repo = make_repo(self.dir)
        cfg = make_config(self.dir, repo)
        import dataclasses
        for field, value in (("default_branch", "x; rm -rf ~"), ("default_branch", "-x"), ("id", "../x"), ("default_branch", "a..b")):
            with self.subTest(field=field, value=value), self.assertRaises(config.ConfigError):
                preflight.write_hooks(cfg.server.state_dir, dataclasses.replace(cfg.projects[0], **{field: value}))

    def test_apply_sets_core_hooks_path_once_and_refuses_another_value_and_touches_nothing_in_the_repo(self):
        repo = make_repo(self.dir)
        cfg = make_config(self.dir, repo)
        before = sorted(os.listdir(repo))
        done = preflight.apply(cfg, "ex")
        self.assertEqual(preflight.current_value(repo), done["directory"])
        self.assertEqual(sorted(os.listdir(repo)), before)
        preflight.apply(cfg, "ex")                                                 # again: the same value is fine
        subprocess.run(["git", "-C", repo, "config", "core.hooksPath", ".githooks"], check=True)
        with self.assertRaisesRegex(config.ConfigError, "already set"):
            preflight.apply(cfg, "ex")
        self.assertEqual(preflight.current_value(repo), ".githooks")               # not overwritten
        with self.assertRaises(config.ConfigError):
            preflight.plan(cfg, "nope")

    def test_other_branches_are_not_judged_and_a_global_git_environment_does_not_matter(self):
        repo = make_repo(self.dir)
        cfg = make_config(self.dir, repo)
        target = preflight.write_hooks(cfg.server.state_dir, cfg.projects[0])
        with open(os.path.join(target, "pre-commit"), "a") as f:           # a project rule of its own: no commit message "x" anywhere
            f.write('\n[ "$(git symbolic-ref --short HEAD)" = switchyard-scratch ] && exit 1\n')
        with mock.patch.dict(os.environ, {"GIT_DIR": os.path.join(self.dir, "nowhere")}):
            self.assertIsNone(preflight.hooks_refuse(target, "main"))

    def test_an_id_of_only_dots_and_a_state_dir_inside_the_repository_are_refused(self):
        repo = make_repo(self.dir)
        cfg = make_config(self.dir, repo)
        import dataclasses
        for bad in ("..", "."):
            with self.subTest(id=bad), self.assertRaises(config.ConfigError):
                preflight.write_hooks(cfg.server.state_dir, dataclasses.replace(cfg.projects[0], id=bad))
        inside = dataclasses.replace(cfg, server=dataclasses.replace(cfg.server, state_dir=os.path.join(repo, "state")))
        with self.assertRaisesRegex(config.ConfigError, "inside the repository"):
            preflight.write_hooks(inside.server.state_dir, inside.projects[0])
        self.assertFalse(os.path.exists(os.path.join(repo, "state")))

    def test_a_tilde_in_core_hooks_path_is_expanded_by_git_for_the_comparison(self):
        repo = make_repo(self.dir)
        cfg = make_config(self.dir, repo)
        with mock.patch.dict(os.environ, {"HOME": self.dir}):
            subprocess.run(["git", "-C", repo, "config", "core.hooksPath", "~/hooks"], check=True, env={**os.environ})
            self.assertEqual(preflight.current_value(repo), os.path.join(self.dir, "hooks"))

    def test_doctor_reports_hooks_that_do_not_protect_the_default_branch(self):
        repo = make_repo(self.dir)
        cfg = make_config(self.dir, repo)
        os.makedirs(os.path.join(repo, ".githooks"))
        subprocess.run(["git", "-C", repo, "config", "core.hooksPath", ".githooks"], check=True)
        self.assertIn("do not refuse a commit on main", doctor.git_hooks_path(cfg))        # set, the directory is there, it is empty
        subprocess.run(["git", "-C", repo, "config", "core.hooksPath", preflight.write_hooks(cfg.server.state_dir, cfg.projects[0])], check=True)
        self.assertIsNone(doctor.git_hooks_path(cfg))


class Job(unittest.TestCase):
    def test_a_partial_line_waits_for_its_rest_and_no_verdict_is_a_failure(self):
        job = preflight.SelftestJob()
        job.start(None, lambda cfg, out: (out.write("FAIL  x: "), out.write("the message\nnext"), None)[2])
        deadline = time.time() + 5
        while time.time() < deadline and job.status()["running"]:
            time.sleep(0.01)
        self.assertEqual((job.status()["lines"], job.status()["code"]), (["FAIL  x: the message", "next"], 1))

    def test_one_at_a_time_lines_streamed_and_a_crash_is_reported_not_lost(self):
        release = threading.Event()

        def slow(cfg, out):
            out.write("selftest: started\nselftest: second line\n")
            release.wait(5)
            return 0
        job = preflight.SelftestJob()
        self.assertTrue(job.start(None, slow))
        self.assertFalse(job.start(None, slow))                                    # a second one is refused while it runs
        deadline = time.time() + 5
        while time.time() < deadline and len(job.status()["lines"]) < 2:
            time.sleep(0.01)
        self.assertEqual((job.status()["running"], job.status()["lines"]), (True, ["selftest: started", "selftest: second line"]))
        release.set()
        while time.time() < deadline and job.status()["running"]:
            time.sleep(0.01)
        self.assertEqual((job.status()["running"], job.status()["code"]), (False, 0))

        def crash(cfg, out):
            raise RuntimeError("boom")
        self.assertTrue(job.start(None, crash))
        while time.time() < deadline and job.status()["running"]:
            time.sleep(0.01)
        self.assertEqual(job.status()["code"], 1)
        self.assertIn("boom", " ".join(job.status()["lines"]))

    def test_a_selftest_that_raises_is_an_event_with_a_store_and_a_log_line_without(self):
        def crash(cfg, out):
            raise RuntimeError("boom")

        def run(job, **kwargs):
            self.assertTrue(job.start(None, crash, **kwargs))
            wait_for(lambda: not job.status()["running"])

        with tempfile.TemporaryDirectory() as d:
            db = Store(os.path.join(d, "events.sqlite3"))
            self.addCleanup(db.close)
            log = io.StringIO()
            with contextlib.redirect_stderr(log):
                run(preflight.SelftestJob(), store=db)
            self.assertEqual([(e["data"]["where"], e["data"]["error_type"], e["data"]["error"])
                              for e in records.query(db, kind="background_error")], [("selftest", "RuntimeError", "boom")])
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            run(preflight.SelftestJob())
        self.assertIn("ERROR web background_error: selftest: RuntimeError: boom", log.getvalue())


class Api(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.repo = make_repo(self.dir)
        self.cfg = make_config(self.dir, self.repo)
        self.collector = collector.Collector(self.cfg, sources={})
        self.server = web.Server(0, self.collector, token=TOKEN)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def call(self, method, path, body=None, token=TOKEN, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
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

    def test_the_hooks_action_shows_the_command_first_and_runs_it_only_with_the_confirmation(self):
        status, body = self.call("POST", "/api/setup/hooks", {"project": "ex"})
        self.assertEqual((status, body["confirmed"]), (200, False))
        directory = body["plan"]["directory"]
        self.assertEqual(body["plan"]["command"], ["git", "-C", os.path.realpath(self.repo), "config", "core.hooksPath", directory])
        self.assertIsNone(preflight.current_value(self.repo))                      # nothing ran on the first answer
        self.assertEqual(self.call("POST", "/api/setup/hooks", {"project": "ex", "confirm": "something else"})[1]["confirmed"], False)
        self.assertEqual(self.call("POST", "/api/setup/hooks", {"project": "ex", "confirm": directory})[1]["confirmed"], True)
        self.assertEqual(preflight.current_value(self.repo), directory)
        subprocess.run(["git", "-C", self.repo, "config", "core.hooksPath", ".githooks"], check=True)
        status, body = self.call("POST", "/api/setup/hooks", {"project": "ex", "confirm": directory})
        self.assertEqual(status, 409)
        self.assertEqual(self.call("POST", "/api/setup/hooks", {"project": "nope"})[0], 400)

    def with_a_store(self):
        db = Store(os.path.join(self.dir, "events.sqlite3"))
        self.addCleanup(db.close)
        self.server.runner = mock.Mock(active=False, store=db)
        return db

    def test_a_git_config_that_exits_non_zero_is_a_git_error_and_a_refusal_is_not(self):
        db = self.with_a_store()
        directory = self.call("POST", "/api/setup/hooks", {"project": "ex"})[1]["plan"]["directory"]
        lock = os.path.join(self.repo, ".git", "config.lock")
        with open(lock, "w"):                       # git cannot write its config while the lock file is there
            pass
        status, body = self.call("POST", "/api/setup/hooks", {"project": "ex", "confirm": directory})
        self.assertEqual(status, 400, body)
        self.assertEqual([(e["data"]["what"], e["data"]["error"]) for e in records.query(db, kind="git_error")],
                         [("set hooks", body["error"])])
        os.unlink(lock)
        subprocess.run(["git", "-C", self.repo, "config", "core.hooksPath", ".githooks"], check=True)
        self.assertEqual(self.call("POST", "/api/setup/hooks", {"project": "ex", "confirm": directory})[0], 409)
        self.assertEqual(len(records.query(db, kind="git_error")), 1)

    def test_a_selftest_started_from_the_page_records_what_it_raises(self):
        db = self.with_a_store()

        def crash(cfg, out):
            raise RuntimeError("boom")
        with mock.patch.object(web.preflight.selftest, "run", crash):
            self.assertEqual(self.call("POST", "/api/setup/selftest", {})[0], 202)
            wait_for(lambda: not self.server.selftest_job.status()["running"])
        self.assertEqual([e["data"]["where"] for e in records.query(db, kind="background_error")], ["selftest"])

    def test_the_hooks_run_in_a_scratch_repository_only_when_asked_and_a_selftest_blocks_a_dispatch(self):
        subprocess.run(["git", "-C", self.repo, "config", "core.hooksPath", os.path.join(self.dir, "empty")], check=True)
        os.makedirs(os.path.join(self.dir, "empty"))
        with mock.patch.object(web.preflight, "installed_plugins", lambda c: []):
            quiet = next(r for r in self.call("GET", "/api/setup/checks")[1]["checks"] if r["name"] == "git hooks")
            asked = next(r for r in self.call("GET", "/api/setup/checks?hooks=1")[1]["checks"] if r["name"] == "git hooks")
        self.assertEqual(quiet["status"], "ok")                                   # set, and nothing was run
        self.assertEqual(asked["status"], "fail")
        self.assertIn("do not refuse a commit on main", asked["problem"])

    def test_checks_come_from_the_doctor_function_and_list_what_each_action_would_run(self):
        with mock.patch.object(web.preflight, "installed_plugins", lambda c: ["eng-laws@eng-laws"]):
            status, body = self.call("GET", "/api/setup/checks")
        self.assertEqual(status, 200)
        names = [r["name"] for r in body["checks"]]
        self.assertEqual(names, [r["name"] for r in doctor.results(self.cfg, None)])
        self.assertEqual(body["plugins"], ["eng-laws@eng-laws"])
        self.assertEqual(body["guard_install"], "/bin/true plugin install eng-laws@eng-laws")
        self.assertEqual(body["hooks"][0]["project"], "ex")
        row = next(r for r in body["checks"] if r["name"] == "git hooks")
        self.assertEqual((row["status"], row["problem"]), ("fail", "core.hooksPath is unset in ex"))
        row = next(r for r in body["checks"] if r["name"] == "logs")
        self.assertEqual((row["status"], row["problem"]), ("ok", None))
        self.assertIn("log: the destination is not known", row["detail"])

    def test_the_selftest_action_refuses_while_a_run_is_active_or_another_selftest_runs(self):
        self.server.runner = mock.Mock(active=True)
        self.assertEqual(self.call("POST", "/api/setup/selftest", {})[0], 409)
        self.server.runner = None
        release = threading.Event()
        with mock.patch.object(web.preflight.selftest, "run", lambda cfg, out: (out.write("selftest: line\n"), release.wait(5), 0)[2]):
            self.assertEqual(self.call("POST", "/api/setup/selftest", {})[0], 202)
            self.assertEqual(self.call("POST", "/api/setup/selftest", {})[0], 409)
            time.sleep(0.2)
            self.assertEqual(self.call("GET", "/api/setup/selftest")[1]["lines"], ["selftest: line"])
            release.set()
            deadline = time.time() + 5
            while time.time() < deadline and self.call("GET", "/api/setup/selftest")[1]["running"]:
                time.sleep(0.02)
        self.assertEqual(self.call("GET", "/api/setup/selftest")[1]["code"], 0)

    def test_the_selftest_waits_for_the_setup_to_finish(self):
        self.server.setup = True
        self.assertEqual(self.call("POST", "/api/setup/selftest", {})[0], 409)
        self.assertIn("not set up yet", next(r for r in self.call("GET", "/api/setup/checks")[1]["checks"] if r["name"] == "config")["problem"])

    def test_every_route_needs_the_token_and_refuses_the_mcp_path_and_a_cross_origin_and_no_route_installs_a_plugin(self):
        routes = [("GET", "/api/setup/checks", None), ("GET", "/api/setup/selftest", None), ("POST", "/api/setup/hooks", {"project": "ex"}),
                  ("POST", "/api/setup/selftest", {})]
        for method, path, body in routes:
            with self.subTest(route=f"{method} {path}"):
                self.assertEqual(self.call(method, path, body, token=None)[0], 401)
                self.assertEqual(self.call(method, path, body, headers={"X-Switchyard-Origin": "mcp"})[0], 403)
                self.assertEqual(self.call(method, path, body, headers={"Origin": "http://evil.example"})[0], 403)
        self.assertIsNone(preflight.current_value(self.repo))
        sources = [os.path.join(ROOT, "switchyard", "cli", "preflight.py")]
        for where, _, names in os.walk(os.path.join(ROOT, "switchyard", "web")):
            sources += [os.path.join(where, name) for name in names if name.endswith(".py")]
        text = ""
        for path in sources:
            with open(path) as f:
                text += f.read()
        self.assertNotIn("plugin install", "\n".join(l for l in text.splitlines() if "f\"" in l and "run(" in l))


class Plugins(unittest.TestCase):
    def test_only_installed_plugins_are_listed(self):
        with tempfile.TemporaryDirectory() as d:
            exe = os.path.join(d, "claude")
            with open(exe, "w") as f:
                f.write(f"#!{sys.executable}\nimport json,sys\nassert sys.argv[1:]==['plugin','list','--json']\nprint(json.dumps([{{'id':'b@m'}},{{'id':'a@m'}},{{'x':1}}]))\n")
            os.chmod(exe, 0o755)
            self.assertEqual(preflight.installed_plugins(make_config(d, make_repo(d), agent_command=exe)), ["a@m", "b@m"])
            self.assertEqual(preflight.installed_plugins(make_config(d, make_repo(d), agent_command="/nonexistent/claude")), [])

    def test_a_plugin_installed_in_several_places_is_listed_once(self):
        with tempfile.TemporaryDirectory() as d:
            exe = os.path.join(d, "claude")
            with open(exe, "w") as f:
                f.write(f"#!{sys.executable}\nimport json\nprint(json.dumps([{{'id':'a@m','scope':'user'}},{{'id':'a@m','scope':'local'}},{{'id':'a@m','scope':'project'}}]))\n")
            os.chmod(exe, 0o755)
            self.assertEqual(preflight.installed_plugins(make_config(d, make_repo(d), agent_command=exe)), ["a@m"])


if __name__ == "__main__":
    unittest.main()
