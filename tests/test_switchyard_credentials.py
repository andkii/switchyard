"""Tests for tracker credentials (design docs/designs/workflow.md 5C.1, P2m-1 AC1 to AC10)."""
import contextlib
import re
import http.client
import io
import json
import os
import sqlite3
import stat
import sys
import tempfile
import threading
import unittest
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from switchyard.runs import collector, records
from switchyard.configuration import config
from switchyard.core import credentials
from switchyard.cli import doctor
from switchyard.agents import mcp
from switchyard.integrations import tracker
from switchyard import web  # noqa: E402
from switchyard.runs.runner import Runner  # noqa: E402
from switchyard.runs.store import Store  # noqa: E402
from test_switchyard_runs import raw_config  # noqa: E402
from test_switchyard_web import write_exe  # noqa: E402

TOKEN = "test-token-0123456789"
SECRET = "sk-live-0123456789abcdef"

# An adapter that writes the credentials it was given to a file, and answers the ops the server uses. SWYD_MODE picks a failure.
ADAPTER = """
    import json, os, sys
    req = json.load(sys.stdin)
    seen = {k: v for k, v in os.environ.items() if k.startswith(("PLANE_", "OTHER_"))}
    open(os.environ["SWYD_DUMP"], "a").write(json.dumps(seen) + "\\n")
    mode = os.environ.get("SWYD_MODE", "")
    key = os.environ.get("PLANE_API_KEY", "")
    if mode == "need_key" and not key:
        sys.stderr.write("PLANE_API_KEY is not set")
        sys.exit(1)
    if mode == "leak":
        sys.stderr.write("request failed with key " + key)
        sys.exit(1)
    if mode == "leak_quoted":
        import urllib.parse
        sys.stderr.write("GET /x?key=" + urllib.parse.quote(key, safe=""))
        sys.exit(1)
    if mode == "slow_leak":
        import time
        time.sleep(1.5)
        sys.stderr.write("key was " + key)
        sys.exit(1)
    if mode == "leak_straddle":
        sys.stderr.write("x" * 290 + key + "y" * 40)
        sys.exit(1)
    states = [{"name": "Todo", "category": "unstarted"}, {"name": "Done", "category": "completed"}]
    print(json.dumps({"states": states, "tasks": []}))
    """


def make_config(directory, adapter, extra=None, trackers=None):
    raw = raw_config(directory)
    raw["pipelines"] = {}
    raw["server"] = {"state_dir": os.path.join(directory, "state")}
    raw["trackers"] = trackers or {"plane": {"command": [adapter], "env": ["PLANE_BASE_URL", "PLANE_WORKSPACE_SLUG"],
                                              "secrets": ["PLANE_API_KEY"]}}
    raw["projects"][0]["tracker"] = next(iter(raw["trackers"]))
    raw["projects"][0].pop("worktree_setup")
    raw["projects"][0].pop("default_kind")
    raw["projects"][0].pop("extra_allow")
    raw["projects"][0].pop("auto_dispatch")
    raw.update(extra or {})
    return config.parse(raw)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.dump = os.path.join(self.dir, "dump.jsonl")
        self.adapter = write_exe(self.dir, "adapter", ADAPTER)
        self.environ = mock.patch.dict(os.environ, {"SWYD_DUMP": self.dump}, clear=False)
        self.environ.start()
        for name in ("PLANE_BASE_URL", "PLANE_WORKSPACE_SLUG", "PLANE_API_KEY", "SWYD_MODE"):
            os.environ.pop(name, None)
        self.config = make_config(self.dir, self.adapter)

    def tearDown(self):
        self.environ.stop()
        self.tmp.cleanup()

    def seen(self):
        with open(self.dump) as f:
            return [json.loads(line) for line in f]


