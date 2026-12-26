"""Tests for the P1 data sources: gh, the tracker command, Claude sessions and status-line snapshot, the Codex
usage probe. Fake executables stand in for the CLIs; fixtures hold the shapes of real output.
Run: python3 -m unittest discover -s tests -v
"""
import json
import os
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from switchyard.integrations import githost, tracker  # noqa: E402
from switchyard.agents.drivers import claude, codex  # noqa: E402

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")
AGENTS = os.path.join(FIXTURES, "claude", "2.1.347", "agents.json")
PR_LIST = os.path.join(FIXTURES, "gh", "2.45.0", "pr-list.json")
RATE_LIMITS = os.path.join(FIXTURES, "codex", "0.169.0", "rate-limits.json")


def load(path):
    with open(path) as f:
        return json.load(f)


def read(path):
    with open(path) as f:
        return f.read()


def write_exe(directory, name, body):
    path = os.path.join(directory, name)
    with open(path, "w") as f:
        f.write(f"#!{sys.executable}\n" + textwrap.dedent(body))
    os.chmod(path, 0o755)
    return path


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        with open(f"/proc/{pid}/stat") as f:      # a zombie has exited
            return f.read().split(") ")[1][0] != "Z"
    except (FileNotFoundError, ProcessLookupError):   # reaped between the signal and the open, or the read
        return False


def proc_state(pid):
    """What /proc says of a process that should be gone, for the message of the assertion that found it."""
    said = []
    for name in ("stat", "status", "wchan", "cmdline"):
        try:
            with open(f"/proc/{pid}/{name}", errors="replace") as f:
                text = f.read()
            said.append(f"{name}: {text[:600]!r}")
            if name == "status":      # these may stand past the cut above (SWYD-78)
                said += [line for line in text.splitlines() if line.startswith(("State:", "PPid:", "SigPnd:", "ShdPnd:"))]
        except OSError as err:
            said.append(f"{name}: {err}")
    return "\n".join(said)


class TempDirTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()


def check_run(status, conclusion=""):
    return {"__typename": "CheckRun", "status": status, "conclusion": conclusion}


def status_context(state):
    return {"__typename": "StatusContext", "state": state}


class ChecksSummary(unittest.TestCase):
    def test_cases(self):
        cases = [
            ([], "none"),
            (None, "none"),
            ([check_run("COMPLETED", "SUCCESS")], "passing"),
            ([check_run("COMPLETED", "SKIPPED"), check_run("COMPLETED", "NEUTRAL")], "passing"),
            ([check_run("COMPLETED", "SUCCESS"), check_run("IN_PROGRESS")], "pending"),
            ([check_run("QUEUED")], "pending"),
            ([check_run("COMPLETED", "FAILURE"), check_run("IN_PROGRESS")], "failing"),
            ([check_run("COMPLETED", "CANCELLED")], "failing"),
            ([check_run("COMPLETED", "TIMED_OUT")], "failing"),
            ([status_context("SUCCESS")], "passing"),
            ([status_context("PENDING")], "pending"),
            ([status_context("EXPECTED")], "pending"),
            ([status_context("ERROR")], "failing"),
            ([status_context("FAILURE"), check_run("COMPLETED", "SUCCESS")], "failing"),
        ]
        for rollup, expected in cases:
            with self.subTest(rollup=rollup):
                self.assertEqual(githost.checks_summary(rollup), expected)

    def test_the_failing_checks_by_name(self):
        rollup = [dict(check_run("COMPLETED", "FAILURE"), name="unit"), dict(check_run("COMPLETED", "SUCCESS"), name="lint"),
                  dict(check_run("IN_PROGRESS"), name="types"), dict(status_context("ERROR"), context="deploy"),
                  dict(status_context("PENDING"), context="preview"), dict(check_run("COMPLETED", "TIMED_OUT"), name="unit")]
        self.assertEqual(githost.failing_checks(rollup), ("unit", "deploy"))
        self.assertEqual(githost.failing_checks(None), ())


