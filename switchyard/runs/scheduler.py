"""The scheduler: unattended dispatch (docs/designs/workflow.md section 5D, P3).

One thread calls `tick` every 60 seconds. A tick observes (the PR observer, the loop guard, gate crossings) always, and dispatches
only for projects with `auto_dispatch = true` while not paused. While not paused it also marks merged tasks done for the projects
with `auto_done = true` (`autodone.py`, docs/designs/automation.md), approves tasks for those with `auto_approve = true`
(`autoapprove.py`) and merges reviewed pull requests for those with `auto_merge = true` (`automerge.py`). Every gate that holds for an owner-started run holds here: the
scheduler only calls `Runner.dispatch(..., trigger="auto", quiet=True)` and adds its own filters (loop guard, backlog, daily cap,
pause). It starts paused, and a gate crossing pauses it.
"""
import json
import os
import threading
import time
from typing import Any, Callable

from ..core import credentials, logs
from ..integrations import githost
from .autoapprove import AutoApprove
from .autodone import AutoDone
from .automerge import AutoMerge
from .retention import sweep
from .store import PR_OUTCOMES

FILE = "scheduler.json"
SWEEP_EVERY_S = 3600            # the retention sweep runs at start, then at most this often
TICK_S = 60
PER_TICK = 5                    # candidates attempted per tick
OBSERVE_PER_TICK = 10           # PRs looked at per tick
OBSERVE_EVERY_S = 300           # a run's PR is looked at at most this often
AWAIT_DAYS = 30                 # a run that ended longer ago is not counted as awaiting the owner
DAY_S = 86400
TASK_GATES = {"is_ready", "pipeline", "criteria", "claim"}
PROJECT_GATES = {"project", "selftest", "hooks_path", "fetch"}
PR_GATES = {"gh_remote"}        # holds for the project's tasks that end with a pull request, not for its report tasks
AGENT_GATES = {"usage", "concurrency"}


LOG = logs.logger("scheduler")