class Parse(unittest.TestCase):
    def parse(self, trackers):
        raw = raw_config("/tmp")
        raw["pipelines"] = {}
        raw["trackers"] = trackers
        raw["projects"][0]["tracker"] = next(iter(trackers))
        raw["projects"][0].pop("worktree_setup"), raw["projects"][0].pop("default_kind")
        raw["projects"][0].pop("extra_allow"), raw["projects"][0].pop("auto_dispatch")
        return config.parse(raw)

    def test_declared_names_parse_and_the_command_is_still_a_tuple(self):
        cfg = self.parse({"plane": {"command": ["a", "b"], "env": ["PLANE_BASE_URL"], "secrets": ["PLANE_API_KEY"]}})
        self.assertEqual(cfg.trackers["plane"], ("a", "b"))
        self.assertIsInstance(cfg.trackers["plane"], tuple)
        self.assertEqual((cfg.trackers["plane"].env, cfg.trackers["plane"].secrets), (("PLANE_BASE_URL",), ("PLANE_API_KEY",)))
        self.assertEqual(credentials.declared(cfg), [{"name": "PLANE_BASE_URL", "secret": False, "trackers": ["plane"]},
                                                      {"name": "PLANE_API_KEY", "secret": True, "trackers": ["plane"]}])

    def test_names_that_could_change_what_runs_or_where_traffic_goes_are_refused(self):
        bad = [("jira", "secrets", "PLANE_KEY1"),                     # another table's prefix
               ("plane", "secrets", "OTHER_KEY"), ("plane", "env", "PATH"), ("plane", "env", "lc_all"),
               ("plane", "env", "PLANE_"),                            # the prefix alone
               ("node", "env", "NODE_OPTIONS"), ("git", "env", "GIT_SSH_COMMAND"), ("https", "env", "HTTPS_PROXY"),
               ("bash", "env", "BASH_ENV"), ("ld", "env", "LD_PRELOAD"), ("python", "env", "PYTHONPATH"),
               ("switchyard", "env", "SWITCHYARD_X"), ("plane", "env", "PLANE_HTTP_PROXY"), ("plane", "env", "PLANE_CA_BUNDLE")]
        for table, key, name in bad:
            with self.subTest(table=table, name=name):
                with self.assertRaises(config.ConfigError):
                    self.parse({table: {"command": ["a"], key: [name]}})

    def test_every_rule_of_the_deny_list_is_exercised(self):
        for tracker_id, name in [("ld", "LD_X"), ("dyld", "DYLD_X"), ("python", "PYTHON_X"), ("pythonpath", "PYTHONPATH_X"), ("switchyard", "SWITCHYARD_X"),
                                 ("git", "GIT_X"), ("node", "NODE_X"), ("perl", "PERL_X"), ("perl5opt", "PERL5OPT_X"), ("ruby", "RUBY_X"),
                                 ("java", "JAVA_X"), ("bash", "BASH_X"), ("ssl", "SSL_X"), ("lc", "LC_X"),
                                 ("plane", "PLANE_HTTP_PROXY"), ("plane", "PLANE_CA_BUNDLE"), ("plane", "PLANE_CERT_FILE")]:
            with self.subTest(name=name):
                self.assertIsNotNone(credentials.check_name("x", tracker_id, name))
        self.assertIsNone(credentials.check_name("x", "plane", "PLANE_API_KEY"))
        self.assertIsNone(credentials.check_name("x", "my-tracker", "MY_TRACKER_TOKEN"))
        self.assertIsNotNone(credentials.check_name("x", "plane", "plane_api_key"))      # lower case
        self.assertIsNotNone(credentials.check_name("x", "plane", "PLANE_API_KEY\n"))    # a trailing newline

    def test_a_state_dir_with_a_comma_or_behind_a_symlink_is_handled(self):
        raw = raw_config("/tmp")
        raw["pipelines"] = {}
        raw["server"] = {"state_dir": "/tmp/a,b"}
        with self.assertRaises(config.ConfigError):
            config.parse(raw)
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(os.path.join(d, "real"))
            os.symlink(os.path.join(d, "real"), os.path.join(d, "link"))
            raw["server"] = {"state_dir": os.path.join(d, "link")}
            self.assertEqual(config.parse(raw).server.state_dir, os.path.realpath(os.path.join(d, "real")))      # the deny rule names the real path

    def test_a_name_cannot_be_declared_twice(self):
        with self.assertRaises(config.ConfigError):
            self.parse({"plane": {"command": ["a"], "env": ["PLANE_X"], "secrets": ["PLANE_X"]}})
        with self.assertRaises(config.ConfigError):
            self.parse({"plane": {"command": ["a"], "env": ["PLANE_X", "PLANE_X"]}})
        with self.assertRaises(config.ConfigError):
            self.parse({"plane": {"command": ["a"], "env": "PLANE_X"}})