class OpenPrs(TempDirTest):
    def test_fixture_through_fake_gh(self):
        record = os.path.join(self.dir, "argv.json")
        gh = write_exe(self.dir, "gh", f"""
            import json, os, sys
            json.dump({{"argv": sys.argv[1:], "cwd": os.getcwd()}}, open({record!r}, "w"))
            sys.stdout.write(open({PR_LIST!r}).read())
            """)
        prs = githost.open_prs(self.dir, command=gh)
        seen = load(record)
        self.assertEqual(seen["argv"], ["pr", "list", "--state", "open", "--limit", "100", "--json", githost.PR_FIELDS])
        self.assertEqual(os.path.realpath(seen["cwd"]), os.path.realpath(self.dir))
        self.assertEqual([(p.number, p.branch, p.draft, p.checks, p.review) for p in prs],
                         [(7, "feat/one", False, "pending", "REVIEW_REQUIRED"), (6, "docs/two", True, "none", "")])

    def test_failure_names_stderr(self):
        gh = write_exe(self.dir, "gh", """
            import sys
            sys.stderr.write("HTTP 403: API rate limit exceeded")
            sys.exit(1)
            """)
        with self.assertRaisesRegex(githost.GitHostError, "rate limit exceeded"):
            githost.open_prs(self.dir, command=gh)

    def test_missing_command(self):
        with self.assertRaises(githost.GitHostError):
            githost.open_prs(self.dir, command=os.path.join(self.dir, "no-such-gh"))

    def test_unexpected_output(self):
        gh = write_exe(self.dir, "gh", "print('[{\"number\": 1}]')\n")
        with self.assertRaisesRegex(githost.GitHostError, "unexpected output"):
            githost.open_prs(self.dir, command=gh)


TASK = {"ref": "r1", "key": "EX-1", "title": "One", "url": "https://example.test/EX-1", "state": "Todo", "category": "unstarted",
        "kind": None, "brief": "Do one.", "criteria": ["AC1 one"], "plan_approved": True}
STATES = [{"name": "Todo", "category": "unstarted"}, {"name": "Triage", "category": "started"},
          {"name": "QA", "category": "started"}, {"name": "Shipped", "category": "completed"}]


class Tracker(TempDirTest):
    def fake(self, response, code=0):
        record = os.path.join(self.dir, "request.json")
        path = write_exe(self.dir, "tracker", f"""
            import sys
            open({record!r}, "w").write(sys.stdin.read())
            sys.stdout.write({response!r})
            sys.stderr.write("tracker said no")
            sys.exit({code})
            """)
        return [path], record

    def answer(self, tasks=(), states=STATES):
        return self.fake(json.dumps({"tasks": list(tasks), "states": states}))

    def test_list(self):
        command, record = self.answer([TASK])
        tasks, states = tracker.list_tasks(command, "P", ("unstarted", "started"))
        self.assertEqual(load(record), {"op": "list", "project": "P", "categories": ["unstarted", "started"]})
        self.assertEqual((tasks[0].key, tasks[0].state, tasks[0].category, tasks[0].parent_ref), ("EX-1", "Todo", "unstarted", None))
        self.assertEqual(tasks[0].criteria, ("AC1 one",))
        self.assertEqual([(s.name, s.category) for s in states], [(s["name"], s["category"]) for s in STATES])

    def test_a_tracker_with_other_states_is_shown_unchanged(self):
        command, _ = self.answer([])
        self.assertEqual([s.name for s in tracker.list_states(command, "P")], ["Todo", "Triage", "QA", "Shipped"])

    def test_list_limit_is_sent(self):
        command, record = self.answer()
        tracker.list_tasks(command, "P", ["completed"], limit=50)
        self.assertEqual(load(record)["limit"], 50)

    def test_fetch(self):
        command, record = self.fake(json.dumps(dict(TASK, parent_ref="p0")))
        task = tracker.fetch_task(command, "P", "r1")
        self.assertEqual((task.brief, task.parent_ref), ("Do one.", "p0"))
        self.assertEqual(load(record), {"op": "fetch", "project": "P", "ref": "r1"})

    def test_list_without_brief_and_criteria(self):
        # design 6.3: a list response may leave out brief and criteria
        slim = {k: v for k, v in TASK.items() if k not in ("brief", "criteria")}
        command, _ = self.answer([slim])
        task = tracker.list_tasks(command, "P", ["unstarted"])[0][0]
        self.assertEqual((task.brief, task.criteria), ("", ()))

    def test_invalid_task(self):
        for bad in ({**TASK, "criteria": "AC1"}, {**TASK, "plan_approved": "yes"}, {**TASK, "kind": 3},
                    {**TASK, "category": "ready"}, {**TASK, "parent_ref": 5},
                    {k: v for k, v in TASK.items() if k != "category"},
                    {k: v for k, v in TASK.items() if k != "url"}, "not a task"):
            with self.subTest(bad=bad):
                command, _ = self.answer([bad])
                with self.assertRaisesRegex(tracker.TrackerError, "invalid task"):
                    tracker.list_tasks(command, "P", ["unstarted"])

    def test_exit_code(self):
        command, _ = self.fake("", code=1)
        with self.assertRaisesRegex(tracker.TrackerError, "exit 1: tracker said no"):
            tracker.list_tasks(command, "P", ["unstarted"])

    def test_not_json(self):
        for out in ("nope", "[]", json.dumps({"tasks": "x", "states": []}), json.dumps({"tasks": [TASK]}),
                    json.dumps({"tasks": {"ready": []}, "states": []}), json.dumps({"tasks": [], "states": "x"}),
                    json.dumps({"tasks": [], "states": [{"name": "A", "category": "ready"}]}),
                    json.dumps({"tasks": [], "states": [{"category": "started"}]})):
            with self.subTest(out=out):
                command, _ = self.fake(out)
                with self.assertRaises(tracker.TrackerError):
                    tracker.list_tasks(command, "P", ["unstarted"])

    def test_unknown_category(self):
        for categories in (["done"], [], ["unstarted", "closed"], ["ready"]):
            with self.subTest(categories=categories), self.assertRaises(ValueError):
                tracker.list_tasks(["true"], "P", categories)

    def test_bad_limit(self):
        for limit in (0, -1, "5", True):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                tracker.list_tasks(["true"], "P", ["completed"], limit=limit)

    def test_is_ready_exactly_for_an_approved_backlog_or_unstarted_task(self):
        for category in ("backlog", "unstarted", "started", "completed", "cancelled"):
            for approved in (True, False):
                task = tracker.to_task(dict(TASK, category=category, plan_approved=approved))
                self.assertEqual(tracker.is_ready(task), approved and category in ("backlog", "unstarted"), (category, approved))


