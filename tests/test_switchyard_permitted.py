"""What a project's assistant does without a card (switchyard/web/routes/permitted.py, assistant.md 8.3): the session's key, the
permissions and the checks that still hold.

The server, runner, local tracker and fake `claude` and `gh` are those of the runner's and the running panel's tests, taken as
modules so that their test classes do not run a second time here. The assistant is a record with a key, as a start leaves it."""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import test_switchyard_cards as cards  # noqa: E402
import test_switchyard_runner as runs  # noqa: E402
import test_switchyard_running as running  # noqa: E402
from switchyard import web  # noqa: E402
from switchyard.agents import assistant  # noqa: E402
from switchyard.configuration import config, settings  # noqa: E402
from switchyard.core import endpoint  # noqa: E402
from switchyard.web import router  # noqa: E402
from switchyard.web.routes.permitted import shares_tasks  # noqa: E402
from test_switchyard_runs import task  # noqa: E402

KEY, GENERAL_KEY, OTHER_KEY = "key-of-ex-0123456789", "key-of-general-0123456789", "key-of-two-0123456789"
MCP = {"X-Switchyard-Origin": "mcp"}


def keyed(key):
    return {**MCP, endpoint.KEY_HEADER: key}


class Permitted(running.Fixture):
    def tearDown(self):
        for r in self.runners:          # a retry of a tracker copy writes the store from its own thread
            r.approvals.retrying.acquire(timeout=10)
        super().tearDown()

    def start_server(self, may=(), edit=None, paused=False):
        """A server with its scheduler, and the assistants of `ex`, of `two` and the general one, each with a key."""
        def changed(raw):
            raw["projects"][0].update(assistant_may=list(may), trust_tracker=True)
            if edit:
                edit(raw)
        r = self.make(changed)
        self.serve(r)
        self.sched = web.make_scheduler(r.config, r, self.collector, self.server)
        self.sched.set_paused(paused)
        self.state_dir = r.config.server.state_dir
        self.record(("ex", KEY), (None, GENERAL_KEY), ("two", OTHER_KEY))
        return r

    def record(self, *held):
        assistant.write(self.state_dir, [assistant.Assistant(project=project, id=f"a{i}", session_id=f"s{i}", name=assistant.session_name(project),
                                                             cwd=self.repo, started_at=0.0, key_hash=assistant.hash_key(key))
                                         for i, (project, key) in enumerate(held)])

    def tool(self, name, args, key=KEY):
        """The MCP tool, as the assistant's session (or with `key` None as any other MCP client): (is it an error, its answer)."""
        with mock.patch.dict(os.environ, {endpoint.KEY_ENV: key} if key else {}):
            return cards.call_tool(self.port, running.TOKEN, name, args)

    def done(self, name, args):
        error, out = self.tool(name, args)
        self.assertFalse(error, out)
        self.assertTrue(out.get("done_without_card"), out)
        return out

    def card(self, name, args, key=KEY):
        error, out = self.tool(name, args, key)
        self.assertFalse(error, out)
        self.assertIn("pending", out)
        return out

    def held(self, name, args, words):
        error, said = self.tool(name, args)
        self.assertTrue(error and words in said, said)
        self.assertEqual(self.state()["pending"], [])          # refused, not turned into a card

    def acts(self):
        return [e["data"] for e in self.runner.store.events(kind="policy_action")]

    def owner_actions(self):
        return [e["data"]["action"] for e in self.runner.store.events(kind="owner_action")]

    def unapproved(self, **more):
        self.write_tracker([task("1", "Todo", updated_at="2026-01-01", **dict({"criteria": ["add a file"], "brief": "Add the file."}, **more)),
                            task("2", "Doing", updated_at="2026-01-02"), task("3", "Shipped", updated_at="2026-01-03")])


