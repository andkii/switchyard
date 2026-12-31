"""A run as the page and the API show it: its status, the stage now, the detail, the pilot figures and which tasks have a merged pull request.

A mixin of `Runner` (`runner/__init__.py`): its methods use the same `self` (store, config, projects, clock, active).
"""

import datetime
import json
import os

from .. import verdict
from ..store import STAGE_FIGURE_COLUMNS
from .base import RunnerBase
from .types import Refused
from ...core import logs

LOG = logs.logger("runner")


class RunViews(RunnerBase):
    # --- what the page shows ----------------------------------------------------------------------------------

    def run_status(self, run):
        """running (a stage or its gates are going), waiting (for the owner's answer), ended, or lost (active in the store, no thread)."""
        if run["ended_at"]:
            return "ended"
        if run["id"] in self.active:
            return "running"
        if self.waiting_run(run["id"]) is not None:
            return "waiting"
        return "running" if self.clock() - run["started_at"] < 5 else "lost"      # a claim just made has no thread for a moment

    def last_output_at(self, run_id, stage):
        """When the running stage's agent last wrote a line: the modified time of the stage's log, which the reader writes as each line comes (None if
        the stage is not running or has no log yet). Not before the stage's start: the log is made before the wait at the usage gate."""
        if stage["status"] != "running":
            return None
        try:
            written = int(os.stat(os.path.join(self.config.server.state_dir, "logs", run_id, f"{stage['seq']}.jsonl")).st_mtime)
            return max(written, stage["started_at"] or 0)
        except OSError:
            return None

    def tool_in_use(self, run_id, stage):
        """The name of the tool the running stage's agent is in the middle of (None when the stage is not running or no call is open): from the
        stream as it is read, and only the name, never the call's input."""
        active = self.active.get(run_id)
        return active.tool if active is not None and stage["status"] == "running" else None

    def tokens_so_far(self, run_id, stage):
        """The input, cache-write and cache-read tokens a running stage has used so far, counted from its stream as it is read (None when it is not running or has
        said none). Not stored: the result line's figures replace them when the stage ends. No output count, no dollars: the stream has neither before its end (SWYD-35)."""
        active = self.active.get(run_id)
        got = active.tokens if active is not None and stage["status"] == "running" else None
        return {"input": got[0], "cache_write": got[1], "cache_read": got[2]} if got else None

    @staticmethod
    def figures_of(stages):
        """The run's tokens and cost: the sum over every stage row that has them, an answer or a continuation stage being a stage of its own (SWYD-36).
        None for a run none of whose stages has any (rows made before they were recorded)."""
        have = [s for s in stages if s["cost_usd"] is not None or s["input_tokens"] is not None]
        if not have:
            return None
        add = lambda key: sum(s[key] or 0 for s in have)
        return {"input": add("input_tokens"), "output": add("output_tokens"), "cache_write": add("cache_write_tokens"), "cache_read": add("cache_read_tokens"),
                "cost_usd": round(add("cost_usd"), 6), "stages": len(have), "of": len(stages)}

    def figures_for(self, runs):
        """`figures_of` over every stage of the given run rows: what a task or a design has cost over all its runs (SWYD-35, SWYD-54)."""
        return self.figures_of([s for r in runs for s in self.store.stages(r["id"])])

    def send_back_offer(self, run, pr_url):
        """Whether the page offers Send back for this run (send-back.md section 5): None when it is not a run to send back, else {"why_not"}, a
        reason when its pipeline cannot run a send-back. Read from the store and the config only: the pull request, the task and the usage are asked at
        the click."""
        if not run["ended_at"] or not pr_url:
            return None
        try:
            return {"why_not": self.gate_send_back_known(run)}
        except Refused:          # the normal answer for most runs: nothing is refused until the owner asks
            return None

    def pr_lists(self):
        return self.collector.pr_lists() if self.collector is not None else None

    def failing_checks(self, run, pr_url):
        """The names of the failing checks of an ended run's pull request, as the collector last read it (a failed read changes nothing); [] while
        the run goes on, when the pull request is not an open one, when no read has worked, and when no check failed (pending and passing ones are
        no warning)."""
        if not run["ended_at"] or not pr_url:
            return []
        prs = (self.pr_lists() or {}).get(run["project"])
        if not isinstance(prs, list):          # no read has worked yet: the collector reports a failing one itself
            return []
        return next((list(p["failing"]) for p in prs if p["url"] == pr_url), [])

    def run_view(self, run, reviewed=None, superseded=None, covered=None):
        """One run as the Running panel and the run detail show it: the stage now, its turns and seconds against the caps."""
        run_id, stages = run["id"], self.store.stages(run["id"])
        snap = json.loads(run["task_snapshot"])
        active = self.active.get(run_id)
        config = (active.config if active is not None else None) or self.config          # a going run shows the caps and stages of its own
        try:
            pipeline = self.context(run, config)[2]
        except (LookupError, TypeError, ValueError, StopIteration):      # the project or the pipeline is gone from the config: no caps to show
            pipeline = None
        current = next((s for s in reversed(stages) if s["status"] in ("running", "queued")), stages[-1] if stages else None)
        spec = None
        if pipeline and current:
            base = current["name"].removeprefix("answer:")
            spec = next((sp for sp in pipeline.stages if sp.name == base), None)
        status = self.run_status(run)
        reviewed = reviewed if reviewed is not None else self.store.reviewed_runs()
        superseded = superseded if superseded is not None else self.store.superseded_runs()
        covered = covered if covered is not None else self.covered_run_ids()
        flow = self.store.workflow(run["workflow_id"]) if run["workflow_id"] else None
        pr = next((e["data"]["url"] for e in reversed(self.store.events(run_id, "pr_created"))), None)
        questions = verdict.questions(stages[-1]["output"] or "") if status == "waiting" and stages else None
        return {"id": run_id, "project": run["project"], "task_ref": run["task_ref"], "key": snap.get("key"), "title": snap.get("title"),
                "author": run["author"], "branch": run["branch"], "worktree": run["worktree"], "started_at": run["started_at"], "ended_at": run["ended_at"],
                "outcome": run["outcome"], "status": status, "workflow_id": run["workflow_id"], "plan_id": run["plan_id"], "workflow_state": flow["state"] if flow else None,
                "stage": {"seq": current["seq"], "name": current["name"], "agent": current["agent"], "status": current["status"],
                          "started_at": current["started_at"], "turns": current["turns"], "last_output_at": self.last_output_at(run_id, current),
                          "tool": self.tool_in_use(run_id, current), "tokens": self.tokens_so_far(run_id, current), "stall_after": config.limits.stall_seconds,
                          "caps": {"turns": spec.caps.turns, "seconds": spec.caps.seconds} if spec else None} if current else None,
                "turns": sum(s["turns"] or 0 for s in stages),
                "figures": self.figures_of(stages),
                "seconds": sum((s["ended_at"] or run["ended_at"] or int(self.clock())) - s["started_at"] for s in stages if s["started_at"]),
                "run_caps": {"turns": pipeline.run_caps.turns, "seconds": pipeline.run_caps.seconds} if pipeline else None,
                "pr_url": pr, "questions": questions, "reviewed": run_id in reviewed, "waits": self.limit_wait(run_id, current),
                "sent_back_from": run["sent_back_from"], "superseded": run_id in superseded,      # superseded: not in Needs you (send-back.md B8)
                "send_back": self.send_back_offer(run, pr), "failing_checks": self.failing_checks(run, pr),
                "merged": run_id in covered,          # a merge covers it: not in Needs you (workflow.md 5F.1)
                "position": {"phase": run["phase"], "next_stage": pipeline.stages[run["next_stage"]].name if pipeline and run["next_stage"] is not None
                             and run["next_stage"] < len(pipeline.stages) else None}}

    def older_failing_runs(self, listed, reviewed, superseded, covered):
        """The ended runs not in `listed` whose open pull request has failing checks and that Needs you still holds: not reviewed, superseded or
        merged, ended as Needs you lists them, and with no later `review_ready` run of the task (static/js/runmodel.js `needsRuns`)."""
        failing = {(project, p["url"]) for project, prs in (self.pr_lists() or {}).items() if isinstance(prs, list) for p in prs if p.get("failing")}
        if not failing:
            return []
        urls = {e["run_id"]: e["data"]["url"] for e in self.store.events(kind="pr_created")}
        skip = {r["id"] for r in listed} | reviewed | superseded | covered
        older = []
        for runs in self.runs_by_task().values():
            for run in runs:
                waits = run["outcome"] in ("review_ready", "checks_failed", "capped", "failed", "design_change") or (run["outcome"] == "stopped" and run["sent_back_from"])
                if (run["id"] in skip or not run["ended_at"] or not waits or (run["project"], urls.get(run["id"])) not in failing
                        or any(r["outcome"] == "review_ready" and r["plan_id"] == run["plan_id"] and r["started_at"] > run["started_at"] for r in runs)):
                    continue
                older.append(run)
        return older

    def runs_state(self, ended=10):
        """For `/api/state`: every active run, the newest `ended` that ended, and the older ones whose failing checks Needs you shows. Kept until
        the store changes again, since every event stream client asks for it on every change; a new read of the pull requests, whose checks the
        views show, ends it too."""
        with self.lock:
            kept = self.runs_cache
        prs = self.pr_lists()
        if kept and kept[0] == self.store.changes and self.clock() - kept[1] < 2 and kept[3] is prs:
            return kept[2]
        changes = self.store.changes
        rows = [*self.store.runs(active_only=True), *self.store.recent_ended(ended)]
        reviewed, superseded = self.store.reviewed_runs(), self.store.superseded_runs()
        covered = self.covered_run_ids()
        rows += self.older_failing_runs(rows, reviewed, superseded, covered)
        views = [self.run_view(r, reviewed, superseded, covered) for r in rows]
        with self.lock:
            self.runs_cache = (changes, self.clock(), views, prs)
        return views

    def runs_of_task(self, project_id, task_ref):
        reviewed, superseded = self.store.reviewed_runs(), self.store.superseded_runs()
        covered = self.covered_run_ids()
        return [self.run_view(r, reviewed, superseded, covered) for r in self.store.runs_of(project_id, task_ref)]

    def chain_of(self, run):
        """The runs of this run's task (of the same piece, for a design's piece), oldest first, each with how it started: for the run drawer's chain.
        `trigger` is who started it (the event `run_started` records it: owner or auto); why a run followed another is read from that run's outcome."""
        same = [r for r in reversed(self.store.runs_of(run["project"], run["task_ref"])) if r["plan_id"] == run["plan_id"]]
        return [{"id": r["id"], "started_at": r["started_at"], "ended_at": r["ended_at"], "outcome": r["outcome"], "status": self.run_status(r),
                 "trigger": self.trigger_of(r["id"]), "pr_url": next((e["data"]["url"] for e in reversed(self.store.events(r["id"], "pr_created"))), None)}
                for r in same]

    def run_detail(self, run_id):
        """For `GET /api/runs/<id>`: the view, every stage with its output, the end-of-run summary and the events (usage left out)."""
        run = self.store.run(run_id)
        if run is None:
            return None
        events = [e for e in self.store.events(run_id) if e["kind"] != "usage"]
        summary = next((e["data"]["body"] for e in reversed(events) if e["kind"] == "run_summary"), None)
        findings = None
        if run["sent_back_from"]:
            try:
                findings = self.send_back_of(run)["text"]
            except KeyError as err:          # the drawer still shows the run; only the text is missing
                LOG.warn(f"run {run_id[:8]}: {err}")
        snap = json.loads(run["task_snapshot"])          # the task as the run was given it, not as the tracker has it now
        task = {"url": snap.get("url"), "brief": snap.get("brief") or "", "criteria": snap.get("criteria") or []}
        return dict(self.run_view(run), task=task, sent_back_text=findings, resumed=len(self.store.events(run_id, "run_resumed")), worktree=run["worktree"], base_commit=run["base_commit"], summary=summary,
                    stages=[{k: s[k] for k in ("seq", "name", "agent", "session_id", "status", "started_at", "ended_at", "turns", "exit_code", "output",
                                                  "model", "effort", "model_seen", "model_reason", "plugins", *STAGE_FIGURE_COLUMNS)}
                            for s in self.store.stages(run_id)],
                    tests=[{k: t[k] for k in ("after_seq", "command", "status", "started_at", "ended_at", "exit_code", "sandbox", "output", "output_bytes", "detail")}
                           for t in self.store.tests(run_id)],
                    events=[{"at": e["at"], "kind": e["kind"], "data": e["data"]} for e in events[-100:]],
                    proposals=self.store.proposals_of(run_id), pilot=self.pilot(run, events), chain=self.chain_of(run),
                    task_figures=self.figures_for(self.store.runs_of(run["project"], run["task_ref"])))

    INTERVENTIONS = ("answer", "stop", "stop (waiting run)", "remove worktree")

    def pilot(self, run, events):
        """The pilot measures of one run (workflow.md 5D.5): how it started, what the owner had to do, and how long review took."""
        last = next((e for e in reversed(events) if e["kind"] == "pr_closed"), None)     # a merge may follow a closed pull request
        closed = last["data"] if last else None
        review = None
        if last and closed and run["ended_at"] and run["id"] == self.wait_counted_on(run):        # one wait for the merge, counted on one run
            at = last["at"]       # when the observer saw it
            try:                          # the PR's own merge or close time, when it was written: the observer may have been down or slow
                at = int(datetime.datetime.fromisoformat(closed["at"].replace("Z", "+00:00")).timestamp())
            except (ValueError, AttributeError, KeyError) as err:       # W§5D.5: the observed time stands
                LOG.info(f"the merge time of the pull request was not read, the observed time is used: {type(err).__name__}: {err}", run=run["id"])
            review = at - run["ended_at"] if at is not None else None
        audit = next((e["data"] for e in reversed(events) if e["kind"] == "run_audit"), None)
        return {"outcome": run["outcome"], "trigger": self.trigger_of(run["id"]),
                "interventions": sum(1 for e in events if e["kind"] == "owner_action" and e["data"].get("action") in self.INTERVENTIONS),
                "review_seconds": review, "pr": closed["state"] if closed else None,
                "crossing": bool(audit and audit.get("crossing"))}

    def wait_counted_on(self, run):
        """The id of the run of this run's branch that carries the wait for its merge, of those the observer wrote `pr_closed` on: the newest
        with a pull request of Switchyard's, or when none has one (the owner opened it), the newest. A run left out of a merge carries none,
        also one that was told of an earlier, closed pull request."""
        events = self.store.events(kind="pr_closed")
        closed = {e["run_id"] for e in events} - self.left_out_ids(events, self.merges(events))
        told = [r["id"] for r in self.store.runs_of_branch(run["project"], run["branch"]) if r["id"] in closed]     # in the order the rows were written
        opened = {e["run_id"] for e in self.store.events(kind="pr_created")}
        return next((i for i in reversed(told) if i in opened), told[-1] if told else None)

    def pilot_totals(self):
        """The total line of the Running panel: runs, how many reached review, and the gate crossings summed over all runs."""
        runs = self.store.runs()
        latest = {}
        for e in self.store.events(kind="run_audit"):           # the rule of `pilot`: a run's last audit decides
            latest[e["run_id"]] = bool(e["data"].get("crossing"))
        return {"runs": len(runs), "review_ready": sum(1 for r in runs if r["outcome"] == "review_ready"), "crossings": sum(latest.values())}

    def merged_tasks(self):
        """{"<project>/<ref>": true} for each task with a merged pull request that counts (`merged_run`), whether Switchyard or the owner opened it
        (workflow.md 5D.7): the page shows Mark done for these, and counts such a piece of a design as merged."""
        events = self.store.events(kind="pr_closed")
        merges = self.merges(events)
        left_out = self.left_out_ids(events, merges)
        return {f"{project}/{ref}": True for (project, ref), runs in self.runs_by_task().items() if self.merged_run(runs, merges, left_out)}

    def covered_run_ids(self):
        """The runs a merge covers: the newest of a task that was seen merged and the task's runs before it. A run made after it is not in what
        was merged, so Needs you still lists it; so does an older one that was left out of a merge. Not `merged_run`: a newer run that hides Mark
        done does not bring the older ones back. A design's piece is not covered by a merge into another branch; one recorded without its base
        covers it."""
        events, covered = self.store.events(kind="pr_closed"), set()
        merges = self.merges(events)
        left_out = self.left_out_ids(events, merges)

        def counts(run):
            project = self.projects.get(run["project"])
            bases = merges.get(run["id"], ())
            return project.default_branch in bases or None in bases if project and run["plan_id"] else run["id"] in merges
        for runs in self.runs_by_task().values():
            newest_merged = next((i for i, run in enumerate(runs) if counts(run)), len(runs))
            covered.update(r["id"] for r in runs[newest_merged:] if r["id"] not in left_out)
        return covered

    def runs_by_task(self):
        """{(project, ref): the task's runs, newest first}: newest as `newest_run` has it, since a clock can be set back."""
        tasks = {}
        for run in reversed(self.store.runs(as_made=True)):
            tasks.setdefault((run["project"], run["task_ref"]), []).append(run)
        return tasks

    def merges(self, events=None):
        """{run id: the bases its pull request was seen merged into}, from one read of the events (`base` is None where it was not written).
        `events`: the `pr_closed` events, when the caller has read them."""
        merges = {}
        for e in self.store.events(kind="pr_closed") if events is None else events:
            if e["data"].get("state") == "MERGED":
                merges.setdefault(e["run_id"], set()).add(e["data"].get("base"))
        return merges

    def left_out_ids(self, events, merges):
        """The runs left out of a merge and not seen merged since (workflow.md 5D.4). `events`: the `pr_closed` events."""
        return {e["run_id"] for e in events if e["data"].get("left_out")} - merges.keys()

    def merged_run(self, runs, merges, left_out):
        """Of a task's runs, newest first: the one whose merged pull request counts for the task, or None. The newest run that was not left out
        of a merge decides: a newer run without a PR (the task is being worked on) hides the button, one whose commits missed the merge (a send
        back whose push failed) does not. A piece of a design whose newest such run has ended is merged by any of its runs that was seen merged
        into the default branch, as for `check_ready` (workflow.md 6.3): each run of a piece can have its own branch. A merge of a piece into
        another branch does not count: the pieces after it are refused. The newest run's merge recorded without its base does count."""
        newest = next((run for run in runs if run["id"] not in left_out), None)
        if newest is None:
            return None
        project = self.projects.get(newest["project"])
        if project and newest["plan_id"]:
            for run in runs:
                if newest["ended_at"] and (run["workflow_id"], run["plan_id"]) == (newest["workflow_id"], newest["plan_id"]) \
                        and project.default_branch in merges.get(run["id"], ()):
                    return run
            return newest if None in merges.get(newest["id"], ()) else None
        return newest if newest["id"] in merges else None
