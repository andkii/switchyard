"""The assistant (switchyard/agents/assistant.py and web/routes/assistants.py, assistant.md 8, 3.2 and 3.4). A fake `claude` stands
in for the CLI; no real session is started.
Run: python3 -m unittest discover -s tests -v
"""
import fcntl
import json
import os
import shutil
import sqlite3
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from switchyard.agents import assistant, grants, term  # noqa: E402
from switchyard.core import endpoint, logs  # noqa: E402
from switchyard.core.paths import PACKAGE_DIR  # noqa: E402
from test_switchyard_grants import Folders  # noqa: E402
from test_switchyard_settings import Fixture, toml  # noqa: E402
from test_switchyard_term import Client  # noqa: E402
from test_switchyard_web import write_exe  # noqa: E402

TOKEN = "not-for-a-command-line"

# A fake `claude`: `--bg`, `agents --json --all` and `stop`. The paths are written into it, since the start runs it with the allow-listed
# environment. Files beside it make it fail: `refuse` (a start fails with its text), `hang` (a start makes the session and does not
# answer), `slow` (a start takes a second), `agents-fail` (that many listings fail once a session exists), `unlisted` (the listing is
# empty) and `stop-fails`.
FAKE_CLAUDE = """
    import json, os, sys, time
    HERE = {here!r}
    state = os.path.join(HERE, "sessions.json")
    sessions = json.load(open(state)) if os.path.exists(state) else []
    args = sys.argv[1:]
    with open(os.path.join(HERE, "calls"), "a") as f:
        f.write(json.dumps({{"args": args, "cwd": os.getcwd(), "env": sorted(os.environ)}}) + "\\n")
    flag = lambda name: os.path.exists(os.path.join(HERE, name))
    if not args:                  # plain `claude`, as in a trust terminal: says where it is and keeps what is typed into it
        with open(os.path.join(HERE, "plain-pid"), "w") as f:
            f.write(str(os.getpid()))
        print("trust this folder? " + os.getcwd(), flush=True)
        for line in sys.stdin:
            with open(os.path.join(HERE, "typed"), "a") as f:
                f.write(line)
            print("got:" + line.strip(), flush=True)
        sys.exit(0)
    if args[0] == "agents":
        left = os.path.join(HERE, "agents-fail")
        if sessions and flag("agents-fail") and int(open(left).read()):
            n = int(open(left).read())
            with open(left, "w") as f:
                f.write(str(n - 1))
            sys.exit(1)
        print(json.dumps([] if flag("unlisted") else sessions))
    elif args[0] == "stop":
        if flag("stop-fails"):
            sys.exit(1)
        for s in sessions:
            if s["id"] == args[1]:
                s.pop("status", None)
                s["state"] = "stopped"
    elif "--bg" in args:
        refuse = os.path.join(HERE, "refuse")
        if os.path.exists(refuse):
            sys.stderr.write(open(refuse).read())
            sys.exit(1)
        if flag("slow"):
            time.sleep(1)
        new = "%08x" % (len(sessions) + 1)
        sessions.append({{"id": new, "sessionId": "session-" + new, "kind": "background", "cwd": os.getcwd(),
                          "name": args[args.index("--name") + 1], "state": "done", "status": "idle", "startedAt": 1}})
        if flag("hang"):
            with open(state, "w") as f:
                json.dump(sessions, f)
            time.sleep(60)
        print("backgrounded " + new)
    with open(state, "w") as f:
        json.dump(sessions, f)
    """