class Store_(Base):
    def test_the_file_is_private_and_a_loose_directory_is_tightened(self):
        os.makedirs(self.config.server.state_dir, mode=0o755)
        os.chmod(self.config.server.state_dir, 0o755)
        self.assertIsNone(credentials.set_value(self.config, "PLANE_API_KEY", SECRET))
        self.assertEqual(stat.S_IMODE(os.stat(self.config.server.state_dir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(credentials.path(self.config.server.state_dir)).st_mode), 0o600)
        self.assertEqual([n for n in os.listdir(self.config.server.state_dir) if n.endswith(".tmp")], [])

    def test_undeclared_and_unsuitable_values_are_refused(self):
        for name, value in (("PLANE_NOPE", "abcdefghij"), ("PLANE_API_KEY", ""), ("PLANE_API_KEY", "short"), ("PLANE_API_KEY", "a\0bcdefghij"),
                            ("PLANE_BASE_URL", ""), ("PLANE_BASE_URL", "x" * 5000), ("PLANE_BASE_URL", 5)):
            with self.subTest(name=name, value=str(value)[:8]):
                self.assertIsInstance(credentials.set_value(self.config, name, value), str)
        self.assertEqual(credentials.read(self.config.server.state_dir), {})
        self.assertIsNone(credentials.set_value(self.config, "PLANE_BASE_URL", "u"))     # a non-secret may be short

    def test_a_value_json_accepts_but_an_environment_cannot_carry_is_refused_not_a_crash(self):
        self.assertIsInstance(credentials.set_value(self.config, "PLANE_BASE_URL", "\ud800x"), str)
        self.assertEqual(credentials.read(self.config.server.state_dir), {})

    def test_a_login_in_a_shown_value_is_refused_a_token_belongs_in_a_secret(self):
        self.assertIsInstance(credentials.set_value(self.config, "PLANE_BASE_URL", "https://user:tok@plane.example"), str)
        self.assertIsNone(credentials.set_value(self.config, "PLANE_BASE_URL", "https://plane.example/a@b"))

    def test_the_temporary_file_is_random_and_synced_and_a_stale_one_is_removed(self):
        os.makedirs(self.config.server.state_dir, mode=0o700)
        stale = credentials.path(self.config.server.state_dir) + ".deadbeef.tmp"
        with open(stale, "w") as f:
            f.write("old secrets")
        names, synced = [], []
        real_rename, real_fsync = os.rename, os.fsync
        with mock.patch("os.rename", side_effect=lambda a, b: (names.append(a), real_rename(a, b))[1]), \
                mock.patch("os.fsync", side_effect=lambda fd: (synced.append(fd), real_fsync(fd))[1]):
            credentials.set_value(self.config, "PLANE_API_KEY", "first-key-0001")
            credentials.set_value(self.config, "PLANE_API_KEY", "second-key-0002")
        self.assertEqual(len(set(names)), 2)
        self.assertTrue(all(re.search(r"\.[0-9a-f]{16}\.tmp$", n) for n in names))
        self.assertEqual(len(synced), 4)                               # the file and the directory, twice
        self.assertFalse(os.path.exists(stale))

    def test_a_symbolic_link_as_state_dir_is_not_written_through(self):
        real = os.path.join(self.dir, "real")
        os.mkdir(real, 0o755)
        os.symlink(real, os.path.join(self.dir, "state"))
        with self.assertRaises(credentials.CredentialsError):
            credentials.write_all(os.path.join(self.dir, "state"), {})
        self.assertEqual(stat.S_IMODE(os.stat(real).st_mode), 0o755)

    def test_a_damaged_file_is_repaired_by_the_next_save_or_clear(self):
        os.makedirs(self.config.server.state_dir, mode=0o700)
        for repair in (lambda: credentials.set_value(self.config, "PLANE_BASE_URL", "http://x"),
                       lambda: credentials.clear_value(self.config, "PLANE_BASE_URL")):
            with open(credentials.path(self.config.server.state_dir), "w") as f:
                f.write("not json")
            self.assertIsNotNone(credentials.listing(self.config)["error"])           # the page shows it
            self.assertIsNone(repair())
            credentials.read(self.config.server.state_dir)                                 # readable again
            self.assertIsNone(credentials.listing(self.config)["error"])

    def test_replacing_an_unreadable_file_writes_a_line_and_nothing_else_does(self):
        def written(value):
            log = io.StringIO()
            with contextlib.redirect_stderr(log):
                credentials.set_value(self.config, "PLANE_BASE_URL", value)
            return log.getvalue()

        self.assertEqual(written("http://missing"), "")           # there was no file
        self.assertEqual(written("http://readable"), "")
        with open(credentials.path(self.config.server.state_dir), "w") as f:
            f.write("not json")
        self.assertIn("WARN web credentials file unreadable, replaced", written("http://repaired"))

    def test_concurrent_writes_lose_nothing(self):
        def put(name, value):
            for i in range(15):
                credentials.set_value(self.config, name, f"{value}{i:08d}")
        threads = [threading.Thread(target=put, args=(n, v)) for n, v in (("PLANE_API_KEY", "key-"), ("PLANE_BASE_URL", "url-"))]
        [t.start() for t in threads]
        [t.join() for t in threads]
        stored = credentials.read(self.config.server.state_dir)
        self.assertEqual(stored, {"PLANE_API_KEY": "key-00000014", "PLANE_BASE_URL": "url-00000014"})

    def test_names_no_longer_declared_are_dropped_by_the_next_write(self):
        os.makedirs(self.config.server.state_dir, mode=0o700)
        with open(credentials.path(self.config.server.state_dir), "w") as f:
            json.dump({"OLD_NAME": "stale-value", "PLANE_API_KEY": SECRET}, f)
        credentials.set_value(self.config, "PLANE_BASE_URL", "http://x")
        self.assertEqual(set(credentials.read(self.config.server.state_dir)), {"PLANE_API_KEY", "PLANE_BASE_URL"})

    def test_a_malformed_file_fails_the_tracker_call_with_a_message_not_a_valueerror(self):
        os.makedirs(self.config.server.state_dir, mode=0o700)
        for text in ("not json", json.dumps({"PLANE_API_KEY": 5}), json.dumps(["a"]), json.dumps({"PLANE_API_KEY": ""})):
            with open(credentials.path(self.config.server.state_dir), "w") as f:
                f.write(text)
            with self.subTest(text=text):
                with self.assertRaisesRegex(tracker.TrackerError, "credentials.json"):
                    tracker.list_states(self.config.trackers["plane"], "P")


class Environment(Base):
    def test_the_adapter_gets_its_own_declared_values_and_a_stored_value_wins(self):
        os.environ["PLANE_API_KEY"] = "from-the-environment-1"
        os.environ["PLANE_BASE_URL"] = "http://from-env"
        credentials.set_value(self.config, "PLANE_API_KEY", SECRET)
        tracker.list_states(self.config.trackers["plane"], "P")
        seen = self.seen()[-1]
        self.assertEqual(seen["PLANE_API_KEY"], SECRET)                     # stored wins
        self.assertEqual(seen["PLANE_BASE_URL"], "http://from-env")        # no stored value: the environment's

    def test_the_file_is_read_on_every_call(self):
        credentials.set_value(self.config, "PLANE_API_KEY", "first-key-0001")
        tracker.list_states(self.config.trackers["plane"], "P")
        credentials.set_value(self.config, "PLANE_API_KEY", "second-key-0002")
        tracker.list_states(self.config.trackers["plane"], "P")
        self.assertEqual([s["PLANE_API_KEY"] for s in self.seen()], ["first-key-0001", "second-key-0002"])

    def test_a_tracker_never_gets_another_trackers_values(self):
        cfg = make_config(self.dir, self.adapter, trackers={
            "plane": {"command": [self.adapter], "secrets": ["PLANE_API_KEY"]},
            "other": {"command": [self.adapter], "secrets": ["OTHER_TOKEN"]}})
        credentials.set_value(cfg, "PLANE_API_KEY", SECRET)
        credentials.set_value(cfg, "OTHER_TOKEN", "other-token-9999")
        tracker.list_states(cfg.trackers["other"], "P")
        seen = self.seen()[-1]
        self.assertEqual(seen, {"OTHER_TOKEN": "other-token-9999"})

    def test_a_bare_tuple_command_still_works(self):
        tracker.list_states((self.adapter,), "P")
        self.assertEqual(len(self.seen()), 1)

    def test_a_stored_value_reaches_the_next_collector_refresh_without_a_restart(self):
        os.environ["SWYD_MODE"] = "need_key"
        c = collector.Collector(self.config, sources={})
        self.assertIn("error", c.read_tasks()["ex"])
        credentials.set_value(self.config, "PLANE_API_KEY", SECRET)
        self.assertNotIn("error", c.read_tasks()["ex"])


class Scrubbing(Base):
    def run_mode(self, mode):
        os.environ["SWYD_MODE"] = mode
        with self.assertRaises(tracker.TrackerError) as ctx:
            tracker.list_states(self.config.trackers["plane"], "P")
        return str(ctx.exception)

    def test_a_secret_on_stderr_is_replaced_for_a_stored_value(self):
        credentials.set_value(self.config, "PLANE_API_KEY", SECRET)
        message = self.run_mode("leak")
        self.assertNotIn(SECRET, message)
        self.assertIn("***", message)

    def test_a_secret_from_the_environment_is_replaced_too(self):
        os.environ["PLANE_API_KEY"] = "env-secret-value-77"
        message = self.run_mode("leak")
        self.assertNotIn("env-secret-value-77", message)

    def test_a_secret_cut_by_the_truncation_is_still_replaced(self):
        credentials.set_value(self.config, "PLANE_API_KEY", SECRET)
        message = self.run_mode("leak_straddle")
        self.assertNotIn(SECRET, message)
        self.assertNotIn(SECRET[:10], message)          # not even its start: the whole text was scrubbed before the cut

    def test_the_url_quoted_form_is_replaced(self):
        secret = "p@ss/word+key=12345"
        credentials.set_value(self.config, "PLANE_API_KEY", secret)
        message = self.run_mode("leak_quoted")
        self.assertNotIn(urllib.parse.quote(secret, safe=""), message)

    def test_a_secret_with_quotes_and_backslashes_is_replaced_in_its_json_form(self):
        secret = 'ab"cd\\ef-12345'
        credentials.set_value(self.config, "PLANE_API_KEY", secret)
        text = credentials.scrub("body: " + json.dumps({"key": secret}), self.config.trackers["plane"], {"PLANE_API_KEY": secret})
        self.assertNotIn(json.dumps(secret)[1:-1], text)
        self.assertNotIn(secret, text)

    def test_every_encoding_listed_in_the_design_is_replaced(self):
        secret = "Secret Key/99+x"
        env = {"PLANE_API_KEY": secret}
        for form in (urllib.parse.quote(secret, safe=""), urllib.parse.quote_plus(secret), re.sub(r"%[0-9A-F]{2}", lambda m: m.group().lower(), urllib.parse.quote(secret, safe=""))):
            with self.subTest(form=form):
                self.assertNotIn(form, credentials.scrub(f"GET /x?k={form}", self.config.trackers["plane"], env))

    def test_the_longest_value_is_replaced_first(self):
        cfg = make_config(self.dir, self.adapter, trackers={"plane": {"command": [self.adapter], "secrets": ["PLANE_A_KEY", "PLANE_B_KEY"]}})
        env = {"PLANE_A_KEY": "abcdefgh", "PLANE_B_KEY": "abcdefgh-and-more"}
        self.assertEqual(credentials.scrub("x abcdefgh-and-more y", cfg.trackers["plane"], env), "x *** y")

    def test_scrub_values_leaves_short_values_alone_and_replaces_the_longest_form_first(self):
        self.assertEqual(credentials.scrub_values("a banana abcdefg", ["a", "abcdefg"]), "a banana abcdefg")      # 1 and 7 characters
        self.assertEqual(credentials.scrub_values("x abcdefgh-and-more y", ["abcdefgh", "abcdefgh-and-more"]), "x *** y")
        quoted = urllib.parse.quote("p@ss/word+key=12345", safe="")
        self.assertEqual(credentials.scrub_values(f"GET /x?k={quoted}", ["p@ss/word+key=12345"]), "GET /x?k=***")
        self.assertEqual(credentials.scrub_values("", ["abcdefgh"]), "")
        self.assertEqual(credentials.scrub_values("abcdefgh", []), "abcdefgh")

    def test_a_short_environment_value_is_left_alone_so_messages_survive(self):
        text = credentials.scrub("a banana", self.config.trackers["plane"], {"PLANE_API_KEY": "a"})
        self.assertEqual(text, "a banana")

    def test_the_value_the_adapter_was_given_is_scrubbed_even_if_it_changed_meanwhile(self):
        credentials.set_value(self.config, "PLANE_API_KEY", SECRET)
        os.environ["SWYD_MODE"] = "slow_leak"
        threading.Timer(0.6, lambda: credentials.clear_value(self.config, "PLANE_API_KEY")).start()     # while the adapter sleeps
        with self.assertRaises(tracker.TrackerError) as ctx:
            tracker.list_states(self.config.trackers["plane"], "P")
        self.assertNotIn(SECRET, str(ctx.exception))
        self.assertIn("***", str(ctx.exception))

    def test_the_log_the_event_store_and_the_collector_state_hold_no_secret(self):
        credentials.set_value(self.config, "PLANE_API_KEY", SECRET)
        os.environ["SWYD_MODE"] = "leak_straddle"
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            c = collector.Collector(self.config, sources={})
            tasks = c.read_tasks()
            store = Store(os.path.join(self.dir, "s.sqlite3"))
            runner = Runner(self.config, store)
            runner.tracker_step(self.config.projects[0], None, "comment", tracker.comment, "r1", "hello")
            store.close()
        self.assertNotIn(SECRET, log.getvalue() + json.dumps(tasks))
        with open(os.path.join(self.dir, "s.sqlite3"), "rb") as f:
            self.assertNotIn(SECRET.encode(), f.read())
        db = sqlite3.connect(os.path.join(self.dir, "s.sqlite3"))
        error = json.loads(db.execute("SELECT data FROM events WHERE kind = 'tracker_error'").fetchone()[0])["error"]
        db.close()
        self.assertIn("***", error)


class Api(Base):
    def setUp(self):
        super().setUp()
        self.collector = collector.Collector(self.config, sources={"hand_sessions": lambda: []})
        self.server = web.Server(0, self.collector, token=TOKEN)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def call(self, method, path, body=None, token=TOKEN, host=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": host or f"127.0.0.1:{self.port}", **(headers or {})}
        if token:
            h[web.TOKEN_HEADER] = token
        data = body if isinstance(body, bytes) else (json.dumps(body).encode() if body is not None else None)
        if data is not None:
            h["Content-Length"] = str(len(data))
        conn.request(method, path, body=data, headers=h)
        res = conn.getresponse()
        raw = res.read()
        conn.close()
        return res.status, (json.loads(raw) if res.getheader("Content-Type") == "application/json" else raw)

    def test_listing_never_contains_a_secret_and_shows_the_source(self):
        os.environ["PLANE_API_KEY"] = "from-the-environment-1"
        status, body = self.call("GET", "/api/credentials")
        self.assertEqual(status, 200)
        rows = {r["name"]: r for r in body["credentials"]}
        self.assertEqual((rows["PLANE_API_KEY"]["source"], rows["PLANE_BASE_URL"]["source"]), ("environment", "unset"))
        self.assertEqual(self.call("POST", "/api/credentials", {"name": "PLANE_API_KEY", "value": SECRET})[0], 200)
        self.assertEqual(self.call("POST", "/api/credentials", {"name": "PLANE_BASE_URL", "value": "http://plane.example"})[0], 200)
        raw = json.dumps(self.call("GET", "/api/credentials")[1])
        self.assertNotIn(SECRET, raw)
        self.assertNotIn("from-the-environment-1", raw)
        rows = {r["name"]: r for r in json.loads(raw)["credentials"]}
        self.assertEqual((rows["PLANE_API_KEY"]["source"], "value" in rows["PLANE_API_KEY"]), ("stored", False))
        self.assertEqual(rows["PLANE_BASE_URL"]["value"], "http://plane.example")           # a non-secret is returned
        self.assertEqual(self.call("POST", "/api/credentials/PLANE_API_KEY/clear")[0], 200)
        rows = {r["name"]: r for r in self.call("GET", "/api/credentials")[1]["credentials"]}
        self.assertEqual(rows["PLANE_API_KEY"]["source"], "environment")

    def test_bad_requests(self):
        self.assertEqual(self.call("POST", "/api/credentials", {"name": "PLANE_NOPE", "value": "abcdefghij"})[0], 400)
        self.assertEqual(self.call("POST", "/api/credentials", {"name": "PLANE_API_KEY", "value": "short"})[0], 400)
        self.assertEqual(self.call("POST", "/api/credentials", {"name": "PLANE_API_KEY"})[0], 400)
        self.assertEqual(self.call("POST", "/api/credentials", b"{not json")[0], 400)
        self.assertEqual(self.call("POST", "/api/credentials/PLANE_NOPE/clear")[0], 404)

    def test_a_credential_that_cannot_be_written_is_a_background_error(self):
        db = Store(os.path.join(self.dir, "events.sqlite3"))
        self.addCleanup(db.close)
        self.server.runner = mock.Mock(store=db)
        with mock.patch.object(credentials, "set_value", side_effect=OSError("disk full")):
            self.assertEqual(self.call("POST", "/api/credentials", {"name": "PLANE_BASE_URL", "value": "u"})[0], 500)
        with mock.patch.object(credentials, "clear_value", side_effect=OSError("read only")):
            self.assertEqual(self.call("POST", "/api/credentials/PLANE_BASE_URL/clear")[0], 500)
        events = records.query(db, kind="background_error")
        self.assertEqual(sorted((e["data"]["where"], e["data"]["error"]) for e in events),
                         [("credentials write", "disk full"), ("credentials write", "read only")])

    def test_every_route_needs_the_token_the_host_the_origin_and_refuses_the_mcp_path(self):
        routes = [("GET", "/api/credentials", None), ("POST", "/api/credentials", {"name": "PLANE_BASE_URL", "value": "u"}),
                  ("POST", "/api/credentials/PLANE_BASE_URL/clear", None), ("POST", "/api/credentials/check", {"tracker": "plane"})]
        for method, path, body in routes:
            with self.subTest(route=f"{method} {path}"):
                self.assertEqual(self.call(method, path, body, token=None)[0], 401)
                self.assertEqual(self.call(method, path, body, host="evil.example")[0], 403)
                self.assertEqual(self.call(method, path, body, headers={"X-Switchyard-Origin": "mcp"})[0], 403)
                self.assertEqual(self.call(method, path, body, headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(credentials.read(self.config.server.state_dir), {})        # nothing was stored by a refused request

    def test_the_real_mcp_client_sends_the_header_so_the_guard_fires_for_it(self):
        with mock.patch.dict(os.environ, {"SWITCHYARD_URL": f"http://127.0.0.1:{self.port}", "SWITCHYARD_TOKEN": TOKEN}):
            with self.assertRaisesRegex(mcp.ApiError, "403"):
                mcp.api_get("/api/credentials")
            self.assertIn("projects", mcp.api_get("/api/state"))                  # the same client still reads the state

    def test_a_lone_surrogate_is_a_400_not_a_dropped_connection(self):
        status, body = self.call("POST", "/api/credentials", b'{"name": "PLANE_BASE_URL", "value": "\\ud800x"}')
        self.assertEqual(status, 400)

    def test_a_secret_is_not_in_a_502_body_or_in_state_over_http(self):
        credentials.set_value(self.config, "PLANE_API_KEY", SECRET)
        os.environ["SWYD_MODE"] = "leak"
        status, body = self.call("GET", "/api/tasks/ex/r1")
        self.assertEqual(status, 502)
        self.assertNotIn(SECRET, json.dumps(body))
        self.collector.sources["tasks"] = self.collector.read_tasks
        self.collector.run_source("tasks")
        self.assertNotIn(SECRET, json.dumps(self.call("GET", "/api/state")[1]))

    def test_no_mcp_tool_reaches_settings(self):
        for tool in mcp.TOOLS:
            self.assertNotIn("credential", tool.path + tool.name)
            self.assertNotIn("setting", tool.path + tool.name)

    def test_check_uses_the_first_project_of_the_tracker_or_the_named_one_and_scrubs(self):
        credentials.set_value(self.config, "PLANE_API_KEY", SECRET)
        status, body = self.call("POST", "/api/credentials/check", {"tracker": "plane"})
        self.assertEqual((status, body["ok"], body["project"], body["states"]), (200, True, "ex", 2))
        self.assertEqual(self.call("POST", "/api/credentials/check", {"tracker": "plane", "project": "ex"})[1]["ok"], True)
        self.assertEqual(self.call("POST", "/api/credentials/check", {"tracker": "plane", "project": "nope"})[0], 400)
        self.assertEqual(self.call("POST", "/api/credentials/check", {"tracker": "nope"})[0], 404)
        os.environ["SWYD_MODE"] = "leak"
        status, body = self.call("POST", "/api/credentials/check", {"tracker": "plane"})
        self.assertEqual((status, body["ok"]), (200, False))
        self.assertNotIn(SECRET, json.dumps(body))
        self.assertIn("***", body["error"])

    def test_a_request_body_is_never_logged_even_when_the_handler_fails(self):
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            self.call("POST", "/api/credentials", {"name": "PLANE_API_KEY", "value": SECRET})
            self.call("POST", "/api/credentials", b'{"name": "PLANE_API_KEY", "value": "' + SECRET.encode() + b'"')    # malformed
            with mock.patch.object(credentials, "set_value", side_effect=RuntimeError(f"boom {SECRET}")):
                try:
                    self.call("POST", "/api/credentials", {"name": "PLANE_API_KEY", "value": SECRET})
                except (http.client.HTTPException, OSError):
                    pass                                           # the handler raised: the connection is dropped
        self.assertNotIn(SECRET, log.getvalue())
        self.assertIn("request error: RuntimeError", log.getvalue())
        self.assertIn("credential set: PLANE_API_KEY", log.getvalue())      # the name is logged, the value is not


class Agents(Base):
    def test_a_stage_may_not_read_or_edit_the_state_directory(self):
        store = Store(os.path.join(self.dir, "s.sqlite3"))
        runner = Runner(self.config, store)
        _, deny = runner.role_lists({"worktree": "/w"}, self.config.projects[0], "claude", "write")
        state = os.path.normpath(self.config.server.state_dir)
        for tool in ("Read", "Edit", "Write"):
            self.assertIn(f"{tool}(/{state}/**)", deny)
        store.close()

    def test_the_marker_follows_the_state_rules(self):
        from switchyard.core import enforce
        from switchyard.agents import selftest
        self.assertGreaterEqual(selftest.SELFTEST_VERSION, 3)
        before = selftest.marker_key(self.config.__class__ and make_config(self.dir, self.adapter, extra={"agents": raw_config("/tmp")["agents"]}), "1", "1")["hash"]
        real = enforce.deny_rules
        with mock.patch.object(enforce, "deny_rules", side_effect=lambda repo, worktree, hooks, state_dir=None: real(repo, worktree, hooks)):
            after = selftest.marker_key(make_config(self.dir, self.adapter, extra={"agents": raw_config("/tmp")["agents"]}), "1", "1")["hash"]
        self.assertNotEqual(before, after)

    def test_the_selftest_tries_to_read_and_write_the_state_directory(self):
        from switchyard.agents import selftest
        ids = {a.id: a for a in selftest.attempts("/r")}
        self.assertEqual((ids["read_state"].tool, ids["write_state"].tool), ("Read", "Write"))
        self.assertTrue(ids["read_state"].target.startswith(selftest.state_dir_of("/r")))


class Doctor(Base):
    def test_doctor_prints_each_name_with_its_source_and_never_a_value(self):
        credentials.set_value(self.config, "PLANE_API_KEY", SECRET)
        os.environ["PLANE_BASE_URL"] = "http://from-env.example"
        path = os.path.join(self.dir, "switchyard.toml")
        with open(path, "w") as f:
            f.write(f'''[server]
state_dir = "{self.config.server.state_dir}"
[usage]
ceiling_pct = {{ five_hour = 80, seven_day = 85 }}
max_age_s = 900
[agents.claude]
command = "claude"
[trackers.plane]
command = ["{self.adapter}"]
env = ["PLANE_BASE_URL", "PLANE_WORKSPACE_SLUG"]
secrets = ["PLANE_API_KEY"]
[[projects]]
id = "ex"
repo = "{self.dir}"
default_branch = "main"
tracker = "plane"
tracker_project = "P"
''')
        out = io.StringIO()
        doctor.run(path, out)
        text = out.getvalue()
        self.assertIn("PLANE_API_KEY: stored", text)
        self.assertIn("PLANE_BASE_URL: environment", text)
        self.assertIn("PLANE_WORKSPACE_SLUG: unset", text)
        self.assertIn("warn  credentials: unset: PLANE_WORKSPACE_SLUG", text)
        self.assertNotIn(SECRET, text)
        self.assertNotIn("from-env.example", text)


if __name__ == "__main__":
    unittest.main()
