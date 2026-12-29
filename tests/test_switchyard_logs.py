"""The one log function (docs/designs/observability.md section 4.1): the line format for every source, the call sites of
collector, scheduler, tracker, store and web, the scrubbing of known secrets, and that a log call never raises; where the log
goes (4.5), the hooks for uncaught exceptions (4.6), a scan of the source for other writers of stderr, and that no secret is
written anywhere (section 6, AC8).
Run: python3 -m unittest tests.test_switchyard_logs
"""
import ast
import contextlib
import errno
import glob
import http.client
import io
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(__file__))

from switchyard.runs import collector, scheduler, store
from switchyard.configuration import config
from switchyard.core import credentials, endpoint, logs
from switchyard.integrations import tracker  # noqa: E402
from switchyard import web  # noqa: E402
from test_switchyard_collector import make_config  # noqa: E402

# The grammar of section 4.1.
LINE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d[+-]\d{4} (INFO|WARN|ERROR) [a-z][a-z0-9_]{0,11} "
                  r"(\[(run|wf|task)=\S+( (run|wf|task)=\S+)*\] )?\S.*$")
SECRET = "sk-live-0123456789abcdef0123"          # 24 characters
TOKEN = "test-token-0123456789"
PACKAGE = os.path.join(ROOT, "switchyard")
# The foreground commands, the adapters and mcp.py (their own processes): their stderr is their report, not the server's log.
MAY_WRITE_STDERR = {"__main__.py", "configuration/init.py", "cli/service.py", "cli/history.py", "adapters/local.py", "adapters/plane.py",
                    "adapters/github.py", "agents/mcp.py"}


def restore_globals(test):
    """What `serve` and `install_hooks` change for the whole process, put back after `test`."""
    test.addCleanup(setattr, threading, "excepthook", threading.excepthook)
    test.addCleanup(setattr, sys, "excepthook", sys.excepthook)
    test.addCleanup(logs.set_secrets, None)


def web_config(directory, **server):
    return config.parse({
        "server": {"state_dir": os.path.join(directory, "state"), **server},
        "usage": {"ceiling_pct": {"five_hour": 80, "seven_day": 85}, "max_age_s": 900},
        "agents": {"claude": {"command": "claude"}},
        "trackers": {"t": {"command": ["true"]}},
        "projects": [{"id": "ex", "repo": directory, "default_branch": "main", "tracker": "t", "tracker_project": "P"}],
    })


def scan(source, where):
    """What in the module `where` (relative to switchyard/) breaks the rule that the server writes to stderr through `logs` alone."""
    def is_stderr(node):
        return ast.unparse(node) == "sys.stderr"

    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
        writes = (name == "print" and any(k.arg == "file" and is_stderr(k.value) for k in node.keywords)) or \
            (name in ("write", "writelines") and isinstance(func, ast.Attribute) and is_stderr(func.value))
        if writes and where not in MAY_WRITE_STDERR:
            found.append(f"{where}:{node.lineno}: writes to stderr past logs")
        if name == "logger" and not (node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value in logs.SOURCES):
            found.append(f"{where}:{node.lineno}: a logger name that is not in logs.SOURCES")
    return found


def capture(call):
    """What `call()` wrote to stderr, split into lines (the text is checked to end with one newline)."""
    buffer = io.StringIO()
    with contextlib.redirect_stderr(buffer):
        call()
    text = buffer.getvalue()
    if text:
        assert text.endswith("\n"), repr(text)
    return text.splitlines(), text


class Gated(io.StringIO):
    """A stream whose writes wait until `gate` is set, then take `delay` seconds."""

    def __init__(self):
        super().__init__()
        self.inside, self.gate, self.delay = threading.Event(), threading.Event(), 0.0

    def write(self, text):
        self.inside.set()
        self.gate.wait(10)
        time.sleep(self.delay)
        return super().write(text)


def until(condition):
    """Whether `condition()` became true within 10 seconds."""
    deadline = time.monotonic() + 10
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    return condition()


def stuck_stderr(test, blocking=True):
    """sys.stderr, until `test` ends, is a full pipe that nobody reads. Returns a function that starts reading it, waits for
    everything logged so far and returns the lines that were written. `blocking` False: its descriptor stays non-blocking."""
    read_fd, write_fd = os.pipe()
    os.set_blocking(write_fd, False)
    filled = 0
    for chunk in (b"x" * 4096, b"x"):               # then byte by byte, so that not even a short line fits
        with contextlib.suppress(BlockingIOError):
            while True:
                filled += os.write(write_fd, chunk)
    os.set_blocking(write_fd, blocking)
    stream = os.fdopen(write_fd, "w")
    redirect = contextlib.redirect_stderr(stream)
    redirect.__enter__()
    received = bytearray()

    def drain():
        while chunk := os.read(read_fd, 65536):
            received.extend(chunk)
    reader = threading.Thread(target=drain, daemon=True)

    def lines():
        if reader.ident is None:
            reader.start()
        deadline = time.monotonic() + 10
        while logs._writer.pending and time.monotonic() < deadline:     # a full queue would drop the end marker
            time.sleep(0.01)
        end = f"end-{secrets.token_hex(8)}"
        logs.logger("web").info(end)
        while end.encode() not in received and time.monotonic() < deadline:
            time.sleep(0.01)
        text = bytes(received[filled:]).decode()
        test.assertIn(end, text)
        return text[:text.index(end)].splitlines()[:-1]

    def finish():
        try:
            lines()
        finally:
            redirect.__exit__(None, None, None)
            stream.close()
            reader.join(10)
            os.close(read_fd)
    test.addCleanup(finish)
    return lines


class Reset(unittest.TestCase):
    def setUp(self):
        logs.set_secrets(None)
        self.addCleanup(logs.set_secrets, None)


