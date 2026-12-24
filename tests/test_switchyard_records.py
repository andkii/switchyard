"""`switchyard events` and `switchyard runs` (docs/designs/observability.md 4.7): every filter alone and together, the text
line, the JSON, the exit codes, the store that is never created, and the columns of the runs table.
Run: python3 -m unittest tests.test_switchyard_records
"""
import contextlib
import io
import json
import os
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)

from switchyard.__main__ import main  # noqa: E402
from switchyard.core import logs  # noqa: E402
from switchyard.runs import records, store  # noqa: E402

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

    def run_into_a_closed_pipe(self, *argv):
        """The exit code of main(argv) with stdout and stderr on one pipe nobody reads any more (`2>&1 | head`)."""
        read_end, write_end = os.pipe()
        os.close(read_end)
        with os.fdopen(os.dup(write_end), "w", buffering=1) as err, os.fdopen(write_end, "w") as out, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            return main([*argv, "--config", self.config])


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

    def test_a_limit_under_1_is_refused_and_over_500_is_capped(self):
        for command in ("events", "runs"):
            for value in ("0", "-5", "x"):
                code, lines, err = self.run_main(command, "--limit", value)
                self.assertEqual((code, lines), (2, []), (command, value))
                self.assertIn("--limit", err)
        s = self.open()
        with s.transaction():
            for _ in range(records.MAX_LIMIT):
                s.event("usage", {"agent": "claude"})
        self.assertEqual(len(self.rows("--limit", "1000")), 500)
        for value in (0, -5):
            self.assertEqual(records.query(s, limit=value), [])
            self.assertEqual(records.runs_listing(s, self.state, limit=value), [])

    def test_a_closed_output_ends_with_one_line_and_1(self):
        for command in ("events", "runs"):
            read_end, write_end = os.pipe()
            os.close(read_end)              # what `head` does once it has its lines
            err = io.StringIO()
            with os.fdopen(write_end, "w") as out, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main([command, "--json", "--config", self.config])
            self.assertEqual((code, err.getvalue()), (1, "switchyard: the output was closed before the end of the listing\n"), command)

    def test_a_closed_output_that_stderr_shares_ends_with_1_and_no_exception(self):
        for command in ("events", "runs"):
            self.assertEqual(self.run_into_a_closed_pipe(command), 1, command)

    def test_stored_data_that_is_no_json_object_is_a_row_that_says_so(self):
        s = self.open()
        damaged = ('{"what": "com', "[1]", "null", '"what"')
        for text in damaged:
            s.db.execute("INSERT INTO events (at, kind, data, level) VALUES (1, 'tracker_error', ?, 'error')", (text,))
        for text in ('{"action": "seen", "ev', '["seen"]', '{"action": "seen", "events": 5}'):          # marks that name nothing
            s.db.execute("INSERT INTO events (at, kind, data, level) VALUES (1, 'owner_action', ?, 'info')", (text,))
        code, lines, err = self.run_main("events", "--errors")
        self.assertEqual((code, len(lines)), (0, len(damaged) + 2), err)             # the two readable errors are listed too
        for line in lines[:len(damaged)]:
            self.assertRegex(line, r" error tracker_error the stored data is not readable$")
        self.assertEqual([(r["data"], r["seen"]) for r in self.rows("--errors")[:len(damaged)]], [({}, False)] * len(damaged))

    def test_an_output_that_is_not_utf_8_shows_what_it_cannot_encode_escaped(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.open().event("git_error", {"what": "push", "error": "caf\u00e9 \u65e5"})
        raw = io.BytesIO()
        out = io.TextIOWrapper(raw, encoding="ascii")
        with contextlib.redirect_stdout(out):
            code = main(["events", "--limit", "1", "--config", self.config])
        self.assertEqual(code, 0)
        self.assertTrue(raw.getvalue().endswith(b" what=push error=caf\\xe9 \\u65e5\n"), raw.getvalue())

    def test_an_unknown_kind_or_outcome_is_refused_and_the_valid_ones_are_named(self):
        for argv, valid in ((["events", "--kind", "git_eror"], store.EVENT_KINDS), (["runs", "--outcome", "fialed"], (*store.OUTCOMES, "running", "waiting"))):
            code, lines, err = self.run_main(*argv)
            self.assertEqual((code, lines), (2, []), argv)
            self.assertIn(argv[2], err)
            for name in valid:
                self.assertIn(name, err)


class Unreadable(Base):
    def assert_one_line(self, command, reason):
        code, lines, err = self.run_main(command)
        self.assertEqual((code, lines), (1, []), command)
        self.assertEqual(err, f"cannot read the store at {self.path}: {reason}\n")

    def test_a_file_that_is_no_database(self):
        os.makedirs(self.state)
        with open(self.path, "w") as f:
            f.write("not a database\n" * 100)
        for command in ("events", "runs"):
            self.assert_one_line(command, "file is not a database")

    def test_a_read_that_fails(self):
        self.open()
        for command, name in (("events", "query"), ("runs", "runs_listing")):
            with mock.patch.object(records, name, side_effect=sqlite3.OperationalError("database is locked")):
                self.assert_one_line(command, "database is locked")


class OldStore(Base):
    """A store made before the stages, runs and events tables gained their columns."""

    def setUp(self):
        super().setUp()
        os.makedirs(self.state)
        db = sqlite3.connect(self.path)
        db.executescript(store.SCHEMA)          # the columns added at open are not in it
        db.execute("INSERT INTO runs (id, project, task_ref, task_snapshot, author, worktree, branch, base_commit, started_at) "
                   "VALUES (?, 'ex', 'r1', '{}', 'claude', '/w', 'b', 'c', 1)", (RUN_A,))
        db.execute("INSERT INTO events (at, run_id, kind, data) VALUES (1, ?, 'run_started', '{}')", (RUN_A,))
        db.commit()
        db.close()

    def test_events_and_runs_read_it(self):
        for command, key in (("events", "run_id"), ("runs", "id")):
            code, lines, err = self.run_main(command, "--json")
            self.assertEqual(code, 0, err)
            self.assertEqual([json.loads(line)[key] for line in lines], [RUN_A], command)

    def test_an_open_while_another_process_adds_the_columns_waits(self):
        other = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")
        other.execute("ALTER TABLE stages ADD COLUMN pid INTEGER")          # the first column an open adds to this store
        failed = []

        def open_it():
            try:
                store.Store(self.path).close()
            except Exception as err:
                failed.append(err)

        opening = threading.Thread(target=open_it)
        opening.start()
        time.sleep(0.5)                 # time for it to reach the column the other has not committed yet
        other.execute("COMMIT")
        opening.join(20)
        self.assertFalse(opening.is_alive())
        self.assertEqual(failed, [])


class NoStore(Base):
    def test_a_missing_store_exits_1_and_is_not_created(self):
        for command in ("events", "runs"):
            code, lines, err = self.run_main(command)
            self.assertEqual((code, lines), (1, []))
            self.assertEqual(err, f"no store at {self.path}: nothing has been recorded yet\n")
            self.assertFalse(os.path.exists(self.state))
            self.assertEqual(self.run_into_a_closed_pipe(command), 1)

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

    def test_a_run_whose_answer_is_on_its_way_is_running(self):
        s = self.open()
        with s.transaction():
            s.set_position(self.ids[2], "waiting")
        self.assertTrue(s.begin_answer(self.ids[2], 0, "yes"))          # the asking stage's row is still the last one
        for outcome, expected in (("waiting", []), ("running", self.ids[2:])):
            code, lines, err = self.run_main("runs", "--json", "--outcome", outcome)
            self.assertEqual(code, 0, err)
            self.assertEqual([json.loads(line)["id"] for line in lines], expected, outcome)

    def test_the_limit_is_capped(self):
        with mock.patch.object(records, "MAX_LIMIT", 2):
            code, lines, err = self.run_main("runs", "--limit", "9")
        self.assertEqual((code, len(lines)), (0, 2), err)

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
