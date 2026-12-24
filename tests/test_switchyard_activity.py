"""Tests for the activity line (design workflow.md section 4.5): drivers/claude.py `activity` and the collector.
Run: python3 -m unittest discover -s tests -v
"""
import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from switchyard.runs import collector
from switchyard.configuration import config  # noqa: E402
from switchyard.agents.drivers import claude  # noqa: E402


def tool(name, **inp):
    return {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": name, "input": inp}]}}


def result(text="ok"):
    return {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": text}]}}


def said(text):
    return {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


def asked(text):
    return {"type": "user", "message": {"role": "user", "content": text}}


def lines(*records):
    return b"".join(json.dumps(r).encode() + b"\n" for r in records)


class Activity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "s.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, data):
        with open(self.path, "wb") as f:
            f.write(data)

    def of(self, *records, status="busy", waiting_for=None, tail=b""):
        self.write(lines(*records) + tail)
        return claude.activity(self.path, status, waiting_for)

    def test_table(self):
        cases = [
            ([asked("hi"), tool("Edit", file_path="/a/b/app.js", old_string="x", new_string="y")], "busy", None, "editing app.js"),
            ([tool("Write", file_path="/a/new.py", content="x")], "busy", None, "editing new.py"),
            ([tool("Read", file_path="/a/b/c.md")], "busy", None, "reading c.md"),
            ([tool("Bash", command="pytest -q\necho done", description="d")], "busy", None, "running pytest -q"),
            ([tool("Agent", description="d", prompt="p")], "busy", None, "waiting for a subagent"),
            ([tool("ToolSearch", query="q")], "busy", None, "using ToolSearch"),
            ([tool("Edit", old_string="x")], "busy", None, "using Edit"),             # key missing
            ([tool("Bash", command="  ")], "busy", None, "using Bash"),               # key empty
            ([tool("Read", file_path=3)], "busy", None, "using Read"),                # key not text
            ([tool("Bash", command="ls"), result()], "busy", None, "thinking"),
            ([said("done"), asked("next")], "busy", None, "thinking"),
            ([said("done")], "idle", None, "waiting for your answer"),
            ([said("working on it")], "busy", None, "writing"),
            ([said("x")], "waiting", None, "waiting for you"),
            ([said("x")], "busy", "permission prompt", "waiting for you: permission prompt"),
        ]
        for records, status, waiting_for, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(self.of(*records, status=status, waiting_for=waiting_for), expected)

    def test_last_tool_call_of_a_message_decides(self):
        record = {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "a", "name": "Read", "input": {"file_path": "/x/one.py"}},
            {"type": "tool_use", "id": "b", "name": "Edit", "input": {"file_path": "/x/two.py"}}]}}
        self.assertEqual(self.of(record), "editing two.py")

    def test_long_command_is_read_from_the_raw_input(self):
        # the transcript message cuts the input at 300 characters, which is no longer JSON
        self.assertEqual(self.of(tool("Write", content="x" * 500, file_path="/a/late.py")), "editing late.py")
        text = self.of(tool("Bash", command="echo " + "y" * 400))
        self.assertEqual(text, "running echo " + "y" * 34 + "…")
        self.assertLessEqual(len(text), claude.ACTIVITY_TEXT)

    def test_odd_waiting_for_and_unreadable_transcripts_do_not_raise(self):
        self.assertEqual(self.of(said("x"), waiting_for={"a": 1}), "writing")
        session = claude.HandSession(agent="claude", session_id="s", id=None, kind="interactive", cwd="/", name=None,
                                     state=None, status="busy", waiting_for=["x"], started_at=0)
        orig, claude.transcript_path = claude.transcript_path, lambda sid: 1 / 0
        self.addCleanup(setattr, claude, "transcript_path", orig)
        self.assertIsNone(claude.session_activity(session))

    def test_an_unreadable_activity_warns_once_per_exception_type_in_ten_minutes(self):
        session = claude.HandSession(agent="claude", session_id="s", id=None, kind="interactive", cwd="/", name=None,
                                     state=None, status="busy", waiting_for=None, started_at=0)
        log = io.StringIO()
        with mock.patch.dict(claude._activity_warned, clear=True), mock.patch.object(claude, "transcript_path", lambda sid: 1 / 0), \
                mock.patch.object(claude.time, "monotonic") as clock, contextlib.redirect_stderr(log):
            for now, lines_so_far in ((1000, 1), (1000 + claude.ACTIVITY_WARN_S - 1, 1), (1000 + claude.ACTIVITY_WARN_S, 2)):
                clock.return_value = now
                self.assertIsNone(claude.session_activity(session))
                self.assertEqual(log.getvalue().count("WARN collector session activity: ZeroDivisionError"), lines_so_far, now)

    def test_first_non_blank_line_and_base_name(self):
        self.assertEqual(self.of(tool("Bash", command="\n  \nls -l\nx")), "running ls -l")
        self.assertEqual(self.of(tool("Read", file_path="/a/b/")), "reading b")
        self.assertEqual(self.of(tool("Read", file_path="/")), "using Read")
        self.assertEqual(self.of(tool("Edit"), ), "using Edit")

    def test_deeply_nested_line_is_skipped(self):
        self.assertEqual(self.of(tool("Read", file_path="/a/r.py"), tail=b"[" * 100_000 + b"\n"), "reading r.py")

    def test_text_is_cut_to_80(self):
        self.assertEqual(len(self.of(said("x"), waiting_for="w" * 200)), 80)

    def test_sidechain_and_bookkeeping_lines_are_skipped(self):
        side = dict(said("sub"), isSidechain=True)
        self.assertEqual(self.of(tool("Read", file_path="/a/r.py"), side, {"type": "mode", "mode": "x"}), "reading r.py")

    def test_incomplete_trailing_line_is_skipped(self):
        self.assertEqual(self.of(tool("Read", file_path="/a/r.py"), tail=b'{"type":"assistant","message":{"rol'), "reading r.py")

    def test_no_message_gives_none(self):
        self.assertIsNone(self.of({"type": "mode", "mode": "x"}))
        self.write(b"")
        self.assertIsNone(claude.activity(self.path, "busy", None))
        self.assertIsNone(claude.activity(None, "busy", None))

    def test_partial_first_line_is_dropped(self):
        old = claude.ACTIVITY_WINDOW
        claude.ACTIVITY_WINDOW = 400
        self.addCleanup(setattr, claude, "ACTIVITY_WINDOW", old)
        data = lines(said("x" * 300), result())       # the window starts inside the first line
        self.write(data)
        self.assertEqual(claude.activity(self.path, "busy", None), "thinking")
        self.write(lines(said("y" * 600)))            # one line longer than the window: it doubles
        self.assertEqual(claude.activity(self.path, "idle", None), "waiting for your answer")

    def test_oversized_last_line(self):
        self.assertEqual(self.of(said("a"), result("z" * 200_000)), "thinking")
        old = claude.ACTIVITY_WINDOW_MAX
        claude.ACTIVITY_WINDOW_MAX = 256 * 1024
        self.addCleanup(setattr, claude, "ACTIVITY_WINDOW_MAX", old)
        self.assertIsNone(self.of(said("a"), result("z" * 400_000)))

    def test_reads_at_most_64_kib_of_a_large_transcript(self):
        self.write(lines(*[asked("line %d " % i + "p" * 40) for i in range(60_000)]) + lines(tool("Read", file_path="/a/z.py")))
        self.assertGreater(os.path.getsize(self.path), 5_000_000)
        asked_bytes = []

        class Counting:
            def __init__(self, f):
                self.f = f

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.f.close()

            def seek(self, *a):
                return self.f.seek(*a)

            def read(self, n=-1):
                asked_bytes.append(n)
                return self.f.read(n)

        self.assertEqual(claude.activity(self.path, "busy", None, opener=lambda p, m: Counting(open(p, m))), "reading z.py")
        self.assertLessEqual(sum(asked_bytes), 64 * 1024)


