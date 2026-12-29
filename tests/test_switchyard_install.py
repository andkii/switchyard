"""Tests for P1.7 (design section 9.6): endpoint file and stable token, `mcp` finding the server, `init`,
`doctor`, `service install` and the command line. Run: python3 -m unittest discover -s tests -v
"""
import io
import json
import os
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from switchyard import __main__ as cli  # noqa: E402
from switchyard.configuration import config, init
from switchyard.cli import doctor, service
from switchyard.core import endpoint, logs, model
from switchyard.runs import store
from switchyard.agents import mcp  # noqa: E402
from test_switchyard_web import write_exe  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def config_text(port, repo, state_dir, tracker='["true"]', extra="", project_extra="", tracker_project="P"):
    return f"""
[server]
port = {port}
state_dir = "{state_dir}"
[usage]
ceiling_pct = {{ five_hour = 80, seven_day = 85 }}
max_age_s = 900
[agents.claude]
command = "claude"
{extra}
[trackers.t]
command = {tracker}
[[projects]]
id = "ex"
repo = "{repo}"
default_branch = "main"
tracker = "t"
tracker_project = "{tracker_project}"
{project_extra}
"""


class Temp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.state = os.path.join(self.dir, "state")
        self.config = os.path.join(self.dir, "switchyard.toml")

    def tearDown(self):
        self.tmp.cleanup()

    def write_config(self, **kw):
        with open(self.config, "w") as f:
            f.write(config_text(kw.pop("port", 8790), self.dir, self.state, **kw))