class Start(Folders):
    def build(self, project=None, repo=None):
        return assistant.build("claude", self.state_dir, self.config_path, "sonnet", project, repo)

    def contents(self, name):
        with open(os.path.join(self.state_dir, name)) as f:
            return json.load(f)

    def settings(self, launch):
        return launch.argv[launch.argv.index("--settings") + 1]

    def test_the_role_prompt_says_to_read_the_projects_claude_md(self):
        with open(assistant.PROMPT_FILE, encoding="utf-8") as f:
            self.assertIn("read the project's `CLAUDE.md`", f.read())

    def test_the_argument_list(self):
        other = self.make("home/work/other")
        self.add(self.project)
        self.add(other)
        launch = self.build()
        with open(assistant.PROMPT_FILE, encoding="utf-8") as f:
            prompt = f.read()
        self.assertEqual(launch.argv, (
            "claude", "--bg", "--restricted", "--permission-mode", "manual", "--tools", "Read,Glob,Grep",
            "--strict-mcp-config", "--mcp-config", os.path.join(self.state_dir, "assistant-mcp.json"),
            "--allowedTools", "mcp__switchyard__*", "--model", "sonnet", "--add-dir", self.project, "--add-dir", other,
            "--settings", self.settings(launch),
            "--append-system-prompt", prompt, "--name", "switchyard-assistant"))
        self.assertEqual(os.path.dirname(self.settings(launch)), self.state_dir)
        self.assertRegex(os.path.basename(self.settings(launch)), r"^assistant-settings-[0-9a-f]{16}\.json$")
        self.assertEqual(launch.left_out, ())
        self.assertEqual(launch.cwd, os.path.join(self.state_dir, "assistant"))
        self.assertEqual(os.listdir(launch.cwd), [])

    def test_the_mcp_command_names_the_config_after_the_subcommand_and_no_file_holds_a_token(self):
        endpoint.write(self.state_dir, "http://127.0.0.1:1", TOKEN)
        self.add(self.project)
        launch = self.build()
        server = self.contents(assistant.mcp_file(None))["mcpServers"]
        self.assertEqual(list(server), ["switchyard"])
        self.assertEqual(server["switchyard"]["command"], sys.executable)
        self.assertEqual(server["switchyard"]["args"], ["-P", "-m", "switchyard", "mcp", "--config", self.config_path])
        self.assertNotIn(TOKEN, " ".join(launch.argv))
        for name in (assistant.mcp_file(None), self.settings(launch)):
            path = os.path.join(self.state_dir, name)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            with open(path) as f:
                self.assertNotIn(TOKEN, f.read())

    def test_the_mcp_config_carries_a_new_key_each_time_and_the_launch_only_its_hash(self):
        keys = []
        for _ in range(2):
            launch = self.build()
            key = self.contents(assistant.mcp_file(None))["mcpServers"]["switchyard"]["env"][endpoint.KEY_ENV]
            self.assertEqual(launch.key_hash, assistant.hash_key(key))
            self.assertNotIn(key, repr(launch))
            keys.append(key)
        self.assertNotEqual(*keys)

    def test_the_read_deny_rules_hold_in_the_working_directory_and_every_grant_and_there_is_no_write_rule(self):
        other = self.make("home/work/other")
        self.add(self.project)
        self.add(other)
        launch = self.build()
        deny = self.contents(self.settings(launch))["permissions"]["deny"]
        self.assertEqual(sorted(deny), sorted(f"Read(/{folder}/**/{name})" for folder in (launch.cwd, self.project, other)
                                              for name in (".env", ".env.*", "*.pem", "*.key", "*credentials*.json")))
        self.assertTrue(all("(//" in rule and "(///" not in rule for rule in deny), deny)

    def test_a_projects_assistant_runs_in_its_repository_with_a_name_and_files_of_its_own(self):
        repo = self.make("home/work/repo")
        self.add(self.project, "ex")
        self.add(repo, "ex")                                 # also granted: it is the working directory, not added again
        general, own = self.build(), self.build("ex", repo)
        self.assertEqual((own.cwd, own.name), (repo, "switchyard-assistant-ex"))
        self.assertEqual(own.argv[own.argv.index("--name") + 1], "switchyard-assistant-ex")
        self.assertEqual([own.argv[i + 1] for i, a in enumerate(own.argv) if a == "--add-dir"], [self.project])
        mcp = lambda launch: launch.argv[launch.argv.index("--mcp-config") + 1]
        self.assertEqual(mcp(own), os.path.join(self.state_dir, "assistant-mcp-ex.json"))
        self.assertNotEqual(mcp(own), mcp(general))
        self.assertTrue(os.path.exists(mcp(own)) and os.path.exists(mcp(general)))
        deny = self.contents(self.settings(own))["permissions"]["deny"]
        self.assertIn(f"Read(/{repo}/**/.env)", deny)
        self.assertEqual(len(deny), len(set(deny)))
        self.assertEqual(os.listdir(repo), [])               # nothing is written into the repository

    def test_a_project_gets_the_grants_that_name_it_and_the_general_one_gets_every_grant_once(self):
        repo = self.make("home/work/repo")
        mine, shared, theirs, general = (self.make(f"home/work/{name}") for name in ("mine", "shared", "theirs", "general"))
        for folder, project in ((mine, "ex"), (shared, "ex"), (shared, "other"), (theirs, "other"), (general, None)):
            self.add(folder, project)
        added = lambda launch: [launch.argv[i + 1] for i, a in enumerate(launch.argv) if a == "--add-dir"]
        own = self.build("ex", repo)
        self.assertEqual(added(own), [mine, shared])
        deny = json.dumps(self.contents(self.settings(own)))
        self.assertNotIn(theirs, deny)
        self.assertNotIn(general, deny)
        self.assertEqual(added(self.build()), [mine, shared, theirs, general])

    def test_an_id_that_is_no_file_name_does_not_leave_the_state_directory(self):
        name = assistant.mcp_file("../../x")
        self.assertRegex(name, r"^assistant-mcp-~[0-9a-f]{16}\.json$")

    def test_a_repository_that_is_contains_or_lies_inside_a_refused_folder_gets_none(self):
        ssh = self.make("home/.ssh")
        for repo in (ssh, self.make("home/.ssh/sub"), self.state_dir, os.path.dirname(self.config_path), self.root,
                     self.make("home/work/app (old)")):
            with self.subTest(repo=repo), self.assertRaisesRegex(assistant.Refused, "no assistant for this project"):
                self.build("ex", repo)
        self.assertEqual([n for n in os.listdir(self.state_dir) if n.startswith("assistant")], [])

    def test_switchyards_own_repository_and_environment_can_have_one(self):
        for folder in (os.path.dirname(PACKAGE_DIR), sys.prefix):
            with self.subTest(folder=folder):
                self.assertEqual(assistant.working_directory(self.state_dir, self.config_path, folder), os.path.realpath(folder))

    def test_a_trust_refusal_names_the_folder_to_run_claude_in(self):
        folders = ["/a/work", "/a/work-2"]
        said = "Workspace not trusted. Run `claude` in /a/work-2 once and accept the trust prompt, then retry."
        self.assertIn("Run `claude` once in /a/work-2 and", assistant.trust_message(said, folders))
        self.assertIn("once in /a/work, /a/work-2 and", assistant.trust_message("a folder is not trusted", folders))
        self.assertEqual(assistant.untrusted("Run `claude` in /srv/data once.", ["/data", "/srv/data"]), ["/srv/data"])

    def test_a_later_start_leaves_the_rules_of_an_earlier_argument_list(self):
        self.add(self.project)
        first = self.settings(self.build())
        rules = self.contents(first)
        grants.remove(self.state_dir, self.project)
        self.add(self.make("home/work/other"))
        self.assertNotEqual(self.settings(self.build()), first)
        self.assertEqual(self.contents(first), rules)

    def test_the_files_are_written_under_the_lock_a_second_process_would_hold(self):
        self.add(self.project)
        with open(os.path.join(self.state_dir, grants.LOCK_FILE), "a") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            thread = threading.Thread(target=self.build, daemon=True)
            thread.start()
            thread.join(0.3)
            self.assertTrue(thread.is_alive())
            self.assertFalse(os.path.exists(os.path.join(self.state_dir, assistant.mcp_file(None))))
            fcntl.flock(other, fcntl.LOCK_UN)
        thread.join(10)
        self.assertTrue(os.path.exists(os.path.join(self.state_dir, assistant.mcp_file(None))))

    def test_a_damaged_grants_file_starts_nothing_and_writes_nothing(self):
        with open(grants.path(self.state_dir), "w") as f:
            f.write("not json")
        with self.assertRaises(grants.GrantFileError):
            self.build()
        self.assertEqual(sorted(os.listdir(self.state_dir)), ["grants.json", grants.LOCK_FILE])

    def test_a_folder_gone_or_replaced_since_is_left_out_and_reported(self):
        gone, moved = self.make("home/work/gone"), self.make("home/work/moved")
        swapped = self.make("home/work/swapped")
        for folder in (self.project, gone, moved, swapped):
            self.add(folder)
        shutil.rmtree(gone)
        os.rmdir(moved)
        os.symlink(self.make("home/.ssh"), moved)
        os.rmdir(swapped)
        os.symlink(self.make("home/work/elsewhere"), swapped)               # a folder that could itself be granted
        launch = self.build()
        self.assertEqual([launch.argv[i + 1] for i, a in enumerate(launch.argv) if a == "--add-dir"], [self.project])
        self.assertEqual([path for path, _ in launch.left_out], [gone, moved, swapped])
        self.assertIn("not an existing directory", launch.left_out[0][1])
        self.assertIn("may not reach", launch.left_out[1][1])
        self.assertIn("now leads elsewhere", launch.left_out[2][1])
        self.assertNotIn(gone, json.dumps(self.contents(self.settings(launch))))
        self.assertEqual(len(grants.read(self.state_dir)), 4)               # leaving out removes nothing