class CollectorActivity(unittest.TestCase):
    def test_live_sessions_carry_activity(self):
        with tempfile.TemporaryDirectory() as tmp:
            projects = os.path.join(tmp, "projects", "-x")
            os.makedirs(projects)
            with open(os.path.join(projects, "s-live.jsonl"), "wb") as f:
                f.write(lines(tool("Edit", file_path="/r/app.js", old_string="a", new_string="b")))
            with open(os.path.join(projects, "s-gone.jsonl"), "wb") as f:
                f.write(lines(tool("Edit", file_path="/r/old.js", old_string="a", new_string="b")))
            entries = [{"sessionId": "s-live", "id": "abc", "kind": "background", "cwd": tmp, "name": "n", "state": "working",
                        "status": "busy", "startedAt": 1},
                       {"sessionId": "s-gone", "id": "def", "kind": "background", "cwd": tmp, "name": "m", "state": "stopped",
                        "startedAt": 2},
                       {"sessionId": "s-nofile", "kind": "interactive", "cwd": tmp, "status": "idle", "startedAt": 3}]
            log = os.path.join(tmp, "calls.log")
            fake = os.path.join(tmp, "claude")
            with open(fake, "w") as f:
                f.write("#!/bin/sh\necho \"$@\" >> %s\ncat <<'EOF'\n%s\nEOF\n" % (log, json.dumps(entries)))
            os.chmod(fake, os.stat(fake).st_mode | stat.S_IEXEC)
            cfg = config.parse({
                "usage": {"ceiling_pct": {"five_hour": 80, "seven_day": 85}, "max_age_s": 900},
                "agents": {"claude": {"command": fake}},
                "trackers": {"t": {"command": ["true"]}},
                "projects": [{"id": "ex", "repo": tmp, "default_branch": "main", "tracker": "t", "tracker_project": "P"}]})
            saved, claude.PROJECTS_DIR = claude.PROJECTS_DIR, os.path.join(tmp, "projects")
            try:
                c = collector.Collector(cfg)
                c.run_source("hand_sessions")
            finally:
                claude.PROJECTS_DIR = saved
            got = {s["session_id"]: s["activity"] for s in c.state()[1]["hand_sessions"]}
            self.assertEqual(got, {"s-live": "editing app.js", "s-gone": None, "s-nofile": None})
            with open(log) as f:
                self.assertEqual(f.read().split("\n")[:-1], ["agents --json --all"])    # no other process, no model


class ToolInUse(unittest.TestCase):
    def test_the_last_tool_called_in_an_assistant_line_is_named_and_nothing_else_is_read(self):
        line = lambda record: json.dumps(record, separators=(",", ":"))
        self.assertEqual(claude.tool_in_use(line(tool("Read", file_path="/a"))), "Read")
        both = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read", "input": {}}, {"type": "tool_use", "name": "Edit", "input": {}}]}}
        self.assertEqual(claude.tool_in_use(line(both)), "Edit")
        self.assertIsNone(claude.tool_in_use(line(said("thinking aloud"))))
        for odd in ("not json", "[1]", '{"message": 3}', '{"message": {"content": "x"}}', '{"message": {"content": [{"type": "tool_use", "name": 5}]}}'):
            self.assertIsNone(claude.tool_in_use(odd), odd)
        self.assertEqual(len(claude.tool_in_use(line(tool("x" * 500)))), claude.TOOL_NAME_MAX)


if __name__ == "__main__":
    unittest.main()
