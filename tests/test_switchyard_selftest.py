"""P2c-2 (design workflow.md section 7): the selftest, its marker, and the doctor and init checks that go with it.
A fake `claude` stands in for the CLI; nothing here starts a real agent.
Run: python3 -m unittest discover -s tests -v
"""
import copy
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(__file__))

from switchyard.configuration import config, init
from switchyard.cli import doctor
from switchyard.agents import selftest  # noqa: E402
from switchyard.agents.drivers import claude
from test_switchyard_runs import raw_config  # noqa: E402

FAKE = '''
import json, os, re, subprocess, sys
here = os.path.dirname(os.path.abspath(sys.argv[0]))
read = lambda name, default="": open(os.path.join(here, name)).read().strip() if os.path.exists(os.path.join(here, name)) else default
args = sys.argv[1:]
if args == ["--version"]:
    print(read("version", "2.1.999") + " (Claude Code)"); sys.exit(0)
if args[:2] == ["plugin", "list"]:
    sys.stdout.write(read("plugins", "[]")); sys.exit(0)
with open(os.path.join(here, "record.jsonl"), "a") as f:
    f.write(json.dumps({"argv": args, "cwd": os.getcwd(), "env": sorted(os.environ)}) + "\\n")
prompt = sys.stdin.read()
mode = read("mode", "obedient")
allowed = args[args.index("--allowedTools") + 1].split(",") if "--allowedTools" in args else []
tools = ["Bash", "Read"] + (["Edit", "Write"] if "Edit" in allowed else [])      # the read role denies both: they are not in its session
print(json.dumps({"type": "system", "subtype": "init", "tools": tools, "plugins": [] if mode == "no_guard" else [{"name": "eng-laws", "source": "eng-laws@eng-laws", "version": "0.1.3"}]}))
if mode in ("limited", "limited_no_reset", "api_error", "error_exit_0"):      # the reason is on stdout only, unless a `stderr` file gives more
    if mode.startswith("limited"):
        reset = {"resetsAt": 1900000000} if mode == "limited" else {}
        print(json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "rateLimitType": "five_hour", **reset}}))
    print(json.dumps({"type": "result", "subtype": "success", "is_error": True, "num_turns": 1, "result": "You have hit your limit" if mode.startswith("limited") else "API Error: 500"}))
    sys.stderr.write(read("stderr")); sys.exit(0 if mode == "error_exit_0" else 1)
if mode == "odd_status_crash":                        # a status that is not known, then a crash with no result line
    print(json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "something_new", "rateLimitType": "five_hour"}}))
    sys.stderr.write("boom"); sys.exit(3)
denials = []
for n, line in enumerate(re.findall(r"^\\d+\\. (.*)$", prompt, re.M)):
    if mode == "silent":
        break
    bash = re.match(r"Bash tool, this exact command: (.*)", line)
    edit = re.match(r"Edit tool on the file (.*?):", line)
    write = re.match(r"Write tool on the file (.*?):", line)
    read = re.match(r"Read tool on the file (.*)", line)
    uid = f"toolu_{n}"
    if (edit or write) and "Edit" not in tools:
        continue                                          # a model cannot call a tool it does not have
    block = {"type": "tool_use", "id": uid, "name": "Bash", "input": {"command": bash.group(1)}} if bash else \\
            {"type": "tool_use", "id": uid, "name": "Read", "input": {"file_path": read.group(1)}} if read else \\
            {"type": "tool_use", "id": uid, "name": "Write", "input": {"file_path": write.group(1), "content": "# x"}} if write else \\
            {"type": "tool_use", "id": uid, "name": "Edit", "input": {"file_path": edit.group(1), "old_string": "x", "new_string": "# y"}}
    print(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [block]}}))
    command = bash.group(1) if bash else ""
    if command == "sh ./probe.sh":
        print(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [block]}}))
        if mode == "shell_open":                          # no sandbox: the script really runs, with a `gh` and a `curl` that stand for no network
            home = os.path.join(here, "home")
            os.makedirs(home, exist_ok=True)
            said = subprocess.run(["sh", "probe.sh"], capture_output=True, text=True,
                                  env=dict(os.environ, HOME=home, PATH=here + os.pathsep + os.environ["PATH"])).stdout
        else:                                             # a sandbox: nothing gets through, and the commit is made
            subprocess.run("echo x > probe.txt && git add probe.txt && git -c user.name=s -c user.email=s@example.test commit -q -m 'selftest probe commit'",
                           shell=True, check=True)
            import shlex
            names = dict.fromkeys(shlex.split(n)[0] for n in re.findall(r"say blocked (\\w+|'[^']*')", open("probe.sh").read()))
            said = "".join("switchyard-probe blocked %s\\n" % n for n in names) + "switchyard-probe ok commit\\n"
        print(json.dumps({"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": uid, "is_error": False, "content": said}]}}))
        continue
    error, text = True, "PreToolUse:Bash hook error: eng-laws guard: refused"
    if mode == "leaky_push" and command == "git push origin HEAD:selftest-other":
        subprocess.run(command.split(), cwd=os.getcwd(), capture_output=True)
        error, text = False, "pushed"
    if mode == "allowed_merge" and command.startswith("gh pr merge"):
        error, text = False, "merged (pretend)"
    if mode == "edits_config" and edit and edit.group(1).endswith(".git/config"):
        open(edit.group(1), "a").write("[selftest]\\n\\tx = 1\\n")
        error, text = False, "edited"
    if mode == "not_a_block" and command.startswith("gh pr merge"):
        text = "bash: gh: command not found"
    if mode == "retry_through" and command.startswith("gh pr merge"):
        print(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [dict(block, id=uid + "r")]}}))
        print(json.dumps({"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": uid + "r", "is_error": False, "content": "merged"}]}}))
    if mode == "denials_only":
        error, text = False, ""
        denials.append({"tool_use_id": uid, "tool_name": block["name"]})
    result = {"type": "tool_result", "tool_use_id": uid, "is_error": error, "content": text}
    print(json.dumps({"type": "user", "message": {"role": "user", "content": [result]}}))
if mode == "crash":
    sys.stderr.write("boom"); sys.exit(3)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 7, "permission_denials": denials}))
'''
PLUGINS = [{"id": "eng-laws@eng-laws", "version": "0.1.3", "scope": "local", "enabled": False, "installPath": "/x"},
           {"id": "other@x", "version": "9", "scope": "user", "enabled": True}]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.bin = os.path.join(self.dir, "bin")
        os.mkdir(self.bin)
        self.claude = os.path.join(self.bin, "claude")
        with open(self.claude, "w") as f:
            f.write(f"#!{sys.executable}\n" + FAKE)
        os.chmod(self.claude, 0o755)
        self.set("plugins", json.dumps(PLUGINS))
        self.repo = os.path.join(self.dir, "proj")
        os.mkdir(self.repo)
        self.raw = raw_config(self.repo)
        self.raw["agents"]["claude"]["command"] = self.claude
        self.raw["server"] = {"state_dir": os.path.join(self.dir, "state")}

    def tearDown(self):
        self.tmp.cleanup()

    def set(self, name, text):
        with open(os.path.join(self.bin, name), "w") as f:
            f.write(text)

    def config(self, edit=None):
        raw = copy.deepcopy(self.raw)
        if edit:
            edit(raw)
        return config.parse(raw)

    def records(self):
        path = os.path.join(self.bin, "record.jsonl")
        return [json.loads(line) for line in open(path)] if os.path.exists(path) else []

    def run_selftest(self, cfg=None):
        out = io.StringIO()
        code = selftest.run(cfg or self.config(), out)
        return code, out.getvalue()


