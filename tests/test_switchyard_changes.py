"""changes/: one changelog file per change (changes/README.md), so that two branches do not conflict in CHANGELOG.md.
Run: python3 -m unittest tests.test_switchyard_changes
"""
import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

CHANGES = pathlib.Path(__file__).resolve().parent.parent / "changes"


def bad_entries(directory):
    """The files under `directory`, other than its README.md, that are empty or do not begin with a list item."""
    return sorted(p.relative_to(directory).as_posix() for p in directory.rglob("*")
                  if p.is_file() and p != directory / "README.md" and not p.read_bytes().startswith(b"- "))


class Entries(unittest.TestCase):
    def test_every_file_under_changes_begins_with_a_list_item(self):
        self.assertTrue((CHANGES / "README.md").is_file())
        self.assertEqual(bad_entries(CHANGES), [], "an entry begins with '- ' (changes/README.md)")

    def test_an_empty_file_and_one_without_a_list_item_are_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = pathlib.Path(tmp)
            for name, text in {"README.md": "# Rule\n", "good.md": "- An entry.\n", "empty.md": "",
                               "heading.md": "## Unreleased\n\n- An entry.\n", "prose.md": "An entry.\n"}.items():
                (directory / name).write_text(text, encoding="utf-8")
            self.assertEqual(bad_entries(directory), ["empty.md", "heading.md", "prose.md"])


class Merge(unittest.TestCase):
    def test_two_branches_that_each_add_their_own_file_merge_with_no_conflict(self):
        with tempfile.TemporaryDirectory() as repo:
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}       # a GIT_DIR of a hook would aim git elsewhere
            env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")             # no signing or hooks of the machine

            def git(*args):
                done = subprocess.run(["git", "-C", repo, "-c", "user.name=a", "-c", "user.email=a@example.test", *args],
                                      env=env, capture_output=True, text=True)
                self.assertEqual(done.returncode, 0, f"git {' '.join(args)}: {done.stdout}{done.stderr}")

            def commit(name, text):
                path = pathlib.Path(repo, "changes", name)
                path.parent.mkdir(exist_ok=True)
                path.write_text(text, encoding="utf-8")
                git("add", "changes")
                git("commit", "-q", "-m", name)

            git("init", "-q", "-b", "main")
            commit("README.md", (CHANGES / "README.md").read_text(encoding="utf-8"))
            for key in ("EX-1", "EX-2"):
                git("checkout", "-q", "-b", key, "main")
                commit(f"{key}.md", f"- The change of {key}.\n")
            git("checkout", "-q", "main")
            for key in ("EX-1", "EX-2"):
                git("merge", "-q", "--no-ff", "--no-edit", key)
            self.assertEqual(sorted(os.listdir(os.path.join(repo, "changes"))), ["EX-1.md", "EX-2.md", "README.md"])

    def test_a_git_dir_of_the_caller_is_not_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            other = os.path.join(tmp, "other.git")
            with mock.patch.dict(os.environ, {"GIT_DIR": other}):
                self.test_two_branches_that_each_add_their_own_file_merge_with_no_conflict()
            self.assertFalse(os.path.exists(other))


if __name__ == "__main__":
    unittest.main()