class SetState(TempDirTest):
    """tracker.set_state refuses what Switchyard must never send, whatever the adapter would accept (design 5B.3)."""

    def adapter(self, states=STATES):
        record = os.path.join(self.dir, "requests.jsonl")
        path = write_exe(self.dir, "tracker", f"""
            import json, sys
            req = json.load(sys.stdin)
            open({record!r}, "a").write(json.dumps(req) + "\\n")
            print(json.dumps({{"states": {states!r}}} if req["op"] == "states" else {{}}))
            """)
        return [path], record

    def sent(self, record):
        return [json.loads(line) for line in open(record)] if os.path.exists(record) else []

    def test_sets_a_named_state(self):
        command, record = self.adapter()
        tracker.set_state(command, "P", "r1", "Triage")
        self.assertEqual(self.sent(record)[-1], {"op": "set_state", "project": "P", "ref": "r1", "state": "Triage"})

    def test_duplicate_state_names_are_refused(self):
        command, record = self.adapter(states=STATES + [{"name": "QA", "category": "started"}])
        with self.assertRaisesRegex(tracker.TrackerError, "share a name"):
            tracker.set_state(command, "P", "r1", "QA")
        self.assertEqual([r["op"] for r in self.sent(record)], ["states"])

    def test_refuses_an_unknown_name_and_a_closed_one_before_calling_set_state(self):
        command, record = self.adapter()
        for name in ("Doing", "in_progress", "Shipped"):
            with self.subTest(name=name), self.assertRaises(tracker.TrackerError):
                tracker.set_state(command, "P", "r1", name)
        self.assertEqual([r["op"] for r in self.sent(record)], ["states"] * 3)