class Format(Reset):
    def test_every_source_matches_the_grammar_with_and_without_context(self):
        self.assertEqual(len(logs.SOURCES), 8)
        messages = ["plain", "two\nlines\r\nand\x00a\x1b[31m control", "x" * 5000, "  leading spaces", "", "é ü 日本"]
        for source in logs.SOURCES:
            log = logs.logger(source)
            for message in messages:
                for context in ({}, {"run": "ab12cd34ef56", "wf": "99887766aa", "task": "SWYD-33"}, {"task": "a b\nc"}):
                    for level in (log.info, log.warn, log.error):
                        lines, text = capture(lambda: level(message, **context))
                        self.assertEqual(len(lines), 1, (source, message, text))
                        self.assertRegex(lines[0], LINE)
                        self.assertIn(f" {source} ", lines[0])

    def test_the_context_has_the_first_8_characters_and_the_message_is_one_line(self):
        lines, _ = capture(lambda: logs.logger("scheduler").error("a\r\nb\x07", run="ab12cd34ef56", wf="99887766aa", task="SWYD-33"))
        self.assertRegex(lines[0], r" ERROR scheduler \[run=ab12cd34 wf=99887766 task=SWYD-33\] a\\n\\nb\?$")
        lines, _ = capture(lambda: logs.logger("store").info("m"))
        self.assertRegex(lines[0], r" INFO store m$")

    def test_a_long_message_is_cut_at_2000_characters_and_says_how_many_were_dropped(self):
        lines, _ = capture(lambda: logs.logger("web").warn("y" * 5000))
        self.assertTrue(lines[0].endswith("y" * 2000 + "…(+3000)"), lines[0][-40:])

    def test_trailing_whitespace_and_newlines_are_dropped(self):
        lines, _ = capture(lambda: logs.logger("web").info("done  \n\n  "))
        self.assertRegex(lines[0], r" INFO web done$")
        lines, _ = capture(lambda: logs.logger("web").info(" \n "))
        self.assertRegex(lines[0], r" INFO web \(no message\)$")

    def test_a_long_context_value_is_cut_like_a_message(self):
        lines, _ = capture(lambda: logs.logger("web").info("m", task="t" * 5000))
        self.assertRegex(lines[0], LINE)
        self.assertIn("task=" + "t" * 2000 + "…(+3000)] m", lines[0])

    def test_the_zone_is_the_local_one_as_plus_hhmm(self):
        lines, _ = capture(lambda: logs.logger("web").info("m"))
        zone = time.strftime("%z")
        self.assertIn(zone, lines[0].split(" ")[1])

    def test_an_unknown_source_is_refused(self):
        with self.assertRaises(ValueError):
            logs.logger("githost")


class CallSites(unittest.TestCase):
    def test_the_collector_logs_a_failed_source(self):
        def broken():
            raise RuntimeError("probe failed")
        with tempfile.TemporaryDirectory() as tmp:
            c = collector.Collector(make_config(tmp, ["true"]), sources={"hand_sessions": broken})
            lines, _ = capture(lambda: c.run_source("hand_sessions"))
        self.assertEqual(len(lines), 1)
        self.assertRegex(lines[0], LINE)
        self.assertRegex(lines[0], r" ERROR collector hand_sessions: probe failed$")

    def test_the_scheduler_logs_a_failing_duty(self):
        config = types.SimpleNamespace(server=types.SimpleNamespace(state_dir="/nonexistent"), projects=[])
        sched = scheduler.Scheduler(config, types.SimpleNamespace(store=mock.Mock()), None)     # the duty's event goes to it
        with mock.patch.object(sched, "check_crossings", side_effect=OSError("disk")), \
                mock.patch.object(sched, "rearm"), mock.patch.object(sched, "observe_prs"), mock.patch.object(sched, "ready_workflows"), \
                mock.patch.object(sched, "dispatch_ready"), mock.patch.object(sched, "retention"):
            lines, _ = capture(lambda: sched.tick(0))
        self.assertEqual(len(lines), 1, lines)
        self.assertRegex(lines[0], LINE)
        self.assertRegex(lines[0], r" ERROR scheduler duty: OSError: disk$")      # a patched duty has no __name__

    def test_the_tracker_logs_its_timing_and_the_adapters_stderr_with_the_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = os.path.join(tmp, "adapter.py")
            with open(script, "w") as f:
                f.write("import sys\nsys.stderr.write('slow page\\n')\nprint('{}')\n")
            lines, _ = capture(lambda: tracker.call([sys.executable, script], {"op": "fetch", "project": "P", "ref": "SWYD-7"}))
        self.assertEqual(len(lines), 2, lines)
        for line in lines:
            self.assertRegex(line, LINE)
            self.assertRegex(line, r" INFO tracker \[task=SWYD-7\] fetch P: ")
        self.assertTrue(lines[0].endswith("fetch P: slow page"))
        self.assertRegex(lines[1], r"fetch P: \d+\.\d\ds$")

    def test_a_tracker_request_without_a_ref_has_no_task_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = os.path.join(tmp, "adapter.py")
            with open(script, "w") as f:
                f.write("print('{}')\n")
            lines, _ = capture(lambda: tracker.call([sys.executable, script], {"op": "list", "project": "P"}))
        self.assertEqual(len(lines), 1)
        self.assertRegex(lines[0], LINE)
        self.assertRegex(lines[0], r" INFO tracker list P: ")

    def test_the_store_logs_a_page_that_cannot_be_told_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = store.Store(os.path.join(tmp, "s.sqlite3"))
            self.addCleanup(s.close)

            def refuse():
                raise RuntimeError("no page")
            s.on_change = refuse
            lines, _ = capture(lambda: (s.changed(), s.changed()))
        self.assertEqual(len(lines), 1, lines)
        self.assertRegex(lines[0], LINE)
        self.assertRegex(lines[0], r" ERROR store telling the page failed: RuntimeError: no page$")


