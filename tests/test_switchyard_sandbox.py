"""The sandbox of a stage with a shell (SWYD-88): switchyard/core/sandbox.py and the deny rules that go with it.
Run: python3 -m unittest tests.test_switchyard_sandbox
"""
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from switchyard.agents.drivers import claude  # noqa: E402
from switchyard.core import enforce, sandbox  # noqa: E402
from switchyard.integrations import githost  # noqa: E402

HOME = os.path.expanduser("~")


class Settings(unittest.TestCase):
    def make(self, worktree="/r/.claude/worktrees/run-1", hooks=".githooks"):
        return sandbox.settings("/r", worktree, hooks, "/state", ["/conf"])

    def test_the_boundary_has_no_way_out_and_no_domain(self):
        got = self.make()
        self.assertEqual({k: got[k] for k in got if k != "filesystem"},
                         {"enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False, "autoAllowBashIfSandboxed": True,
                          "excludedCommands": [], "network": {"allowedDomains": [], "strictAllowlist": True}})

    def test_the_private_paths_are_denied_for_reads_and_writes(self):
        filesystem = self.make()["filesystem"]
        for path in ("/state", "/conf", f"{HOME}/.ssh", f"{HOME}/.netrc", f"{HOME}/.git-credentials", f"{HOME}/.config/gh",
                     f"{HOME}/.config/git/credentials"):
            with self.subTest(path=path):
                self.assertIn(path, filesystem["denyRead"])
                self.assertIn(path, filesystem["denyWrite"])

    def test_both_trees_hooks_and_settings_and_git_redirections_are_denied_for_writes(self):
        worktree = "/r/.claude/worktrees/run-1"
        writes = self.make(worktree)["filesystem"]["denyWrite"]
        expected = ["/r/.git/config", "/r/.git/hooks", "/r/.git/config.worktree", "/r/.git/commondir", "/r/.git/modules",
                    "/r/.githooks", f"{worktree}/.githooks", f"{worktree}/.git"]
        expected += [f"{tree}/.claude/{name}" for tree in ("/r", worktree) for name in ("settings.json", "settings.local.json")]
        for path in expected:
            with self.subTest(path=path):
                self.assertIn(path, writes)
        self.assertNotIn("/r/.git", writes)                       # `git commit` writes there
        self.assertFalse([p for p in writes if "*" in p])         # Linux takes no wildcard in a write list

    def test_hooks_under_the_state_directory_can_be_read_and_not_written(self):
        filesystem = self.make(hooks="/state/hooks/p")["filesystem"]
        self.assertEqual(filesystem["allowRead"], ["/state/hooks/p"])
        self.assertIn("/state/hooks/p", filesystem["denyWrite"])
        for hooks in (".githooks", "/state", "/srv/hooks"):                  # nothing is re-opened that was not denied, and never the state directory
            with self.subTest(hooks=hooks):
                self.assertNotIn("allowRead", self.make(hooks=hooks)["filesystem"])

    def test_the_shell_cannot_cut_the_history_that_git_reads(self):
        self.assertIn("/r/.git/shallow", self.make()["filesystem"]["denyWrite"])
        self.assertIn("Edit(//r/.git/shallow)", enforce.deny_rules("/r", "/w", ".githooks", shell=True))

    def test_an_absolute_hooks_path_is_the_one_denied(self):
        writes = self.make(hooks="/srv/hooks")["filesystem"]["denyWrite"]
        self.assertIn("/srv/hooks", writes)
        self.assertNotIn("/r/.githooks", writes)

    def test_the_git_directory_of_the_runs_worktree_cannot_be_redirected_and_another_is_denied_whole(self):
        with tempfile.TemporaryDirectory() as repo:
            own, other = (os.path.join(repo, ".git", "worktrees", name) for name in ("run-1", "run-2"))
            for path in (own, other, os.path.join(repo, "w")):
                os.makedirs(path)
            with open(os.path.join(repo, "w", ".git"), "w") as f:
                f.write(f"gitdir: {own}\n")
            writes = sandbox.settings(repo, f"{repo}/w", ".githooks", "/state", [])["filesystem"]["denyWrite"]
            for name in ("commondir", "gitdir", "config.worktree", "modules"):
                self.assertIn(os.path.join(own, name), writes)
            self.assertNotIn(own, writes)                                 # `git commit` writes its index there
            self.assertIn(other, writes)
            self.assertFalse([p for p in writes if p.startswith(other + os.sep)])

    def test_what_a_commit_from_the_worktree_does_not_write_is_denied(self):
        with tempfile.TemporaryDirectory() as repo:
            os.makedirs(os.path.join(repo, ".git"))
            with open(os.path.join(repo, ".git", "sharedindex.0123"), "w"):
                pass
            writes = sandbox.settings(repo, f"{repo}/w", ".githooks", "/state", [])["filesystem"]["denyWrite"]
            for name in ("index", "sharedindex.0123", "HEAD", "info", "remotes", "branches", "objects/info/alternates"):
                self.assertIn(os.path.join(repo, ".git", name), writes)
            for name in ("objects", "refs", "logs", "worktrees"):
                self.assertNotIn(os.path.join(repo, ".git", name), writes)
        rules = enforce.deny_rules("/r", "/w", ".githooks", shell=True)
        for name in ("index", "sharedindex.*", "HEAD", "info/**", "remotes/**", "branches/**", "objects/info/alternates"):
            self.assertIn(f"Edit(//r/.git/{name})", rules)

    def test_the_logins_of_the_agent_clis_are_denied(self):
        got = sandbox.credential_paths({})
        for path in (f"{HOME}/.claude/.credentials.json", f"{HOME}/.claude.json", f"{HOME}/.codex/auth.json"):
            self.assertIn(path, got)
        got = sandbox.credential_paths({"CLAUDE_CONFIG_DIR": "/cc", "CODEX_HOME": "/cx"})
        for path in ("/cc/.credentials.json", "/cc/.claude.json", "/cx/auth.json"):
            self.assertIn(path, got)

    def test_a_config_directory_that_holds_the_worktree_directory_does_not_take_the_worktree_with_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(os.path.realpath(tmp), "r")
            config = SimpleNamespace(path=os.path.join(repo, ".claude", "c.toml"),
                                     projects=[SimpleNamespace(repo=repo, worktree_dir=".claude/worktrees")])
            boundary = claude.shell_sandbox(config, repo, os.path.join(repo, ".claude", "worktrees", "run-1"), ".githooks", "/state", environ={})
            writes = boundary["filesystem"]["denyWrite"]
            self.assertIn(config.path, writes)
            self.assertNotIn(os.path.dirname(config.path), writes)

    def test_linked_worktrees_that_cannot_be_listed_stop_the_stage(self):
        with mock.patch.object(sandbox.os, "listdir", side_effect=PermissionError("no")):
            with self.assertRaises(PermissionError):
                self.make()

    def test_a_login_directory_that_the_environment_names_is_denied(self):
        self.assertIn("/elsewhere/gh", sandbox.credential_paths({"GH_CONFIG_DIR": "/elsewhere/gh"}))
        self.assertIn("/xdg/gh", sandbox.credential_paths({"XDG_CONFIG_HOME": "/xdg"}))

    def test_the_configuration_directory_or_the_file_alone_when_the_directory_holds_more(self):
        self.assertEqual(sandbox.config_paths(None, "/d/sw/switchyard.toml", []), ["/d/sw"])
        self.assertEqual(sandbox.config_paths("/e/c.toml", "/d/sw/switchyard.toml", ["/r"]), ["/d/sw", "/e"])
        self.assertEqual(sandbox.config_paths("/e/c.toml", "/d/sw/switchyard.toml", ["/e/repo"]), ["/d/sw", "/e/c.toml"])
        home = os.path.realpath(HOME)
        self.assertIn(os.path.join(home, "c.toml"), sandbox.config_paths(os.path.join(home, "c.toml"), "/d/sw/switchyard.toml", []))