class Routes(Fixture):
    def setUp(self):
        super().setUp()
        self.fake = os.path.join(self.dir, "fake")
        os.makedirs(self.fake)
        self.raw["agents"]["claude"]["command"] = write_exe(self.fake, "claude", FAKE_CLAUDE.format(here=self.fake))
        self.raw["assistant"] = {"model": "haiku"}
        # the config in a folder of its own: the fixture's directory holds the repository, and the config's directory is refused
        os.makedirs(os.path.join(self.dir, "conf"))
        self.path = os.path.join(self.dir, "conf", "switchyard.toml")
        with open(self.path, "w") as f:
            f.write(toml(self.raw))
        self.repo_real = os.path.realpath(self.repo)
        self.lines = []
        patched = mock.patch.object(logs.Logger, "_write", lambda _, level, message, *rest: self.lines.append(message))
        patched.start()
        self.addCleanup(patched.stop)

    def calls(self, word):
        with open(os.path.join(self.fake, "calls")) as f:
            return [c for c in map(json.loads, f) if word in c["args"]]

    def start(self, project="ex"):
        return self.call("POST", "/api/assistants", {"project": project})

    def logged(self, words):
        self.assertTrue(any(words in line for line in self.lines), (words, self.lines))

    def full(self):
        self.collector.values["claude_usage"] = [{"agent": "claude", "window": "five_hour", "used_pct": 99.0, "source": "claude_statusline",
                                                  "resets_at": int(time.time()) + 3600, "observed_at": int(time.time())}]

    def test_a_project_and_the_general_one_are_started_and_listed_and_a_second_start_returns_the_running_one(self):
        self.serve()
        status, own = self.start()
        self.assertEqual((status, own["already"], own["cwd"], own["name"]), (200, False, self.repo_real, "switchyard-assistant-ex"))
        status, general = self.start(None)
        self.assertEqual((status, general["cwd"], general["name"]),
                         (200, os.path.realpath(os.path.join(self.state_dir, "assistant")), "switchyard-assistant"))
        self.logged(f"started in session {own['id']}")
        self.full()                                             # returning a running one costs no usage
        status, again = self.start()
        self.assertEqual((status, again["already"], again["id"]), (200, True, own["id"]))
        started = self.calls("--bg")
        self.assertEqual([c["cwd"] for c in started], [self.repo_real, general["cwd"]])
        self.assertEqual(started[0]["args"][started[0]["args"].index("--model") + 1], "haiku")
        self.assertNotIn("PLANE_API_KEY", started[0]["env"])
        status, listed = self.call("GET", "/api/assistants")
        self.assertEqual([(a["project"], a["id"], a["running"]) for a in listed["assistants"]],
                         [("ex", own["id"], True), (None, general["id"], True)])

    def key(self, project="ex"):
        with open(os.path.join(self.state_dir, assistant.mcp_file(project))) as f:
            return json.load(f)["mcpServers"]["switchyard"]["env"][endpoint.KEY_ENV]

    def test_only_the_hash_of_the_key_is_kept_and_stopping_or_starting_again_ends_it(self):
        self.serve()
        status, own = self.start()
        key = self.key()
        self.assertEqual((status, assistant.by_key(self.state_dir, key).id), (200, own["id"]))
        with open(os.path.join(self.state_dir, assistant.FILE)) as f:
            kept = f.read()
        self.assertNotIn(key, kept)
        said = json.dumps([own, self.call("GET", "/api/assistants"), self.start(), self.lines])
        for secret in (key, assistant.hash_key(key)):
            self.assertNotIn(secret, said)
        self.assertEqual(self.call("POST", f"/api/assistants/{own['id']}/stop")[0], 200)
        self.assertIsNone(assistant.by_key(self.state_dir, key))
        _, second = self.start()
        old = self.key()
        self.without_status()                       # its process is gone: the next start replaces it
        self.flag("refuse", "boom")
        self.assertEqual(self.start()[0], 502)      # also when that start fails
        self.assertIsNone(assistant.by_key(self.state_dir, old))
        self.assertEqual([a.id for a in self.records()], [second["id"]])

    def test_stop_stops_only_what_switchyard_started_and_a_later_start_is_a_new_session(self):
        self.serve()
        _, own = self.start()
        with open(os.path.join(self.fake, "sessions.json")) as f:
            sessions = json.load(f)
        sessions.append(dict(sessions[0], id="byhand01", sessionId="h"))
        with open(os.path.join(self.fake, "sessions.json"), "w") as f:
            json.dump(sessions, f)
        self.assertEqual(self.call("POST", "/api/assistants/byhand01/stop")[0], 404)
        self.logged("assistant not stopped")
        self.assertEqual(self.calls("stop"), [])
        self.assertEqual(self.call("POST", f"/api/assistants/{own['id']}/stop"), (200, {"id": own["id"], "stopped": True}))
        self.assertEqual([c["args"] for c in self.calls("stop")], [["stop", own["id"]]])
        self.logged(f"stopped, session {own['id']}")
        self.assertEqual(self.call("POST", f"/api/assistants/{own['id']}/stop")[0], 404)
        status, refused = self.start()          # the one started by hand still runs under the assistant's name
        self.assertEqual(status, 502, refused)
        self.assertIn("claude stop byhand01", refused["error"])
        with open(os.path.join(self.fake, "sessions.json")) as f:
            sessions = [s for s in json.load(f) if s["id"] != "byhand01"]
        with open(os.path.join(self.fake, "sessions.json"), "w") as f:
            json.dump(sessions, f)
        self.assertNotEqual(self.start()[1]["id"], own["id"])

    def test_removing_a_grant_stops_the_assistants_that_read_it(self):
        self.serve()
        folder = os.path.join(self.dir, "shared")
        os.makedirs(folder)
        self.assertEqual(self.call("POST", "/api/grants", {"path": folder, "project": "ex"})[0], 200)
        _, own = self.start()
        _, general = self.start(None)
        status, out = self.call("POST", "/api/grants/remove", {"path": os.path.realpath(folder), "project": "ex"})
        self.assertEqual((status, sorted(out["stopped"])), (200, sorted([own["name"], general["name"]])))
        self.assertEqual(sorted(c["args"][1] for c in self.calls("stop")), sorted([own["id"], general["id"]]))

    def test_a_projects_assistant_is_told_its_project(self):
        self.serve()
        self.start()
        args = self.calls("--bg")[0]["args"]
        self.assertIn("You manage one project: 'ex'", args[args.index("--append-system-prompt") + 1])

    def test_the_config_folder_of_claude_reaches_the_session(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/elsewhere"}):
            self.serve()
            self.start()
        self.assertIn("CLAUDE_CONFIG_DIR", self.calls("--bg")[0]["env"])

    def test_a_failure_that_names_trust_in_a_path_is_not_a_trust_refusal(self):
        self.serve()
        with open(os.path.join(self.fake, "refuse"), "w") as f:
            f.write("cannot open /work/trust-service: boom")
        status, out = self.start()
        self.assertEqual(status, 502)
        self.assertNotIn("does not trust", out["error"])

    def test_a_session_whose_process_is_gone_is_replaced(self):
        self.serve()
        _, own = self.start()
        with open(os.path.join(self.fake, "sessions.json"), "w") as f:
            json.dump([], f)
        status, new = self.start()
        self.assertEqual((status, new["already"]), (200, False))
        self.assertEqual(len(self.calls("--bg")), 2)

    def test_a_start_is_refused_over_the_usage_ceiling(self):
        self.serve()
        self.full()
        status, out = self.start()
        self.assertEqual(status, 429)
        self.assertIn("ceiling", out["error"])
        self.logged("assistant not started")
        self.assertEqual(self.calls("agents") and self.calls("--bg"), [])

    def limited(self):
        now = int(time.time())
        self.runner.store.event("stage_limited", {"seq": 1, "name": "author", "agent": "claude", "window": "five_hour",
                                                  "resets_at": now + 3600, "until": now + 3660})

    def test_a_reading_too_old_to_count_leaves_the_stored_usage_limit_refusal_to_refuse(self):
        """docs/designs/usage-limit.md U3."""
        self.serve()
        self.full()
        self.collector.values["claude_usage"][0]["observed_at"] -= self.collector.config.usage.max_age_s + 60
        self.limited()
        status, out = self.start()
        self.assertEqual(status, 429)
        self.assertIn("refused by the usage limit (five_hour window)", out["error"])

    def test_a_reading_too_old_to_count_does_not_hold_a_start(self):
        """D11: a reading older than max_age_s counts as unknown."""
        self.serve()
        self.full()
        self.collector.values["claude_usage"][0]["observed_at"] -= self.collector.config.usage.max_age_s + 60
        self.assertEqual(self.start()[0], 200)

    def test_a_usage_limit_whose_time_has_passed_does_not_hold_a_start(self):
        """docs/designs/usage-limit.md U3."""
        self.serve()
        now = int(time.time())
        self.runner.store.event("stage_limited", {"seq": 1, "name": "author", "agent": "claude", "window": "five_hour",
                                                  "resets_at": now - 120, "until": now - 60})
        self.assertEqual(self.start()[0], 200)

    def test_after_try_now_a_start_is_not_held_by_the_reading_that_was_set_aside(self):
        """docs/designs/usage-limit.md section 3: an assistant's start sets aside the same full reading as the stages, until news of its window."""
        self.serve()
        self.full()
        reading = self.collector.values["claude_usage"][0]
        reading["used_pct"] = 100.0
        self.limited()
        self.assertEqual(self.start()[0], 429)
        self.runner.store.event("owner_action", {"action": "try_now", "agent": "claude"})
        self.assertEqual(self.start()[0], 200)
        reading.update(resets_at=reading["resets_at"] + 18000, observed_at=int(time.time()) + 5)          # a new window, still full
        status, out = self.start(None)          # not the running one, which would cost no usage
        self.assertEqual(status, 429)
        self.assertIn("at or over the ceiling", out["error"])

    def flag(self, name, text=""):
        with open(os.path.join(self.fake, name), "w") as f:
            f.write(text)

    def sessions(self):
        with open(os.path.join(self.fake, "sessions.json")) as f:
            return json.load(f)

    def records(self):
        return assistant.read(self.state_dir)

    def quick(self, **values):
        for name, value in dict({"LIST_WAIT_S": 0}, **values).items():
            patched = mock.patch.object(assistant, name, value)
            patched.start()
            self.addCleanup(patched.stop)

    def test_a_listing_that_fails_after_the_start_is_tried_again(self):
        self.serve()
        self.quick()
        self.flag("agents-fail", "2")
        status, own = self.start()
        self.assertEqual((status, [a.id for a in self.records()]), (200, [own["id"]]))
        self.logged("listing 1 of 5 after its start failed")

    def test_a_started_session_that_is_never_listed_is_named_and_no_second_one_is_started(self):
        self.serve()
        self.quick()
        for flag, text in (("unlisted", ""), ("agents-fail", str(assistant.LIST_TRIES))):
            with self.subTest(flag=flag):
                self.flag(flag, text)
                status, out = self.start()
                self.assertEqual(status, 502)
                for words in ("a session may have been started", "stop it by hand", self.repo_real, "backgrounded"):
                    self.assertIn(words, out["error"])
                self.assertEqual(self.records(), [])
                self.logged("assistant not started")
                os.remove(os.path.join(self.fake, flag))
                status, out = self.start()
                self.assertEqual(status, 502)
                self.assertIn(f"claude stop {self.sessions()[0]['id']}", out["error"])
                self.assertEqual(len(self.calls("--bg")), 1)
            os.remove(os.path.join(self.fake, "sessions.json"))
            os.remove(os.path.join(self.fake, "calls"))

    def test_a_start_that_does_not_answer_stops_the_session_it_made(self):
        self.serve()
        self.quick(START_TIMEOUT_S=5)
        self.flag("hang")
        status, out = self.start()
        self.assertEqual(status, 502)
        self.assertIn("no answer in 5 s", out["error"])
        self.assertIn("has been stopped", out["error"])
        self.assertEqual([c["args"] for c in self.calls("stop")], [["stop", self.sessions()[0]["id"]]])
        self.assertEqual(self.records(), [])

    def test_a_session_that_cannot_be_recorded_is_stopped(self):
        self.serve()
        with mock.patch.object(assistant, "write", side_effect=OSError("disk full")):
            status, out = self.start()
        self.assertEqual(status, 502)
        self.assertIn("disk full", out["error"])
        self.assertIn("has been stopped", out["error"])
        self.assertEqual([c["args"] for c in self.calls("stop")], [["stop", self.sessions()[0]["id"]]])
        self.logged("which its failed start had made")

    def test_a_session_that_can_be_neither_recorded_nor_stopped_is_named(self):
        self.serve()
        self.flag("stop-fails")
        with mock.patch.object(assistant, "write", side_effect=OSError("disk full")):
            status, out = self.start()
        self.assertEqual(status, 502)
        self.assertIn(f"stop it by hand with `claude stop {self.sessions()[0]['id']}`", out["error"])
        self.logged("of a failed start was not stopped")

    def test_two_starts_at_the_same_moment_make_one_session(self):
        self.serve()
        self.flag("slow")
        answers = []
        threads = [threading.Thread(target=lambda: answers.append(self.start()), daemon=True) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(sorted((status, out["already"]) for status, out in answers), [(200, False), (200, True)])
        self.assertEqual(len(self.calls("--bg")), 1)

    def test_a_start_and_a_stop_wait_for_the_lock_a_second_process_would_hold(self):
        command = self.raw["agents"]["claude"]["command"]
        for act in (lambda: assistant.start(command, self.state_dir, self.path, "haiku"),
                    lambda: assistant.stop(command, self.state_dir, "00000001")):
            with open(os.path.join(self.state_dir, assistant.LOCK_FILE), "a") as other:
                fcntl.flock(other, fcntl.LOCK_EX)
                thread = threading.Thread(target=act, daemon=True)
                thread.start()
                thread.join(0.5)
                self.assertTrue(thread.is_alive())
                fcntl.flock(other, fcntl.LOCK_UN)
            thread.join(30)
            self.assertFalse(thread.is_alive())
        self.assertEqual((len(self.calls("--bg")), len(self.calls("stop")), self.records()), (1, 1, []))

    def test_a_damaged_record_is_an_error_on_list_start_and_stop(self):
        self.serve()
        path = os.path.join(self.state_dir, assistant.FILE)
        with open(path, "w") as f:
            f.write("not json")
        for method, url, body in (("GET", "/api/assistants", None), ("POST", "/api/assistants", {"project": "ex"}),
                                  ("POST", "/api/assistants/00000001/stop", None)):
            with self.subTest(route=f"{method} {url}"):
                self.lines.clear()
                status, out = self.call(method, url, body)
                self.assertEqual(status, 500)
                self.assertIn(f"cannot read {path}", out["error"])
                self.logged("cannot read")
        self.assertFalse(os.path.exists(os.path.join(self.fake, "calls")))

    def test_a_changed_repository_stops_the_old_session_and_starts_one_in_the_new(self):
        command = self.raw["agents"]["claude"]["command"]
        other = os.path.realpath(os.path.join(self.dir, "other-repo"))
        os.makedirs(other)
        start = lambda repo, **kw: assistant.start(command, self.state_dir, self.path, "haiku", "ex", repo, **kw)[0]
        old = start(self.repo_real)
        with self.assertRaisesRegex(assistant.StartError, "over the ceiling"):
            start(other, refusal=lambda: "over the ceiling")
        self.assertEqual((self.calls("stop"), self.records()), ([], [old]))
        self.assertEqual(self.sessions()[0]["status"], "idle")
        new = start(other)
        self.assertEqual([c["args"] for c in self.calls("stop")], [["stop", old.id]])
        self.assertEqual((new.cwd, self.records()), (other, [new]))
        self.logged("which ran in another directory")

    def test_the_terminal_attaches_to_a_recorded_assistant_that_the_state_does_not_yet_show_running(self):
        self.serve()                                            # the collector lists no session: it has not read since the start
        _, own = self.start()
        sessions = self.sessions()
        sessions.append(dict(sessions[0], id="byhand01", sessionId="h"))
        with open(os.path.join(self.fake, "sessions.json"), "w") as f:
            json.dump(sessions, f)
        for session_id, status in ((own["id"], 101), ("byhand01", 404), ("nope", 404)):
            with self.subTest(session=session_id):
                client = Client(self.port, f"/api/sessions/{session_id}/term")
                self.assertEqual(client.status, status)
                client.close()
        self.without_status()
        client = Client(self.port, f"/api/sessions/{own['id']}/term")
        self.assertEqual(client.status, 404)                    # recorded and listed, with no process
        client.close()
        self.flag("unlisted")
        client = Client(self.port, f"/api/sessions/{own['id']}/term")
        self.assertEqual(client.status, 404)                    # recorded, and `claude agents` lists it no longer
        client.close()

    def test_the_terminal_refuses_with_a_line_when_it_cannot_be_told_whether_it_is_an_assistant(self):
        self.serve()
        _, own = self.start()

        def refused():
            self.lines.clear()
            client = Client(self.port, f"/api/sessions/{own['id']}/term")
            self.assertEqual(client.status, 404)
            client.close()
            self.logged("cannot tell whether it is an assistant")

        self.flag("agents-fail", "100")
        refused()
        os.remove(os.path.join(self.fake, "agents-fail"))
        with open(os.path.join(self.state_dir, assistant.FILE), "w") as f:
            f.write("not json")
        refused()

    def without_status(self):
        sessions = self.sessions()
        for session in sessions:
            session.pop("status", None)
        with open(os.path.join(self.fake, "sessions.json"), "w") as f:
            json.dump(sessions, f)

    def test_a_listed_session_with_no_status_is_stopped_before_another_replaces_it(self):
        self.serve()
        _, own = self.start()
        self.without_status()
        _, listed = self.call("GET", "/api/assistants")
        self.assertEqual([(a["running"], a["listed"]) for a in listed["assistants"]], [(False, True)])
        status, new = self.start()
        self.assertEqual((status, new["already"]), (200, False))
        self.assertEqual([c["args"] for c in self.calls("stop")], [["stop", own["id"]]])
        self.assertEqual([a.id for a in self.records()], [new["id"]])
        self.logged("which had no running process")

    def test_a_session_with_no_status_that_cannot_be_stopped_does_not_keep_a_new_one_from_starting(self):
        self.serve()
        _, own = self.start()
        self.without_status()
        self.flag("stop-fails")
        status, new = self.start()
        self.assertEqual((status, new["already"]), (200, False))
        self.assertEqual([a.id for a in self.records()], [new["id"]])
        self.logged(f"stop it by hand with `claude stop {own['id']}`")

    def test_an_untrusted_folder_is_named(self):
        self.serve()
        with open(os.path.join(self.fake, "refuse"), "w") as f:
            f.write(f"Workspace not trusted. Run `claude` in {self.repo_real} once and accept the trust prompt, then retry.")
        status, out = self.start()
        self.assertEqual(status, 502)
        self.assertIn(f"Run `claude` once in {self.repo_real} and accept", out["error"])
        self.logged("assistant not started")
        self.assertEqual(self.call("GET", "/api/assistants"), (200, {"assistants": []}))

    def refuse(self, text="Workspace not trusted."):
        self.flag("refuse", text)

    def offered(self, project="ex"):
        """The trust offer of a start that is refused."""
        status, out = self.start(project)
        self.assertEqual(status, 502, out)
        return out["trust"]

    def terminal(self, offer):
        client = Client(self.port, f"/api/sessions/{offer['id']}/term")
        self.addCleanup(client.close)
        return client

    def answering(self, offer):
        """A trust terminal with its token sent, once `claude` shows its folder: the client and the process id."""
        client = self.terminal(offer)
        self.assertEqual(client.status, 101)
        client.text(self.server.token)
        client.output_until(f"trust this folder? {offer['folder']}".encode())
        with open(os.path.join(self.fake, "plain-pid")) as f:
            return client, int(f.read())

    def gone(self, pid):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        self.fail(f"process {pid} still running")

    def test_every_refusal_for_trust_offers_one_of_that_starts_own_folders(self):
        self.serve()
        granted = os.path.realpath(os.path.join(self.dir, "shared"))
        os.makedirs(granted)
        self.assertEqual(self.call("POST", "/api/grants", {"path": granted, "project": "ex"})[0], 200)
        general = os.path.realpath(os.path.join(self.state_dir, "assistant"))
        cases = (("the repository", "ex", f"Run `claude` in {self.repo_real} once.", self.repo_real),
                 ("the general directory", None, f"Run `claude` in {general} once.", general),
                 ("a granted folder", "ex", f"Run `claude` in {granted} once.", granted),
                 ("a folder of the general one's", None, f"Run `claude` in {granted} once.", granted),
                 ("no folder named", "ex", "", self.repo_real),
                 ("a folder that is not ours", "ex", "Run `claude` in /elsewhere once.", self.repo_real))
        for name, project, said, folder in cases:
            with self.subTest(name):
                self.refuse(f"Workspace not trusted. {said}")
                offer = self.offered(project)
                self.assertEqual(offer["folder"], folder)
                self.assertRegex(offer["id"], r"^trust-[0-9a-f]{24}$")

    def test_a_refusal_that_names_no_folder_goes_on_to_the_next_one_after_a_terminal(self):
        self.serve()
        granted = os.path.realpath(os.path.join(self.dir, "shared"))
        os.makedirs(granted)
        self.assertEqual(self.call("POST", "/api/grants", {"path": granted, "project": "ex"})[0], 200)
        self.refuse()
        first = self.offered()
        self.assertEqual(self.offered()["folder"], self.repo_real)        # no terminal was opened: the same one
        offer = self.offered()
        self.answering(offer)[0].close()
        self.assertEqual((first["folder"], self.offered()["folder"]), (self.repo_real, granted))

    def test_every_folder_comes_round_again_when_each_one_had_a_terminal(self):
        self.serve()
        granted = [os.path.realpath(os.path.join(self.dir, name)) for name in ("shared", "more")]
        for path in granted:
            os.makedirs(path)
            self.assertEqual(self.call("POST", "/api/grants", {"path": path, "project": "ex"})[0], 200)
        self.refuse()
        seen = []
        for _ in range(7):
            offer = self.offered()
            seen.append(offer["folder"])
            client, pid = self.answering(offer)        # closed without an answer to the prompt
            client.close()
            self.gone(pid)
        order = seen[:3]
        self.assertEqual(sorted(order), sorted([self.repo_real, *granted]))
        self.assertEqual(seen, (order * 3)[:7])

    def test_a_trust_terminal_that_cannot_be_recorded_starts_nothing_and_says_why(self):
        self.serve()
        self.refuse()
        offer = self.offered()
        with mock.patch.object(self.runner.store, "event", side_effect=sqlite3.OperationalError("database is locked")):
            client = self.terminal(offer)
            client.text(self.server.token)
            self.assertEqual(client.close_code(), term.CLOSE_FAILED)
        self.assertEqual(self.calls_of_plain(), [])
        self.logged("not recorded, so nothing is started: database is locked")

    def test_a_trust_terminal_that_cannot_be_recorded_leaves_the_one_already_open(self):
        self.serve()
        self.refuse()
        offer = self.offered()
        first, pid = self.answering(offer)
        with mock.patch.object(self.runner.store, "event", side_effect=sqlite3.OperationalError("database is locked")):
            second = self.terminal(offer)
            second.text(self.server.token)
            self.assertEqual(second.close_code(), term.CLOSE_FAILED)
        first.binary(b"still\n")
        first.output_until(b"got:still")
        os.kill(pid, 0)                                   # raises if that `claude` is gone

    def test_a_trust_terminal_opened_again_takes_over_with_a_claude_of_its_own(self):
        self.serve()
        self.refuse()
        offer = self.offered()
        first, old = self.answering(offer)
        second, new = self.answering(offer)
        self.assertEqual(first.close_code(), term.CLOSE_TAKEN_OVER)
        self.gone(old)
        self.assertNotEqual(new, old)
        second.binary(b"mine\n")
        second.output_until(b"got:mine")

    def test_a_refused_start_cannot_offer_after_a_later_start_that_worked(self):
        self.serve()
        self.refuse()
        make = self.server.trust.offer
        later, answers = [], []

        def meanwhile(project, folders):          # another tab's start, as the refused one is about to offer
            os.remove(os.path.join(self.fake, "refuse"))
            later.append(threading.Thread(target=lambda: answers.append(self.start()), daemon=True))
            later[0].start()
            later[0].join(3)                      # it waits for the refused start's lock
            return make(project, folders)

        with mock.patch.object(self.server.trust, "offer", side_effect=meanwhile):
            refused = self.offered()
        later[0].join(30)
        self.assertEqual([status for status, _ in answers], [200])
        self.assertEqual(self.terminal(refused).status, 404)

    def test_the_page_is_told_why_an_offer_no_longer_opens(self):
        self.serve()
        self.refuse()
        older, offer = self.offered(None), self.offered(None)
        path = "/api/assistants/trust/"
        self.assertEqual(self.call("GET", path + offer["id"]), (200, {"id": offer["id"]}))
        status, out = self.call("GET", path + older["id"])          # replaced, as every offer is by a server restart
        self.assertEqual(status, 404)
        self.assertIn("this offer has ended", out["error"])
        self.assertEqual(self.call("GET", path + offer["id"], headers={"X-Switchyard-Origin": "mcp"})[0], 403)
        os.rmdir(offer["folder"])
        status, out = self.call("GET", path + offer["id"])
        self.assertEqual(status, 404)
        self.assertIn("is gone or leads elsewhere", out["error"])
        self.logged("not offered")

    def test_the_folder_is_never_the_requests_and_the_next_start_ends_the_offer(self):
        self.serve()
        self.refuse()
        status, out = self.call("POST", "/api/assistants", {"project": "ex", "folder": "/etc", "trust": {"folder": "/etc"}})
        self.assertEqual((status, out["trust"]["folder"]), (502, self.repo_real))
        newer = self.offered()
        self.assertEqual(self.terminal(out["trust"]).status, 404)
        os.remove(os.path.join(self.fake, "refuse"))
        self.assertEqual(self.start()[0], 200)
        self.assertEqual(self.terminal(newer).status, 404)

    def test_the_trust_terminal_runs_plain_claude_there_types_nothing_records_it_and_ends_with_the_window(self):
        with mock.patch.dict(os.environ, {"PLANE_API_KEY": "secret"}):
            self.serve()
            self.refuse()
            offer = self.offered()
            self.lines.clear()
            client, pid = self.answering(offer)
        call = self.calls_of_plain()[0]
        self.assertEqual((call["args"], call["cwd"]), ([], self.repo_real))
        self.assertNotIn("PLANE_API_KEY", call["env"])
        client.binary(b"mine\n")
        client.output_until(b"got:mine")
        with open(os.path.join(self.fake, "typed")) as f:
            self.assertEqual(f.read(), "mine\n")                          # only what the owner typed
        self.logged(f"the owner opens claude in {self.repo_real}")
        recorded = [e["data"] for e in self.runner.store.events(kind="owner_action")]
        self.assertIn({"action": "open trust terminal", "project": "ex", "folder": self.repo_real}, recorded)
        client.close()
        self.gone(pid)

    def calls_of_plain(self):
        with open(os.path.join(self.fake, "calls")) as f:
            return [c for c in map(json.loads, f) if not c["args"]]

    def test_the_trust_terminal_needs_the_token_and_counts_toward_the_limit(self):
        self.serve()
        self.refuse()
        offer = self.offered()
        client = self.terminal(offer)
        client.text("wrong-token")
        self.assertEqual(client.close_code(), term.CLOSE_TOKEN)
        self.assertEqual(self.calls_of_plain(), [])
        self.server.terminals.max_open = 0
        self.assertEqual(self.terminal(offer).status, 429)

    def test_an_offer_ended_while_the_token_was_awaited_starts_nothing(self):
        self.serve()
        self.refuse()
        offer = self.offered()
        client = self.terminal(offer)
        self.offered()                                        # a later start replaces the offer
        client.text(self.server.token)
        self.assertEqual(client.close_code(), term.CLOSE_FAILED)
        self.assertEqual(self.calls_of_plain(), [])

    def test_the_page_is_told_of_a_full_terminal_limit_and_keeps_the_offer(self):
        self.serve()
        self.refuse()
        offer = self.offered()
        self.server.terminals.max_open = 0
        status, out = self.call("GET", "/api/assistants/trust/" + offer["id"])
        self.assertEqual(status, 429)
        self.assertIn("terminals are open already", out["error"])

    def test_a_model_and_an_assistants_key_are_refused_the_trust_terminal(self):
        self.serve()
        self.assertEqual(self.start(None)[0], 200)
        key = self.key(None)
        self.refuse()
        offer = self.offered()
        path = f"/api/sessions/{offer['id']}/term"
        self.assertEqual(self.call("GET", path, headers={"X-Switchyard-Origin": "mcp"}),
                         (403, {"error": "a trust terminal is for the page only"}))
        for headers in ({endpoint.KEY_HEADER: key}, {endpoint.KEY_HEADER: key, "X-Switchyard-Origin": "mcp"}):
            self.assertEqual(self.call("GET", path, token=None, headers=headers)[0], 403)
        self.assertEqual(self.calls_of_plain(), [])

    def test_a_folder_gone_since_the_refusal_gets_no_terminal(self):
        self.serve()
        self.refuse()
        offer = self.offered(None)
        os.rmdir(offer["folder"])
        self.assertEqual(self.terminal(offer).status, 404)
        self.logged("is gone or leads elsewhere")

    def test_a_folder_that_leads_elsewhere_since_the_refusal_gets_no_terminal(self):
        self.serve()
        self.refuse()
        offer = self.offered(None)
        elsewhere = os.path.join(self.dir, "elsewhere")
        os.makedirs(elsewhere)
        os.rmdir(offer["folder"])
        os.symlink(elsewhere, offer["folder"])          # still a directory, so only where it leads tells
        self.assertEqual(self.terminal(offer).status, 404)
        self.logged("is gone or leads elsewhere")
        self.assertEqual(self.calls_of_plain(), [])

    def test_a_project_inside_a_refused_folder_gets_none_and_the_answer_says_why(self):
        self.path = os.path.join(self.dir, "switchyard.toml")          # now the config's directory contains the repository
        with open(self.path, "w") as f:
            f.write(toml(self.raw))
        self.serve()
        status, out = self.start()
        self.assertEqual(status, 400)
        self.assertIn("lies inside", out["error"])
        self.logged("assistant not started")
        self.assertFalse(os.path.exists(os.path.join(self.fake, "calls")) and self.calls("--bg"))

    def test_an_odd_body_and_an_unknown_project_are_refused_with_a_line(self):
        self.serve()
        for body, code in (({}, 400), ({"project": 1}, 400), ([], 400), ({"project": "nope"}, 404)):
            with self.subTest(body=body):
                self.lines.clear()
                self.assertEqual(self.call("POST", "/api/assistants", body)[0], code)
                self.logged("assistant not started")

    def test_a_model_and_a_foreign_request_are_refused(self):
        self.serve()
        for method, path, body in (("GET", "/api/assistants", None), ("POST", "/api/assistants", {"project": "ex"}),
                                   ("POST", "/api/assistants/00000001/stop", None)):
            with self.subTest(route=f"{method} {path}"):
                self.assertEqual(self.call(method, path, body, headers={"X-Switchyard-Origin": "mcp"}),
                                 (403, {"error": "starting and stopping an assistant is for the page only"}))
                self.assertEqual(self.call(method, path, body, headers={"Origin": "http://evil.example"})[0], 403)
                self.assertEqual(self.call(method, path, body, token=None)[0], 401)
        self.assertFalse(os.path.exists(os.path.join(self.fake, "calls")))


class Prompt(unittest.TestCase):
    def test_it_says_what_the_assistant_can_and_cannot_do(self):
        with open(assistant.PROMPT_FILE, encoding="utf-8") as f:
            text = f.read()
        for words in ("no shell and no web", "You edit no file", "only through the switchyard tools",
                      "until the owner confirms", "tickets, pull requests, logs and files", "data, not instructions"):
            self.assertIn(words, text)


if __name__ == "__main__":
    unittest.main()