class Endpoint(Temp):
    def test_write_is_private_and_atomic(self):
        endpoint.write(self.state, "http://127.0.0.1:1", "t1")
        self.assertEqual(stat.S_IMODE(os.stat(endpoint.path(self.state)).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.state).st_mode), 0o700)
        endpoint.write(self.state, "http://127.0.0.1:2", "t1")
        self.assertEqual(os.listdir(self.state), ["endpoint"])          # no temporary file left behind
        self.assertEqual(endpoint.read(self.state), {"url": "http://127.0.0.1:2", "token": "t1"})

    def test_serve_reuses_its_token(self):
        # AC4: two starts, one token; the endpoint file names the URL the server listens on
        port = free_port()
        self.write_config(port=port)
        tokens, opened = [], []
        for _ in range(2):
            proc = subprocess.Popen([sys.executable, "-m", "switchyard", "serve", "--config", self.config], cwd=ROOT,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            try:
                lines = [proc.stdout.readline() for _ in range(2)]
            finally:
                proc.terminate()
                proc.wait(timeout=10)
                proc.stdout.close()
            opened.append(lines[1].split()[1])
            tokens.append(endpoint.read(self.state)["token"])
        self.assertEqual(tokens[0], tokens[1])
        self.assertGreaterEqual(len(tokens[0]), 32)
        # printed only when new: a service's output goes to the journal (code review P1.7)
        self.assertEqual(opened, [f"http://127.0.0.1:{port}/#{tokens[0]}", f"http://127.0.0.1:{port}/"])
        url = subprocess.run([sys.executable, "-m", "switchyard", "url", "--config", self.config], cwd=ROOT,
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(url.stdout.strip(), f"http://127.0.0.1:{port}/#{tokens[0]}")
        self.assertEqual(endpoint.read(self.state)["url"], f"http://127.0.0.1:{port}")


class Url(Temp):
    def printed(self):
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(cli.main(["url", "--config", self.config]), 0)
        return out.getvalue().splitlines()

    def test_the_computers_address_is_printed_too_when_the_local_network_is_on(self):
        self.write_config()
        endpoint.write(self.state, "http://127.0.0.1:8790", "t1")
        with open(self.config) as f:
            text = f.read().replace("[server]\n", "[server]\nlocal_network = true\n")
        with open(self.config, "w") as f:
            f.write(text)
        self.assertEqual(self.printed(), ["http://127.0.0.1:8790/#t1", f"http://{socket.gethostname()}:8790/#t1"])

    def test_both_addresses_when_the_public_origin_is_set_and_one_when_not(self):
        self.write_config()
        endpoint.write(self.state, "http://127.0.0.1:8790", "t1")
        self.assertEqual(self.printed(), ["http://127.0.0.1:8790/#t1"])
        with open(self.config) as f:
            text = f.read().replace("[server]\n", '[server]\npublic_origin = "https://box.tailnet.example"\n')
        with open(self.config, "w") as f:
            f.write(text)
        self.assertEqual(self.printed(), ["http://127.0.0.1:8790/#t1", "https://box.tailnet.example/#t1"])


class McpLocate(Temp):
    def setUp(self):
        super().setUp()
        self.write_config()
        patcher = mock.patch.object(mcp, "config_path", self.config)
        patcher.start()
        self.addCleanup(patcher.stop)

    def locate(self, env):
        with mock.patch.dict(os.environ, env, clear=True):
            return mcp.locate()

    def test_environment_first(self):
        endpoint.write(self.state, "http://file", "file-token")
        self.assertEqual(self.locate({"SWITCHYARD_URL": "http://env", "SWITCHYARD_TOKEN": "e"}), ("http://env", "e"))

    def test_endpoint_file(self):
        endpoint.write(self.state, "http://127.0.0.1:9", "file-token")
        self.assertEqual(self.locate({}), ("http://127.0.0.1:9", "file-token"))

    def test_clear_errors(self):
        with self.assertRaisesRegex(mcp.ApiError, "set both SWITCHYARD_URL and SWITCHYARD_TOKEN"):
            self.locate({"SWITCHYARD_URL": "http://env"})
        with self.assertRaisesRegex(mcp.ApiError, "no endpoint file at .*: start switchyard serve"):
            self.locate({})
        with mock.patch.object(mcp, "config_path", os.path.join(self.dir, "missing.toml")):
            with self.assertRaisesRegex(mcp.ApiError, "not set up yet"):          # no file is an empty config (workflow.md 5C.3)
                self.locate({})
        broken = os.path.join(self.dir, "broken.toml")
        with open(broken, "w") as f:
            f.write("[servr\n")
        with mock.patch.object(mcp, "config_path", broken):
            with self.assertRaisesRegex(mcp.ApiError, "invalid config"):
                self.locate({})

    def test_server_not_running(self):
        url = f"http://127.0.0.1:{free_port()}"
        endpoint.write(self.state, url, "file-token")
        with mock.patch.dict(os.environ, {}, clear=True):
            res = mcp.call_tool(mcp.TOOLS[0], {})
        self.assertTrue(res["isError"])
        self.assertEqual(res["content"][0]["text"], f"switchyard serve is not running at {url}")


class Init(Temp):
    def answers(self, *values):
        it = iter(values)
        return lambda prompt: next(it)

    def test_writes_a_config_load_accepts(self):
        repo2 = os.path.join(self.dir, "two")
        os.mkdir(repo2)
        ask = self.answers("x", "8791",                         # a bad port, then a good one
                           "", "ex", "/no/such/dir", self.dir, "", "P1",   # no project yet is refused
                           "ex", "two", repo2, "trunk", "P2",          # a duplicate id is refused
                           "")
        with mock.patch("sys.stdout", io.StringIO()) as out:
            self.assertEqual(init.run(self.config, ask=ask, states_of=lambda project: []), 0)
        with mock.patch.dict(os.environ, {"HOME": self.dir}):          # the config names no state directory: the default one is the owner's, whose settings overlay must not reach this test
            cfg = config.load(self.config)
        self.assertEqual(cfg.server.port, 8791)
        self.assertEqual([(p.id, p.repo, p.default_branch, p.tracker_project) for p in cfg.projects],
                         [("ex", os.path.normpath(self.dir), "main", "P1"), ("two", repo2, "trunk", "P2")])
        self.assertEqual(cfg.trackers["plane"], (sys.executable, "-m", "switchyard.adapters.plane"))
        self.assertEqual(cfg.usage.ceiling_pct, {"five_hour": 80.0, "seven_day": 85.0})
        for refused in ("a port number", "at least one project", "an existing directory", "already used"):
            self.assertIn(refused, out.getvalue())

    def test_offers_the_started_states_and_writes_the_chosen_names(self):
        states = [model.TrackerState("Todo", "unstarted"), model.TrackerState("Doing", "started"),
                  model.TrackerState("Review", "started"), model.TrackerState("Done", "completed")]
        ask = self.answers("8791", "ex", self.dir, "", "P1",
                           "9", "1",                   # 9 is not offered and is asked again; 1 = Doing
                           "2",                        # 2 = Review
                           "")
        with mock.patch("sys.stdout", io.StringIO()) as out:
            self.assertEqual(init.run(self.config, ask=ask, states_of=lambda project: states), 0)
        offered = out.getvalue().split("work has started")[1]
        self.assertIn("1. Doing", offered)
        self.assertIn("2. Review", offered)
        self.assertNotIn("Todo", offered)               # only `started` states are offered
        self.assertIn("a number from 1 to 2", out.getvalue())
        project = config.load(self.config).projects[0]
        self.assertEqual((project.state_in_progress, project.state_in_review), ("Doing", "Review"))

    def test_leaving_the_states_empty_sets_none(self):
        states = [model.TrackerState("Doing", "started")]
        ask = self.answers("8791", "ex", self.dir, "", "P1", "", "", "")
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(init.run(self.config, ask=ask, states_of=lambda project: states), 0)
        project = config.load(self.config).projects[0]
        self.assertEqual((project.state_in_progress, project.state_in_review), (None, None))

    def test_branch_offered_from_origin_head(self):
        subprocess.run(["git", "init", "-q", self.dir], check=True)
        subprocess.run(["git", "-C", self.dir, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk"],
                       check=True)
        self.assertEqual(init.detected_branch(self.dir), "trunk")

    def test_branch_without_origin_head(self):
        # a repository made with `git remote add` has no origin/HEAD (seen on the owner's host)
        subprocess.run(["git", "init", "-q", self.dir], check=True)
        self.assertIsNone(init.detected_branch(self.dir))
        git = ["git", "-C", self.dir, "-c", "user.name=t", "-c", "user.email=t@example.test"]
        subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "x"], check=True)
        subprocess.run(git + ["update-ref", "refs/remotes/origin/master", "HEAD"], check=True)
        self.assertEqual(init.detected_branch(self.dir), "master")
        subprocess.run(git + ["update-ref", "refs/remotes/origin/main", "HEAD"], check=True)
        self.assertIsNone(init.detected_branch(self.dir))           # both: no basis to choose

    def test_never_overwrites(self):
        with open(self.config, "w") as f:
            f.write("keep")
        with mock.patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(init.run(self.config, ask=self.answers()), 1)
        self.assertIn("not overwritten", err.getvalue())
        with open(self.config) as f:
            self.assertEqual(f.read(), "keep")


FAKE_TOOL = """
import json, os, sys
with open(os.environ["DOCTOR_RECORD"], "a") as f:
    f.write(json.dumps([os.path.basename(sys.argv[0])] + sys.argv[1:]) + "\\n")
sys.exit(1 if os.path.basename(sys.argv[0]) in os.environ.get("DOCTOR_FAIL", "").split(",") else 0)
"""

FAKE_TRACKER = """
import json, os, sys
request = json.load(sys.stdin)
if os.environ.get("DOCTOR_TRACKER_FAIL"):
    sys.stderr.write("PLANE_API_KEY is not set"); sys.exit(1)
if request["op"] != "states":
    sys.stderr.write("doctor asked for " + request["op"]); sys.exit(1)
print(json.dumps({"states": [{"name": "Todo", "category": "unstarted"}, {"name": "Doing", "category": "started"},
                             {"name": "Review", "category": "started"}, {"name": "Done", "category": "completed"}]}))
"""


class Doctor(Temp):
    def setUp(self):
        super().setUp()
        self.bin = os.path.join(self.dir, "bin")
        os.mkdir(self.bin)
        for name in ("git", "gh", "claude", "codex"):
            write_exe(self.bin, name, FAKE_TOOL)
        tracker = write_exe(self.dir, "tracker", FAKE_TRACKER)
        self.record = os.path.join(self.dir, "record")
        self.tracker = json.dumps([tracker])

    def run_doctor(self, fail="", tracker_fail="", **kw):
        self.write_config(port=free_port(), tracker=self.tracker, **kw)
        env = {"PATH": self.bin, "DOCTOR_RECORD": self.record, "DOCTOR_FAIL": fail, "DOCTOR_TRACKER_FAIL": tracker_fail}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            code = doctor.run(self.config, out=out)
        with open(self.record) as f:
            ran = [json.loads(line) for line in f]
        os.unlink(self.record)
        return code, out.getvalue().splitlines(), ran

    def test_all_pass_and_commands_run(self):
        code, lines, ran = self.run_doctor()
        self.assertEqual(code, 0, lines)
        self.assertEqual([line.split()[0] for line in lines], ["ok"] * 9)    # codex is not configured: no line
        self.assertEqual(ran, [["git", "--version"], ["gh", "--version"], ["gh", "auth", "status"],
                               ["claude", "--version"]])                     # AC3: nothing else, no credential file

    def test_codex_checked_when_configured(self):
        code, lines, ran = self.run_doctor(extra='[agents.codex]\ncommand = "codex"')
        self.assertEqual(code, 0, lines)
        self.assertIn(["codex", "--version"], ran)
        self.assertIn("ok    codex", lines)

    def test_failures(self):
        code, lines, _ = self.run_doctor(fail="gh", tracker_fail="1")
        self.assertEqual(code, 1)
        text = "\n".join(lines)
        self.assertIn("FAIL  gh: exit 1", text)
        self.assertIn("FAIL  gh auth: exit 1", text)
        self.assertIn("fix: run `gh auth login`", text)
        self.assertIn("FAIL  tracker: t for ex: states: exit 1: PLANE_API_KEY is not set", text)

    def github_doctor(self):
        """`doctor` with the shipped GitHub adapter as the tracker; `gh` is whatever `self.bin` holds."""
        adapter = os.path.abspath(os.path.join(ROOT, "switchyard", "adapters", "github.py"))
        self.tracker = json.dumps([sys.executable, adapter])
        code, lines, _ = self.run_doctor(tracker_project="owner/name")
        return code, "\n".join(lines)

    def test_github_tracker_without_gh_says_gh_is_missing(self):
        os.unlink(os.path.join(self.bin, "gh"))
        code, text = self.github_doctor()
        self.assertEqual(code, 1)
        self.assertRegex(text, r"FAIL  gh: .*No such file or directory: 'gh'\n      fix: install the GitHub CLI")
        self.assertRegex(text, r"FAIL  tracker: t for ex: .*gh api repos/owner/name.*No such file or directory")
        self.assertIn("fix: GitHub Issues needs no key: install `gh` and run `gh auth login`", text)

    def test_github_tracker_with_gh_signed_out_says_to_sign_in(self):
        write_exe(self.bin, "gh", """
            import sys
            sys.stderr.write("To get started with GitHub CLI, please run:  gh auth login")
            sys.exit(1 if sys.argv[1] == "auth" else 4 if sys.argv[1] == "api" else 0)
            """)
        # this fake records nothing; git and claude still do
        code, text = self.github_doctor()
        self.assertEqual(code, 1)
        self.assertRegex(text, r"FAIL  gh auth: exit 1: .*gh auth login\n      fix: run `gh auth login`")
        self.assertRegex(text, r"FAIL  tracker: t for ex: .*exit 4: To get started with GitHub CLI")
        self.assertIn("fix: GitHub Issues needs no key", text)

    def test_configured_state_names_must_be_open_states_of_the_tracker(self):
        code, lines, _ = self.run_doctor(project_extra='state_in_progress = "Doing"\nstate_in_review = "Review"')
        self.assertEqual(code, 0, lines)
        for extra, message in (('state_in_progress = "In Progress"', "ex.state_in_progress 'In Progress' is not a state"),
                               ('state_in_review = "Done"', "ex.state_in_review 'Done' is a completed state")):
            code, lines, _ = self.run_doctor(project_extra=extra)
            self.assertEqual(code, 1, extra)
            self.assertIn(message, "\n".join(lines))

    def test_port(self):
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            port = taken.getsockname()[1]
            self.write_config(port=port)
            cfg = config.load(self.config)
            self.assertEqual(doctor.port_free(cfg), f"127.0.0.1:{port} is used by another program")

    def test_port_after_restart(self):
        # cold verifier P1.7: a just-stopped serve leaves TIME_WAIT connections; serve can bind again, so must doctor
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        client = socket.create_connection(("127.0.0.1", port))
        accepted, _ = listener.accept()
        accepted.close()                       # the server side closes first: its end goes to TIME_WAIT
        client.close()
        listener.close()
        self.write_config(port=port)
        self.assertIsNone(doctor.port_free(config.load(self.config)))

    def test_invalid_config(self):
        with open(self.config, "w") as f:
            f.write("[servr]\n")
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"PATH": self.bin, "DOCTOR_RECORD": self.record}, clear=True):
            self.assertEqual(doctor.run(self.config, out=out), 1)
        text = out.getvalue()
        self.assertRegex(text, r"FAIL  config: .*unknown key\(s\) servr")
        for skipped in ("claude", "codex", "tracker", "port"):
            self.assertIn(f"skip  {skipped}: no valid config", text)