class Keys(Permitted):
    def test_a_key_reaches_only_what_a_model_reaches_and_no_page_only_route(self):
        self.start_server()
        posts = [("POST", entry, path) for entry, path in cards.post_paths()]
        gets = [("GET", entry, entry.pattern.pattern.replace(router.SEGMENT, "x")) for entry in router.ROUTES if entry.method == "GET"]
        for method, entry, path in posts + gets:
            if entry.handler == "stream_events":          # never ends; it has no gate of its own
                continue
            found, segments = router.find(method, path)
            self.assertIs(found, entry, path)
            body = {} if method == "POST" else None
            closed = not entry.token or (entry.only is not None and found.proposal(segments)[0] is None)
            with self.subTest(route=f"{method} {path}"):
                status = self.call(method, path, body, token=None, headers=keyed(GENERAL_KEY))[0]
                if closed:
                    self.assertEqual(status, 403)
                else:
                    self.assertNotIn(status, (401, 403))
                # without the MCP origin, a key opens nothing
                self.assertEqual(self.call(method, path, body, token=None, headers={endpoint.KEY_HEADER: GENERAL_KEY})[0], 403)

    def test_a_key_that_is_unknown_or_ended_is_refused_also_beside_the_token(self):
        self.start_server()
        self.assertEqual(self.call("GET", "/api/state", token=None, headers=keyed(KEY))[0], 200)
        self.assertEqual(self.call("GET", "/api/state", headers=keyed("not-a-key"))[0], 401)
        self.record((None, GENERAL_KEY))          # as after a stop of `ex`
        self.assertEqual(self.call("GET", "/api/state", token=None, headers=keyed(KEY))[0], 401)

    def test_the_tool_sends_the_key_and_no_token(self):
        self.start_server()
        with mock.patch.dict(os.environ, {endpoint.KEY_ENV: KEY}):
            error, out = cards.call_tool(self.port, "not-the-token", "get_usage", {})
        self.assertFalse(error, out)


class Cards(Permitted):
    def test_without_the_permission_without_a_project_or_without_a_key_every_action_is_a_card(self):
        self.unapproved()
        r = self.start_server()
        args = {"project": "ex", "ref": "1"}
        self.card("approve_task", args)                               # nothing permitted
        self.card("start_run", {"project": "ex", "task_ref": "1"})
        r = self.start_server(may=("approve", "runs", "done"))
        self.card("approve_task", args, key=GENERAL_KEY)              # the general assistant
        self.card("approve_task", args, key=None)                     # the Ask box, another MCP client
        self.assertIsNone(r.approvals.row("ex", "1"))
        self.assertEqual(self.acts(), [])

    def test_an_action_on_another_projects_target_is_a_card(self):
        self.unapproved()
        other = os.path.join(self.dir, "other.json")
        with open(self.tracker_file) as f, open(other, "w") as g:
            g.write(f.read())

        def two(raw):
            raw["trackers"]["second"] = dict(raw["trackers"][raw["projects"][0]["tracker"]])
            raw["trackers"]["second"]["command"] = [*raw["trackers"]["second"]["command"][:-1], other]
            raw["projects"].append(dict(raw["projects"][0], id="two", tracker="second", assistant_may=["approve", "runs", "done"]))
        r = self.start_server(may=("approve", "runs", "done"), edit=two)
        r.store.start_run("r1", "ex", "1", runs.asdict_task(), "claude", "/w", "agent/L-1", "base", "owner")
        for name, args in (("approve_task", {"project": "ex", "ref": "1"}), ("stop_run", {"id": "r1"})):
            with self.subTest(tool=name):
                self.card(name, args, key=OTHER_KEY)          # `two` asks for what is `ex`'s
        self.assertIsNone(r.approvals.row("ex", "1"))
        self.assertEqual(self.acts(), [])

    def test_a_task_two_projects_read_is_neither_ones_own(self):
        self.unapproved()

        def two(raw):
            raw["projects"].append(dict(raw["projects"][0], id="two", assistant_may=[]))
        r = self.start_server(may=("approve",), edit=two)
        self.assertTrue(shares_tasks(r.config, r.config.projects[0]))
        self.card("approve_task", {"project": "ex", "ref": "1"})

    def test_what_no_setting_covers_is_a_card_and_what_is_closed_stays_closed(self):
        r = self.start_server(may=("approve", "runs", "done"))
        r.store.start_run("r1", "ex", "1", runs.asdict_task(), "claude", "/w", "agent/L-1", "base", "owner")
        r.store.end_run("r1", "review_ready")
        self.card("mark_run_reviewed", {"id": "r1"})
        self.assertEqual(r.store.reviewed_runs(), set())
        # settings, setup, restart, design actions and a review have no permission at all
        covered = sorted(p.tool for entry in router.ROUTES for p in entry.proposals.values() if p.may)
        self.assertEqual(covered, sorted(["approve_task", "withdraw_task", "mark_task_done", "start_run", "stop_run", "answer_run", "send_back_run"]))
        for path in ("/api/credentials", "/api/grants", "/api/pending/x/confirm"):
            with self.subTest(path=path):
                self.assertEqual(self.call("POST", path, {}, token=None, headers=keyed(KEY))[0], 403)

    def test_an_approval_that_auto_approve_would_not_make_is_a_card(self):
        for why, more, edit in (("no criteria", {"criteria": []}, None),
                                ("not trusted", {}, lambda raw: raw["projects"][0].update(trust_tracker=False))):
            with self.subTest(why=why):
                self.unapproved(**more)
                r = self.start_server(may=("approve",), edit=edit)
                self.card("approve_task", {"project": "ex", "ref": "1"})
                self.assertIsNone(r.approvals.row("ex", "1"))


