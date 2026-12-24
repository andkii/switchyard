"""`switchyard events` and `switchyard runs` (docs/designs/observability.md 4.7): every filter alone and together, the text
line, the JSON, the exit codes, the store that is never created, and the columns of the runs table.
Run: python3 -m unittest tests.test_switchyard_records
"""
import contextlib
import io
import json
import os
import socket
import sys
import tempfile
import time
import unittest
from datetime import datetime

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)

from switchyard.__main__ import main  # noqa: E402
from switchyard.core import logs  # noqa: E402
from switchyard.runs import store  # noqa: E402

RUN_A = "aaaa1111-0000-4000-8000-000000000001"
RUN_B = "aaaa2222-0000-4000-8000-000000000002"

CONFIG = """
[server]
port = {port}
state_dir = "{tmp}/state"
[usage]
ceiling_pct = {{ five_hour = 80, seven_day = 85 }}
max_age_s = 900
[agents.claude]
command = "claude"
[trackers.t]
command = ["true"]
[[projects]]
id = "ex"
repo = "{tmp}"
default_branch = "main"
tracker = "t"
tracker_project = "P"
"""


def local(*parts):
    return int(datetime(*parts).timestamp())


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(os.path.realpath(self.tmp.name), "state")
        self.path = os.path.join(self.state, "switchyard.sqlite3")
        self.config = os.path.join(self.tmp.name, "switchyard.toml")
        with socket.socket() as free:            # a port nothing listens on once this block ends: there is no server
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        with open(self.config, "w") as f:
            f.write(CONFIG.format(port=port, tmp=self.tmp.name))
        self.now = [0]
        logs.set_secrets(None)

    def open(self):
        os.makedirs(self.state, exist_ok=True)
        s = store.Store(self.path, clock=lambda: self.now[0])
        self.addCleanup(s.close)
        return s

    def run_main(self, *argv):
        """(exit code, stdout lines, stderr) of main(argv); argparse's exit is a code too."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = main([*argv, "--config", self.config])
            except SystemExit as exit_:
                code = exit_.code
        return code, out.getvalue().splitlines(), err.getvalue()


class Events(Base):
    def setUp(self):
        super().setUp()
        s = self.open()
        self.ids = {}

        def add(name, at, write):
            self.now[0] = at
            write()
            self.ids[name] = s.db.execute("SELECT MAX(id) AS id FROM events").fetchone()["id"]

        with contextlib.redirect_stderr(io.StringIO()):          # warn and error events are mirrored to the log
            add("start_a", local(2020, 1, 10, 9, 0), lambda: s.start_run(RUN_A, "ex", "r1", {"key": "SWYD-1"}, "claude", "/w", "b", "c0"))
            add("tracker", local(2020, 2, 10, 9, 0), lambda: s.event("tracker_error", {"what": "comment", "error": "boom\nagain"}, RUN_A))
            add("start_b", local(2020, 3, 10, 9, 0), lambda: s.start_run(RUN_B, "ex", "r2", {"key": "SWYD-2"}, "claude", "/w", "b", "c0"))
            add("refused", local(2020, 4, 10, 9, 0), lambda: s.event("dispatch_refused", {"gate": "g", "message": "no"}, task="SWYD-2"))
            add("git", int(time.time()) - 600, lambda: s.event("git_error", {"what": "push", "error": "denied"}, RUN_B))

    def rows(self, *argv):
        code, lines, err = self.run_main("events", "--json", *argv)
        self.assertEqual(code, 0, err)
        return [json.loads(line) for line in lines]

    def assert_ids(self, argv, *names):
        self.assertEqual([r["id"] for r in self.rows(*argv)], [self.ids[n] for n in names], argv)

    def test_no_filter_is_newest_first(self):
        self.assert_ids([], "git", "refused", "start_b", "tracker", "start_a")

    def test_each_filter_alone(self):
        self.assert_ids(["--run", RUN_A], "tracker", "start_a")
        self.assert_ids(["--run", "aaaa2"], "git", "start_b")
        self.assert_ids(["--run", "aaaa"], "git", "start_b", "tracker", "start_a")
        self.assert_ids(["--task", "swyd-2"], "git", "refused", "start_b")
        self.assert_ids(["--kind", "git_error"], "git")
        self.assert_ids(["--kind", "git_error", "--kind", "tracker_error"], "git", "tracker")
        self.assert_ids(["--errors"], "git", "tracker")
        self.assert_ids(["--limit", "2"], "git", "refused")

    def test_since_in_each_form(self):
        for value in ("30m", "2h", "7d"):
            self.assert_ids(["--since", value], "git")
        self.assert_ids(["--since", "5m"])
        self.assert_ids(["--since", "2020-03-10"], "git", "refused", "start_b")
        self.assert_ids(["--since", "2020-03-10T09:01"], "git", "refused")
        self.assert_ids(["--since", "2020-04-10 09:00"], "git", "refused")

    def test_filters_together(self):
        self.assert_ids(["--task", "SWYD-2", "--errors"], "git")
        self.assert_ids(["--run", "aaaa1", "--kind", "run_started"], "start_a")
        self.assert_ids(["--run", "aaaa", "--task", "SWYD-1", "--kind", "tracker_error", "--since", "2020-02-01", "--errors", "--limit", "5"],
                        "tracker")

    def test_no_match_prints_nothing_and_exits_0(self):
        code, lines, _ = self.run_main("events", "--task", "SWYD-99")
        self.assertEqual((code, lines), (0, []))

    def test_the_text_line(self):
        at = datetime.fromtimestamp(local(2020, 2, 10, 9, 0)).astimezone().strftime("%Y-%m-%d %H:%M:%S%z")
        code, lines, _ = self.run_main("events", "--kind", "tracker_error")
        self.assertEqual(code, 0)
        self.assertEqual(lines, [f"{at} error tracker_error run=aaaa1111 task=SWYD-1 what=comment error=boom\\nagain"])
        code, lines, _ = self.run_main("events", "--kind", "dispatch_refused")
        self.assertRegex(lines[0], r" warn dispatch_refused task=SWYD-2 gate=g message=no$")          # no run, so no run=

    def test_json_and_text_hold_the_same_events_and_messages(self):
        rows = self.rows()
        code, lines, _ = self.run_main("events")
        self.assertEqual(code, 0)
        self.assertEqual([r["id"] for r in rows], [self.ids[n] for n in ("git", "refused", "start_b", "tracker", "start_a")])
        self.assertEqual(len(lines), len(rows))
        for row, line in zip(rows, lines):
            self.assertIn(f" {row['level']} {row['kind']} ", line)
            self.assertTrue(line.endswith(" " + logs.one_line(row["message"])), line)
        self.assertEqual(rows[0]["data"], {"what": "push", "error": "denied"})

    def test_errors_as_json_with_no_server_listening(self):
        code, lines, err = self.run_main("events", "--errors", "--json")
        self.assertEqual(code, 0, err)
        parsed = [json.loads(line) for line in lines]
        self.assertEqual([r["level"] for r in parsed], ["error", "error"])

    def test_a_bad_value_exits_2(self):
        for argv in (["--since", "yesterday"], ["--since", "2020-13-01"], ["--since", "7w"], ["--since", "2020-01-01T10"], ["--run", "zz"]):
            code, lines, err = self.run_main("events", *argv)
            self.assertEqual((code, lines), (2, []), argv)
            self.assertIn(argv[0], err)


class NoStore(Base):
    def test_a_missing_store_exits_1_and_is_not_created(self):
        for command in ("events", "runs"):
            code, lines, err = self.run_main(command)
            self.assertEqual((code, lines), (1, []))
            self.assertEqual(err, f"no store at {self.path}: nothing has been recorded yet\n")
            self.assertFalse(os.path.exists(self.state))

    def test_a_config_that_does_not_parse_exits_2_and_an_incomplete_one_1(self):
        for text, expected in (("[servr]\n", 2), (f'[server]\nstate_dir = "{self.state}"\n', 1)):
            with open(self.config, "w") as f:
                f.write(text)
            for command in ("events", "runs"):
                self.assertEqual(self.run_main(command)[0], expected, text)


class Runs(Base):
    def setUp(self):
        super().setUp()
        s = self.open()
        self.worktree = os.path.join(self.tmp.name, "wt")
        os.makedirs(self.worktree)
        # newest first is the order of this list: (id digit, key, outcome, waiting, has a log directory, has a worktree)
        made = (("1", "SWYD-1", "review_ready", False, True, True), ("2", "SWYD-2", "failed", False, False, False),
                ("3", "SWYD-3", None, True, True, True), ("4", "SWYD-4", None, False, True, False), ("5", "SWYD-5", None, False, False, True))
        self.ids = []
        for digit, key, outcome, waiting, logged, has_worktree in made:
            run = f"{digit * 8}-0000-4000-8000-000000000000"
            self.ids.append(run)
            self.now[0] = local(2020, 6, 10 - int(digit), 9, 0)
            s.start_run(run, "ex", "ref-" + key, {"key": key}, "claude", self.worktree if has_worktree else self.worktree + "-" + digit, "b", "c0")
            if waiting:
                s.add_stage(run, 1, "author", "claude", "needs_input")
            if outcome:
                s.end_run(run, outcome)
            if logged:
                os.makedirs(os.path.join(self.state, "logs", run))
                with open(os.path.join(self.state, "logs", run, "1.jsonl"), "w") as f:
                    f.write("x" * 100)

    def test_the_columns_of_the_five_runs(self):
        code, lines, err = self.run_main("runs")
        self.assertEqual(code, 0, err)
        columns = [line.split("  ") for line in lines]
        self.assertEqual([c[0] for c in columns], [r[:8] for r in self.ids])
        self.assertEqual([c[1] for c in columns], ["SWYD-1", "SWYD-2", "SWYD-3", "SWYD-4", "SWYD-5"])
        self.assertEqual([c[2] for c in columns], ["ex"] * 5)
        self.assertEqual([c[5] for c in columns], ["review_ready", "failed", "waiting", "running", "running"])

        def kept(n):
            return f"{os.path.join(self.state, 'logs', self.ids[n])} (100 B)"
        self.assertEqual([c[6] for c in columns], [kept(0), "removed", kept(2), kept(3), "none"])
        self.assertEqual([c[7] for c in columns], [self.worktree, "gone", self.worktree, "gone", self.worktree])
        self.assertEqual(columns[2][4], "-")
        self.assertNotEqual(columns[0][4], "-")

    def test_each_filter_and_together(self):
        def listed(*argv):
            code, lines, err = self.run_main("runs", "--json", *argv)
            self.assertEqual(code, 0, err)
            return [self.ids.index(json.loads(line)["id"]) + 1 for line in lines]
        self.assertEqual(listed("--task", "swyd-3"), [3])
        self.assertEqual(listed("--project", "ex"), [1, 2, 3, 4, 5])
        self.assertEqual(listed("--project", "other"), [])
        self.assertEqual(listed("--outcome", "failed"), [2])
        self.assertEqual(listed("--outcome", "waiting"), [3])
        self.assertEqual(listed("--outcome", "running"), [4, 5])
        self.assertEqual(listed("--since", "2020-06-07"), [1, 2, 3])
        self.assertEqual(listed("--limit", "2"), [1, 2])
        self.assertEqual(listed("--outcome", "running", "--limit", "1"), [4])        # the limit counts what matches
        self.assertEqual(listed("--task", "SWYD-4", "--project", "ex", "--outcome", "running", "--since", "2020-06-01"), [4])

    def test_json_keys(self):
        code, lines, _ = self.run_main("runs", "--json")
        self.assertEqual(code, 0)
        rows = [json.loads(line) for line in lines]
        for key in ("id", "project", "task_ref", "task_snapshot", "worktree", "started_at", "ended_at", "outcome", "status", "logs_path",
                    "logs_bytes", "worktree_exists"):
            self.assertIn(key, rows[0])
        self.assertEqual((rows[0]["logs_bytes"], rows[0]["worktree_exists"]), (100, True))
        self.assertEqual((rows[1]["logs_path"], rows[1]["logs_bytes"], rows[1]["worktree_exists"]), (None, None, False))
        self.assertEqual((rows[2]["outcome"], rows[2]["status"]), (None, "waiting"))


if __name__ == "__main__":
    unittest.main()