class Remote(unittest.TestCase):
    def test_which_urls_are_directories_on_this_machine(self):
        self.assertEqual(sandbox.local_path("/srv/x.git", "/r"), "/srv/x.git")
        self.assertEqual(sandbox.local_path("file:///srv/x%20y.git", "/r"), "/srv/x y.git")
        self.assertEqual(sandbox.local_path("../x.git", "/srv/r"), "/srv/x.git")
        self.assertEqual(sandbox.local_path("./a:b", "/r"), "/r/a:b")
        for url in ("git@example.test:o/r.git", "https://example.test/o/r.git", "ssh://git@example.test/o/r", "ext::sh -c x"):
            with self.subTest(url=url):
                self.assertIsNone(sandbox.local_path(url, "/r"))

    def test_only_a_local_remote_the_shell_could_write_is_named(self):
        with mock.patch.object(sandbox, "temp_dirs", return_value=["/tmp"]):
            roots = sandbox.writable_roots("/srv/r", ".claude/worktrees")
        for url in ("/tmp/x.git", "/srv/r/.git", "/srv/r", "."):
            with self.subTest(url=url):
                self.assertIsNotNone(sandbox.writable_remote([url], "/srv/r", roots))
        self.assertIsNone(sandbox.writable_remote(["/srv/remote.git", "git@example.test:o/r"], "/srv/r", roots))
        self.assertEqual(sandbox.writable_remote(["https://example.test/o/r", "/tmp/x.git"], "/srv/r", roots)[0], "/tmp/x.git")


