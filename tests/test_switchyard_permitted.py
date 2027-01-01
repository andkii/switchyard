"""What a project's assistant does without a card (switchyard/web/routes/permitted.py, assistant.md 8.3): the session's key, the
permissions and the checks that still hold.

The server, runner, local tracker and fake `claude` and `gh` are those of the runner's and the running panel's tests, taken as
modules so that their test classes do not run a second time here. The assistant is a record with a key, as a start leaves it."""
import contextlib
import json
import os
import sys
import threading
import time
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
from switchyard.core import endpoint, logs  # noqa: E402
from switchyard.web import router  # noqa: E402
from switchyard.integrations.tracker import reads  # noqa: E402
from switchyard.web.routes.permitted import shares_tasks  # noqa: E402
from test_switchyard_runs import task  # noqa: E402

KEY, GENERAL_KEY, OTHER_KEY = "key-of-ex-0123456789", "key-of-general-0123456789", "key-of-two-0123456789"
MCP = {"X-Switchyard-Origin": "mcp"}
DONE_BY_ASSISTANT = "Marked done by the assistant, which the project's assistant_may setting permits, not by the owner: PR #7 merged."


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

    def merged_run_of_task(self, r):
        """A run of task 1 that ended with a pull request which is merged."""
        r.store.start_run("r1", "ex", "1", runs.asdict_task(), "claude", "/w", "agent/L-1", "base", "owner")
        r.store.event("pr_created", {"url": runs.PR_URL}, "r1")
        r.store.end_run("r1", "review_ready")
        with open(os.path.join(self.bin, "prs.json"), "w") as f:
            json.dump(runs.MarkDone.PR, f)

    @contextlib.contextmanager
    def records_refused(self, r):
        """The store takes every event but a `policy_action`."""
        write = r.store.event

        def event(kind, *args, **kw):
            if kind == "policy_action":
                raise RuntimeError("disk full")
            return write(kind, *args, **kw)
        with mock.patch.object(r.store, "event", event):
            yield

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
        posts = [("POST", entry, path) for entry, path in cards.route_paths()]
        gets = [("GET", entry, path) for entry, path in cards.route_paths("GET")]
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

    def test_a_key_is_refused_and_it_is_logged_while_the_record_cannot_be_read(self):
        self.start_server()
        with open(os.path.join(self.state_dir, assistant.FILE), "w") as f:
            f.write("{")
        lines = []
        with mock.patch.object(logs.Logger, "_write", lambda _, level, message, *rest: lines.append((level, message))):
            self.assertEqual(self.call("GET", "/api/state", headers=keyed(KEY))[0], 401)
        self.assertTrue(any(level == "ERROR" and "key was not checked" in message for level, message in lines), lines)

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
        self.card("approve_task", args, key=None)                     # another MCP client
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
        self.assertEqual(covered, sorted(["approve_task", "withdraw_task", "mark_task_done", "start_run", "stop_run", "answer_run", "send_back_run",
                                          "create_task", "update_task", "comment_task"]))
        for path in ("/api/credentials", "/api/grants", "/api/pending/x/confirm"):
            with self.subTest(path=path):
                self.assertEqual(self.call("POST", path, {}, token=None, headers=keyed(KEY))[0], 403)

    def test_an_approval_that_auto_approve_would_not_make_is_a_card(self):
        for why, more, edit in (("no criteria", {"criteria": []}, None),
                                ("made by Switchyard", {"marker": "switchyard-proposal r1/1"}, None),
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
        error, out = self.tool("approve_task", {"project": "ex", "ref": "1"})
        self.assertFalse(error, out)
        self.assertEqual((out.get("unchanged"), out.get("done_without_card")), (True, None), out)
        self.assertEqual(r.approvals.row("ex", "1")["by"], "owner")
        self.assertEqual(self.acts(), [])          # nothing was done, so nothing says the assistant did it

    def test_an_approval_that_would_start_a_run_too_is_a_card(self):
        self.unapproved()
        r = self.start_server(may=("approve", "runs"))
        status, out = self.call("POST", "/api/tasks/ex/1/approve", {"run": True}, token=None, headers=keyed(KEY))
        self.assertEqual(status, 200, out)
        self.assertIn("pending", out)
        self.assertEqual((r.approvals.row("ex", "1"), r.store.runs(), self.acts()), (None, [], []))

    def test_an_approval_lapses_with_the_text_and_auto_approve_leaves_it_alone(self):
        self.unapproved()
        r = self.start_server(may=("approve",), edit=lambda raw: raw["projects"][0].update(auto_approve=True))
        self.done("approve_task", {"project": "ex", "ref": "1"})
        approved = r.approvals.row("ex", "1")
        self.unapproved(brief="Add another file instead.")
        self.collector.run_source("tasks")
        self.assertTrue(next(t for t in self.state()["tasks"]["ex"] if t["ref"] == "1")["approval"]["lapsed"])
        self.sched.auto_approve.run(self.sched.clock())
        row = r.approvals.row("ex", "1")
        self.assertEqual((row["by"], row["digest"]), ("assistant", approved["digest"]))
        self.assertEqual([a["action"] for a in self.acts()], ["approve"])
        self.assertEqual(r.dispatch("ex", "1")["refused"], "is_ready")

    def test_an_act_whose_record_cannot_be_written_is_not_made(self):
        self.unapproved()
        r = self.start_server(may=("approve",))
        write = r.store.event

        def refuse_records(kind, *args, **kw):
            if kind == "policy_action":
                raise RuntimeError("disk full")
            return write(kind, *args, **kw)
        with self.records_refused(r):
            with self.assertRaisesRegex(RuntimeError, "disk full"):
                r.approvals.approve("ex", "1", by="assistant")
        self.assertIsNone(r.approvals.row("ex", "1"))

    def test_a_start_whose_record_cannot_be_written_claims_nothing(self):
        r = self.start_server(may=("runs",))
        with self.records_refused(r):
            with self.assertRaisesRegex(RuntimeError, "disk full"):
                r.dispatch("ex", "1", trigger="assistant")
        self.assertEqual((r.store.runs(), dict(r.active)), ([], {}))

    def test_a_stop_whose_record_cannot_be_written_stops_nothing(self):
        self.behavior({"author": {"sleep": 60}})
        r = self.start_server(may=("runs",))
        run_id = self.start_over_http()
        with self.records_refused(r):
            with self.assertRaisesRegex(RuntimeError, "disk full"):
                r.stop(run_id, by="assistant")
            self.assertFalse(r.active[run_id].stop.is_set())

    def test_an_answer_whose_record_cannot_be_written_is_not_taken(self):
        self.behavior({"author": {"text": running.ASKS}})
        r = self.start_server(may=("runs",))
        run_id = self.start_over_http()
        r.join(run_id, 30)
        with self.records_refused(r):
            with self.assertRaisesRegex(RuntimeError, "disk full"):
                r.answer(run_id, "file.txt", by="assistant")
        self.assertEqual(r.run_status(r.store.run(run_id)), "waiting")

    def test_a_mark_done_whose_record_cannot_be_written_is_said_and_the_ticket_still_tells(self):
        r = self.start_server(may=("done",), edit=lambda raw: raw["projects"][0].update(state_done="Shipped"))
        self.merged_run_of_task(r)
        with self.records_refused(r):
            self.assertEqual(r.mark_done("ex", "1", by="assistant"), {"done": "1", "pr": 7})
        self.assertEqual(self.comments("1"), [DONE_BY_ASSISTANT])
        self.assertEqual([e["data"]["where"] for e in r.store.events(kind="background_error")], ["mark done record"])

    def test_a_permitted_start_is_held_by_the_usage_ceiling(self):
        r = self.start_server(may=("runs",))
        r.store.event("usage", {"agent": "claude", "window": "five_hour", "used_pct": 95.0, "resets_at": 2000000000,
                                "source": "claude_rate_limit_event", "observed_at": int(time.time()) + 60})
        self.held("start_run", {"project": "ex", "task_ref": "1"}, "at or over the ceiling")
        self.assertEqual((r.store.runs(), self.acts()), ([], []))

    def test_a_send_back_is_held_by_the_pause_the_backlog_and_the_daily_cap(self):
        def limits(name, value):
            return lambda raw: raw.setdefault("limits", {}).update({name: value})
        for gate, edit, paused, words in (("paused", None, True, "unattended runs are paused"),
                                          ("backlog", limits("max_unreviewed", 1), False, "await your review"),
                                          ("daily", limits("max_auto_runs_per_day", 1), False, "without a click in 24 hours")):
            with self.subTest(gate=gate):
                r = self.start_server(may=("runs",), edit=edit, paused=paused)
                run_id = f"old-{gate}"
                snapshot = dict(runs.asdict_task(), url="", brief="Add the file.", criteria=["add a file"], plan_approved=False, category="started")
                r.store.start_run(run_id, "ex", "1", snapshot, "claude", "/w", "agent/L-1", "base", "assistant")
                r.store.event("pr_created", {"url": runs.PR_URL}, run_id)
                r.store.end_run(run_id, "review_ready")
                self.held("send_back_run", {"id": run_id, "text": "Name the file."}, words)
                self.assertEqual((len(r.store.runs()), self.acts()), (1, []))

    def test_a_crossing_no_tick_has_handled_and_a_check_that_fails_hold_a_start(self):
        r = self.start_server(may=("runs",))
        r.store.start_run("r0", "ex", "2", runs.asdict_task(), "claude", "/w", "agent/L-2", "base", "owner")
        r.store.event("run_audit", {"crossing": True, "reasons": ["it pushed"]}, "r0")
        r.store.end_run("r0", "review_ready")
        with mock.patch.object(self.sched, "check_crossings", side_effect=OSError("disk full")):
            self.held("start_run", {"project": "ex", "task_ref": "1"}, "the check for gate crossings failed")
        self.held("start_run", {"project": "ex", "task_ref": "1"}, "crossed a gate: it pushed")
        self.assertTrue(self.sched.read_state()["paused"])
        self.assertEqual((len(r.store.runs()), self.acts()), (1, []))

    @contextlib.contextmanager
    def start_under_way(self, r):
        """A permitted start of task 1 that has passed `held` and is in its dispatch, under `scheduler.lock`, until the block ends."""
        inside, release, answers, dispatch = threading.Event(), threading.Event(), [], r.dispatch

        def slow(*args, **kw):
            inside.set()
            release.wait(30)
            return dispatch(*args, **kw)

        def start():
            answers.append(self.call("POST", "/api/runs", {"project": "ex", "task_ref": "1"}, token=None, headers=keyed(KEY)))
        with mock.patch.object(r, "dispatch", slow):
            first = threading.Thread(target=start)
            first.start()
            try:
                self.assertTrue(inside.wait(30))
                yield
            finally:
                release.set()
                first.join(60)
        status, out = answers[0]
        self.assertEqual(status, 200, out)
        r.join(out["run_id"], 60)

    def test_a_pause_waits_for_a_start_under_way_and_holds_the_next(self):
        r = self.start_server(may=("runs",))
        pause = threading.Thread(target=self.sched.set_paused, args=(True,))
        with self.start_under_way(r):
            pause.start()
            pause.join(0.3)
            self.assertTrue(pause.is_alive())          # not answered while a start is being made
        pause.join(30)
        self.assertFalse(pause.is_alive())
        self.held("start_run", {"project": "ex", "task_ref": "2"}, "unattended runs are paused")

    def test_a_second_start_waits_for_the_first_and_counts_it(self):
        r = self.start_server(may=("runs",), edit=lambda raw: raw.setdefault("limits", {}).update(max_auto_runs_per_day=1))
        answers = []

        def start():
            answers.append(self.call("POST", "/api/runs", {"project": "ex", "task_ref": "2"}, token=None, headers=keyed(KEY)))
        second = threading.Thread(target=start)
        with self.start_under_way(r):
            second.start()
            second.join(0.3)
            self.assertTrue(second.is_alive())
        second.join(30)
        status, out = answers[0]
        self.assertEqual(status, 409, out)
        self.assertIn("max_auto_runs_per_day", out["error"])
        self.assertEqual(len(r.store.runs()), 1)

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

    def test_a_send_back_on_a_task_with_no_current_approval_is_a_card(self):
        self.unapproved()
        r = self.start_server(may=("runs",))
        snapshot = dict(runs.asdict_task(), url="", brief="Add the file.", criteria=["add a file"], plan_approved=False, category="started")
        r.store.start_run("r1", "ex", "1", snapshot, "claude", "/w", "agent/L-1", "base", "owner")
        r.store.event("pr_created", {"url": runs.PR_URL}, "r1")
        r.store.end_run("r1", "review_ready")
        with open(os.path.join(self.bin, "prs.json"), "w") as f:
            json.dump([{"number": 7, "state": "OPEN", "url": runs.PR_URL}], f)
        self.card("send_back_run", {"id": "r1", "text": "Name the file."})
        self.assertEqual((len(r.store.runs()), self.acts()), (1, []))

    def test_an_approval_the_owner_withdrew_or_let_lapse_is_the_owners(self):
        for state, digest in (("withdrawn", None), ("approved", "another-text")):
            with self.subTest(state=state):
                self.unapproved()
                r = self.start_server(may=("approve",))
                r.store.put_approval("ex", "1", state, "owner", None, None, digest)
                self.card("approve_task", {"project": "ex", "ref": "1"})
                self.assertEqual(r.approvals.row("ex", "1")["by"], "owner")

    def test_the_same_adapter_spelled_another_way_reads_the_same_tasks(self):
        self.assertEqual(reads(("python3", "-m", "switchyard.adapters.local", __file__)),
                         reads(("/usr/bin/python3", "-P", "-m", "switchyard.adapters.local", os.path.relpath(__file__))))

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
        # the text is a model's, and nothing says it is the owner's
        prompt = self.records("fix")[-1]["prompt"]
        self.assertIn("The project's assistant, a model, sent this finished run back with these findings", prompt)
        self.assertNotIn("The owner sent this finished run back", prompt)
        self.assertIn("Every finding the assistant sent back is fixed: Name the file.", self.records("review")[-1]["prompt"])
        said = {verb: [c["argv"][c["argv"].index("--body") + 1] for c in self.gh_calls() if c["argv"][:2] == ["pr", verb]]
                for verb in ("create", "comment")}
        self.assertIn(", started by the assistant.", said["create"][0])
        self.assertTrue(any("which the assistant's findings started" in body for body in said["comment"]), said["comment"])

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

    def test_an_answer_waits_for_the_owner_while_a_restart_waits(self):
        self.behavior({"author": {"text": running.ASKS}})
        r = self.start_server(may=("runs",))
        run_id = self.start_over_http()
        r.join(run_id, 30)
        self.server.restart_waiting = True
        error, out = self.tool("answer_run", {"id": run_id, "text": "file.txt"})
        self.assertTrue(error, out)
        self.assertIn("restart waits", str(out))
        self.assertEqual(self.acts(), [])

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
        self.assertEqual(self.comments("1"), [DONE_BY_ASSISTANT])
        self.assertEqual([(a["action"], a["run_id"], a["prs"]) for a in self.acts()], [("mark done", "r1", [7])])
        self.assertNotIn("mark done", self.owner_actions())


class Setting(runs.Base):
    def test_it_is_empty_by_default_guarded_and_takes_only_what_is_built(self):
        self.assertEqual(config.parse(self.raw).projects[0].assistant_may, ())
        self.raw["projects"][0]["assistant_may"] = ["tasks", "approve", "runs", "done"]
        self.assertEqual(config.parse(self.raw).projects[0].assistant_may, ("tasks", "approve", "runs", "done"))
        self.assertTrue(settings.is_guarded(("projects", "ex", "assistant_may")))
        for not_built in ("merge",):
            with self.subTest(value=not_built), self.assertRaisesRegex(config.ConfigError, "assistant_may"):
                self.raw["projects"][0]["assistant_may"] = [not_built]
                config.parse(self.raw)


if __name__ == "__main__":
    unittest.main()
