"""The assistant's folder grants (switchyard/agents/grants.py and web/routes/grants.py, assistant.md 3.4).
Run: python3 -m unittest discover -s tests -v
"""
import fcntl
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from switchyard.agents import grants  # noqa: E402
from switchyard.core import credentials  # noqa: E402
from test_switchyard_settings import Fixture  # noqa: E402


class Folders(unittest.TestCase):
    """A home of its own, holding the state directory, the config's directory and a project folder."""

    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.home = self.make("home")
        patched = mock.patch.dict(os.environ, {"HOME": self.home})
        patched.start()
        self.addCleanup(patched.stop)
        self.state_dir = self.make("home/state")
        self.config_path = os.path.join(self.make("home/conf"), "switchyard.toml")
        self.project = self.make("home/work/project")

    def make(self, name):
        folder = os.path.join(self.root, name)
        os.makedirs(folder, exist_ok=True)
        return folder

    def add(self, folder, project=None):
        return grants.add(self.state_dir, self.config_path, folder, project)


class Storage(Folders):
    def test_a_grant_is_the_resolved_directory_and_the_time_in_a_private_file(self):
        os.symlink(self.project, os.path.join(self.root, "link"))
        with mock.patch.object(grants.time, "time", lambda: 1234.5):
            grant = self.add(os.path.join(self.root, "link"))
        self.assertEqual(grant, grants.Grant(self.project, 1234.5))
        self.assertEqual(os.stat(grants.path(self.state_dir)).st_mode & 0o777, 0o600)
        self.assertEqual(grants.read(self.state_dir), [grant])              # read from the file alone, as after a restart

    def test_a_folder_granted_again_is_listed_once_and_can_be_removed_when_it_is_gone(self):
        first = self.add(self.project)
        self.assertEqual(self.add(self.project + "/"), first)
        self.assertEqual(grants.read(self.state_dir), [first])
        os.rmdir(self.project)
        self.assertTrue(grants.remove(self.state_dir, self.project))
        self.assertFalse(grants.remove(self.state_dir, self.project))
        self.assertEqual(grants.read(self.state_dir), [])

    def test_a_folder_is_granted_to_each_project_and_removed_from_one_at_a_time(self):
        none, one, two = self.add(self.project), self.add(self.project, "one"), self.add(self.project, "two")
        self.assertEqual(self.add(self.project, "one"), one)
        self.assertEqual(grants.read(self.state_dir), [none, one, two])
        self.assertFalse(grants.remove(self.state_dir, self.project, "three"))
        self.assertTrue(grants.remove(self.state_dir, self.project, "one"))
        self.assertEqual(grants.read(self.state_dir), [none, two])
        self.assertTrue(grants.remove(self.state_dir, self.project))
        self.assertEqual(grants.read(self.state_dir), [two])

    def test_a_stored_grant_without_a_project_reads_as_the_general_assistants(self):
        with open(grants.path(self.state_dir), "w") as f:
            f.write('[{"path": "/a", "granted_at": 1}]')
        self.assertEqual(grants.read(self.state_dir), [grants.Grant("/a", 1.0, None)])

    def test_a_damaged_file_is_an_error_and_is_not_overwritten(self):
        for text in ("not json", "{}x", '[{"path": "relative", "granted_at": 1}]', '[{"path": "/a"}]', "[1]",
                     '[{"path": "/a", "granted_at": 1, "project": 1}]'):
            with self.subTest(text=text):
                with open(grants.path(self.state_dir), "w") as f:
                    f.write(text)
                with self.assertRaises(grants.GrantFileError):
                    self.add(self.project)
                with open(grants.path(self.state_dir)) as f:
                    self.assertEqual(f.read(), text)


class Refused(Folders):
    def test_a_moved_login_folder_is_refused(self):
        moved = self.make("home/moved/codex")
        xdg = self.make("home/xdg/gh")
        with mock.patch.dict(os.environ, {"CODEX_HOME": moved, "XDG_CONFIG_HOME": os.path.dirname(xdg)}):
            for folder in (moved, xdg, self.make("home/.codex"), self.make("home/work/app (old)")):
                with self.subTest(folder=folder), self.assertRaises(grants.GrantError):
                    self.add(folder)

    def test_a_config_file_in_the_home_directory_does_not_refuse_every_folder(self):
        self.config_path = os.path.join(self.home, "switchyard.toml")
        self.assertEqual(self.add(self.project).path, self.project)