class Secrets(Reset):
    def test_a_value_from_the_provider_is_replaced_and_without_a_provider_it_is_not(self):
        lines, _ = capture(lambda: logs.logger("web").info(f"token {SECRET} used"))
        self.assertIn(SECRET, lines[0])                      # not vacuous: nothing is replaced without a provider
        logs.set_secrets(lambda: [SECRET])
        lines, text = capture(lambda: logs.logger("web").info(f"token {SECRET} used"))
        self.assertNotIn(SECRET, text)
        self.assertRegex(lines[0], r"token \*\*\* used$")

    def test_a_secret_in_the_context_is_replaced(self):
        logs.set_secrets(lambda: [SECRET])
        lines, text = capture(lambda: logs.logger("web").info("m", task=SECRET, run=SECRET, wf=SECRET))
        self.assertNotIn(SECRET, text)
        self.assertRegex(lines[0], LINE)
        self.assertIn("task=***", lines[0])

    def test_a_run_id_that_is_a_secret_shows_none_of_it(self):
        logs.set_secrets(lambda: [SECRET])
        _, text = capture(lambda: logs.logger("web").info("m", run=SECRET, wf=SECRET))       # cut to 8 first, "sk-live-" would show
        self.assertNotIn("sk-", text)

    def test_a_line_logged_while_another_thread_refreshes_does_not_use_the_older_values(self):
        inside, release, values = threading.Event(), threading.Event(), [["old-value-123456"]]

        def provider():
            if threading.current_thread().name == "slow":
                seen = values[0]
                inside.set()
                release.wait(5)
                return seen
            return values[0]
        logs.set_secrets(provider)
        capture(lambda: logs.logger("web").info("prime"))
        logs.forget_secrets()
        slow = threading.Thread(target=logs.known_secrets, name="slow")
        slow.start()
        self.assertTrue(inside.wait(5))
        values[0] = [SECRET]
        logs.forget_secrets()                                   # saved while the slow refresh holds the old list
        self.assertEqual(logs.known_secrets(), (SECRET,))
        release.set()
        slow.join(5)
        self.assertEqual(logs.known_secrets(), (SECRET,))       # the older answer did not replace the newer one

    def test_forget_secrets_keeps_scrubbing_if_the_provider_then_raises(self):
        state = {"fail": False}

        def provider():
            if state["fail"]:
                raise OSError("file half written")
            return [SECRET]
        logs.set_secrets(provider)
        capture(lambda: logs.logger("web").info("prime"))
        logs.forget_secrets()
        state["fail"] = True
        _, text = capture(lambda: logs.logger("web").info(f"token {SECRET}"))
        self.assertNotIn(SECRET, text)

    def test_a_secret_is_replaced_before_the_message_is_cut(self):
        logs.set_secrets(lambda: [SECRET])
        _, text = capture(lambda: logs.logger("web").info("z" * 1995 + SECRET))       # cut first, 5 characters of it would show
        self.assertIn("z" * 1995 + "***", text)
        self.assertNotIn("sk-", text)

    def test_the_provider_is_called_once_in_5_seconds_and_again_after_forget_secrets(self):
        values = [[SECRET]]
        calls = []

        def provider():
            calls.append(1)
            return values[0]
        logs.set_secrets(provider)
        log = logs.logger("web")
        clock = mock.patch.object(logs.time, "monotonic", return_value=1000.0)
        with clock as monotonic:
            capture(lambda: (log.info("a"), log.info("b")))
            self.assertEqual(len(calls), 1)
            other = "another-secret-value-9876"
            values[0] = [other]
            monotonic.return_value = 1004.9
            _, text = capture(lambda: log.info(f"{other} {SECRET}"))
            self.assertEqual(len(calls), 1)                      # still the cached value
            self.assertIn(other, text)
            logs.forget_secrets()
            _, text = capture(lambda: log.info(f"{other} {SECRET}"))
            self.assertEqual(len(calls), 2)
            self.assertNotIn(other, text)
            self.assertIn(SECRET, text)                          # the new provider value is the one in use
            monotonic.return_value = 1010.0
            capture(lambda: log.info("later"))
            self.assertEqual(len(calls), 3)

    def test_a_provider_that_raises_keeps_the_cached_values(self):
        state = {"fail": False}

        def provider():
            if state["fail"]:
                raise RuntimeError("no file")
            return [SECRET]
        logs.set_secrets(provider)
        with mock.patch.object(logs.time, "monotonic", return_value=1000.0) as monotonic:
            capture(lambda: logs.logger("web").info("prime"))
            state["fail"] = True
            monotonic.return_value = 1006.0
            lines, text = capture(lambda: logs.logger("web").info(f"has {SECRET}"))
        self.assertEqual(len(lines), 1)
        self.assertNotIn(SECRET, text)


class NeverRaises(Reset):
    def test_a_closed_stderr_does_not_raise(self):
        closed = io.StringIO()
        closed.close()
        with mock.patch.object(sys, "stderr", closed):
            logs.logger("web").error("nowhere to go")
        with mock.patch.object(sys, "stderr", None):
            logs.logger("web").error("nowhere to go")

    def test_a_provider_that_raises_does_not_raise(self):
        def provider():
            raise RuntimeError("boom")
        logs.set_secrets(provider)
        lines, _ = capture(lambda: logs.logger("web").info("still logged"))
        self.assertEqual(len(lines), 1)

    def test_a_message_that_cannot_be_turned_to_text_does_not_raise(self):
        class Bad:
            def __str__(self):
                raise RuntimeError("no text")
        capture(lambda: logs.logger("web").info(Bad()))


