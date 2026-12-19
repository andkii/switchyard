"""The one log function (docs/designs/observability.md section 4.1): the line format for every source, the call sites of
collector, scheduler, tracker and store, the scrubbing of known secrets, and that a log call never raises.
Run: python3 -m unittest tests.test_switchyard_logs
"""
import contextlib
import io
import os
import re
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(__file__))

from switchyard import collector, logs, store, tracker  # noqa: E402
import test_switchyard_scheduler as scheduler_tests  # noqa: E402
from test_switchyard_collector import make_config  # noqa: E402

# The grammar of section 4.1.
LINE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d[+-]\d{4} (INFO|WARN|ERROR) [a-z][a-z0-9_]{0,11} "
                  r"(\[(run|wf|task)=\S+( (run|wf|task)=\S+)*\] )?\S.*$")
SECRET = "sk-live-0123456789abcdef0123"          # 24 characters


def capture(call):
    """What `call()` wrote to stderr, split into lines (the text is checked to end with one newline)."""
    buffer = io.StringIO()
    with contextlib.redirect_stderr(buffer):
        call()
    text = buffer.getvalue()
    if text:
        assert text.endswith("\n"), repr(text)
    return text.splitlines(), text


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
        class Sched(scheduler_tests.Base):
            def runTest(self):
                pass
        case = Sched()
        case.setUp()
        try:
            case.resume()
            with mock.patch.object(case.sched, "check_crossings", side_effect=OSError("disk")):
                lines, _ = capture(case.tick)
        finally:
            case.tearDown()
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
        capture(lambda: (log.info("a"), log.info("b")))
        self.assertEqual(len(calls), 1)
        other = "another-secret-value-9876"
        values[0] = [other]
        _, text = capture(lambda: log.info(f"{other} {SECRET}"))
        self.assertEqual(len(calls), 1)                      # still the cached value
        self.assertIn(other, text)
        logs.forget_secrets()
        _, text = capture(lambda: log.info(f"{other} {SECRET}"))
        self.assertEqual(len(calls), 2)
        self.assertNotIn(other, text)
        self.assertIn(SECRET, text)                          # the new provider value is the one in use
        with mock.patch.object(logs.time, "monotonic", return_value=time.monotonic() + 6):
            capture(lambda: log.info("later"))
        self.assertEqual(len(calls), 3)

    def test_a_provider_that_raises_keeps_the_cached_values(self):
        state = {"fail": False}

        def provider():
            if state["fail"]:
                raise RuntimeError("no file")
            return [SECRET]
        logs.set_secrets(provider)
        capture(lambda: logs.logger("web").info("prime"))
        state["fail"] = True
        with mock.patch.object(logs.time, "monotonic", return_value=time.monotonic() + 6):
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


if __name__ == "__main__":
    unittest.main()