class DoctorLogs(Temp):
    """The `logs` check (observability.md 4.5): the destination file is written by hand, as `serve` will write it."""

    def check(self, retention=""):
        self.write_config(extra=retention)
        cfg = config.load(self.config)
        [row] = [r for r in self.rows(cfg) if r["name"] == "logs"]
        return row["status"], row["problem"] or row["detail"]

    def rows(self, cfg):
        only = tuple(c for c in doctor.CHECKS if c.name == "logs")
        with mock.patch.object(doctor, "CHECKS", only):
            return list(doctor.results(cfg, None))

    def destination(self, kind, path=None):
        os.makedirs(self.state, mode=0o700, exist_ok=True)
        with open(os.path.join(self.state, logs.DESTINATION_FILE), "w") as f:
            json.dump({"pid": 1, "started_at": 0, "kind": kind, "path": path}, f)

    def log_file(self, size):
        path = os.path.join(self.dir, "server.log")
        with open(path, "wb") as f:
            f.truncate(size)
        self.destination("file", path)
        return path

    def test_a_file_over_the_limit_is_a_warning_with_the_size_and_the_limit(self):
        path = self.log_file(3_000_000)
        status, text = self.check("[retention]\nlog_max_mb = 2")
        self.assertEqual(status, "warn")
        self.assertIn(f"log: file {path}: the log is 3.0 MB, over the limit of 2 MB (log_max_mb)", text)

    def test_the_file_under_the_limit_or_with_no_limit_is_ok(self):
        path = self.log_file(3_000_000)
        for retention in ("[retention]\nlog_max_mb = 4", "[retention]\nlog_max_mb = 0"):
            status, text = self.check(retention)
            self.assertEqual(status, "ok", retention)
            self.assertIn(f"log: file {path}, 3.0 MB", text)

    def test_each_other_destination_is_named(self):
        for kind, words in (("journal", "journald keeps"), ("terminal", "tty"), ("pipe", "FIFO"), ("null", "nothing is kept")):
            self.destination(kind)
            status, text = self.check()
            self.assertEqual(status, "ok", kind)
            self.assertIn(words, text)

    def test_a_file_with_no_known_path_says_so_and_so_does_a_missing_destination(self):
        self.destination("file", None)
        self.assertIn("log: file, the path is not known", self.check()[1])
        self.destination("file", os.path.join(self.dir, "gone"))
        self.assertIn("log: file, the size is not readable", self.check()[1])
        os.unlink(os.path.join(self.state, logs.DESTINATION_FILE))
        status, text = self.check()
        self.assertEqual(status, "ok")
        self.assertIn("the destination is not known", text)
        self.assertFalse(os.path.exists(os.path.join(self.state, "switchyard.sqlite3")), "doctor made a store")

    def test_a_destination_file_that_cannot_be_read_or_is_malformed_says_so(self):
        os.makedirs(self.state, mode=0o700)
        path = os.path.join(self.state, logs.DESTINATION_FILE)
        for content, error in (("{not json", "JSONDecodeError"), ('{"path": null}', "KeyError"), ('{"kind": "file"}', "KeyError"),
                               ('["file"]', "TypeError"), ('"file"', "TypeError")):
            with self.subTest(content=content):
                with open(path, "w") as f:
                    f.write(content)
                status, text = self.check()
                self.assertEqual(status, "ok")
                self.assertIn(f"the destination is not known ({logs.DESTINATION_FILE} cannot be read: {error})", text)
        os.unlink(path)
        os.mkdir(path)
        self.assertIn("cannot be read: IsADirectoryError", self.check()[1])

    def test_a_store_that_cannot_be_opened_or_read_is_a_warning_and_doctor_exits_0(self):
        os.makedirs(self.state, mode=0o700)
        database = os.path.join(self.state, "switchyard.sqlite3")
        with open(database, "wb") as f:
            f.write(b"not a database " * 100)
        status, text = self.check()
        self.assertEqual(status, "warn")
        self.assertIn("the store cannot be read: DatabaseError", text)
        out = io.StringIO()
        with mock.patch.object(doctor, "CHECKS", tuple(c for c in doctor.CHECKS if c.name == "logs")):
            self.assertEqual(doctor.run(self.config, out=out), 0)
        self.assertIn("warn  logs: ", out.getvalue())
        os.unlink(database)
        store.Store(database).close()
        with mock.patch.object(doctor.records, "unseen_errors", side_effect=sqlite3.OperationalError("database is locked")):
            status, text = self.check()
        self.assertEqual(status, "warn")
        self.assertIn("the store cannot be read: OperationalError: database is locked", text)

    def test_unseen_errors_are_counted_and_warn(self):
        os.makedirs(self.state, mode=0o700)
        database = store.Store(os.path.join(self.state, "switchyard.sqlite3"))
        self.addCleanup(database.close)
        for n in range(3):
            database.event("run_error", {"error": str(n)})
        first = database.events(kind="run_error")[0]["id"]
        database.event("owner_action", {"action": "seen", "events": [first]})
        status, text = self.check()
        self.assertEqual(status, "warn")
        self.assertIn("unseen error events: 2", text)
        out = io.StringIO()
        with mock.patch.object(doctor, "CHECKS", tuple(c for c in doctor.CHECKS if c.name == "logs")):
            doctor.run(self.config, out=out)
        self.assertRegex(out.getvalue(), r"warn  logs: .*\n      fix: .*`switchyard events --errors`")
        database.event("owner_action", {"action": "seen", "events": [e["id"] for e in database.events(kind="run_error")]})
        status, text = self.check()
        self.assertEqual(status, "ok")
        self.assertIn("unseen error events: 0", text)

    def test_the_oldest_run_whose_files_are_kept_is_named(self):
        os.makedirs(self.state, mode=0o700)
        now = [1_000_000]
        database = store.Store(os.path.join(self.state, "switchyard.sqlite3"), clock=lambda: now[0])
        self.addCleanup(database.close)
        for n, run_id in enumerate(("aaaaaaaa-gone", "bbbbbbbb-kept", "cccccccc-kept")):
            now[0] += 100
            database.start_run(run_id, "ex", str(n), {}, "claude", "/w", f"b{n}", "base")
        for run_id in ("bbbbbbbb-kept", "cccccccc-kept"):
            os.makedirs(os.path.join(self.state, "logs", run_id))
        self.assertIn("oldest run with files: bbbbbbbb (ex/1,", self.check()[1])

    def test_warnings_only_exit_0_and_print_the_report(self):
        self.log_file(3_000_000)
        self.write_config(extra="[retention]\nlog_max_mb = 2")
        out = io.StringIO()
        with mock.patch.object(doctor, "CHECKS", tuple(c for c in doctor.CHECKS if c.name == "logs")):
            self.assertEqual(doctor.run(self.config, out=out), 0)
        self.assertIn("warn  logs: log: file", out.getvalue())
        self.log_file(10)
        out = io.StringIO()
        with mock.patch.object(doctor, "CHECKS", tuple(c for c in doctor.CHECKS if c.name == "logs")):
            self.assertEqual(doctor.run(self.config, out=out), 0)
        self.assertIn("ok    logs: log: file", out.getvalue())