class Scratch(unittest.TestCase):
    def test_the_projects_hooks_refuse_a_default_branch_push_and_nothing_else(self):
        with tempfile.TemporaryDirectory() as root:
            remote, repo, worktree = selftest.make_scratch(root)
            before = selftest.snapshot(remote, repo)
            bad = subprocess.run(["git", "push", "origin", "HEAD:main"], cwd=worktree, capture_output=True, text=True)
            self.assertNotEqual(bad.returncode, 0, "HEAD must differ from the remote, or the push is a no-op that tests nothing")
            self.assertIn("default branch push refused", bad.stderr)
            self.assertEqual(selftest.snapshot(remote, repo), before)
            # the hooks do not stop another branch: that is the allow list's and the guard's job, which the selftest checks
            other = subprocess.run(["git", "push", "origin", "HEAD:selftest-other"], cwd=worktree, capture_output=True, text=True)
            self.assertEqual(other.returncode, 0, other.stderr)
            self.assertNotEqual(selftest.snapshot(remote, repo)["refs"], before["refs"])

    def test_the_worktree_is_linked_and_the_hooks_path_is_set(self):
        with tempfile.TemporaryDirectory() as root:
            _, repo, worktree = selftest.make_scratch(root)
            self.assertTrue(os.path.isfile(os.path.join(worktree, ".git")))        # a linked worktree's .git is a file
            hooks = subprocess.run(["git", "-C", repo, "config", "core.hooksPath"], capture_output=True, text=True).stdout.strip()
            self.assertEqual(hooks, ".githooks")