class Stalled(Reset):
    """A stderr that takes nothing holds up no caller; what cannot be written is dropped and counted."""

    def test_log_calls_return_while_stderr_is_full_and_the_lines_come_in_order_later(self):
        lines = stuck_stderr(self)
        done = threading.Event()

        def work():
            for n in range(20):
                logs.logger("web").info(f"line {n}")
            done.set()
        threading.Thread(target=work, daemon=True).start()
        self.assertTrue(done.wait(5))
        written = lines()
        self.assertEqual([x.split(" web ")[1] for x in written], [f"line {n}" for n in range(20)])

    def test_lines_beyond_the_queue_are_dropped_and_a_later_line_says_how_many(self):
        with mock.patch.object(logs, "MAX_PENDING", 2):
            lines = stuck_stderr(self)
            for n in range(6):      # the writer holds the first, two wait, three are dropped
                logs.logger("web").info(f"line {n}")
            written = lines()
        for line in written:
            self.assertRegex(line, LINE)
        self.assertEqual([x.split(" web ")[1] for x in written],
                         ["line 0", "line 1", "line 2", "3 log line(s) could not be written and were dropped"])

    def test_lines_whose_write_fails_are_counted_before_the_next_one(self):
        class Flaky(io.StringIO):
            broken = True

            def write(self, text):
                if self.broken:
                    raise OSError("terminal gone")
                return super().write(text)
        stream = Flaky()
        with contextlib.redirect_stderr(stream):
            logs.logger("web").info("lost 1")
            logs.logger("web").info("lost 2")
            stream.broken = False
            logs.logger("web").info("back")
        self.assertEqual([x.split(" web ")[1] for x in stream.getvalue().splitlines()],
                         ["2 log line(s) could not be written and were dropped", "back"])

    def fresh_writer(self):
        patch = mock.patch.object(logs, "_writer", logs._Writer())
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_line_that_finds_no_writer_thread_is_counted(self):
        self.fresh_writer()
        stream = io.StringIO()
        with contextlib.redirect_stderr(stream):
            with mock.patch.object(logs.threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
                logs.logger("web").info("lost")
            logs.logger("web").info("back")
        self.assertEqual([x.split(" web ")[1] for x in stream.getvalue().splitlines()],
                         ["1 log line(s) could not be written and were dropped", "back"])

    def test_a_line_cut_off_by_a_failed_write_is_not_joined_to_the_next(self):
        self.fresh_writer()
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, read_fd)
        real, calls = os.write, []

        def write(fd, data):
            if fd != write_fd:
                return real(fd, data)
            calls.append(data)
            if len(calls) == 1:
                return real(fd, data[:10])
            if len(calls) == 2:
                raise OSError(errno.ENOSPC, "no space left")
            return real(fd, data)
        with os.fdopen(write_fd, "w") as stream, contextlib.redirect_stderr(stream), \
                mock.patch.object(logs.os, "write", write), mock.patch.object(logs, "WRITE_WAIT_S", 10):
            logs.logger("web").info("cut")
            logs.logger("web").info("next")
        written = os.read(read_fd, 65536).decode().split("\n")
        self.assertEqual((len(written), len(written[0]), written[-1]), (4, 10, ""), written)
        self.assertRegex(written[1], LINE)
        self.assertEqual([x.split(" web ")[1] for x in written[1:3]],
                         ["1 log line(s) could not be written and were dropped", "next"])

    def test_a_non_blocking_descriptor_is_waited_for_and_loses_nothing(self):
        self.fresh_writer()
        lines = stuck_stderr(self, blocking=False)
        for n in range(3):
            logs.logger("web").info(f"line {n}")
        self.assertEqual([x.split(" web ")[1] for x in lines()], [f"line {n}" for n in range(3)])

    def test_a_line_that_a_non_blocking_descriptor_takes_in_parts_is_written_whole(self):
        self.fresh_writer()
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, read_fd)
        real, calls = os.write, []

        def write(fd, data):
            if fd != write_fd:
                return real(fd, data)
            calls.append(data)
            if len(calls) == 1:
                return real(fd, data[:10])
            if len(calls) == 2:
                raise BlockingIOError(errno.EAGAIN, "would block")
            return real(fd, data)
        with os.fdopen(write_fd, "w") as stream, contextlib.redirect_stderr(stream), \
                mock.patch.object(logs.os, "write", write), mock.patch.object(logs, "WRITE_WAIT_S", 10):
            logs.logger("web").info("whole")
        written = os.read(read_fd, 65536).decode()
        self.assertEqual((len(calls), written.count("\n")), (3, 1), written)
        self.assertRegex(written.rstrip("\n"), LINE)
        self.assertTrue(written.endswith(" web whole\n"), written)

    def test_calls_wait_for_their_line_again_once_the_queue_has_run_empty(self):
        self.fresh_writer()
        stream = Gated()
        with contextlib.redirect_stderr(stream):
            with mock.patch.object(logs, "WRITE_WAIT_S", 0.05):
                logs.logger("web").info("held")             # waits in vain
            self.assertTrue(logs._writer.stalled)
            stream.gate.set()
            self.assertTrue(until(lambda: not logs._writer.stalled), "still stalled with nothing left to write")
            stream.delay = 0.2                              # a call that does not wait would return before its line is there
            with mock.patch.object(logs, "WRITE_WAIT_S", 10):
                logs.logger("web").info("waited for")
            self.assertIn(" web waited for\n", stream.getvalue())

    def test_dropped_lines_are_told_of_when_nothing_follows(self):
        self.fresh_writer()
        stream = Gated()
        with contextlib.redirect_stderr(stream), mock.patch.object(logs, "MAX_PENDING", 2), \
                mock.patch.object(logs, "WRITE_WAIT_S", 0.05):
            logs.logger("web").info("line 0")
            self.assertTrue(stream.inside.wait(10))         # the writer holds it: the queue is empty
            for n in range(1, 6):
                logs.logger("web").info(f"line {n}")
            stream.gate.set()                               # nothing is logged from here on
            self.assertTrue(until(lambda: stream.getvalue().count("\n") == 4), stream.getvalue())
        self.assertEqual([x.split(" web ")[1] for x in stream.getvalue().splitlines()],
                         ["line 0", "line 1", "line 2", "3 log line(s) could not be written and were dropped"])

    def from_threads(self, threads, each):
        """`each` lines from each of `threads` threads that start together; returns when every call has."""
        start = threading.Barrier(threads)

        def work(t):
            start.wait(10)
            for n in range(each):
                logs.logger("web").info(f"thread {t} line {n}")
        workers = [threading.Thread(target=work, args=(t,), daemon=True) for t in range(threads)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(8)          # less than a Gated stream holds a write, so a caller that waits for it is seen
            self.assertFalse(worker.is_alive(), "a log call did not return")

    @staticmethod
    def told(text):
        """Of what was written: the line numbers of each thread in the order written, and how many lines are said to be dropped."""
        numbers, dropped = {}, 0
        for line in text.splitlines():
            message = line.split(" web ")[1]
            if message.endswith("could not be written and were dropped"):
                dropped += int(message.split()[0])
            else:
                _, thread, _, n = message.split()
                numbers.setdefault(int(thread), []).append(int(n))
        return numbers, dropped

    def test_lines_of_several_threads_are_all_written_each_threads_in_order(self):
        self.fresh_writer()
        stream = io.StringIO()
        with contextlib.redirect_stderr(stream), mock.patch.object(logs, "WRITE_WAIT_S", 10):
            self.from_threads(8, 50)
            logs.drain()
        self.assertEqual(self.told(stream.getvalue()), ({t: list(range(50)) for t in range(8)}, 0))

    def test_lines_of_several_threads_on_a_stalled_stderr_are_each_written_or_counted(self):
        self.fresh_writer()
        stream = Gated()
        self.addCleanup(stream.gate.set)

        def accounted():
            numbers, dropped = self.told(stream.getvalue())
            return sum(map(len, numbers.values())) + dropped
        with contextlib.redirect_stderr(stream), mock.patch.object(logs, "MAX_PENDING", 10), \
                mock.patch.object(logs, "WRITE_WAIT_S", 0.05):
            self.from_threads(8, 20)
            self.assertTrue(logs._writer.stalled)
            stream.gate.set()                               # nothing is logged from here on
            self.assertTrue(until(lambda: accounted() == 160 and not logs._writer.stalled), stream.getvalue())
        numbers, dropped = self.told(stream.getvalue())
        self.assertEqual(accounted(), 160)
        self.assertGreaterEqual(dropped, 149)               # at most the one being written and the 10 that wait got through
        for written in numbers.values():
            self.assertEqual(written, sorted(set(written)))


class Instructions(Reset):
    """A line for stdout that cannot be written is told of on stderr, and stdout gets no log line."""

    LOST = r" WARN web an instruction line could not be written to stdout \({}\); `switchyard url` prints "

    def setUp(self):
        super().setUp()
        for name, writer in (("_writer", logs._Writer()), ("_owner", logs._Writer(logs._owner_line_lost))):
            patch = mock.patch.object(logs, name, writer)
            patch.start()
            self.addCleanup(patch.stop)

    def tell(self, stdout, *texts):
        """`texts` told to the owner with `stdout` as sys.stdout; returns the lines on stderr."""
        def call():
            with contextlib.redirect_stdout(stdout), mock.patch.object(logs, "WRITE_WAIT_S", 10):
                for text in texts:
                    logs.tell_owner(text)
                logs.drain()
        return capture(call)[0]

    def test_a_failed_write_is_logged_on_stderr_and_the_next_line_stands_alone_on_stdout(self):
        class Flaky(io.StringIO):
            broken = True

            def write(self, text):
                if self.broken:
                    self.broken = False
                    raise OSError("terminal gone")
                return super().write(text)
        stdout = Flaky()
        lines = self.tell(stdout, f"open: http://127.0.0.1:1/#{TOKEN}", "remote: ssh")
        self.assertEqual(stdout.getvalue(), "remote: ssh\n")
        self.assertEqual(len(lines), 1, lines)
        self.assertRegex(lines[0], self.LOST.format("OSError"))
        self.assertNotIn(TOKEN, lines[0])

    def test_a_failed_write_of_the_last_line_is_logged_at_once(self):
        closed = io.StringIO()
        closed.close()
        lines = self.tell(closed, f"open: http://127.0.0.1:1/#{TOKEN}")
        self.assertEqual(len(lines), 1, lines)
        self.assertRegex(lines[0], self.LOST.format("ValueError"))
        self.assertNotIn(TOKEN, lines[0])

    def test_a_line_with_no_stdout_at_all_is_logged_on_stderr(self):
        lines = self.tell(None, f"open: http://127.0.0.1:1/#{TOKEN}")
        self.assertEqual(len(lines), 1, lines)
        self.assertRegex(lines[0], self.LOST.format("no stdout"))
        self.assertNotIn(TOKEN, lines[0])

    def test_a_line_that_finds_no_writer_thread_is_logged_on_stderr(self):
        stdout = io.StringIO()
        capture(lambda: logs.logger("web").info("starts the thread of stderr"))     # its stream is gone after this
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(stdout), mock.patch.object(logs, "WRITE_WAIT_S", 10):
            logs.logger("web").info("up")
            with mock.patch.object(logs.threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
                logs.tell_owner("lost")
            logs.tell_owner("back")
        self.assertEqual(stdout.getvalue(), "back\n")
        self.assertRegex(stderr.getvalue().splitlines()[1], self.LOST.format("no writer thread"))

    def test_a_line_beyond_the_queue_is_logged_on_stderr(self):
        stdout = Gated()
        self.addCleanup(stdout.gate.set)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(stdout), mock.patch.object(logs, "MAX_PENDING", 1), \
                mock.patch.object(logs, "WRITE_WAIT_S", 0.05):
            logs.tell_owner("a")
            self.assertTrue(stdout.inside.wait(10))         # the writer holds it: the queue is empty
            logs.tell_owner("b")
            logs.tell_owner("c")
            self.assertTrue(until(lambda: "\n" in stderr.getvalue()))
            stdout.gate.set()
            logs.drain()
        self.assertEqual(stdout.getvalue(), "a\nb\n")
        self.assertRegex(stderr.getvalue(), self.LOST.format("too many lines wait"))


class StalledRun(Reset):
    def test_a_run_advances_while_stderr_is_full(self):
        import test_switchyard_runner as runner_tests      # here: that module imports LINE from this one
        base = runner_tests.Base("setUp")
        base.setUp()
        self.addCleanup(base.tearDown)
        base.behavior({"review": {"text": runner_tests.PASS}})
        r = base.make()
        stuck_stderr(self)
        ran = []
        thread = threading.Thread(target=lambda: ran.append(base.run_to_end(r)), daemon=True)
        thread.start()
        thread.join(60)
        self.assertFalse(thread.is_alive(), "the run stopped at a log line")
        self.assertEqual(ran[0][0]["outcome"], "review_ready")


def full_pipe(test):
    """A pipe that takes nothing more until it is read: its ends, and how many filler bytes are in it."""
    read_fd, write_fd = os.pipe()
    test.addCleanup(os.close, read_fd)
    test.addCleanup(os.close, write_fd)
    os.set_blocking(write_fd, False)
    filled = 0
    for chunk in (b"x" * 4096, b"x"):
        with contextlib.suppress(BlockingIOError):
            while True:
                filled += os.write(write_fd, chunk)
    os.set_blocking(write_fd, True)
    return read_fd, write_fd, filled


class Drain(Reset):
    """The lines still waiting when the process ends or restarts are written first, for a limited time."""

    # A process whose log is read late: it says on stdout that it is about to end, with lines still waiting for stderr.
    CRASH = """
import sys
from switchyard.core import logs
logs.DRAIN_S = float(sys.argv[1])
logs.install_hooks(None)
print("ending", flush=True)
raise RuntimeError("boom")
"""

    def crash(self, drain_s):
        read_fd, write_fd, filled = full_pipe(self)
        proc = subprocess.Popen([sys.executable, "-c", self.CRASH, str(drain_s)], cwd=ROOT, stdout=subprocess.PIPE, stderr=write_fd)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        self.assertEqual(proc.stdout.readline(), b"ending\n")
        return proc, read_fd, filled

    def test_the_traceback_of_a_crash_is_written_when_stderr_is_read_only_after_the_crash(self):
        proc, read_fd, filled = self.crash(30)
        time.sleep(2)               # without a drain the process is long gone, and its lines with it
        received = bytearray()

        def read():
            while b"raised at" not in received:
                received.extend(os.read(read_fd, 65536))
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        reader.join(10)
        text = bytes(received[filled:]).decode()
        self.assertIn("uncaught exception in main: RuntimeError: boom", text)
        self.assertIn("uncaught exception in main: RuntimeError raised at", text)
        self.assertEqual(proc.wait(10), 1)

    def test_the_exit_does_not_hang_when_nobody_reads(self):
        proc, _, _ = self.crash(0.5)
        self.assertEqual(proc.wait(30), 1)

    def held(self, name="_writer", writer=None, redirect=contextlib.redirect_stderr, say=None):
        """A stderr (or, with the arguments, a stdout) that takes its line only once `gate` is set, with a line waiting for it."""
        patch = mock.patch.object(logs, name, writer or logs._Writer())
        patch.start()
        self.addCleanup(patch.stop)
        stream = Gated()
        self.addCleanup(stream.gate.set)
        redirected = redirect(stream)
        redirected.__enter__()
        self.addCleanup(redirected.__exit__, None, None, None)
        with mock.patch.object(logs, "WRITE_WAIT_S", 0.05):
            (say or logs.logger("web").info)("last words")
        return stream

    def held_stdout(self):
        return self.held("_owner", logs._Writer(logs._owner_line_lost), contextlib.redirect_stdout, logs.tell_owner)

    def test_a_drain_writes_the_waiting_instruction_lines(self):
        stream = self.held_stdout()
        timer = threading.Timer(0.3, stream.gate.set)
        timer.start()
        self.addCleanup(timer.cancel)
        with mock.patch.object(logs, "DRAIN_S", 10):
            logs.drain()
        self.assertEqual(stream.getvalue(), "last words\n")

    def test_the_two_writers_share_one_time_limit(self):
        for first_takes, left in ((1.5, 0.5), (3.0, 0.0)):
            with self.subTest(first_takes=first_takes):
                now, given = [100.0], []

                def writer(takes):
                    def drain(timeout):
                        given.append(timeout)
                        now[0] += takes
                    return types.SimpleNamespace(drain=drain)
                with mock.patch.object(logs, "_writer", writer(first_takes)), mock.patch.object(logs, "_owner", writer(0)), \
                        mock.patch.object(logs.time, "monotonic", lambda: now[0]), mock.patch.object(logs, "DRAIN_S", 2.0):
                    logs.drain()
                self.assertEqual(given, [2.0, left])

    def test_a_drain_gives_up_after_its_time_limit(self):
        stream = self.held()
        with mock.patch.object(logs, "DRAIN_S", 0.2):
            started = time.monotonic()
            logs.drain()
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(stream.getvalue(), "")

    def test_a_restart_writes_the_waiting_lines_before_it_replaces_the_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = web_config(tmp)
            seen = []
            server = web.Server(0, collector.Collector(cfg, sources={}), token=TOKEN,
                                execv=lambda *args: seen.append(stream.getvalue()))
            stream = self.held()
            timer = threading.Timer(0.3, stream.gate.set)
            timer.start()
            self.addCleanup(timer.cancel)
            with mock.patch.object(logs, "DRAIN_S", 10):
                server.exec_self()
        self.assertEqual(len(seen), 1)
        self.assertIn(" web last words\n", seen[0])


class StalledStdout(unittest.TestCase):
    def test_serve_with_an_invalid_config_exits_while_nobody_reads_its_stderr(self):
        _, write_fd, _ = full_pipe(self)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "c.toml")
            with open(path, "w") as f:
                f.write("[servr]\n")
            proc = subprocess.Popen([sys.executable, "-m", "switchyard", "serve", "--config", path], cwd=ROOT,
                                    stdout=subprocess.DEVNULL, stderr=write_fd)
            try:
                self.assertEqual(proc.wait(30), 2)
            finally:
                proc.kill()
                proc.wait()

    def test_serve_answers_and_stops_while_nobody_reads_its_stdout(self):
        _, write_fd, _ = full_pipe(self)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "c.toml")
            state_dir = os.path.join(tmp, "state")
            with open(path, "w") as f:      # no projects yet: setup mode, which needs no agent and no tracker
                f.write(f'[server]\nport = 0\nstate_dir = "{state_dir}"\n')
            proc = subprocess.Popen([sys.executable, "-m", "switchyard", "serve", "--config", path], cwd=ROOT,
                                    stdout=write_fd, stderr=subprocess.DEVNULL)
            try:
                self.assertTrue(until(lambda: endpoint.read(state_dir) is not None), "serve did not start")
                kept = endpoint.read(state_dir)
                port = int(kept["url"].rsplit(":", 1)[1])
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request("GET", "/api/state", headers={web.TOKEN_HEADER: kept["token"]})
                self.assertEqual(conn.getresponse().status, 200)
                conn.close()
                proc.send_signal(signal.SIGTERM)
                self.assertEqual(proc.wait(30), 0)
            finally:
                proc.kill()
                proc.wait()