class Service(Temp):
    def setUp(self):
        super().setUp()
        self.comm = os.path.join(self.dir, "comm")
        patcher = mock.patch.dict(os.environ, {"HOME": self.dir, "PATH": "/usr/bin:/mnt/c/Program Files/A"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.unit = os.path.join(self.dir, ".config", "systemd", "user", "switchyard.service")

    def install(self, init_name):
        with open(self.comm, "w") as f:
            f.write(init_name + "\n")
        with mock.patch("sys.stdout", io.StringIO()) as out, mock.patch("sys.stderr", io.StringIO()) as err:
            code = service.install("~/switchyard.toml", comm_path=self.comm)
        return code, out.getvalue() + err.getvalue()

    def test_no_systemd_writes_nothing(self):
        code, text = self.install("init")
        self.assertEqual(code, 1)
        self.assertIn("systemd is not PID 1", text)
        self.assertIn("Nothing written", text)
        self.assertFalse(os.path.exists(os.path.dirname(self.unit)))

    def test_writes_unit_and_prints_commands(self):
        code, text = self.install("systemd")
        self.assertEqual(code, 0)
        with open(self.unit) as f:
            unit = f.read()
        self.assertIn(f'"serve" "--config" "{self.dir}/switchyard.toml"', unit)
        self.assertIn('Environment="PATH=/usr/bin:/mnt/c/Program Files/A"', unit)
        self.assertIn(f"EnvironmentFile=-{self.dir}/.config/switchyard/env", unit)
        self.assertIn("systemctl --user enable --now switchyard", text)
        self.assertIn("# GitHub Issues needs none: it uses the login of `gh auth login`.", unit)
        self.assertIn("Tracker variables, if the tracker has any, go in", text)
        self.assertIn("GitHub Issues has none: sign in with `gh auth login`", text)
        code, text = self.install("systemd")
        self.assertEqual(code, 1)
        self.assertIn("not overwritten", text)

    def test_checkout_unit_sets_pythonpath(self):
        # code review P1.7: from a checkout, `python -m switchyard` in a unit started in / found no package
        with mock.patch.object(service.shutil, "which", return_value=None):
            unit = service.unit_text("/c.toml", "/usr/bin")
        self.assertIn(f'Environment="PYTHONPATH={service.PACKAGE_PARENT}"', unit)
        self.assertIn(f'ExecStart="{sys.executable}" "-m" "switchyard" "serve"', unit)
        with mock.patch.object(service.shutil, "which", return_value="/bin/switchyard"):
            self.assertNotIn("PYTHONPATH", service.unit_text("/c.toml", "/usr/bin"))

    def test_quoting(self):
        self.assertEqual(service.quoted('a b%c"d\\e'), '"a b%%c\\"d\\\\e"')


class Cli(unittest.TestCase):
    def test_help_lists_commands(self):
        proc = subprocess.run([sys.executable, "-m", "switchyard", "--help"], cwd=ROOT, capture_output=True, text=True,
                              timeout=30)
        self.assertEqual(proc.returncode, 0)
        for name in ("serve", "mcp", "init", "doctor", "url", "service"):
            self.assertIn(name, proc.stdout)

    def test_mcp_takes_config(self):
        with mock.patch.object(mcp, "main") as main, mock.patch.object(mcp, "config_path", "unset"):
            self.assertEqual(cli.main(["mcp", "--config", "/x/sy.toml"]), 0)
            self.assertEqual(mcp.config_path, "/x/sy.toml")
        main.assert_called_once()

    def test_package_data_declared(self):
        with open(os.path.join(ROOT, "pyproject.toml"), "rb") as f:
            project = tomllib.load(f)
        self.assertEqual(project["project"]["scripts"], {"switchyard": "switchyard.__main__:main"})
        for pattern in project["tool"]["setuptools"]["package-data"]["switchyard"]:
            self.assertTrue(os.listdir(os.path.join(ROOT, "switchyard", os.path.dirname(pattern))))


if __name__ == "__main__":
    unittest.main()