class OwnGit(unittest.TestCase):
    """What Switchyard's own git does with what a shell stage can leave behind (integrations/githost.py): it runs outside the sandbox."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.realpath(tmp.name)
        self.repo = os.path.join(self.dir, "r")
        self.worktree = os.path.join(self.repo, "w")
        environ = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t",
                                               "GIT_AUTHOR_EMAIL": "t@example.test", "GIT_COMMITTER_NAME": "t",
                                               "GIT_COMMITTER_EMAIL": "t@example.test"})
        environ.start()
        self.addCleanup(environ.stop)
        self.git(self.dir, "init", "-q", "-b", "main", self.repo)
        self.git(self.repo, "commit", "-q", "--allow-empty", "-m", "init")

    @staticmethod
    def git(where, *args):
        return subprocess.run(["git", "-C", where, *args], check=True, capture_output=True, text=True).stdout

    def add_worktree(self):
        self.git(self.repo, "worktree", "add", "-q", "-b", "run", self.worktree)

    def test_a_redirected_commondir_of_a_worktree_is_not_followed(self):
        self.add_worktree()                                  # after any settings were written: its files could not be named
        self.git(self.repo, "config", "selftest.who", "the repository")
        planted = os.path.join(self.dir, "planted")
        shutil.copytree(os.path.join(self.repo, ".git"), planted)
        self.git(self.dir, "config", "--file", os.path.join(planted, "config"), "selftest.who", "the shell")
        with open(os.path.join(self.repo, ".git", "worktrees", "w", "commondir"), "w") as f:
            f.write(planted + "\n")
        self.assertEqual(self.git(self.worktree, "config", "selftest.who"), "the shell\n")        # git alone follows it
        self.assertEqual(githost.git(self.worktree, "config", "selftest.who").stdout, "the repository\n")

    def test_a_repository_made_inside_the_worktree_runs_nothing(self):
        self.add_worktree()
        base = githost.rev(self.worktree, "HEAD")
        sub = os.path.join(self.worktree, "sub")
        self.git(self.dir, "init", "-q", "-b", "main", sub)
        self.git(sub, "commit", "-q", "--allow-empty", "-m", "s")
        marker, hook = os.path.join(self.dir, "ran"), os.path.join(self.dir, "hook")
        with open(hook, "w") as f:
            f.write(f"#!/bin/sh\n: > '{marker}'\n")
        os.chmod(hook, 0o755)
        self.git(sub, "config", "core.fsmonitor", hook)
        self.git(self.worktree, "add", "sub")
        with open(os.path.join(self.worktree, ".gitmodules"), "w") as f:          # which may not ask for the look that was turned off
            f.write('[submodule "sub"]\n\tpath = sub\n\turl = ./sub\n\tignore = none\n')
        with open(os.path.join(self.worktree, "new.txt"), "w") as f:
            f.write("new\n")
        if os.path.exists(marker):
            os.unlink(marker)
        self.git(self.worktree, "status", "--porcelain")
        self.assertTrue(os.path.exists(marker), "git alone runs it: without that this test shows nothing")
        os.unlink(marker)
        githost.uncommitted_paths(self.worktree)
        githost.is_dirty(self.worktree)
        self.assertIn(("A", "new.txt"), githost.changed_status(self.worktree, base))
        self.assertIn("sub", githost.changed_paths(self.worktree, base))          # the submodule's commit is still a change
        githost.diff_text(self.worktree, base)
        githost.commits_text(self.worktree, base)
        self.assertFalse(os.path.exists(marker))

    def test_a_name_with_a_carriage_return_does_not_drop_new_files_from_the_diff(self):
        self.add_worktree()
        base = githost.rev(self.worktree, "HEAD")
        for name in ("a\rb.txt", "new.txt"):
            with open(os.path.join(self.worktree, name), "w") as f:
                f.write("new\n")
        self.assertEqual(githost.untracked_paths(self.worktree), {"a\rb.txt", "new.txt"})
        githost.mark_new_files(self.worktree)
        named = subprocess.run(["git", "-C", self.worktree, "diff", "--name-only", "-z", base], check=True, capture_output=True).stdout
        self.assertEqual(named, b"a\rb.txt\0new.txt\0")              # bytes: text mode would translate the carriage return

    def test_a_planted_replace_ref_hides_nothing(self):
        self.add_worktree()
        base = githost.rev(self.worktree, "HEAD")
        with open(os.path.join(self.worktree, "new.txt"), "w") as f:
            f.write("new\n")
        self.git(self.worktree, "add", "new.txt")
        self.git(self.worktree, "commit", "-q", "-m", "work")
        self.git(self.worktree, "replace", base, "HEAD")                     # as a stage's shell can: the base now reads as the head
        honouring = {k: v for k, v in os.environ.items() if k != "GIT_NO_REPLACE_OBJECTS"}
        fooled = subprocess.run(["git", "-C", self.worktree, "diff", "--name-only", base], check=True, capture_output=True, text=True, env=honouring)
        self.assertEqual(fooled.stdout, "")                                  # git alone follows it
        self.assertEqual(githost.changed_paths(self.worktree, base), ["new.txt"])
        self.assertIn("+new", githost.diff_text(self.worktree, base))
        self.assertIn("work", githost.commits_text(self.worktree, base))
        # the design file is read with a `git show` that is given no environment of its own (runs/workflow.py)
        self.assertNotEqual(subprocess.run(["git", "-C", self.repo, "show", f"{base}:new.txt"], capture_output=True).returncode, 0)

    def test_a_forged_commit_graph_hides_nothing(self):
        self.add_worktree()
        base = githost.rev(self.worktree, "HEAD")
        with open(os.path.join(self.worktree, "new.txt"), "w") as f:
            f.write("new\n")
        self.git(self.worktree, "add", "new.txt")
        self.git(self.worktree, "commit", "-q", "-m", "work")
        self.git(self.worktree, "config", "core.commitGraph", "true")        # the repository's own config does not bring it back
        self.git(self.worktree, "-c", "core.commitGraph=true", "commit-graph", "write", "--reachable")
        # as a stage's shell can: the graph now says that the head has the base's tree, and the files and the index are the base's
        trees = [bytes.fromhex(githost.rev(self.worktree, f"{ref}^{{tree}}")) for ref in ("HEAD", base)]
        graph = os.path.join(self.repo, ".git", "objects", "info", "commit-graph")
        with open(graph, "rb") as f:
            data = f.read()[:-20]
        self.assertEqual(data.count(trees[0]), 1)
        data = data.replace(trees[0], trees[1])
        os.chmod(graph, 0o644)
        with open(graph, "wb") as f:
            f.write(data + hashlib.sha1(data).digest())
        self.git(self.worktree, "read-tree", "--reset", "-u", base)
        honouring = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG_") or k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM")}
        fooled = subprocess.run(["git", "-C", self.worktree, "status", "--porcelain"], check=True, capture_output=True, text=True, env=honouring)
        self.assertEqual(fooled.stdout, "")                                  # git alone believes it
        self.assertTrue(githost.is_dirty(self.worktree))
        self.assertEqual(githost.uncommitted_paths(self.worktree), ["new.txt"])

    def test_new_files_that_cannot_be_marked_are_an_error_not_a_shorter_diff(self):
        self.add_worktree()
        with mock.patch.object(githost, "untracked_paths", return_value={"not-there"}):
            with self.assertRaises(githost.GitHostError):
                githost.mark_new_files(self.worktree)

    def test_an_untracked_repository_is_not_made_a_submodule(self):
        self.add_worktree()
        sub = os.path.join(self.worktree, "sub")
        self.git(self.dir, "init", "-q", "-b", "main", sub)
        self.git(sub, "commit", "-q", "--allow-empty", "-m", "s")
        with open(os.path.join(self.worktree, ":new.txt"), "w") as f:             # a name that is not a pathspec
            f.write("new\n")
        githost.mark_new_files(self.worktree)
        self.assertEqual(self.git(self.worktree, "ls-files").splitlines(), [":new.txt"])


class DenyRules(unittest.TestCase):
    def test_a_shell_stage_may_commit_and_a_stage_without_one_is_unchanged(self):
        plain = enforce.deny_rules("/r", "/w", ".githooks", "/state")
        self.assertIn("Edit(//r/.git/**)", plain)
        self.assertNotIn("Edit(//w/.git)", plain)
        shell = enforce.deny_rules("/r", "/w", ".githooks", "/state", shell=True)
        self.assertNotIn("Edit(//r/.git/**)", shell)
        for rule in ("Edit(//r/.git/config)", "Edit(//r/.git/hooks/**)", "Edit(//w/.git)", "Edit(//w/.githooks/**)",
                     "Edit(//w/.claude/settings*)", "Read(//state/**)"):
            self.assertIn(rule, shell)

    def test_bash_stays_forbidden_in_a_role_list(self):
        for entry in ("Bash", "Bash(*)", "Bash(:*)"):
            self.assertIsNotNone(enforce.forbidden(entry), entry)


if __name__ == "__main__":
    unittest.main()
