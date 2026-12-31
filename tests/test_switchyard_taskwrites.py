"""A model creates, changes and comments on a task (switchyard/runs/taskwrites.py, assistant.md 3.5 and 8.3): the cards, what the
permitted assistant does without one, and that nothing but the owner approves what was written.

The server, runner, local tracker and assistants are those of test_switchyard_permitted, taken as a module so that its test classes
do not run a second time here."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import test_switchyard_permitted as permitted  # noqa: E402
from switchyard.integrations import tracker  # noqa: E402
from switchyard.runs.autoapprove import policy_refusal  # noqa: E402
from test_switchyard_runs import task  # noqa: E402

NEW = {"project": "ex", "title": "Add a second file", "brief": "Add second.txt.", "criteria": ["second.txt exists"]}
HEAD = "Switchyard, from the assistant (a model):"


class Writes(permitted.Permitted):
    def confirm(self, card):
        return self.call("POST", f"/api/pending/{card['pending']}/confirm")

    def stored(self, ref):
        return next(t for t in self.tracker_data()["tasks"] if t["ref"] == ref)

    def change_in_tracker(self, ref, **more):
        data = self.tracker_data()
        next(t for t in data["tasks"] if t["ref"] == ref).update(more)
        self.write_tracker(data["tasks"])


class Cards(Writes):
    def test_a_new_task_is_a_card_with_its_full_text_and_confirm_creates_it(self):
        self.unapproved()
        r = self.start_server()
        card = self.card("create_task", NEW, key=None)
        self.assertIn("Title: Add a second file\n\nAdd second.txt.\n\nAcceptance criteria:\n- second.txt exists", card["summary"])
        self.assertEqual(len(self.tracker_data()["tasks"]), 3)
        status, out = self.confirm(card)
        self.assertEqual(status, 200, out)
        made = self.stored(out["ref"])
        self.assertEqual((made["title"], made["brief"], made["criteria"], made["plan_approved"], made["parent_ref"]),
                         ("Add a second file", "Add second.txt.", ["second.txt exists"], False, None))
        self.assertTrue(made["marker"].startswith("switchyard-assistant "))
        self.assertTrue(r.store.assistant_wrote("ex", out["ref"]))
        self.assertIn("create task", self.owner_actions())
        self.assertEqual(self.acts(), [])

    def test_an_edit_card_shows_old_and_new_and_confirm_writes_it(self):
        self.unapproved()
        self.start_server()
        card = self.card("update_task", {"project": "ex", "ref": "1", "brief": "Add two files."})
        self.card_shows(card, "Old text, in full:\nTitle: Task 1\n\nAdd the file.", "New text, in full:\nTitle: Task 1\n\nAdd two files.")
        self.assertEqual(self.stored("1")["brief"], "Add the file.")
        status, out = self.confirm(card)
        self.assertEqual(status, 200, out)
        self.assertEqual((self.stored("1")["brief"], self.stored("1")["criteria"]), ("Add two files.", ["add a file"]))

    def card_shows(self, card, *parts):
        for part in parts:
            self.assertIn(part, card["summary"])

    def test_an_edit_of_text_that_changed_since_the_card_is_refused(self):
        self.unapproved()
        r = self.start_server()
        card = self.card("update_task", {"project": "ex", "ref": "1", "title": "Mine"})
        self.change_in_tracker("1", brief="Someone else's.")
        status, out = self.confirm(card)
        self.assertEqual(status, 409, out)
        self.assertIn("changed since the card was made", out["error"])
        self.assertEqual(self.stored("1")["title"], "Task 1")
        self.assertFalse(r.store.assistant_wrote("ex", "1"))

    def test_an_edit_that_changes_nothing_or_names_a_closed_task_is_refused_at_once(self):
        self.unapproved()
        self.start_server()
        for args, words in (({"ref": "1", "title": "Task 1"}, "change nothing"), ({"ref": "3", "title": "x"}, "only an open task"),
                            ({"ref": "1"}, "at least one of")):
            with self.subTest(args=args):
                self.held("update_task", dict(args, project="ex"), words)

    def test_a_comment_is_a_card_with_its_text_and_closing_keywords_are_guarded(self):
        self.unapproved()
        r = self.start_server()
        card = self.card("comment_task", {"project": "ex", "ref": "1", "text": "This fixes #12."})
        self.assertIn(f"{HEAD}\n\nThis fixes #12.", card["summary"])
        self.assertEqual(self.comments("1"), [])
        with self.said() as said:
            self.assertEqual(self.confirm(card)[0], 200)
        # the limited text is what a public repository gets (github-tracker.md section 6); the GitHub adapter guards mentions
        self.assertEqual(said, [(f"{HEAD}\n\nThis fixes \u200b#12.", "Switchyard: the assistant commented on this task.")])
        self.assertEqual(r.config.projects[0].public_comments, "limited")


class Failures(Writes):
    def down(self, name):
        return mock.patch.object(tracker, name, side_effect=tracker.TrackerError("down"))

    def test_an_edit_the_tracker_refuses_has_still_lapsed_the_approval(self):
        self.unapproved()
        r = self.start_server()
        card = self.card("update_task", {"project": "ex", "ref": "1", "brief": "Add two files."})
        digest = tracker.fetch_task(r.approvals.command(r.approvals.projects["ex"]), r.approvals.projects["ex"].tracker_project, "1").digest
        r.store.put_approval("ex", "1", "approved", "owner", None, None, digest)
        with self.down("update_task"):
            status, out = self.confirm(card)
        self.assertEqual(status, 502, out)
        self.assertTrue(r.store.assistant_wrote("ex", "1"))
        self.assertTrue(tracker.lapsed(r.approvals.row("ex", "1"), digest))

    def test_a_create_or_a_comment_the_tracker_refuses_records_nothing(self):
        self.unapproved()
        self.start_server()
        for name, args, call in (("create_task", NEW, "create_task"),
                                 ("comment_task", {"project": "ex", "ref": "1", "text": "Hello."}, "comment")):
            with self.subTest(tool=name):
                card = self.card(name, args, key=None)
                with self.down(call):
                    status, out = self.confirm(card)
                self.assertEqual(status, 502, out)
                self.assertEqual((self.acts(), [a for a in self.owner_actions() if "task" in a]), ([], []))

    def test_a_ref_spelled_another_way_is_refused(self):
        self.unapproved()
        r = self.start_server(may=("tasks", "approve"))
        real = tracker.fetch_task

        def any_spelling(command, project, ref):          # as an adapter that reads `007` as issue 7
            return real(command, project, ref.lstrip("0"))

        with mock.patch.object(tracker, "fetch_task", any_spelling):
            for name, args in (("approve_task", {}), ("update_task", {"title": "x"}), ("comment_task", {"text": "x"})):
                with self.subTest(tool=name):
                    error, said = self.tool(name, {"project": "ex", "ref": "001", **args})
                    self.assertTrue(error and "by its ref" in said, said)
        self.assertEqual((r.approvals.row("ex", "001"), self.stored("1")["title"], self.acts()), (None, "Task 1", []))

    def test_a_kept_criterion_is_shown_on_the_card_as_it_will_be_written(self):
        self.unapproved(criteria=["add a file\n  - with a line"])
        self.start_server()
        card = self.card("update_task", {"project": "ex", "ref": "1", "brief": "Add two files."})
        new = card["summary"].split("New text, in full:")[1]
        self.assertIn("- add a file - with a line", new)


class Permission(Writes):
    def test_with_tasks_the_three_happen_without_a_card_and_are_recorded(self):
        self.unapproved()
        r = self.start_server(may=("tasks",))
        ref = self.done("create_task", NEW)["ref"]
        self.done("update_task", {"project": "ex", "ref": ref, "criteria": ["second.txt is empty"]})
        self.done("comment_task", {"project": "ex", "ref": ref, "text": "Filed."})
        self.assertEqual(self.stored(ref)["criteria"], ["second.txt is empty"])
        self.assertEqual([(a["action"], a["project"], a["ref"], a["run_id"], a["by"]) for a in self.acts()],
                         [(action, "ex", ref, None, "assistant") for action in ("create task", "update task", "comment task")])
        self.assertEqual((self.state()["pending"], r.approvals.row("ex", ref)), ([], None))

    def test_without_it_for_the_general_assistant_and_for_other_clients_each_is_a_card(self):
        self.unapproved()
        calls = (("create_task", NEW), ("update_task", {"project": "ex", "ref": "1", "title": "x"}),
                 ("comment_task", {"project": "ex", "ref": "1", "text": "x"}))
        for may, key in ((("approve", "runs", "done"), permitted.KEY), (("tasks",), permitted.GENERAL_KEY),
                         (("tasks",), permitted.OTHER_KEY), (("tasks",), None)):
            self.start_server(may=may)
            for name, args in calls:
                with self.subTest(tool=name, may=may, key=key):
                    self.card(name, args, key=key)
        self.assertEqual((len(self.tracker_data()["tasks"]), self.stored("1")["title"], self.comments("1"), self.acts()),
                         (3, "Task 1", [], []))

    def test_a_task_two_projects_read_is_a_card_and_what_it_writes_counts_for_both(self):
        self.unapproved()

        def two(raw):
            raw["projects"].append(dict(raw["projects"][0], id="two", assistant_may=["tasks"]))
        r = self.start_server(may=("tasks",), edit=two)
        card = self.card("update_task", {"project": "ex", "ref": "1", "title": "x"})
        self.assertEqual(self.confirm(card)[0], 200)
        self.assertEqual((r.store.assistant_wrote("ex", "1"), self.acts()), (True, []))
        for project in ("ex", "two"):
            with self.subTest(project=project):
                self.assertIn("the assistant", policy_refusal(r.store, r.config, project, "1", None, True, True))


class OwnTasks(Writes):
    def everything(self, edit=None):
        def auto(raw):
            raw["projects"][0].update(auto_approve=True, auto_dispatch=True)
            if edit:
                edit(raw)
        return self.start_server(may=("tasks", "approve", "runs"), edit=auto)

    def assert_nothing_starts(self, r, ref):
        """Every way that starts a run on a task without the owner: the setting's approval, the scheduler and the assistant."""
        self.collector.run_source("tasks")
        self.sched.auto_approve.run(self.sched.clock())
        self.collector.run_source("tasks")
        self.sched.dispatch_ready(self.sched.clock())
        self.card("approve_task", {"project": "ex", "ref": ref})
        error, said = self.tool("start_run", {"project": "ex", "task_ref": ref})
        self.assertTrue(error and "is_ready" in said, said)
        self.assertEqual(r.store.runs_of("ex", ref), [])

    def only_task(self):
        """One task that is ready for nothing, so that what the scheduler might start is the one under test."""
        self.write_tracker([task("1", "Todo", updated_at="2026-01-01", criteria=["add a file"], brief="Add the file.")])

    def test_a_task_the_assistant_created_starts_only_after_the_owner_approves_it(self):
        self.write_tracker([])
        r = self.everything()
        ref = self.done("create_task", NEW)["ref"]
        self.change_in_tracker(ref, state="Todo")          # out of the backlog, so that `auto_approve` looks at it
        self.assert_nothing_starts(r, ref)
        self.assertIsNone(r.approvals.row("ex", ref))
        self.assertEqual(self.call("POST", f"/api/tasks/ex/{ref}/approve", {})[0], 200)
        self.assertEqual(r.approvals.row("ex", ref)["by"], "owner")
        run_id = self.done("start_run", {"project": "ex", "task_ref": ref})["run_id"]
        r.join(run_id, 60)

    def test_auto_approve_refuses_an_edited_task_also_without_its_marker(self):
        self.only_task()
        r = self.everything()
        self.done("update_task", {"project": "ex", "ref": "1", "brief": "Add another."})
        self.assertIsNone(self.stored("1").get("marker"))
        self.assert_nothing_starts(r, "1")
        self.assertIsNone(r.approvals.row("ex", "1"))

    def test_an_edit_lapses_the_owners_approval_and_records_none(self):
        self.only_task()
        r = self.everything()
        self.assertEqual(self.call("POST", "/api/tasks/ex/1/approve", {})[0], 200)
        self.assertTrue(self.done("update_task", {"project": "ex", "ref": "1", "brief": "Add another."})["lapsed"])
        self.assert_nothing_starts(r, "1")
        row = r.approvals.row("ex", "1")
        self.assertEqual((row["by"], row["digest"]), ("owner", "lapsed"))

    def test_an_edit_that_is_undone_leaves_the_approval_lapsed(self):
        self.only_task()
        r = self.everything()
        self.assertEqual(self.call("POST", "/api/tasks/ex/1/approve", {})[0], 200)
        self.done("update_task", {"project": "ex", "ref": "1", "brief": "Add another."})
        self.done("update_task", {"project": "ex", "ref": "1", "brief": "Add the file."})
        self.assert_nothing_starts(r, "1")

    def test_an_edit_lapses_an_approval_that_is_only_the_trackers_mark(self):
        self.only_task()
        self.change_in_tracker("1", plan_approved=True)
        r = self.start_server(may=("tasks", "runs"))
        self.assertTrue(self.done("update_task", {"project": "ex", "ref": "1", "brief": "Add another."})["lapsed"])
        self.held("start_run", {"project": "ex", "task_ref": "1"}, "changed since it was approved")
        self.assertEqual(r.store.runs(), [])


if __name__ == "__main__":
    unittest.main()
