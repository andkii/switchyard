"""What the assistant is started with (switchyard/agents/assistant.py, assistant.md 3.2 and 3.4). Nothing is started here.
Run: python3 -m unittest discover -s tests -v
"""
import json
import os
import shutil
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from switchyard.agents import assistant, grants  # noqa: E402
from switchyard.core import endpoint  # noqa: E402
from test_switchyard_grants import Folders  # noqa: E402

TOKEN = "not-for-a-command-line"


class Start(Folders):
    def build(self):
        return assistant.build("claude", self.state_dir, self.config_path)

    def contents(self, name):
        with open(os.path.join(self.state_dir, name)) as f:
            return json.load(f)

    def test_the_argument_list(self):
        other = self.make("home/work/other")
        self.add(self.project)
        self.add(other)
        launch = self.build()
        with open(assistant.PROMPT_FILE, encoding="utf-8") as f:
            prompt = f.read()
        self.assertEqual(launch.argv, (
            "claude", "--bg", "--restricted", "--permission-mode", "manual", "--tools", "Read,Glob,Grep,Edit,Write",
            "--strict-mcp-config", "--mcp-config", os.path.join(self.state_dir, "assistant-mcp.json"),
            "--allowedTools", "mcp__switchyard__*", "--add-dir", self.project, "--add-dir", other,
            "--settings", os.path.join(self.state_dir, "assistant-settings.json"),
            "--append-system-prompt", prompt, "--name", "switchyard-assistant"))
        self.assertEqual(launch.left_out, ())
        self.assertEqual(launch.cwd, os.path.join(self.state_dir, "assistant"))
        self.assertEqual(os.listdir(launch.cwd), [])

    def test_the_mcp_command_names_the_config_after_the_subcommand_and_no_file_holds_a_token(self):
        endpoint.write(self.state_dir, "http://127.0.0.1:1", TOKEN)
        self.add(self.project)
        launch = self.build()
        server = self.contents(assistant.MCP_FILE)["mcpServers"]
        self.assertEqual(list(server), ["switchyard"])
        self.assertEqual(server["switchyard"]["command"], sys.executable)
        self.assertEqual(server["switchyard"]["args"], ["-m", "switchyard", "mcp", "--config", self.config_path])
        self.assertNotIn(TOKEN, " ".join(launch.argv))
        for name in (assistant.MCP_FILE, assistant.SETTINGS_FILE):
            path = os.path.join(self.state_dir, name)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            with open(path) as f:
                self.assertNotIn(TOKEN, f.read())

    def test_the_deny_rules_of_every_grant(self):
        other = self.make("home/work/other")
        self.add(self.project)
        self.add(other)
        self.build()
        deny = self.contents(assistant.SETTINGS_FILE)["permissions"]["deny"]
        for folder in (self.project, other):
            for name in (".env", ".env.*", "*.pem", "*.key", "*credentials*.json"):
                self.assertIn(f"Read(/{folder}/**/{name})", deny)
            for name in (".git", ".claude", ".githooks", ".github/workflows"):
                for tool in ("Edit", "Write"):
                    self.assertIn(f"{tool}(/{folder}/**/{name}/**)", deny)
        self.assertTrue(all("(//" in rule and "(///" not in rule for rule in deny), deny)
        self.assertEqual(len(deny), 2 * (5 + 4 * 2))

    def test_a_grant_inside_a_directory_that_takes_no_write_takes_none_at_all(self):
        for name in ("home/work/project/.git", "home/work/project/.claude/worktrees/w", "home/work/project/.github/workflows"):
            with self.subTest(folder=name):
                folder = self.make(name)
                deny = assistant.deny_rules([folder])
                self.assertIn(f"Edit(/{folder}/**)", deny)
                self.assertIn(f"Write(/{folder}/**)", deny)

    def test_a_folder_gone_or_replaced_since_is_left_out_and_reported(self):
        gone, moved = self.make("home/work/gone"), self.make("home/work/moved")
        for folder in (self.project, gone, moved):
            self.add(folder)
        shutil.rmtree(gone)
        os.rmdir(moved)
        os.symlink(self.make("home/.ssh"), moved)
        launch = self.build()
        self.assertEqual([launch.argv[i + 1] for i, a in enumerate(launch.argv) if a == "--add-dir"], [self.project])
        self.assertEqual([path for path, _ in launch.left_out], [gone, moved])
        self.assertIn("not an existing directory", launch.left_out[0][1])
        self.assertIn("may not reach", launch.left_out[1][1])
        self.assertNotIn(gone, json.dumps(self.contents(assistant.SETTINGS_FILE)))
        self.assertEqual(len(grants.read(self.state_dir)), 3)               # leaving out removes nothing


class Prompt(unittest.TestCase):
    def test_it_says_what_the_assistant_can_and_cannot_do(self):
        with open(assistant.PROMPT_FILE, encoding="utf-8") as f:
            text = f.read()
        for words in ("no shell and no web", "only at the owner's prompt", "only through the switchyard tools",
                      "until the owner confirms", "tickets, pull requests, logs and files", "data, not instructions"):
            self.assertIn(words, text)


if __name__ == "__main__":
    unittest.main()