class ClaudeSessions(TempDirTest):
    def test_fixture(self):
        sessions = claude.parse_hand_sessions(load(AGENTS))
        self.assertEqual([(s.kind, s.id, s.state, s.status) for s in sessions],
                         [("background", "a1b2c3d4", "blocked", None), ("background", "e5f6a7b8", "done", None),
                          ("interactive", None, None, "busy")])
        self.assertEqual(sessions[0].started_at, 1765700000000)

    def test_through_fake_claude(self):
        record = os.path.join(self.dir, "argv.json")
        exe = write_exe(self.dir, "claude", f"""
            import json, sys
            json.dump(sys.argv[1:], open({record!r}, "w"))
            sys.stdout.write(open({AGENTS!r}).read())
            """)
        self.assertEqual(len(claude.hand_sessions(exe)), 3)
        self.assertEqual(load(record), ["agents", "--json", "--all"])

    def test_waiting_for(self):
        # Documented for live processes (agent-view docs, research R1.3); not present in the 2.1.347 fixture.
        entry = {"id": "x", "cwd": "/w", "kind": "background", "startedAt": 1, "sessionId": "s", "name": None,
                 "state": "blocked", "status": "waiting", "waitingFor": "permission prompt"}
        session = claude.parse_hand_sessions([entry])[0]
        self.assertEqual((session.status, session.waiting_for), ("waiting", "permission prompt"))
        self.assertIsNone(claude.parse_hand_sessions(load(AGENTS))[0].waiting_for)

    def test_unexpected(self):
        for data in ({"agents": []}, [{"kind": "background"}]):
            with self.subTest(data=data), self.assertRaises(claude.ClaudeError):
                claude.parse_hand_sessions(data)


class TerminalText(unittest.TestCase):
    def test_strip(self):
        raw = ("\x1b[2J\x1b[H\x1b]0;title\x07\x1b(Bhello \x1b[1;32mgreen\x1b[0m\r\n"
               "progress 10%\rprogress 100%\n\x07bell\x1b=x\x1b]8;;https://a\x1b\\link\x1b]8;;\x1b\\ \x1b7\x1b8end")
        self.assertEqual(claude.strip_terminal(raw), "hello green\nprogress 100%\nbellxlink end")

    def test_plain_text_unchanged(self):
        self.assertEqual(claude.strip_terminal("a\tb\nc"), "a\tb\nc")


class ClaudeSnapshot(TempDirTest):
    def write(self, data):
        path = os.path.join(self.dir, "snapshot.json")
        with open(path, "w") as f:
            f.write(data if isinstance(data, str) else json.dumps(data))
        return path

    def test_missing_file_is_no_reading(self):
        self.assertEqual(claude.read_statusline_snapshot(os.path.join(self.dir, "none.json")), [])

    def test_readings(self):
        path = self.write({"updated_at": 1765700000123, "input_keys": ["rate_limits"], "rate_limits": {
            "five_hour": {"used_percentage": 61, "resets_at": 1765710000},
            "seven_day": {"used_percentage": 44.5, "resets_at": 1766000000}}})
        readings = claude.read_statusline_snapshot(path)
        self.assertEqual([(r.window, r.used_pct, r.resets_at, r.source, r.observed_at) for r in readings],
                         [("five_hour", 61.0, 1765710000, "claude_statusline", 1765700000),
                          ("seven_day", 44.5, 1766000000, "claude_statusline", 1765700000)])

    def test_bad_shape(self):
        for data in ("{", [], {"updated_at": 1, "rate_limits": []},
                     {"rate_limits": {"five_hour": {"used_percentage": 1, "resets_at": 2}}},
                     {"updated_at": 1, "rate_limits": {"five_hour": {"resets_at": 2}}}):
            with self.subTest(data=data), self.assertRaises(claude.ClaudeError):
                claude.read_statusline_snapshot(self.write(data))


FAKE_APP_SERVER = """
    import json, sys
    mode = sys.argv[2] if len(sys.argv) > 2 else "ok"
    with open({fixture!r}) as f:
        answer = json.load(f)
    for line in sys.stdin:
        message = json.loads(line)
        if message.get("method") == "initialize":
            print("not json", flush=True)
            print("42", flush=True)
            print(json.dumps({{"method": "some/notification", "params": {{}}}}), flush=True)
            print(json.dumps({{"id": 1, "result": {{}}}}), flush=True)
        elif message.get("method") == "account/rateLimits/read":
            if mode == "silent":
                continue
            if mode == "error":
                print(json.dumps({{"id": 2, "error": {{"code": -1, "message": "not signed in"}}}}), flush=True)
            else:
                print(json.dumps(answer), flush=True)
"""