class Acts(Permitted):
    def test_an_approval_and_a_withdrawal_happen_are_the_assistants_and_are_recorded(self):
        self.unapproved()
        r = self.start_server(may=("approve",))
        self.done("approve_task", {"project": "ex", "ref": "1"})
        self.assertEqual(r.approvals.row("ex", "1")["by"], "assistant")
        self.done("withdraw_task", {"project": "ex", "ref": "1"})
        self.assertEqual((r.approvals.row("ex", "1")["state"], r.approvals.row("ex", "1")["by"]), ("withdrawn", "assistant"))
        self.assertEqual([(a["action"], a["project"], a["ref"], a["run_id"], a["by"]) for a in self.acts()],
                         [("approve", "ex", "1", None, "assistant"), ("withdraw", "ex", "1", None, "assistant")])
        self.assertNotIn("approve", self.owner_actions())
        status, out = self.call("GET", "/api/eventlog?kind=policy_action")
        self.assertIn("by=assistant", out["events"][0]["message"])
        self.assertNotIn(KEY, json.dumps([out, self.state()]))

    def test_the_assistant_does_not_take_over_the_owners_approval(self):
        self.unapproved()
        r = self.start_server(may=("approve",))
        self.assertEqual(self.call("POST", "/api/tasks/ex/1/approve", {})[0], 200)
        self.done("approve_task", {"project": "ex", "ref": "1"})
        self.assertEqual(r.approvals.row("ex", "1")["by"], "owner")

    def test_a_start_is_held_by_the_pause_the_backlog_and_the_daily_cap(self):
        def limits(name, value):
            return lambda raw: raw.setdefault("limits", {}).update({name: value})
        r = self.start_server(may=("runs",), paused=True)
        self.held("start_run", {"project": "ex", "task_ref": "1"}, "unattended runs are paused")
        self.assertEqual(r.store.runs(), [])
        for gate, edit, words in (("backlog", limits("max_unreviewed", 1), "await your review"),
                                  ("daily", limits("max_auto_runs_per_day", 1), "without a click in 24 hours")):
            with self.subTest(gate=gate):
                r = self.start_server(may=("runs",), edit=edit)
                run_id = f"old-{gate}"
                r.store.start_run(run_id, "ex", "2", runs.asdict_task(), "claude", "/w", "agent/L-2", "base", "assistant")
                r.store.event("pr_created", {"url": runs.PR_URL}, run_id)
                r.store.end_run(run_id, "review_ready")
                self.held("start_run", {"project": "ex", "task_ref": "1"}, words)
                self.assertEqual(len(r.store.runs()), 1)

    def test_a_start_and_a_send_back_happen_and_count_as_automatic(self):
        self.behavior({"review": {"text": runs.PASS}})
        r = self.start_server(may=("runs",))
        run_id = self.done("start_run", {"project": "ex", "task_ref": "1"})["run_id"]
        r.join(run_id, 60)
        self.assertEqual(r.trigger_of(run_id), "assistant")
        with open(os.path.join(self.bin, "prs.json"), "w") as f:
            json.dump([{"number": 7, "state": "OPEN", "url": runs.PR_URL}], f)
        back = self.done("send_back_run", {"id": run_id, "text": "Name the file."})["run_id"]
        r.join(back, 60)
        self.assertEqual((r.trigger_of(back), r.send_back_of(r.store.run(back))["text"]), ("assistant", "Name the file."))
        self.assertEqual([(a["action"], a["run_id"], a["by"]) for a in self.acts()],
                         [("start", run_id, "assistant"), ("send_back", run_id, "assistant")])
        self.assertNotIn("send_back", self.owner_actions())
        self.assertEqual(self.sched.started_without_click(self.sched.clock()), 2)

    def test_a_run_gate_still_refuses_with_its_reason(self):
        self.unapproved()
        r = self.start_server(may=("runs",))
        self.held("start_run", {"project": "ex", "task_ref": "1"}, "is_ready")
        self.assertEqual((r.store.runs(), self.acts()), ([], []))

    def test_a_stop_happens_without_counting_as_the_owners(self):
        self.behavior({"author": {"sleep": 60}})
        r = self.start_server(may=("runs",))
        run_id = self.start_over_http()
        self.done("stop_run", {"id": run_id})
        r.join(run_id, 30)
        self.assertEqual(r.store.run(run_id)["outcome"], "stopped")
        self.assertNotIn("stop", self.owner_actions())
        self.assertEqual([(a["action"], a["run_id"]) for a in self.acts()], [("stop", run_id)])

    def test_an_answer_happens(self):
        self.behavior({"author": {"text": running.ASKS}})
        r = self.start_server(may=("runs",))
        run_id = self.start_over_http()
        r.join(run_id, 30)
        self.done("answer_run", {"id": run_id, "text": "file.txt"})
        r.join(run_id, 30)
        self.assertNotIn("answer", self.owner_actions())
        self.assertEqual([(a["action"], a["run_id"]) for a in self.acts()], [("answer", run_id)])

    def test_mark_done_happens_and_keeps_its_checks(self):
        r = self.start_server(may=("done",), edit=lambda raw: raw["projects"][0].update(state_done="Shipped"))
        r.store.start_run("r1", "ex", "1", runs.asdict_task(), "claude", "/w", "agent/L-1", "base", "owner")
        r.store.event("pr_created", {"url": runs.PR_URL}, "r1")
        r.store.end_run("r1", "review_ready")
        self.held("mark_task_done", {"project": "ex", "ref": "1"}, "409")          # no merged pull request
        with open(os.path.join(self.bin, "prs.json"), "w") as f:
            json.dump(runs.MarkDone.PR, f)
        self.done("mark_task_done", {"project": "ex", "ref": "1"})
        self.assertEqual(self.task_state("1"), "Shipped")
        self.assertEqual([(a["action"], a["run_id"], a["prs"]) for a in self.acts()], [("mark done", "r1", [7])])
        self.assertNotIn("mark done", self.owner_actions())


class Setting(runs.Base):
    def test_it_is_empty_by_default_guarded_and_takes_only_what_is_built(self):
        self.assertEqual(config.parse(self.raw).projects[0].assistant_may, ())
        self.raw["projects"][0]["assistant_may"] = ["approve", "runs", "done"]
        self.assertEqual(config.parse(self.raw).projects[0].assistant_may, ("approve", "runs", "done"))
        self.assertTrue(settings.is_guarded(("projects", "ex", "assistant_may")))
        for not_built in ("tasks", "merge"):
            with self.subTest(value=not_built), self.assertRaisesRegex(config.ConfigError, "assistant_may"):
                self.raw["projects"][0]["assistant_may"] = [not_built]
                config.parse(self.raw)


if __name__ == "__main__":
    unittest.main()