class Concurrency(Folders):
    def at_once(self, change, folders):
        """`change(folder)` for every folder in its own thread, with time between each read of the file and its write."""
        real = grants.read

        def slow(state_dir):
            found = real(state_dir)
            time.sleep(0.05)
            return found

        with mock.patch.object(grants, "read", slow):
            threads = [threading.Thread(target=change, args=(folder,)) for folder in folders]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)

    def test_no_add_or_remove_is_lost(self):
        folders = [self.make(f"home/work/p{i}") for i in range(4)]
        self.at_once(self.add, folders)
        self.assertEqual(sorted(g.path for g in grants.read(self.state_dir)), folders)
        self.at_once(lambda folder: grants.remove(self.state_dir, folder), folders)
        self.assertEqual(grants.read(self.state_dir), [])

    def test_a_change_waits_for_the_lock_a_second_process_would_hold(self):
        self.add(self.project)
        other_folder = self.make("home/work/other")
        for change in (lambda: self.add(other_folder), lambda: grants.remove(self.state_dir, self.project)):
            before = grants.read(self.state_dir)
            with open(os.path.join(self.state_dir, grants.LOCK_FILE), "a") as other:
                fcntl.flock(other, fcntl.LOCK_EX)
                thread = threading.Thread(target=change, daemon=True)
                thread.start()
                thread.join(0.3)
                self.assertTrue(thread.is_alive())
                self.assertEqual(grants.read(self.state_dir), before)
                fcntl.flock(other, fcntl.LOCK_UN)
            thread.join(10)
            self.assertNotEqual(grants.read(self.state_dir), before)


class Refusals(Folders):
    def refused(self, folder, why):
        with self.assertRaises(grants.GrantError) as caught:
            self.add(folder)
        self.assertIn(why, str(caught.exception))
        self.assertFalse(os.path.exists(grants.path(self.state_dir)))

    def test_the_home_directory(self):
        self.refused(self.home, "home directory")
        self.refused("~", "home directory")
        self.refused(self.project + "/../..", "home directory")

    def test_a_folder_that_is_contains_or_lies_inside_a_refused_one(self):
        for name in grants.REFUSED_HOME_FOLDERS:
            with self.subTest(folder=name):
                folder = self.make("home/" + name[2:])
                self.refused(folder, "is " + folder)
                self.refused(self.make("home/" + name[2:] + "/sub"), "lies inside " + folder)
        self.refused(self.make("home/.config"), "contains")
        self.refused(self.state_dir, "is " + self.state_dir)
        self.refused(os.path.dirname(self.config_path), "may not reach")
        self.refused(self.root, "contains")                      # above the home directory
        self.refused("/", "contains")

    def test_links_and_dot_dot_are_resolved_first(self):
        ssh = self.make("home/.ssh")
        os.symlink(ssh, os.path.join(self.project, "keys"))
        self.refused(os.path.join(self.project, "keys"), ssh)
        self.refused(self.project + "/../../.ssh", ssh)

    def test_the_directory_of_a_linked_config_is_refused_on_both_sides(self):
        real = self.make("home/dotfiles")
        with open(os.path.join(real, "switchyard.toml"), "w"):
            pass
        os.symlink(os.path.join(real, "switchyard.toml"), self.config_path)
        self.refused(real, "may not reach")
        self.refused(os.path.dirname(self.config_path), "may not reach")

    def test_what_is_no_existing_absolute_directory(self):
        with open(os.path.join(self.project, "file"), "w"):
            pass
        self.refused(os.path.join(self.project, "file"), "not an existing directory")
        self.refused(os.path.join(self.project, "nothing"), "not an existing directory")
        self.refused("work/project", "not an absolute path")
        for odd in ("", "/tmp\0x", "/tmp/\nx", None):
            self.refused(odd, "printable")

    def test_a_name_that_a_deny_rule_cannot_hold(self):
        for name in ("a*b", "a?b", "a[1]", "a\\b"):
            with self.subTest(name=name):
                self.refused(self.make("home/work/" + name), "deny rules cannot name")