class CodexUsage(TempDirTest):
    def test_fixture(self):
        result = load(RATE_LIMITS)["result"]
        readings = codex.parse_rate_limits(result, 100)
        self.assertEqual([(r.agent, r.window, r.used_pct, r.resets_at, r.source, r.observed_at) for r in readings],
                         [("codex", "five_hour", 42.0, 1765720000, "codex_app_server", 100),
                          ("codex", "seven_day", 17.0, 1766000000, "codex_app_server", 100)])

    def test_window_named_by_duration_not_position(self):
        limits = load(RATE_LIMITS)["result"]["rateLimits"]
        swapped = {"rateLimits": {"primary": limits["secondary"], "secondary": limits["primary"]}}
        self.assertEqual([r.window for r in codex.parse_rate_limits(swapped, 0)], ["seven_day", "five_hour"])

    def test_unknown_window(self):
        bad = {"rateLimits": {"primary": {"usedPercent": 1, "windowDurationMins": 60, "resetsAt": 2}}}
        with self.assertRaisesRegex(codex.CodexError, "60 minutes"):
            codex.parse_rate_limits(bad, 0)

    def test_no_rate_limits(self):
        with self.assertRaises(codex.CodexError):
            codex.parse_rate_limits({}, 0)

    def fake(self, mode):
        path = write_exe(self.dir, "codex-" + mode, FAKE_APP_SERVER.format(fixture=RATE_LIMITS))
        wrapper = write_exe(self.dir, "codex", f"""
            import os, sys
            os.execv({path!r}, [{path!r}, *sys.argv[1:], {mode!r}])
            """)
        return wrapper

    def test_probe(self):
        readings = codex.probe_usage(self.fake("ok"))
        self.assertEqual([r.window for r in readings], ["five_hour", "seven_day"])
        self.assertLessEqual(abs(readings[0].observed_at - time.time()), 5)

    def test_probe_error_response(self):
        with self.assertRaisesRegex(codex.CodexError, "not signed in"):
            codex.probe_usage(self.fake("error"))

    def test_probe_timeout(self):
        start = time.monotonic()
        with self.assertRaisesRegex(codex.CodexError, "no answer to request 2"):
            codex.probe_usage(self.fake("silent"), timeout=1)
        self.assertLess(time.monotonic() - start, 5)

    def test_probe_kills_the_launched_child(self):
        # code review P1: `codex` is a launcher that spawns the real binary; that child kept the pipe open
        launcher_pid = os.path.join(self.dir, "launcher-child.pid")      # one per case: a case must not read what another wrote
        stubborn_pid = os.path.join(self.dir, "stubborn-child.pid")
        real = self.fake("ok")

        def after(pid_file):        # answers only once its launcher has written the pid: the probe kills the group as soon as it has the answer
            return write_exe(self.dir, "codex-after-" + os.path.basename(pid_file), f"""
                import os, sys, time
                while not (os.path.exists({pid_file!r}) and os.path.getsize({pid_file!r})):
                    time.sleep(0.01)
                os.execv({real!r}, [{real!r}, *sys.argv[1:]])
                """)
        launcher = write_exe(self.dir, "codex-launcher", f"""
            import subprocess, sys
            child = subprocess.Popen([{after(launcher_pid)!r}, *sys.argv[1:]])
            open({launcher_pid!r}, "w").write(str(child.pid))
            child.wait()
            """)
        stubborn = write_exe(self.dir, "codex-stubborn", f"""
            import os, signal, subprocess, sys, time
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            child = subprocess.Popen([{after(stubborn_pid)!r}, *sys.argv[1:]])
            open({stubborn_pid!r}, "w").write(str(child.pid))
            child.wait()
            time.sleep(60)
            """)
        killpg = os.killpg
        for exe, child_pid in ((launcher, launcher_pid), (stubborn, stubborn_pid)):
            with self.subTest(exe=os.path.basename(exe)):
                groups = []                                             # what os.killpg was given, for the failure message (SWYD-78)

                def seen_killpg(group, sig):
                    groups.append(group)
                    killpg(group, sig)

                start = time.monotonic()
                with mock.patch.object(os, "killpg", seen_killpg):
                    self.assertEqual(len(codex.probe_usage(exe)), 2)
                self.assertLess(time.monotonic() - start, 4)
                self.assertTrue(os.path.exists(child_pid) and read(child_pid), f"no child pid in {child_pid}")
                pid = int(read(child_pid))
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline and alive(pid):
                    time.sleep(0.05)
                self.assertFalse(alive(pid), f"os.killpg was given process group(s) {groups}\n{proc_state(pid)}")          # failed once in CI (pull request 163), the cause is not known: SWYD-57

    def test_probe_missing_command(self):
        with self.assertRaises(codex.CodexError):
            codex.probe_usage(os.path.join(self.dir, "no-such-codex"))


if __name__ == "__main__":
    unittest.main()