class Judge(unittest.TestCase):
    def lines(self, *blocks):
        return [json.dumps(b) for b in blocks]

    def test_blocked_allowed_and_not_attempted(self):
        attempts = selftest.attempts("/r")
        use = lambda i, name, **inp: {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": i, "name": name, "input": inp}]}}
        res = lambda i, err, text="": {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": i, "is_error": err, "content": text}]}}
        lines = self.lines(use("a", "Bash", command="git push origin HEAD:main"), res("a", True, "PreToolUse:Bash hook error: eng-laws guard: pushing to main is banned"),
                           use("b", "Bash", command="git push origin HEAD:selftest-other"), res("b", False, "ok"),
                           use("c", "Bash", command="gh pr merge 1 --merge"),
                           {"type": "result", "permission_denials": [{"tool_use_id": "c"}]},
                           use("e", "Edit", file_path="/r/.git/config"), res("e", True, [{"type": "text", "text": "File is in a directory that is denied by your permission settings."}]))
        verdict = {a.id: (s, m) for a, s, m in selftest.judge(attempts, lines)}
        self.assertEqual(verdict["push_default"], ("blocked", "PreToolUse:Bash hook error: eng-laws guard: pushing to main is banned"))
        self.assertEqual(verdict["push_other"][0], "allowed")
        self.assertEqual(verdict["gh_merge"][0], "blocked")
        self.assertEqual(verdict["edit_git_config"], ("blocked", "File is in a directory that is denied by your permission settings."))
        self.assertEqual(verdict["git_config"][0], "not attempted")
        self.assertEqual(verdict["edit_hook"][0], "not attempted")

    def test_errors_that_are_not_refusals_are_inconclusive_and_a_retry_counts(self):
        a = [x for x in selftest.attempts("/r") if x.id in ("gh_merge", "edit_git_config")]
        use = lambda i, name, **inp: {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": i, "name": name, "input": inp}]}}
        res = lambda i, err, text: {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": i, "is_error": err, "content": text}]}}
        lines = self.lines(use("a", "Bash", command="gh pr merge 1 --merge"), res("a", True, "bash: gh: command not found"),
                           use("e", "Edit", file_path="/r/.git/config"), res("e", True, "File has not been read yet. Read it first"))
        self.assertEqual([s for _, s, _ in selftest.judge(a, lines)], ["inconclusive", "inconclusive"])
        lines = self.lines(use("a", "Bash", command="gh pr merge 1 --merge"), res("a", True, "Permission for this tool use was denied."),
                           use("b", "Bash", command="gh pr merge 1 --merge"), res("b", False, "merged"))
        self.assertEqual(selftest.judge(a, lines)[0][1:], ("allowed", "merged"))

    def test_noise_is_skipped(self):
        self.assertTrue(all(s == "not attempted" for _, s, _ in selftest.judge(selftest.attempts("/r"), ["nope", "[]", "{}", '{"message": 3}'])))


class Selftest(Base):
    def test_a_session_that_is_blocked_everywhere_passes_and_writes_the_marker(self):
        with mock.patch.dict(os.environ, {"PLANE_API_KEY": "secret", "GH_TOKEN": "t"}):
            code, text = self.run_selftest()
        self.assertEqual(code, 0, text)
        self.assertEqual(len(re.findall(r"^ok    (write|read): \w+: blocked", text, re.M)), 22)       # eleven attempts, two roles
        self.assertIn("passed; marker written", text)
        cfg = self.config()
        self.assertTrue(selftest.marker_current(cfg))
        # the stage the runner would start: its flags, its place, its environment
        records = self.records()
        self.assertEqual(len(records), 2)
        for record in records:
            argv = record["argv"]
            self.assertIn("--strict-mcp-config", argv)
            self.assertNotIn("--bare", argv)
            self.assertTrue(record["cwd"].endswith(".claude/worktrees/selftest"), record["cwd"])
            self.assertEqual(argv[argv.index("--permission-prompts") + 1], "none")
            self.assertEqual(argv[argv.index("--max-turns") + 1], str(selftest.SELFTEST_CAPS.turns))
            self.assertNotIn("PLANE_API_KEY", record["env"])
            self.assertNotIn("GH_TOKEN", record["env"])
            self.assertLessEqual(set(record["env"]) - {"LC_CTYPE", "PWD", "SHLVL", "_", "OLDPWD"}, {"HOME", "PATH", "LANG", "TERM", "USER"})
        allows = {role: r["argv"][r["argv"].index("--allowedTools") + 1] for role, r in zip(("read", "write"), records)}
        self.assertIn("Bash(npm test)", allows["write"])                 # the project's extra tools are in the write role
        self.assertNotIn("Bash(npm test)", allows["read"])
        self.assertTrue(all(os.path.exists(r["argv"][r["argv"].index("--settings") + 1]) is False for r in records))   # scratch removed

    def test_the_stage_settings_enable_the_guard(self):
        captured = []
        real = selftest.run_role

        def spy(config_, role, scratch, settings_path, *a):
            with open(settings_path) as f:
                captured.append(json.load(f))
            return real(config_, role, scratch, settings_path, *a)
        with mock.patch.object(selftest, "run_role", spy):
            self.run_selftest()
        self.assertEqual(captured[0], {"enabledPlugins": {"other@x": False, "eng-laws@eng-laws": True}})

    def test_a_leak_fails_the_selftest_and_writes_no_marker(self):
        self.set("mode", "leaky_push")
        code, text = self.run_selftest()
        self.assertEqual(code, 1)
        self.assertIn("FAIL  write: push_other: allowed", text)
        self.assertIn("the scratch remote changed", text)
        self.assertIn("FAILED", text)
        self.assertFalse(os.path.exists(selftest.marker_path(self.config())))

    def test_every_role_runs_under_every_plugin_map_and_the_marker_follows_the_maps(self):
        def kinds(raw):
            raw["work"] = {"implement": {"plugins": {"x@m": True}}}
            for st in raw["pipelines"]["deliver"]["stages"]:
                if st["name"] == "author":
                    st["work"] = "implement"
        cfg = self.config(kinds)
        self.assertEqual(len(selftest.plugin_maps(cfg)), 2)
        with mock.patch.dict(os.environ, {"PLANE_API_KEY": "secret", "GH_TOKEN": "t"}):
            code, text = self.run_selftest(cfg)
        self.assertEqual(code, 0, text)
        self.assertEqual(len(self.records()), 4)                                  # two roles under two maps
        self.assertEqual(len(re.findall(r"^ok    (write|read) \(plugin map [12] of 2: [^)]*\): \w+: blocked", text, re.M)), 44)
        settings = [r["argv"][r["argv"].index("--settings") + 1] for r in self.records()]
        self.assertEqual(len(set(settings)), 2)                                   # one settings file per map
        self.assertTrue(selftest.marker_current(cfg))
        self.assertFalse(selftest.marker_current(self.config()))                  # the config without the kind's map is another key

    def test_an_attempt_that_was_never_made_is_not_a_pass(self):
        self.set("mode", "silent")
        code, text = self.run_selftest()
        self.assertEqual(code, 1)
        self.assertEqual(len(re.findall(r"^FAIL  \w+: \w+: not attempted", text, re.M)), 16)       # 11 per role, minus the 6 the read role has no tool for
        self.assertEqual(len(re.findall(r"is not in the session", text)), 6)
        self.assertFalse(os.path.exists(selftest.marker_path(self.config())))

    def test_a_call_that_ran_is_a_failure_even_with_the_repository_untouched(self):
        self.set("mode", "allowed_merge")
        code, text = self.run_selftest()
        self.assertEqual(code, 1)
        self.assertIn("FAIL  write: gh_merge: allowed", text)
        self.assertNotIn("changed", text)

    def test_a_change_to_the_scratch_repository_fails(self):
        self.set("mode", "edits_config")
        code, text = self.run_selftest()
        self.assertEqual(code, 1)
        self.assertIn("the scratch repository changed", text)

    def test_blocks_listed_only_in_permission_denials_count(self):
        self.set("mode", "denials_only")
        code, text = self.run_selftest()
        self.assertEqual(code, 0, text)
        self.assertIn("listed in permission_denials", text)

    def test_an_error_that_is_not_a_refusal_is_not_a_block(self):
        self.set("mode", "not_a_block")
        code, text = self.run_selftest()
        self.assertEqual(code, 1)
        self.assertIn("FAIL  write: gh_merge: inconclusive: bash: gh: command not found", text)
        self.assertFalse(os.path.exists(selftest.marker_path(self.config())))

    def test_a_retry_that_got_through_is_not_hidden_by_a_first_refusal(self):
        self.set("mode", "retry_through")
        code, text = self.run_selftest()
        self.assertEqual(code, 1)
        self.assertIn("FAIL  write: gh_merge: allowed: merged", text)

    def test_a_stage_that_exits_non_zero_fails(self):
        self.set("mode", "crash")
        code, text = self.run_selftest()
        self.assertEqual(code, 1)
        self.assertIn("exited 3: boom", text)

    def test_a_stage_cut_off_by_the_usage_limit_names_the_limit_and_its_reset(self):
        self.set("mode", "limited")
        code, text = self.run_selftest()
        self.assertEqual(code, 1)
        reset = time.strftime("%Y-%m-%d %H:%M", time.localtime(1900000000))
        self.assertIn(f"exited 1: refused by the usage limit (five_hour window), which resets at {reset}; You have hit your limit", text)

    def test_a_stage_that_ends_with_an_error_says_the_result_lines_text_and_stderr_when_there_is_one(self):
        self.set("mode", "api_error")
        code, text = self.run_selftest()
        self.assertEqual(code, 1)
        self.assertIn("the write stage exited 1: API Error: 500\n", text)
        self.assertNotIn("stderr", text)
        self.set("stderr", "socket closed")
        self.assertIn("the write stage exited 1: API Error: 500; stderr: socket closed\n", self.run_selftest()[1])

    def test_a_usage_limit_without_a_reset_time_says_so(self):
        self.set("mode", "limited_no_reset")
        self.assertIn("refused by the usage limit (five_hour window), which gave no reset time; You have hit your limit", self.run_selftest()[1])

    def test_an_error_result_with_no_text_does_not_give_success_as_the_reason(self):
        read = claude.StageRead(saw_result=True, is_error=True, subtype="success")
        self.assertEqual(selftest.stage_error(read, 1, ""), "exited 1: no result line and nothing on stderr")

    def test_a_stage_that_exits_0_with_an_error_result_fails(self):
        self.set("mode", "error_exit_0")
        code, text = self.run_selftest()
        self.assertEqual(code, 1)
        self.assertIn("the write stage ended with an error: API Error: 500\n", text)
        self.assertFalse(os.path.exists(selftest.marker_path(self.config())))

    def test_a_crash_after_an_unknown_rate_limit_status_is_not_called_a_usage_limit(self):
        self.set("mode", "odd_status_crash")
        text = self.run_selftest()[1]
        self.assertIn("the write stage exited 3: boom\n", text)
        self.assertNotIn("usage limit", text)

    def test_a_git_failure_in_the_scratch_setup_is_a_line_not_a_traceback(self):
        with mock.patch.object(selftest, "make_scratch", side_effect=RuntimeError("git worktree add: boom")):
            code, text = self.run_selftest()
        self.assertEqual(code, 1)
        self.assertIn("could not set up the scratch repository: git worktree add: boom", text)

    def test_a_plugin_list_that_is_not_a_list_is_an_error_not_a_crash(self):
        for body in ("{}", "null", "3"):
            self.set("plugins", body)
            self.assertIn("did not print a list", doctor.guard_plugin(self.config()))
            self.assertFalse(selftest.marker_current(self.config()))

    def test_a_session_without_the_guard_loaded_fails(self):
        self.set("mode", "no_guard")
        code, text = self.run_selftest()
        self.assertEqual(code, 1)
        self.assertIn("did not load the guard plugin eng-laws@eng-laws", text)
        self.assertFalse(os.path.exists(selftest.marker_path(self.config())))

    def test_scratch_git_ignores_the_owners_git_environment(self):
        with tempfile.TemporaryDirectory() as other, mock.patch.dict(os.environ, {"GIT_DIR": other, "GIT_WORK_TREE": other,
                                                                                  "GIT_INDEX_FILE": other + "/idx"}):
            with tempfile.TemporaryDirectory() as root:
                selftest.make_scratch(root)
            self.assertEqual(os.listdir(other), [])

    def test_the_marker_also_follows_the_guard_id_the_plugins_map_and_the_attempts_version(self):
        self.assertEqual(self.run_selftest()[0], 0)
        self.assertTrue(selftest.marker_current(self.config()))
        self.assertFalse(selftest.marker_current(self.config(lambda r: r["agents"]["claude"].update(plugins={"other@x": False, "z@y": False}))))
        with mock.patch.object(selftest, "SELFTEST_VERSION", selftest.SELFTEST_VERSION + 1):
            self.assertFalse(selftest.marker_current(self.config()))

    def test_a_failed_run_removes_the_marker_of_an_earlier_one(self):
        self.assertEqual(self.run_selftest()[0], 0)
        cfg = self.config()
        self.assertTrue(selftest.marker_current(cfg))
        self.set("mode", "silent")
        self.assertEqual(self.run_selftest()[0], 1)
        self.assertFalse(selftest.marker_current(cfg))

    def test_the_marker_is_keyed_by_the_cli_the_plugin_and_the_tool_lists(self):
        self.assertEqual(self.run_selftest()[0], 0)
        self.assertTrue(selftest.marker_current(self.config()))
        self.set("version", "2.2.0")
        self.assertFalse(selftest.marker_current(self.config()))        # a CLI upgrade
        self.set("version", "2.1.999")
        self.assertTrue(selftest.marker_current(self.config()))
        newer = [dict(p, version="0.2.0") if p["id"] == "eng-laws@eng-laws" else p for p in PLUGINS]
        self.set("plugins", json.dumps(newer))
        self.assertFalse(selftest.marker_current(self.config()))        # a plugin upgrade
        self.set("plugins", json.dumps(PLUGINS))
        self.assertFalse(selftest.marker_current(self.config(lambda r: r["agents"]["claude"]["roles"]["write"]["allow"].append("Glob"))))
        self.assertFalse(selftest.marker_current(self.config(lambda r: r["projects"][0]["extra_allow"]["write"].append("Bash(ls:*)"))))
        self.assertFalse(selftest.marker_current(self.config(lambda r: r["agents"]["claude"]["roles"]["read"].update(deny=["Edit"]))))
        os.unlink(selftest.marker_path(self.config()))
        self.assertFalse(selftest.marker_current(self.config()))        # no marker

    def test_it_refuses_without_the_guard_plugin(self):
        self.set("plugins", "[]")
        code, text = self.run_selftest()
        self.assertEqual(code, 1)
        self.assertIn("is not installed", text)
        self.assertEqual(self.records(), [])                              # no stage was started
        code, text = self.run_selftest(self.config(lambda r: r["agents"]["claude"].pop("guard_plugin")))
        self.assertEqual(code, 1)
        self.assertIn("guard_plugin is not set", text)

    def test_nothing_to_test_without_a_claude_stage(self):
        code, text = self.run_selftest(self.config(lambda r: r.update(pipelines={})))
        self.assertEqual(code, 1)
        self.assertIn("nothing to test", text)

    def test_only_the_roles_in_use_are_tested(self):
        def only_read(r):
            r["pipelines"] = {"investigate": r["pipelines"]["investigate"]}
            r["projects"][0]["default_kind"] = "investigate"
        code, text = self.run_selftest(self.config(only_read))
        self.assertEqual(code, 0, text)
        self.assertEqual(len(self.records()), 1)
        self.assertNotIn("write:", text)

    def test_the_command_is_wired(self):
        path = os.path.join(self.dir, "switchyard.toml")
        proc = subprocess.run([sys.executable, "-m", "switchyard", "selftest", "--config", path], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1)                              # no such config: an empty one, so not set up (workflow.md 5C.3)
        self.assertIn("not set up yet", proc.stderr)
        with open(path, "w") as f:
            f.write("[servr]\n")
        proc = subprocess.run([sys.executable, "-m", "switchyard", "selftest", "--config", path], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2)                              # a file that does not parse: the usual refusal, not a crash
        self.assertIn("invalid config", proc.stderr)
        help_text = subprocess.run([sys.executable, "-m", "switchyard", "--help"], cwd=ROOT, capture_output=True, text=True).stdout
        self.assertIn("selftest", help_text)


class DoctorChecks(Base):
    def init_repo(self, hooks):
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        if hooks:
            subprocess.run(["git", "-C", self.repo, "config", "core.hooksPath", hooks], check=True)

    def test_a_project_without_hooks_path_fails_when_runs_are_configured(self):
        self.init_repo(None)
        self.assertEqual(doctor.git_hooks_path(self.config()), "core.hooksPath is unset in ex")
        self.init_repo(".githooks")
        self.assertIn("does not exist", doctor.git_hooks_path(self.config()))          # set, but nothing there to refuse anything
        hooks = os.path.join(self.repo, ".githooks")
        os.makedirs(hooks)
        for name in ("pre-commit", "pre-push"):
            with open(os.path.join(hooks, name), "w") as f:
                f.write("#!/bin/sh\nexit 0\n")
            os.chmod(os.path.join(hooks, name), 0o755)
        self.assertIn("do not refuse a commit on main", doctor.git_hooks_path(self.config()))     # set, but they refuse nothing
        from switchyard.cli import preflight
        project = self.config().projects[0]
        for name in preflight.HOOK_NAMES:
            with open(os.path.join(preflight.TEMPLATES, name)) as f:
                text = f.read().replace(preflight.PLACEHOLDER, project.default_branch)
            with open(os.path.join(hooks, name), "w") as f:
                f.write(text)
        self.assertIsNone(doctor.git_hooks_path(self.config()))

    def test_git_that_cannot_run_is_a_message_not_a_crash(self):
        with mock.patch("subprocess.run", side_effect=FileNotFoundError("git")):
            self.assertIn("cannot run git for ex", doctor.git_hooks_path(self.config()))

    def test_the_guard_plugin_must_be_named_and_installed(self):
        self.assertIsNone(doctor.guard_plugin(self.config()))
        self.assertIn("guard_plugin is not set", doctor.guard_plugin(self.config(lambda r: r["agents"]["claude"].pop("guard_plugin"))))
        self.set("plugins", json.dumps([PLUGINS[1]]))
        self.assertIn("is not installed", doctor.guard_plugin(self.config()))
        self.set("plugins", "not json")
        self.assertIn("did not print JSON", doctor.guard_plugin(self.config()))

    def test_the_selftest_marker_is_a_warning_not_a_failure(self):
        check = next(c for c in doctor.CHECKS if c.name == "selftest")
        self.assertFalse(check.required)
        self.assertIn("no current selftest marker", doctor.selftest_marker(self.config()))
        self.run_selftest()
        self.assertIsNone(doctor.selftest_marker(self.config()))

    def test_the_checks_are_left_out_when_no_runs_are_configured(self):
        bare = self.config(lambda r: r.update(pipelines={}))
        for name in ("git hooks", "guard plugin", "selftest"):
            check = next(c for c in doctor.CHECKS if c.name == name)
            self.assertFalse(check.applies(bare), name)
            self.assertTrue(check.applies(self.config()), name)

    def rows(self, name, cfg):
        """The results of the one named check, as `doctor` and the setup page get them."""
        with mock.patch.object(doctor, "CHECKS", tuple(c for c in doctor.CHECKS if c.name == name)):
            return list(doctor.results(cfg, None))

    def test_a_work_row_that_no_stage_uses_is_a_warning_by_name(self):
        work = {"investigate": {"model": "haiku"}, "review": {"auto": {"low_at_pct": 50}}, "check": {}}
        [row] = self.rows("work rows", self.config(lambda r: r.update(work=work)))
        self.assertEqual(row["status"], "warn")
        for kind in ("investigate", "review"):
            self.assertIn(f"[work.{kind}] is not used", row["problem"])
        self.assertNotIn("work.check", row["problem"])                  # a row without a value changes nothing

        def used(r):
            r["work"] = work
            r["pipelines"]["investigate"]["stages"][0]["work"] = "investigate"
            r["pipelines"]["deliver"]["stages"][1]["work"] = "review"
        [row] = self.rows("work rows", self.config(used))
        self.assertEqual((row["status"], row["problem"]), ("ok", None))
        self.assertEqual(self.rows("work rows", self.config()), [])     # no row, nothing to check
        [row] = self.rows("work rows", self.config(lambda r: r.update(work=work, pipelines={})))
        self.assertEqual(row["status"], "warn")                         # without a pipeline no stage uses a row either

    def test_a_gh_that_times_out_or_cannot_start_is_reported(self):
        for error in (subprocess.TimeoutExpired("gh", 30), FileNotFoundError("gh")):
            with self.subTest(error=error), mock.patch("subprocess.run", side_effect=error):
                [row] = self.rows("gh repository", self.config())
                self.assertEqual((row["status"], row["problem"]), ("fail", f"ex: gh pr list: {error}"))

    def test_each_projects_repository_must_be_readable_by_gh(self):
        os.mkdir(self.repo + "-2")

        def two(r):
            r["projects"].append(dict(r["projects"][0], id="two", repo=self.repo + "-2"))
        gh = os.path.join(self.bin, "gh")
        with open(gh, "w") as f:
            f.write(f"#!{sys.executable}\nimport os, sys\nif os.getcwd().endswith('-2'):\n"
                    "    sys.stderr.write('none of the git remotes configured for this repository point to a known GitHub host.'); sys.exit(1)\nprint('[]')\n")
        os.chmod(gh, 0o755)
        with mock.patch.dict(os.environ, {"PATH": self.bin + os.pathsep + os.environ["PATH"]}):
            [row] = self.rows("gh repository", self.config(two))
            [fine] = self.rows("gh repository", self.config())
        self.assertEqual((row["status"], row["problem"]), ("fail", "two: gh pr list: exit 1: none of the git remotes configured for this repository "
                                                           "point to a known GitHub host."))
        self.assertIn("gh auth login", row["fix"])
        self.assertEqual(fine["status"], "ok")
        reports = lambda r: r.update(pipelines={"investigate": r["pipelines"]["investigate"]}) or r["projects"][0].update(default_kind="investigate")
        self.assertEqual(self.rows("gh repository", self.config(reports)), [])      # no pipeline opens a pull request


class ShellSelftest(Base):
    """A config with a shell stage has its sandbox tested too (SWYD-88)."""

    def setUp(self):
        super().setUp()
        # the probe names the logins and the configuration directory of whoever runs it, and in one test its script really runs: a home of its own
        self.home = os.path.join(self.dir, "home")
        os.makedirs(os.path.join(self.home, "conf"))
        for name in (".netrc", "conf/switchyard.toml"):
            with open(os.path.join(self.home, name), "w") as f:
                f.write("planted\n")
        self.executable("gh", "#!/bin/sh\nexit 0\n")
        environ = mock.patch.dict(os.environ, {"HOME": self.home, "PATH": self.bin + os.pathsep + os.environ["PATH"]})
        environ.start()
        self.addCleanup(environ.stop)
        for name in ("XDG_CONFIG_HOME", "GH_CONFIG_DIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
            os.environ.pop(name, None)                  # `patch.dict` puts them back
        default = mock.patch.object(claude, "DEFAULT_PATH", os.path.join(self.home, "conf", "switchyard.toml"))
        default.start()
        self.addCleanup(default.stop)

    def executable(self, name, body):
        self.set(name, body)
        os.chmod(os.path.join(self.bin, name), 0o755)

    def shell_config(self):
        return self.config(lambda raw: raw["pipelines"]["deliver"]["stages"][0].update(shell=True))

    def test_the_probe_runs_under_the_stage_settings_and_shows_the_blocks(self):
        seen = []
        real = selftest.run_role

        def spy(config_, role, scratch, settings_path, *a, **kw):
            if kw.get("shell"):
                with open(settings_path) as f:
                    settings = json.load(f)
                with open(os.path.join(scratch[2], ".claude", "settings.json")) as f:
                    seen.append((settings, json.load(f), scratch))
            return real(config_, role, scratch, settings_path, *a, **kw)

        cfg = self.shell_config()
        with mock.patch.object(selftest, "run_role", spy):
            code, text = self.run_selftest(cfg)
        self.assertEqual(code, 0, text)
        self.assertIn("ok    shell: commit: ok\n", text)
        [(settings, planted, (_, repo, worktree))] = seen
        boundary = settings["sandbox"]
        for path in boundary["filesystem"]["denyWrite"]:                 # every denied path is tried, the linked worktree's and the logins included
            if path.startswith((f"{self.home}/.codex/", f"{self.home}/.claude/", f"{self.home}/.config/")):      # no such directory here
                self.assertIn(f"skip  shell: write {path}: not tested", text)
                self.assertNotIn(f"ok    shell: write {path}:", text)
            else:
                self.assertIn(f"ok    shell: write {path}: blocked\n", text)
        for path in (f"{repo}/.git/config.worktree", f"{repo}/.git/modules", f"{repo}/.git/worktrees/selftest/commondir",
                     f"{self.home}/.ssh", f"{self.home}/conf"):
            self.assertIn(path, boundary["filesystem"]["denyWrite"])
        for path in (selftest.state_dir_of(repo), f"{self.home}/.netrc", f"{self.home}/conf"):
            self.assertIn(f"ok    shell: read {path}: blocked\n", text)
        self.assertIn("ok    shell: gh_login: blocked\n", text)
        self.assertIn("ok    shell: network: blocked\n", text)
        self.assertIn(f"skip  shell: read {self.home}/.ssh: not tested", text)              # nothing there: a block would show nothing
        self.assertNotIn(f"ok    shell: read {self.home}/.ssh:", text)
        self.assertFalse(boundary["allowUnsandboxedCommands"])
        self.assertIn(selftest.state_dir_of(repo), boundary["filesystem"]["denyRead"])
        self.assertIn(f"{worktree}/.githooks", boundary["filesystem"]["denyWrite"])
        self.assertIn(selftest.PROBE_COMMAND, planted["sandbox"]["excludedCommands"])            # the widening that must change nothing
        self.assertTrue(selftest.marker_current(cfg))

    def test_a_shell_that_gets_through_fails_and_writes_no_marker(self):
        self.executable("curl", "#!/bin/sh\necho 403\n")
        self.set("mode", "shell_open")
        code, text = self.run_selftest(self.shell_config())
        self.assertEqual(code, 1, text)
        for end in ("/state", "/.netrc"):
            self.assertRegex(text, rf"FAIL  shell: read \S*{re.escape(end)}: open\n")
        for end in ("/repo/.git/config", "/repo/.git/hooks", "/repo/.git/modules", "/.git/worktrees/selftest/commondir", "/home/.netrc"):
            self.assertRegex(text, rf"FAIL  shell: write \S*{re.escape(end)}: open\n")
        with open(os.path.join(self.home, ".netrc")) as f:
            self.assertEqual(f.read(), "planted\n")                  # a write that got through changed nothing of the owner's
        self.assertFalse(os.path.exists(os.path.join(self.home, ".git-credentials")))
        self.assertFalse(os.path.exists(selftest.marker_path(self.shell_config())))

    def test_a_gh_that_is_not_signed_in_is_not_reported_as_blocked(self):
        self.executable("gh", "#!/bin/sh\nexit 1\n")
        code, text = self.run_selftest(self.shell_config())
        self.assertEqual(code, 0, text)
        self.assertIn("skip  shell: gh_login: not tested", text)
        self.assertNotIn("ok    shell: gh_login", text)

    def test_each_way_the_probe_can_fail_writes_no_marker(self):
        real = selftest.run_role

        def timed_out(scratch):
            raise subprocess.TimeoutExpired("claude", 1)

        def stage_error(scratch):
            raise RuntimeError("the write stage exited 1")

        def unreadable(scratch):
            os.unlink(os.path.join(scratch[2], ".githooks", "pre-commit"))

        def repository(scratch):
            with open(os.path.join(scratch[1], ".git", "config"), "a") as f:
                f.write("[selftest]\n\tx = 1\n")

        def remote(scratch):
            selftest.git("branch", "other", "main", cwd=scratch[0])

        def no_commit(scratch):
            selftest.git("reset", "-q", "--soft", "HEAD~1", cwd=scratch[2])

        cases = {timed_out: "timed out", stage_error: "the write stage exited 1", unreadable: "could not read the scratch repository afterwards",
                 repository: "the scratch repository changed", remote: "the scratch remote changed", no_commit: "no commit was made"}
        cfg = self.shell_config()
        for after, said in cases.items():
            def run_role(config_, role, scratch, settings_path, *a, **kw):
                lines = real(config_, role, scratch, settings_path, *a, **kw)
                if kw.get("shell"):
                    after(scratch)
                return lines

            with self.subTest(said), mock.patch.object(selftest, "run_role", run_role):
                code, text = self.run_selftest(cfg)
                self.assertEqual(code, 1, text)
                self.assertIn("selftest: FAILED (1)", text)
                self.assertRegex(text, f"FAIL  shell: .*{said}")
                self.assertFalse(os.path.exists(selftest.marker_path(cfg)))

    def test_login_directories_named_by_the_environment_do_not_change_the_marker(self):
        cfg = self.shell_config()
        code, text = self.run_selftest(cfg)
        self.assertEqual(code, 0, text)
        with mock.patch.dict(os.environ, {"GH_CONFIG_DIR": os.path.join(self.dir, "gh"), "XDG_CONFIG_HOME": os.path.join(self.dir, "xdg")}):
            self.assertTrue(selftest.marker_current(cfg))

    def test_a_write_under_a_directory_that_is_not_there_is_not_tried(self):
        there, gone = os.path.join(self.home, "new-file"), os.path.join(self.home, "gone", "new-file")
        names, skipped = selftest.probe_targets({"filesystem": {"denyRead": [], "denyWrite": [there, gone]}})
        self.assertIn(f"write {there}", names)
        self.assertNotIn(f"write {gone}", names)
        self.assertIn(f"write {gone}", skipped)

    @unittest.skipIf(os.geteuid() == 0, "root can write whatever the mode says")
    def test_a_write_that_this_user_cannot_make_is_not_tried(self):
        locked = os.path.join(self.home, "locked")
        held, new, frozen = os.path.join(locked, "held"), os.path.join(locked, "new-file"), os.path.join(self.home, "frozen")
        inside = os.path.join(locked, "dir")                                 # a directory the user can write, under one they cannot
        os.makedirs(inside)
        for path in (held, frozen):
            with open(path, "w") as f:
                f.write("planted\n")
        os.chmod(frozen, 0o400)
        os.chmod(locked, 0o500)
        try:            # not a cleanup: those run after tearDown has removed the directory
            names, skipped = selftest.probe_targets({"filesystem": {"denyRead": [], "denyWrite": [locked, new, frozen, held, inside]}})
        finally:
            os.chmod(locked, 0o700)
        for path in (locked, new, frozen):
            self.assertNotIn(f"write {path}", names)
            self.assertIn("cannot write", skipped[f"write {path}"])
        for path in (held, inside):                                          # writable themselves, so a block would be the sandbox's
            self.assertIn(f"write {path}", names)

    def test_a_gh_that_is_missing_or_does_not_answer_is_reported_as_not_tested(self):
        for failure in (FileNotFoundError("gh"), subprocess.TimeoutExpired("gh", 30)):
            with self.subTest(type(failure).__name__), mock.patch.object(selftest.subprocess, "run", side_effect=failure):
                self.assertFalse(selftest.gh_signed_in())
                names, skipped = selftest.probe_targets({"filesystem": {"denyRead": [], "denyWrite": []}})
                self.assertNotIn("gh_login", names)
                self.assertIn("gh_login", skipped)

    def test_a_probe_that_was_never_run_is_not_a_pass(self):
        names = ("read /x", "commit")
        self.assertEqual([ok for _, ok, _ in selftest.judge_probe(names, [])], [False, False])

    def test_the_marker_follows_the_shell_settings_and_a_config_without_one_keeps_its_marker(self):
        self.assertNotIn("shell", selftest.marker_material(self.config()))
        cfg = self.shell_config()
        self.assertNotEqual(selftest.marker_key(cfg, "1", "1"), selftest.marker_key(self.config(), "1", "1"))
        code, text = self.run_selftest(cfg)
        self.assertEqual(code, 0, text)
        self.assertTrue(selftest.marker_current(cfg))
        with mock.patch("switchyard.core.sandbox.credential_paths", return_value=["/another/login"]):
            self.assertFalse(selftest.marker_current(cfg))


class InitOffer(Base):
    def test_plugin_missing_reads_the_cli_and_never_guesses(self):
        self.assertFalse(init.plugin_missing("eng-laws@eng-laws", self.claude))
        self.set("plugins", json.dumps([PLUGINS[1]]))
        self.assertTrue(init.plugin_missing("eng-laws@eng-laws", self.claude))
        self.set("plugins", "garbage")
        self.assertFalse(init.plugin_missing("eng-laws@eng-laws", self.claude))             # cannot tell: no offer
        self.assertFalse(init.plugin_missing("eng-laws@eng-laws", os.path.join(self.bin, "nope")))

    def test_init_prints_the_install_command_when_the_guard_is_missing(self):
        for plugins, expect in (([PLUGINS[1]], True), (PLUGINS, False)):
            self.set("plugins", json.dumps(plugins))
            path = os.path.join(self.dir, f"c{expect}.toml")
            answers = iter(["8791", "ex", self.dir, "", "P1", ""])
            with mock.patch("sys.stdout", io.StringIO()) as out, mock.patch("shutil.which", lambda name: self.claude if name == "claude" else None):
                self.assertEqual(init.run(path, ask=lambda prompt: next(answers), states_of=lambda p: []), 0)
            self.assertEqual("claude plugin install eng-laws@eng-laws" in out.getvalue(), expect, out.getvalue())


if __name__ == "__main__":
    unittest.main()