class Scheduler:
    def __init__(self, config, runner, collector, clock=time.time, gh="gh", is_restarting=lambda: False, restart_waiting=lambda: False):
        self.config, self.runner, self.collector, self.clock, self.gh = config, runner, collector, clock, gh
        self.is_restarting = is_restarting
        self.restart_waiting = restart_waiting          # the owner asked for a restart once no run is active: no start without a click meanwhile
        self.state_dir = config.server.state_dir
        self.store = runner.store
        self.lock = threading.Lock()         # held around a dispatch and by Pause (5D.2), so a Pause answered means no further start
        self.state_lock = threading.Lock()   # one read-modify-write of scheduler.json at a time: a crossing's pause and the owner's click
        self.crossings_lock = threading.Lock()   # one look for crossings at a time: a tick's and an assistant's start's (`held`)
        self.stopped = threading.Event()
        self.thread = None
        self.last_tick: float | None = None
        self.last_error: str | None = None
        self.observer_error: str | None = None
        self.waiting = {}                  # "<project>/<ref>" -> {gate, message}: current, for /api/state
        self.last_gate = {}                # "<project>/<ref>" -> gate last recorded as a dispatch_refused event
        self.attempted = {}                # "<project>/<ref>" -> time of the last attempt
        self.refused_now = set()
        self.crossings_failed = False
        self.dispatch_error = False        # a dispatch raised in the last tick: last_error stays until a tick has none
        self.observed = {}                 # run id -> time of the last look at its PR
        self.observer_failing = False
        self.swept_at: float | None = None  # the last retention sweep
        self.enabled = [p.id for p in config.projects if p.auto_dispatch]
        self.auto_done = AutoDone(self)
        self.auto_approve = AutoApprove(self)
        self.auto_merge = AutoMerge(self)

    def reconfigure(self, config):
        """Take a saved config (S§6.1). Under `lock`, which every start, approval, merge and Mark done of a tick is made under: once this has
        returned none is made under the old settings."""
        with self.lock:
            self.config = config
            self.enabled = [p.id for p in config.projects if p.auto_dispatch]
            self.auto_done.enabled = [p.id for p in config.projects if p.auto_done]
            self.auto_approve.enabled = [p.id for p in config.projects if p.auto_approve]
            self.auto_approve.vouched = {p.id for p in config.projects if p.trust_tracker}
            self.auto_merge.enabled = [p.id for p in config.projects if p.auto_merge]
            self.waiting = {}

    # --- the state file (5D.3) -----------------------------------------------------------------------------------

    def read_state(self):
        """{paused, reason, crossings_seen, unreported (the reason of a pause whose event is still to be written)}. A missing, unreadable or malformed file, or a non-boolean `paused`, means paused;
        an unreadable or malformed one (not a missing one, the first start) is also a `background_error`."""
        try:
            with open(os.path.join(self.state_dir, FILE)) as f:
                data = json.load(f)
            seen = data.get("crossings_seen", 0)
            if not isinstance(data, dict) or not isinstance(data.get("paused"), bool) or not isinstance(seen, int) or isinstance(seen, bool):
                raise ValueError("malformed")
            return {"paused": data["paused"], "reason": str(data.get("reason", "")), "crossings_seen": seen, "unreported": str(data.get("unreported", ""))}
        except (OSError, ValueError, AttributeError) as err:
            if not isinstance(err, FileNotFoundError):
                self.failed("read_state", err)
            return {"paused": True, "reason": "no scheduler state yet: resume to start unattended runs", "crossings_seen": self.last_event_id(), "unreported": ""}

    def failed(self, where, err, task=None):
        """An exception the scheduler carries on from, as a `background_error` (throttled: a tick or a page read can repeat it)."""
        self.store.failure("background_error", {"where": f"scheduler.{where}", "error_type": type(err).__name__, "error": str(err)},
                           task=task, throttle=True)

    def write_state(self, **changes):
        with self.state_lock:
            state = dict(self.read_state(), **changes)
            credentials.write_private(self.state_dir, FILE, state)
        self.store.changed()
        return state

    def last_event_id(self):
        events = self.store.events(kind="run_audit")
        return max((e["id"] for e in events), default=0)

    def set_paused(self, paused, reason=""):
        """The owner's Pause or Resume (the page's only route). Takes the lock a tick takes before each dispatch, so once this has
        answered no further run is started by a tick that read the flag before."""
        with self.lock:
            self.write_state(paused=paused, reason=reason)
        self.store.event("owner_action", {"action": "pause auto-dispatch" if paused else "resume auto-dispatch"})

    # --- the thread ----------------------------------------------------------------------------------------------

    def start(self):
        self.ensure_state()              # before the thread: a crossing audited from here on is beyond `crossings_seen`
        self.auto_done.ensure()          # before the thread: a merge the observer records from here on is one to act on
        if self.thread is None:
            self.thread = threading.Thread(target=self.loop, name="scheduler", daemon=True)
            self.thread.start()

    def loop(self):
        try:                            # the sweep also runs at start, without waiting for the first tick
            self.retention(self.clock())
        except Exception as err:
            self.duty_failed("retention", err)
        while not self.stopped.wait(TICK_S):
            self.tick(self.clock())

    def stop(self):
        self.stopped.set()
        if self.thread is not None:
            self.thread.join(5)

    # --- a tick --------------------------------------------------------------------------------------------------

    def tick(self, now):
        self.last_tick = now
        failed = False
        # check_crossings is first and its failure stops the dispatch of this tick: a pause that could not be written fails closed
        duties: tuple[Callable[..., Any], ...] = (self.check_crossings, self.rearm, self.note_auto_done, self.observe_prs, self.ready_workflows,
                                                self.merge_reviewed, self.mark_merged, self.approve_tasks, self.dispatch_ready, self.retention)
        for duty in duties:
            if self.stopped.is_set():
                return
            if duty in (self.merge_reviewed, self.mark_merged, self.approve_tasks, self.dispatch_ready) and self.crossings_failed:
                continue
            try:
                if duty == self.check_crossings:
                    self.check_crossings()
                    self.crossings_failed = False
                else:
                    duty(now)
            except Exception as err:            # a bug in one duty must not end the thread or the other duties
                failed = True
                if duty == self.check_crossings:
                    self.crossings_failed = True
                self.duty_failed(getattr(duty, "__name__", "duty"), err)
        if not failed and not self.dispatch_error:
            self.last_error = None

    def duty_failed(self, name, err):
        self.last_error = f"{name}: {type(err).__name__}: {err}"
        LOG.error(self.last_error)
        self.failed(name, err)

    def retention(self, now):
        """The retention sweep (observability.md 4.4), when the last one is SWEEP_EVERY_S old. The time is taken first, so a
        sweep that raises is tried again in an hour and not at every tick. A last sweep in the future (the system clock was set
        back) does not hold the next one."""
        if self.swept_at is not None and 0 <= now - self.swept_at < SWEEP_EVERY_S:
            return
        self.swept_at = now
        sweep(self.config, self.store, self.runner.active, now)

    def note_auto_done(self, now):
        self.auto_done.ensure()

    def merge_reviewed(self, now):
        self.auto_merge.run(now)

    def mark_merged(self, now):
        self.auto_done.run(now)

    def approve_tasks(self, now):
        self.auto_approve.run(now)

    def tasks(self):
        return self.collector.base_state()["tasks"]          # not under the collector's lock: it reads the approvals from the store

    def tasks_read_at(self):
        """When the collector last read the tasks, or None: a snapshot older than a run's end says nothing about what the run did."""
        with self.collector.cond:
            return self.collector.refreshed_at.get("tasks")

    # --- observe: the PR observer, the loop guard, crossings (5D.2, 5D.4) -----------------------------------------

    def rearm(self, now):
        """A task whose newest run has ended and that the tracker now lists as not ready (or no longer lists) has been seen leaving the
        ready state: write `task_rearmed` once for that run. A project whose tasks were not read (an error) is not judged."""
        tasks, read_at, seen = self.tasks(), self.tasks_read_at(), set()
        for run in self.store.recent_ended(200):
            key = (run["project"], run["task_ref"])
            if key in seen or not isinstance(tasks.get(run["project"]), list):
                continue
            seen.add(key)
            if read_at is None or read_at <= run["ended_at"]:        # read before the run ended: the task may still show its old state
                continue
            if any(t.get("ref") == run["task_ref"] and t.get("ready") for t in tasks[run["project"]]) or self.rearmed(run["id"]):
                continue
            self.store.event("task_rearmed", {"run": run["id"]})

    def rearmed(self, run_id):
        return any(e["data"].get("run") == run_id for e in self.store.events(kind="task_rearmed"))

    def ensure_state(self):
        """The first tick writes the initial state (paused), so that a crossing after it is beyond `crossings_seen`."""
        if not os.path.exists(os.path.join(self.state_dir, FILE)):
            self.write_state(**self.read_state())

    def check_crossings(self):
        """A run_audit event beyond `crossings_seen` with `crossing: true` pauses the scheduler, with the reason."""
        with self.crossings_lock:
            self.look_for_crossings()

    def look_for_crossings(self):
        self.ensure_state()
        state = self.read_state()
        newest, reason = state["crossings_seen"], None
        for event in self.store.events(kind="run_audit"):
            if event["id"] <= state["crossings_seen"]:
                continue
            newest = max(newest, event["id"])
            if event["data"].get("crossing"):
                reason = f"run {(event['run_id'] or '')[:8]} crossed a gate: {'; '.join(event['data'].get('reasons', []))}"
        if reason:
            # `crossings_seen` moves with the pause, so a Resume is not undone by the same crossing; the event is owed until it is written
            state = self.write_state(paused=True, reason=reason, crossings_seen=newest, unreported=reason)
            LOG.warn(f"paused: {reason}")
        elif newest != state["crossings_seen"]:
            state = self.write_state(crossings_seen=newest)
        if state["unreported"] and self.store.failure("scheduler_paused", {"reason": state["unreported"]}):
            self.write_state(unreported="")

    def awaiting_runs(self, now):
        """Runs that wait for the owner: asking, or ended with a PR that has no `pr_closed` event, ended less than 30 days ago. A branch waits once,
        for its newest run with a PR; a sent-back run's counts however it ended (docs/designs/send-back.md B8)."""
        waiting = [r for r in self.store.runs(active_only=True) if r["id"] not in self.runner.active and self.runner.waiting_run(r["id"])]
        closed = {e["run_id"] for e in self.store.events(kind="pr_closed")}
        opened = {e["run_id"] for e in self.store.events(kind="pr_created")}
        superseded = self.store.superseded_runs()
        pr_runs = [r for r in self.store.recent_ended(10000)
                   if (r["outcome"] in PR_OUTCOMES or r["sent_back_from"]) and r["id"] in opened and r["id"] not in closed
                   and r["id"] not in superseded and now - r["ended_at"] < AWAIT_DAYS * DAY_S]
        return waiting, pr_runs

    def observe_prs(self, now):
        _, pr_runs = self.awaiting_runs(now)
        # also the branches of a design's children that no seen merge covers: the owner may open and merge a pull request Switchyard did not (6.3)
        waited = {(r["project"], r["branch"]) for r in pr_runs}
        children = [r for row in self.store.workflows(active_only=True) if row["state"] == "implementing"
                    for r in self.runner.workflows.unmerged_child_runs(row) if (r["project"], r["branch"]) not in waited]
        child_ids = {r["id"] for r in children}
        # the pull requests that wait for the owner take the tick's budget first: a design's pieces have no age limit and can be many
        due = sorted((r for r in pr_runs + children if now - self.observed.get(r["id"], 0) >= OBSERVE_EVERY_S),
                     key=lambda r: (r["id"] in child_ids, self.observed.get(r["id"], 0)))
        errors = []
        for run in due[:OBSERVE_PER_TICK]:
            self.observed[run["id"]] = now
            project = self.runner.projects.get(run["project"])
            if project is None:
                continue
            try:
                self.observe_branch(project, run, run["id"] in child_ids)
            except githost.GitHostError as err:
                errors.append(f"{run['id'][:8]}: {err}")
        if not due:                 # nothing was looked at this tick: the last answer stands
            return
        self.observer_error = "; ".join(errors) or None
        if not errors:
            self.observer_failing = False
        elif not self.observer_failing:                 # stays False until the event is stored: a failed write is tried again
            self.observer_failing = self.store.failure("git_error", {"what": "pr observer", "error": self.observer_error})

    def observe_branch(self, project, run, child):
        """Look at the pull requests of the run's branch and record what closed. `child`: the branch of a design's piece that does not wait for
        the owner."""
        prs = githost.prs_of_branch(project.repo, run["branch"], self.gh)
        merged_prs = [p for p in prs if p.get("state") == "MERGED" or p.get("mergedAt")]
        still_open = githost.any_open(prs)          # nothing is written yet
        if child:
            # only a merge into the default branch is written: after anything else the owner may still merge one from this branch
            merged_prs = [p for p in merged_prs if p.get("baseRefName") == project.default_branch]
            if merged_prs and not still_open:
                data = {"state": "MERGED", "at": max(p.get("mergedAt") or "" for p in merged_prs), "base": project.default_branch}
                self.record_closed(project, run, data, merged_prs, told=set())       # a run that was told of an earlier, closed pull request is told of the merge too
            elif merged_prs:
                LOG.info(f"the merge of {run['branch']!r} is not recorded yet: pull request "
                         f"{', '.join(str(p.get('number')) for p in prs if p.get('state') == 'OPEN')} of it is still open", run=run["id"])
        elif prs and not still_open:
            at = max((p.get("mergedAt") or p.get("closedAt") or "" for p in prs), default="")
            bases = [p.get("baseRefName") for p in merged_prs]
            base = project.default_branch if project.default_branch in bases else next(iter(bases), None)
            data = {"state": "MERGED" if merged_prs else "CLOSED", "at": at, "base": base}
            self.record_closed(project, run, data, merged_prs, told={e["run_id"] for e in self.store.events(kind="pr_closed")})

    def record_closed(self, project, run, data, merged_prs, told):
        """`pr_closed` on every ended run of the run's branch that is not in `told`. A run whose commits are not in the merge is told that the pull
        request is closed, not that it was merged (`left_out`)."""
        ended = [r for r in self.store.runs_of_branch(run["project"], run["branch"]) if r["ended_at"]]
        others = [r for r in ended if r["id"] not in told]
        left_out = self.left_out(project, ended, merged_prs) if merged_prs else set()      # before the transaction: it asks `gh` and may fetch
        not_merged = dict(data, state="CLOSED", base=None, left_out=True)
        with self.store.transaction():          # all or none: a run that is told is not looked at again (B9)
            for other in others:
                self.store.event("pr_closed", not_merged if other["id"] in left_out else data, other["id"])

    def left_out(self, project, runs, merged_prs):
        """The ids of the runs of a branch whose commits are not in any of its merged pull requests (workflow.md 5D.4). A run that Switchyard
        pushed is in it, unless its `publish` step could not read where it ended. When the merge holds no run's commits (the owner rewrote them), nothing tells which are missing: none is left out."""
        heads, out = None, set()
        for run in runs:
            done = self.store.step_data(run["id"], "publish") or {}
            if done.get("pr_url") and done.get("head", "") is not None:       # a record from before `head` was stored has no key
                continue
            # the commit the run ended at; a run that ended before `publish` stored it has the one of its last stage
            tip = done.get("head") or next((e["data"]["head"] for e in reversed(self.store.events(run["id"], "stage_ended"))
                                            if e["data"].get("head")), None)
            if tip is None or tip == run["start_commit"]:      # the run made no commit: nothing of its own can be missing
                continue
            if heads is None:
                heads = [(p["number"], githost.pr_view(project.repo, p["number"], command=self.gh).get("headRefOid")) for p in merged_prs]
            if not any(githost.holds(project.repo, head, tip, number) for number, head in heads):
                out.add(run["id"])
        return out if len(out) < len(runs) else set()

    def ready_workflows(self, now):
        """A workflow whose last open child was merged by the owner becomes `ready` (workflow.md 6.3): no run ends then, so nothing else asks."""
        for row in self.store.workflows(active_only=True):
            if row["state"] == "implementing":
                self.runner.workflows.check_ready(row)

    # --- dispatch (5D.2) -----------------------------------------------------------------------------------------

    def refused(self, key, project_id, task_ref, gate, message, task_key=None):
        """Remember the refusal for the state and write a `dispatch_refused` event when the gate of this task changed."""
        self.waiting[key] = {"gate": gate, "message": message}
        self.refused_now.add(key)
        if self.last_gate.get(key) != gate:
            self.last_gate[key] = gate
            self.store.event("dispatch_refused", {"project": project_id, "task_ref": task_ref, "gate": gate, "message": message},
                             task=task_key or task_ref)

    def started_without_click(self, now):
        """The runs of the last 24 hours that the scheduler or an assistant started: max_auto_runs_per_day counts both."""
        return sum(1 for e in self.store.events(kind="run_started") if e["data"].get("trigger") in ("auto", "assistant") and now - e["at"] < DAY_S)

    def limit_held(self, now):
        """(gate, message) when the review backlog or the daily cap holds a start that nobody clicked, else None."""
        limits = self.config.limits
        waiting, pr_runs = self.awaiting_runs(now)
        if len(waiting) + len(pr_runs) >= limits.max_unreviewed:
            return "backlog", f"{len(waiting) + len(pr_runs)} runs await your review (max_unreviewed {limits.max_unreviewed})"
        started = self.started_without_click(now)
        if started >= limits.max_auto_runs_per_day:
            return "daily", f"{started} runs started without a click in 24 hours (max_auto_runs_per_day {limits.max_auto_runs_per_day})"
        return None

    def held(self, now):
        """(gate, message) when an automatic start may not happen now, else None: a check for gate crossings that fails, the pause, then
        `limit_held`. For an assistant's start or send back without a card (assistant.md 8.3), asked under `lock`, which the start is
        made under. Crossings are looked for here, as a tick does before it dispatches: one that no tick has handled yet pauses now."""
        try:
            self.check_crossings()
            self.crossings_failed = False
        except Exception as err:            # as in a tick: a pause that could not be written fails closed
            self.crossings_failed = True
            self.duty_failed("check_crossings", err)
            return "crossings", f"the check for gate crossings failed, so nothing starts without a click: {type(err).__name__}: {err}"
        if self.restart_waiting():
            return "restarting", "a restart waits for the active runs to end, so nothing starts without a click"
        state = self.read_state()
        if state["paused"]:
            return "paused", "unattended runs are paused" + (f": {state['reason']}" if state["reason"] else "")
        return self.limit_held(now)

    def dispatch_ready(self, now):
        self.waiting = {}
        self.refused_now = set()
        self.dispatch_error = False
        try:
            self.dispatch_ready_inner(now)
        finally:                    # a project-level gate that no longer holds is forgotten, so its next refusal is a new event (5D.2);
            for key in [k for k in self.last_gate if k.endswith("/") and k not in self.refused_now]:   # a task's is forgotten on its success
                del self.last_gate[key]

    def dispatch_ready_inner(self, now):
        state = self.read_state()
        if state["paused"] or not self.enabled or self.is_restarting() or self.runner.restarting or self.restart_waiting():
            return
        limits = self.config.limits
        held = self.limit_held(now)
        if held:
            for project_id in self.enabled:
                self.refused(f"{project_id}/", project_id, None, *held)
            return
        free = min(limits.max_parallel - self.runner.slots_used(), limits.max_auto_runs_per_day - self.started_without_click(now))
        if free <= 0:
            return
        candidates = self.candidates()
        candidates.sort(key=lambda c: self.attempted.get(c[0], 0))                      # least recently attempted first; stable otherwise
        skip_projects, skip_prs, skip_authors, attempts = set(), set(), set(), 0
        for key, project_id, task in candidates:
            if attempts >= PER_TICK or free <= 0:
                break
            project = self.runner.projects.get(project_id)
            if project is None or project_id in skip_projects or project.author in skip_authors or (project_id in skip_prs and self.opens_pr(project, task)):
                continue
            with self.lock:
                if self.read_state()["paused"] or self.stopped.is_set() or self.restart_waiting():
                    return
                if project_id not in self.enabled:          # a save turned it off since the candidates were listed
                    continue
                attempts += 1
                self.attempted[key] = now
                try:
                    result = self.runner.dispatch(project_id, task["ref"], trigger="auto", quiet=True)
                except Exception as err:            # one candidate's bug must not cost the others their turn (5D.2)
                    self.dispatch_error = True
                    self.last_error = f"dispatch {key}: {type(err).__name__}: {err}"
                    LOG.error(self.last_error)
                    self.failed("dispatch", err, task=task.get("key") or task["ref"])
                    continue
            if "run_id" in result:
                self.last_gate.pop(key, None)
                free -= 1
                continue
            gate = result["refused"]
            self.refused(key, project_id, task["ref"], gate, result["message"], task.get("key"))
            if gate in TASK_GATES:
                continue
            if gate in PROJECT_GATES:
                skip_projects.add(project_id)
            elif gate in PR_GATES:
                skip_prs.add(project_id)
            elif gate in AGENT_GATES:
                skip_authors.add(project.author)
            else:                               # restarting, start, a gate not in the table: the server's, so the tick ends
                return

    def opens_pr(self, project, task):
        """Whether the listed task's pipeline ends with a pull request. False for a kind that names no pipeline: `dispatch` says why."""
        pipeline = self.config.pipelines.get(task.get("kind") or project.default_kind)
        return pipeline is not None and pipeline.opens_pr

    def candidates(self):
        """[(key, project id, task)] of the ready tasks of the projects with auto_dispatch that pass the loop guard."""
        out = []
        tasks = self.tasks()
        for project_id in self.enabled:
            listed = tasks.get(project_id, [])
            for task in listed if isinstance(listed, list) else []:          # a project whose tracker read failed holds {"error": ...}
                if not task.get("ready"):
                    continue
                key = f"{project_id}/{task['ref']}"
                runs = self.store.runs_of(project_id, task["ref"])
                if runs and not self.rearmed(runs[0]["id"]):
                    ended = runs[0]["ended_at"]
                    self.waiting[key] = {"gate": "loop", "message": "ran at " + (time.strftime("%H:%M", time.localtime(ended)) if ended else "an earlier time")
                                         + "; the scheduler waits until the task has left the ready state and come back"}
                    continue
                out.append((key, project_id, task))
        return out

    # --- the page's state (5D.3) ---------------------------------------------------------------------------------

    def view(self):
        state = self.read_state()
        # every project the pause holds something back for: the page shows its Pause and Resume button for these
        enabled = [p.id for p in self.config.projects
                   if p.id in self.enabled or p.id in self.auto_done.enabled or p.id in self.auto_approve.enabled
                   or p.id in self.auto_merge.enabled]
        return {"enabled": enabled, "paused": state["paused"], "reason": state["reason"], "last_tick": self.last_tick,
                "last_error": self.last_error, "observer_error": self.observer_error, "waiting": {**self.auto_approve.why, **self.waiting},
                "merge": {} if state["paused"] else self.auto_merge.why}