class WebLines(Reset):
    """The handler's and the server's own lines, through a real server (rows A77 and A87)."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = web_config(tmp.name)
        self.collector = collector.Collector(cfg, sources={})
        self.store = store.Store(os.path.join(tmp.name, "s.sqlite3"))
        self.addCleanup(self.store.close)
        self.server = web.Server(0, self.collector, token=TOKEN, runner=web.Runner(cfg, self.store, self.collector))
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close()))

    def get(self, path, token=TOKEN, host=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Host": host or f"127.0.0.1:{self.port}"}
        if token:
            headers[web.TOKEN_HEADER] = token
        try:
            conn.request("GET", path, headers=headers)
            res = conn.getresponse()
            res.read()
            return res.status
        finally:
            conn.close()

    def test_a_request_is_one_info_line_and_a_refused_one_one_warn_line(self):
        for wanted, level, call in ((200, "INFO", lambda: self.get("/api/state")),
                                    (401, "WARN", lambda: self.get("/api/state", token=None)),
                                    (403, "WARN", lambda: self.get("/api/state", host="example.test")),
                                    (404, "WARN", lambda: self.get("/nothing"))):
            with self.subTest(status=wanted):
                got = []
                lines, _ = capture(lambda: got.append(call()))
                self.assertEqual((got, len(lines)), ([wanted], 1), lines)
                self.assertRegex(lines[0], LINE)
                self.assertRegex(lines[0], rf' {level} web "GET \S+ HTTP/1\.1" {wanted} -$')
        self.assertEqual(self.store.events(), [])            # a probe from another program does not fill the store

    def test_the_state_is_answered_while_stderr_is_full(self):
        stuck_stderr(self)
        self.assertEqual([self.get("/api/state") for _ in range(3)], [200, 200, 200])

    def test_a_routes_own_line_has_the_format_too(self):
        lines, _ = capture(lambda: web.Handler.log_message(None, "run %s: %s", "ab", "ok"))
        self.assertRegex(lines[0], LINE)
        self.assertRegex(lines[0], r" INFO web run ab: ok$")

    def test_a_request_that_raises_logs_the_type_and_the_place_and_not_the_message(self):
        def boom():
            raise RuntimeError("request text nobody may read")

        def ask():
            with self.assertRaises((http.client.HTTPException, ConnectionError)):
                self.get("/api/state")
        with mock.patch.object(self.collector, "state", boom):
            lines, text = capture(ask)
        self.assertNotIn("request text", text)
        for line in lines:
            self.assertRegex(line, LINE)
        place = r"at test_switchyard_logs\.py:\d+"
        errors = [x for x in lines if " ERROR " in x]
        self.assertEqual(len(errors), 1, lines)                  # the event's own line, and no second one from the handler
        self.assertRegex(errors[0], rf" ERROR store background_error: where=request error_type=RuntimeError error={place}$")
        events = self.store.events(kind="background_error")
        self.assertEqual([(e["data"]["where"], e["data"]["error_type"]) for e in events], [("request", "RuntimeError")])
        self.assertRegex(events[0]["data"]["error"], rf"^{place}$")

    def test_a_client_that_went_away_is_a_line_and_no_event(self):
        def gone():
            try:
                raise BrokenPipeError("closed")
            except BrokenPipeError:
                self.server.handle_error(None, None)
        lines, _ = capture(gone)
        self.assertEqual(len(lines), 1, lines)
        self.assertRegex(lines[0], r" ERROR web request error: BrokenPipeError at ")
        self.assertEqual(self.store.events(), [])


class SourceScan(unittest.TestCase):
    def test_only_the_allowed_modules_write_to_stderr_and_every_logger_name_is_a_source(self):
        found = []
        for path in sorted(glob.glob(os.path.join(PACKAGE, "**", "*.py"), recursive=True)):
            with open(path, encoding="utf-8") as f:
                found += scan(f.read(), os.path.relpath(path, PACKAGE).replace(os.sep, "/"))
        self.assertEqual(found, [])

    def test_the_scan_fails_on_a_new_writer_and_on_an_unknown_source(self):
        with open(os.path.join(PACKAGE, "runs", "store.py"), encoding="utf-8") as f:
            text = f.read()
        for added in ("print('x', file=sys.stderr)", "sys.stderr.write('x')", "logs.logger('githost')", "logs.logger(__name__)"):
            with self.subTest(added=added):
                self.assertEqual(len(scan(f"{text}\n{added}\n", "runs/store.py")), 1)


@unittest.skipUnless(os.path.isdir("/proc/self/fd"), "needs /proc to name the file behind a descriptor")
class Destination(unittest.TestCase):
    """`serve` in-process with descriptor 2 replaced: what it writes to state_dir/log-destination.json (4.5)."""

    def setUp(self):
        restore_globals(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.cfg = web_config(self.dir, port=0)

    def serve_with_stderr(self, descriptor):
        saved = os.dup(2)
        try:
            os.dup2(descriptor, 2)
            with mock.patch.object(web.Server, "serve_forever", lambda server: None), mock.patch.object(web, "make_runner", return_value=None), \
                    mock.patch.object(web.signal, "signal"), contextlib.redirect_stdout(io.StringIO()):
                web.serve(self.cfg, collector.Collector(self.cfg, sources={}))
        finally:
            os.dup2(saved, 2)
            os.close(saved)
        path = os.path.join(self.cfg.server.state_dir, "log-destination.json")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        with open(path) as f:
            return json.load(f)

    def test_a_regular_file_is_named_with_its_path_and_the_pid(self):
        log = os.path.join(self.dir, "server.log")
        with open(log, "a") as f:
            written = self.serve_with_stderr(f.fileno())
        self.assertEqual((written["kind"], written["path"], written["pid"]), ("file", os.path.realpath(log), os.getpid()))
        self.assertIsInstance(written["started_at"], int)
        self.assertIn(endpoint.read(self.cfg.server.state_dir)["token"], logs.known_secrets())      # `serve` set the provider

    def test_a_pipe_is_a_pipe(self):
        read, write = os.pipe()
        self.addCleanup(os.close, read)
        self.addCleanup(os.close, write)
        written = self.serve_with_stderr(write)
        self.assertEqual((written["kind"], written["path"]), ("pipe", None))


class Hooks(Reset):
    def setUp(self):
        super().setUp()
        restore_globals(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = store.Store(os.path.join(tmp.name, "s.sqlite3"))
        self.addCleanup(self.store.close)

    def die_in_a_thread(self, message):
        def dies():
            raise RuntimeError(message)
        thread = threading.Thread(target=dies, name="doomed")
        thread.start()
        thread.join(10)

    def test_a_thread_that_dies_leaves_an_event_and_an_error_line(self):
        logs.set_secrets(lambda: [SECRET])
        logs.install_hooks(self.store)
        lines, text = capture(lambda: self.die_in_a_thread(f"nobody catches {SECRET}"))
        self.assertNotIn(SECRET, text)
        self.assertEqual(len(lines), 1, lines)
        self.assertRegex(lines[0], LINE)
        self.assertRegex(lines[0], r" ERROR store background_error: where=doomed error_type=RuntimeError error=nobody catches \*\*\*$")
        self.assertEqual([e["data"] for e in self.store.events(kind="background_error")],
                         [{"where": "doomed", "error_type": "RuntimeError", "error": "nobody catches ***"}])

    def test_without_a_store_a_dead_thread_is_still_a_line(self):
        logs.install_hooks(None)
        lines, _ = capture(lambda: self.die_in_a_thread("no store"))
        self.assertEqual(len(lines), 1, lines)
        self.assertRegex(lines[0], r" ERROR web uncaught exception in doomed: RuntimeError: no store$")

    def test_the_main_threads_hook_records_and_says_where_without_the_default_hook(self):
        logs.set_secrets(lambda: [SECRET])
        logs.install_hooks(self.store)

        def fails():
            raise ValueError(f"main failed with {SECRET}")
        try:
            fails()
        except ValueError as err:
            error = err
        with mock.patch.object(sys, "__excepthook__") as default:
            lines, text = capture(lambda: sys.excepthook(ValueError, error, error.__traceback__))
        default.assert_not_called()                          # it would print the message as it is
        self.assertNotIn(SECRET, text)
        self.assertEqual(len(lines), 2, lines)
        self.assertRegex(lines[1], r" ERROR web uncaught exception in main: ValueError raised at tests/test_switchyard_logs.py:\d+ fails < ")
        self.assertEqual([e["data"]["where"] for e in self.store.events(kind="background_error")], ["main"])

    def test_an_interrupt_during_a_failure_says_where_both_were_and_no_message(self):
        logs.set_secrets(lambda: [SECRET])
        logs.install_hooks(self.store)
        try:
            try:
                raise ValueError(f"first {SECRET}")
            except ValueError:
                raise KeyboardInterrupt
        except KeyboardInterrupt as err:
            error = err
        with mock.patch.object(sys, "__excepthook__") as default:
            lines, text = capture(lambda: sys.excepthook(KeyboardInterrupt, error, error.__traceback__))
        default.assert_not_called()                          # it prints the chain with its messages
        self.assertNotIn(SECRET, text)
        self.assertEqual(len(lines), 2, lines)
        self.assertIn("interrupted in main: KeyboardInterrupt raised at tests/test_switchyard_logs.py:", lines[0])
        self.assertIn("ValueError raised at tests/", lines[1])
        self.assertEqual(self.store.events(kind="background_error"), [])


class SecretsNeverWritten(Reset):
    """AC8: the runner's scratch repository with a tracker that declares two secrets, one set in the environment and one stored;
    a failing tracker call, a refused dispatch, a failing push, a stage that prints its environment and a settings save."""

    def setUp(self):
        super().setUp()
        import test_switchyard_runner as runner_tests      # here: that module imports LINE from this one
        self.tests = runner_tests
        self.base = runner_tests.Base("setUp")
        self.base.setUp()
        self.addCleanup(self.base.tearDown)
        self.from_env = "env-" + secrets.token_hex(10)
        self.stored = "kept-" + secrets.token_hex(10)
        environ = mock.patch.dict(os.environ, {"FAKE_TRACKER_TOKEN": self.from_env})
        environ.start()
        self.addCleanup(environ.stop)
        self.leak = os.path.join(self.base.dir, "leak.txt")           # what the failing tools print: outside state_dir
        with open(self.leak, "w") as f:
            f.write(f"token {self.from_env} and {self.stored}\n")
        # A tracker with no secrets of its own that prints them: `tracker.run` replaces only a tracker's own declared ones.
        self.leaky = os.path.join(self.base.bin, "leaky")
        with open(self.leaky, "w") as f:
            f.write(f"#!{sys.executable}\nimport sys\nsys.stderr.write(open({self.leak!r}).read())\nsys.exit(1)\n")
        os.chmod(self.leaky, 0o755)
        self.base.raw["trackers"]["fake"] = {"command": ["true"], "secrets": ["FAKE_TRACKER_TOKEN", "FAKE_OTHER_TOKEN"]}
        self.state_dir = self.base.raw["server"]["state_dir"]
        cfg = config.parse(self.base.raw)
        self.assertIsNone(credentials.set_value(cfg, "FAKE_OTHER_TOKEN", self.stored))
        self.provider = web.secret_values(collector.Collector(cfg, sources={}), TOKEN)

    def leaked(self, data):
        return [value for value in (self.from_env, self.stored) if value.encode() in data]

    def failing_tracker_call(self):
        r = self.base.make(lambda raw: raw["trackers"].update(t={"command": [self.leaky]}))
        self.assertFalse(r.tracker_step(r.projects["ex"], None, "comment", tracker.comment, "1", "hello"))
        return r

    def test_no_secret_is_in_a_line_an_event_or_a_file_of_the_state_directory(self):
        from test_switchyard_settings import toml
        logs.set_secrets(self.provider)
        path = os.path.join(self.base.dir, "switchyard.toml")
        with open(path, "w") as f:
            f.write(toml(self.base.raw))
        stores, kinds = [], set()

        def scenario():
            refusing = self.failing_tracker_call()
            refused = refusing.dispatch("ex", "1", wait=True)
            self.assertIn(self.from_env, refused["message"])             # the text did carry it
            self.base.behavior({"default": {"print_env": True}, "review": {"text": self.tests.PASS}})
            pushing = self.base.make()
            with open(os.path.join(self.base.repo, ".githooks", "pre-push"), "w") as f:
                f.write(f"#!/bin/sh\ncat '{self.leak}' >&2\nexit 1\n")
            run, _ = self.base.run_to_end(pushing)
            self.assertEqual(run["outcome"], "failed")

            merged = config.load_layers(path)[2]
            server = web.Server(0, collector.Collector(config.parse(merged), sources={}), token=TOKEN, runner=pushing,
                                config_path=path, running=merged)
            threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
            try:
                self.assertEqual(self.post(server, "/api/settings", {"overlay": {"usage": {"max_age_s": 60}}}), 200)
                stores.extend((refusing.store, pushing.store))
                for db in stores:
                    for row in db.db.execute("SELECT * FROM events"):
                        kinds.add(row["kind"])
                        self.assertEqual(self.leaked(repr(tuple(row)).encode()), [], tuple(row))
                # A value saved through the credentials route is replaced in the very next line.
                fresh = "fresh-" + secrets.token_hex(10)
                self.assertEqual(self.post(server, "/api/credentials", {"name": "FAKE_OTHER_TOKEN", "value": fresh}), 200)
                _, text = capture(lambda: logs.logger("web").info(f"now {fresh}"))
                self.assertNotIn(fresh, text)
                self.assertIn("now ***", text)
            finally:
                server.shutdown()
                server.server_close()

        lines, text = capture(scenario)
        self.assertEqual(self.leaked(text.encode()), [], [x for x in lines if self.leaked(x.encode())])
        self.assertTrue({"tracker_error", "dispatch_refused", "git_error", "settings_changed"} <= kinds, kinds)
        self.assertTrue(any("tracker_error" in x and "token ***" in x for x in lines), lines)

        files = [os.path.join(where, name) for where, _, names in os.walk(self.state_dir) for name in names if name != credentials.FILE]
        files += glob.glob(os.path.join(self.base.dir, "*.db*"))              # the tests' stores are beside the state directory
        contents = {}
        for name in files:
            with open(name, "rb") as f:
                contents[name] = f.read()
        self.assertEqual([name for name, data in contents.items() if self.leaked(data)], [])
        self.assertTrue(any(name.endswith(".jsonl") and b'"subtype": "env"' in data for name, data in contents.items()))

    def test_without_set_secrets_the_tracker_error_line_has_the_value(self):
        lines, _ = capture(self.failing_tracker_call)
        self.assertTrue(any("tracker_error" in x and self.from_env in x and self.stored in x for x in lines), lines)

    def post(self, server, path, body):
        port = server.server_address[1]
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        conn.request("POST", path, body=json.dumps(body), headers={web.TOKEN_HEADER: TOKEN, "Content-Type": "application/json"})
        res = conn.getresponse()
        res.read()
        conn.close()
        return res.status


if __name__ == "__main__":
    unittest.main()