class Routes(Fixture):
    def folder(self):
        folder = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        return folder

    def test_the_page_lists_adds_and_removes_and_a_grant_survives_a_restart(self):
        self.serve()
        folder = self.folder()
        self.assertEqual(self.call("GET", "/api/grants"), (200, {"grants": []}))
        status, grant = self.call("POST", "/api/grants", {"path": folder})
        self.assertEqual((status, grant["path"]), (200, folder))
        self.server.shutdown()
        self.server.server_close()
        self.serve()
        self.assertEqual(self.call("GET", "/api/grants"), (200, {"grants": [grant]}))
        self.assertEqual(self.call("POST", "/api/grants/remove", {"path": folder}), (200, {"removed": folder}))
        self.assertEqual(self.call("POST", "/api/grants/remove", {"path": folder})[0], 404)
        self.assertEqual(self.call("GET", "/api/grants"), (200, {"grants": []}))

    def test_a_folder_is_granted_to_a_project_of_the_config_only(self):
        self.serve()
        folder = self.folder()
        status, out = self.call("POST", "/api/grants", {"path": folder, "project": "nope"})
        self.assertEqual((status, out), (404, {"error": "no project 'nope'"}))
        self.assertFalse(os.path.exists(grants.path(self.state_dir)))
        status, grant = self.call("POST", "/api/grants", {"path": folder, "project": "ex"})
        self.assertEqual((status, grant["project"]), (200, "ex"))
        self.assertEqual(self.call("POST", "/api/grants/remove", {"path": folder})[0], 404)
        self.assertEqual(self.call("POST", "/api/grants/remove", {"path": folder, "project": "ex"}), (200, {"removed": folder}))
        for path in ("/api/grants", "/api/grants/remove"):
            self.assertEqual(self.call("POST", path, {"path": folder, "project": 1})[0], 400)

    def test_a_refusal_says_why_and_an_odd_body_is_refused(self):
        self.serve()
        status, out = self.call("POST", "/api/grants", {"path": self.state_dir})
        self.assertEqual(status, 400)
        self.assertIn("may not reach", out["error"])
        for path in ("/api/grants", "/api/grants/remove"):
            for body in ({}, {"path": 1}, []):
                self.assertEqual(self.call("POST", path, body)[0], 400)

    def test_a_damaged_file_answers_500_on_every_route(self):
        self.serve()
        folder = self.folder()
        with open(grants.path(self.state_dir), "w") as f:
            f.write("not json")
        for method, path, body in (("GET", "/api/grants", None), ("POST", "/api/grants", {"path": folder}),
                                   ("POST", "/api/grants/remove", {"path": folder})):
            with self.subTest(route=f"{method} {path}"):
                status, out = self.call(method, path, body)
                self.assertEqual(status, 500)
                self.assertIn("cannot read", out["error"])

    def test_a_failed_write_answers_500_and_changes_nothing(self):
        self.serve()
        kept, new = self.folder(), self.folder()
        self.assertEqual(self.call("POST", "/api/grants", {"path": kept})[0], 200)
        before = grants.read(self.state_dir)
        with mock.patch.object(credentials, "write_private", side_effect=OSError("disk full")):
            for path, folder in (("/api/grants", new), ("/api/grants/remove", kept)):
                self.assertEqual(self.call("POST", path, {"path": folder}), (500, {"error": "disk full"}))
        self.assertEqual(grants.read(self.state_dir), before)

    def test_a_model_and_a_foreign_request_are_refused(self):
        self.serve()
        folder = self.folder()
        for method, path, body in (("GET", "/api/grants", None), ("POST", "/api/grants", {"path": folder}),
                                   ("POST", "/api/grants/remove", {"path": folder})):
            with self.subTest(route=f"{method} {path}"):
                self.assertEqual(self.call(method, path, body, headers={"X-Switchyard-Origin": "mcp"}),
                                 (403, {"error": "folder grants are for the page only"}))
                self.assertEqual(self.call(method, path, body, headers={"Origin": "http://evil.example"})[0], 403)
                self.assertEqual(self.call(method, path, body, token=None)[0], 401)
        self.assertFalse(os.path.exists(grants.path(self.state_dir)))


if __name__ == "__main__":
    unittest.main()
