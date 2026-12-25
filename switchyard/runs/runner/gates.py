"""The gates a run passes before it starts (S§7.1): usage against the ceilings, the model chosen from it, concurrency, the task and the pipeline, and `dispatch`, which
checks them in order and starts the run.

A mixin of `Runner` (`runner/__init__.py`): its methods use the same `self` (store, config, projects, clock, active).
"""

import os
import threading
import time
import uuid
from dataclasses import asdict
from typing import Any

from ...agents.drivers import claude
from ...core import logs
from ...integrations import githost, tracker
from ..store import ActiveRun
from .types import Active, Refused
from .base import RunnerBase

LOG = logs.logger("runner")

LIMIT_WINDOWS = {"five_hour": "five-hour", "seven_day": "weekly"}      # the windows as the page and the ticket name them; another is named as the CLI does


def news(reading, event, resets_at):
    """Whether `reading` says something that was not known when `event` was stored, of a window then due to reset at `resets_at`."""
    if reading.get("event", event["id"]) < event["id"]:        # stored before it: not news, whatever the times say (a system clock can be set back)
        return False
    at = event["at"]
    if "printed_at" in reading:
        return reading["printed_at"] > at
    # a status line stamps its file when it is drawn, over figures of the session's last answer: only a new window is news there
    return reading["observed_at"] > at and reading["resets_at"] > (resets_at or 0)


class Gates(RunnerBase):
    # --- usage -------------------------------------------------------------------------------------------------

    def usage_readings(self, agent):
        """Newest reading per window for `agent`: our own rate_limit_events (newest `usage` event) and the collector's. Newest by when the figure
        was printed, where that is known: a stage that ends later may bring an older one. One of our own has the id of its `usage` event in `event`."""
        newest = {}

        def seen(r):
            return r.get("printed_at", r["observed_at"])
        for e in self.store.events(kind="usage", limit=200):
            r = {**e["data"], "event": e["id"]}
            if r.get("agent") == agent and (r["window"] not in newest or seen(r) >= seen(newest[r["window"]])):
                newest[r["window"]] = r
        if self.collector is not None:
            _, state = self.collector.snapshot()
            for r in state["usage"]:
                if r["agent"] == agent and (r["window"] not in newest or seen(r) > seen(newest[r["window"]])):
                    newest[r["window"]] = r
        return newest

    def fresh_readings(self, agent, usage=None):
        """The newest reading of each window that is recent enough to count and has not reset (the usage gate and `auto` share it), without the
        full ones that the owner's Try now set aside."""
        usage, now = usage or self.config.usage, self.clock()        # a caller that also reads a ceiling passes its own: a save can swap the config between two reads
        fresh = [r for r in self.usage_readings(agent).values() if now - r["observed_at"] <= usage.max_age_s and r["resets_at"] >= now]
        return {r["window"]: r for r in self.without_set_aside(agent, fresh)}

    def without_set_aside(self, agent, readings):
        """`readings` of `agent` without the full ones that the owner's Try now set aside (the usage gate, `auto` and the Ask box share it). One
        counts again only with news (usage-limit.md U4): else the ceiling would hold what Try now was pressed for."""
        tried = self.store.tried_now(agent) if any(r["used_pct"] >= 100 for r in readings) else None
        if tried is None:
            return readings
        refused: dict[str | None, float] = {}                                               # window -> the latest reset of the refusals that Try now set aside
        for e in self.store.events(kind="stage_limited", limit=200):
            data = e["data"]
            if data.get("agent") == agent and e["id"] < tried["id"]:
                refused[data["window"]] = max(refused.get(data["window"], 0), data.get("resets_at") or 0)
        if any(window not in claude.WINDOWS for window in refused):      # a refusal that names no window we read may be of any full one; only a
            for window in claude.WINDOWS:                                # figure printed after the press is news then (its reset cannot be compared)
                refused.setdefault(window, float("inf"))
        return [r for r in readings if r["used_pct"] < 100 or r["window"] not in refused or news(r, tried, refused[r["window"]])]

    def choose_model(self, spec, task, agent_name):
        """(model, effort, reason) for a stage (workflow.md 5E): the stage's own value, else its kind of work's row, else None (the CLI's
        default); then `auto` may swap in the row's low or high values, usage before size. The reason is null without `auto`."""
        row = self.config.work.get(spec.work) if spec.work else None
        if row is None:
            return spec.model, spec.effort, None
        model, effort = spec.model or row.model, spec.effort or row.effort
        auto = row.auto
        if auto is None:
            return model, effort, None
        candidates = []
        if auto.low and auto.low_at_pct is not None:
            try:                           # a reading that cannot be used loses the usage rule only: the size rule and the row's values stay
                over = sorted((w, r["used_pct"]) for w, r in self.fresh_readings(agent_name).items() if r["used_pct"] >= auto.low_at_pct)
            except Exception as err:
                over = []
                self.store.failure("background_error", {"where": "runner.choose_model", "error_type": type(err).__name__, "error": str(err)},
                                   task=task.key, throttle=True)
            if over:
                candidates.append((auto.low, f"usage: {over[0][0]} {over[0][1]:g}% is at or over {auto.low_at_pct:g}%"))
        if auto.high and auto.high_at_criteria is not None and len(task.criteria) >= auto.high_at_criteria:
            candidates.append((auto.high, f"size: {len(task.criteria)} criteria, at least {auto.high_at_criteria}"))
        for pick, reason in candidates:    # usage first; a rule that would change nothing for this stage does not use up the next
            new_model = pick.get("model") if not spec.model else None
            new_effort = pick.get("effort") if not spec.effort else None
            if new_model or new_effort:
                return new_model or model, new_effort or effort, reason
        return model, effort, "base"

    def limited(self, agent):
        """{window, until} of the usage-limit refusal `agent` still waits out, else None (docs/designs/usage-limit.md U2 to U4). A `stage_limited`
        of the agent is in force until its `until`, until a newer reading of its window is under 100 %, or until the owner's Try now; readings of
        any age count. Of several in force (runs refused side by side, in different windows) the latest `until` is the one waited for."""
        def lifts(reading, event):
            if reading is None or reading["used_pct"] >= 100:
                return False
            return news(reading, event, event["data"].get("resets_at"))
        now = self.clock()
        ahead = [e for e in self.store.events(kind="stage_limited", limit=200) if e["data"].get("agent") == agent and e["data"]["until"] > now]
        if not ahead:
            return None
        tried = self.store.tried_now(agent)
        if tried is not None:
            ahead = [e for e in ahead if e["id"] > tried["id"]]
        readings, held = self.usage_readings(agent), []
        for event in ahead:
            if not lifts(readings.get(event["data"]["window"]), event):
                held.append(event["data"])
        if not held:
            return None
        last = max(held, key=lambda data: data["until"])
        return {"window": last["window"], "until": last["until"]}

    def limit_wait(self, run_id, stage) -> dict[str, Any] | None:
        """{agent, window, until, text} while the run's `stage` (its newest row) waits at the usage gate for a usage-limit refusal, else None
        (usage-limit.md U7): `text` is what the page and the ticket say, before the time."""
        active = self.active.get(run_id)
        if active is None or not active.at_gate or stage is None or stage["status"] != "queued":
            return None
        limit = self.limited(stage["agent"])
        if limit is None:
            return None
        window = LIMIT_WINDOWS.get(limit["window"], limit["window"])
        text = f"waits for the {' '.join(filter(None, (stage['agent'], window)))} limit"
        return {"agent": stage["agent"], "window": limit["window"], "until": limit["until"], "text": text}

    def limit_refusal(self, agent):
        """Why no session of `agent` may start while it is `limited`, else None: asked by a stage, a dispatch and the Ask box."""
        limit = self.limited(agent)
        if limit is None:
            return None
        until = time.strftime("%Y-%m-%d %H:%M", time.localtime(limit["until"]))
        return f"{agent} was refused by the usage limit ({limit['window'] or 'unnamed'} window): no session until {until}"

    def usage_gate(self, agent):
        """None when a stage of `agent` may start; else the reason. A usage-limit refusal still in force refuses first (usage-limit.md U3). D11:
        at or over the ceiling refuses; with no reading, or only old ones, at most one stage of the agent runs at a time (that stage's own
        rate_limit_event is the next reading)."""
        refusal = self.limit_refusal(agent)
        if refusal:
            return refusal
        usage = self.config.usage
        fresh = self.fresh_readings(agent, usage)
        for window, r in fresh.items():
            ceiling = usage.ceiling_pct.get(window)
            if ceiling is not None and r["used_pct"] >= ceiling:
                return f"{agent} {window} usage {r['used_pct']:g}% is at or over the ceiling {ceiling:g}%"
        if not fresh and self.running_stages(agent) >= 1:
            return f"no fresh usage reading for {agent}: one stage at a time until the running stage reports one"
        return None

    def running_stages(self, agent):
        with self.lock:
            return sum(1 for a in self.active.values() if a.proc is not None and a.proc.poll() is None and a.agent == agent)

    # --- dispatch -----------------------------------------------------------------------------------------------

    def refuse(self, project_id, task_ref, gate, message, quiet=False, key=None):
        """`key` is the task's, when the tracker read succeeded before the gate refused; else the event's task is the ref the caller gave."""
        if not quiet:             # the scheduler decides itself which refusals are recorded (workflow.md 5D.2)
            self.event("dispatch_refused", {"project": project_id, "task_ref": task_ref, "gate": gate, "message": message}, task=key or task_ref)
        return {"refused": gate, "message": message}

    def slots_used(self):
        """Runs that hold a slot: the ones `gate_start` counts (a run waiting for an answer holds none)."""
        with self.lock:
            return len([r for r in self.store.runs(active_only=True) if r["id"] in self.active])

    def dispatch(self, project_id, task_ref, wait=False, trigger="owner", quiet=False, workflow=None):
        """Gates in order (workflow.md P2c adjustments), then a run in its own thread. {"run_id"} or {"refused", "message"}."""
        project = self.projects.get(project_id)
        if project is None:
            return self.refuse(project_id, task_ref, "project", f"{project_id!r} is not a project of the config", quiet)
        task = None
        try:
            task = self.gate_task(project, task_ref, ready=workflow is None or not workflow.get("skip_approval"),
                                  unstarted=bool(workflow and workflow.get("plan_id")))
            pipeline = self.gate_pipeline(project, task, workflow["phase"] if workflow else None)
            run = self.gate_start(project, task, pipeline, trigger, workflow)
        except Refused as r:
            return self.refuse(project_id, task_ref, r.gate, r.message, quiet, key=r.key or (task.key if task else None))
        thread = threading.Thread(target=self.execute, args=(run, project, task, pipeline), name=f"run-{run['id'][:8]}", daemon=True)
        with self.lock:
            self.threads[run["id"]] = thread
        try:
            thread.start()
        except RuntimeError as err:             # no thread: release the claim rather than hold it for ever
            self.store.failure("run_error", {"error": f"the run thread did not start: {err}"}, run["id"])
            self.active.pop(run["id"], None)
            self.store.end_run(run["id"], "failed")
            return {"refused": "start", "message": f"the run thread did not start: {err}"}
        if wait:
            thread.join()
        return {"run_id": run["id"]}

    def gate_task(self, project, task_ref, ready=True, unstarted=False):
        """`ready` False: a design revision or retry of a task that is already in the owner's hands, so approval is not asked again."""
        try:
            task = tracker.fetch_task(self.tracker_command(project), project.tracker_project, task_ref)
        except tracker.TrackerError as err:
            raise Refused("is_ready", f"the task could not be read from the tracker: {err}") from None
        if not ready and task.category in ("completed", "cancelled"):
            raise Refused("is_ready", f"{task.key} is in a {task.category} state: its design cannot go on", task.key)
        if unstarted and task.category not in ("backlog", "unstarted"):         # a child: the owner's Approve is its approval, the tracker's state says whether it was taken
            raise Refused("is_ready", f"{task.key} is in state {task.state!r} (category {task.category}): only a child in a backlog or unstarted state runs", task.key)
        if ready and not tracker.is_ready(task, self.approvals.row(project.id, task.ref)):
            why = (f"is in state {task.state!r} (category {task.category})" if task.category not in ("backlog", "unstarted")
                   else "is not approved (approve it on the page, or mark it ready in the tracker)")
            raise Refused("is_ready", f"{task.key} {why}: only an approved task in a backlog or unstarted state can run", task.key)
        if not self.marker_current():
            raise Refused("selftest", "no current selftest marker: run `switchyard selftest` (a CLI, plugin or tool-list change needs a new one)", task.key)
        try:
            hooks = githost.hooks_path(project.repo)
        except githost.GitHostError as err:
            raise Refused("hooks_path", str(err), task.key) from None
        if not hooks:
            raise Refused("hooks_path", f"core.hooksPath is unset in {project.repo}: the project's hooks are what refuse a default-branch push", task.key)
        return task

    def gate_pipeline(self, project, task, phase=None):
        if phase is not None:                      # a workflow's design phase names its pipeline (workflow.md 6.2)
            if not task.criteria:
                raise Refused("criteria", f"{task.key} has no acceptance criteria: nothing to {'design against' if phase.name == 'design' else 'check the work against'}")
            return self.config.pipelines[phase.pipeline]
        if self.store.child_by_task(project.id, task.ref):
            raise Refused("pipeline", f"{task.key} is a child of a design workflow: it runs from the design page, after the design and its dependencies are merged")
        kind = task.kind or project.default_kind
        pipeline = self.config.pipelines.get(kind)
        if kind in self.config.workflows:
            raise Refused("pipeline", f"{kind!r} has a workflow: its tasks run through Start design on the page, not as one pipeline")
        if pipeline is not None and pipeline.output == "design":
            raise Refused("pipeline", f"{kind!r} is a design pipeline: it runs only as the design phase of a workflow (Start a design from the page)")
        if pipeline is None:
            raise Refused("pipeline", f"the task's kind {kind!r} names no pipeline (configured: {', '.join(sorted(self.config.pipelines)) or 'none'})")
        if not task.criteria:
            raise Refused("criteria", f"{task.key} has no acceptance criteria: nothing to check the work against")
        return pipeline

    def gate_start(self, project, task, pipeline, trigger="owner", workflow=None):
        try:
            githost.fetch_origin(project.repo)
        except githost.GitHostError as err:
            raise Refused("fetch", str(err)) from None
        if pipeline.opens_pr:                  # before the worktree and any agent: the push step would fail after all the work
            problem = githost.read_problem(project.repo, self.gh)
            if problem:
                said, no_known_host = problem
                if no_known_host:
                    raise Refused("gh_remote", f"gh cannot read {project.repo}, so the run could not open its pull request: {said}. Point a remote of "
                                               "the repository at a host gh knows, or sign gh in to its host with `gh auth login --hostname <host>`")
                LOG.warn(f"{project.id}: the run is not refused, but gh could not read the repository: {said}")      # no network, say: it may work by the time the run pushes
        author = project.author
        reason = self.usage_gate(author)
        if reason:
            raise Refused("usage", reason)
        with self.lock:
            if self.restarting:
                raise Refused("restarting", "the server is restarting to apply settings")
            why = self.hold() if self.hold else None
            if why:
                raise Refused("selftest", why)
            active = [r for r in self.store.runs(active_only=True) if r["id"] in self.active]
            if len(active) >= self.config.limits.max_parallel:
                raise Refused("concurrency", f"{len(active)} runs are active (max_parallel {self.config.limits.max_parallel})")
            per_agent = self.config.limits.max_parallel_per_agent.get(author)
            if per_agent is not None and sum(1 for r in active if r["author"] == author) >= per_agent:
                raise Refused("concurrency", f"{author} already has {per_agent} active runs (max_parallel_per_agent)")
            run_id = str(uuid.uuid4())
            branch = project.branch.format(key=task.key, run8=run_id[:8])
            worktree = os.path.join(project.repo, project.worktree_dir, f"run-{task.key}-{run_id[:8]}")
            child = workflow.get("plan_id") if workflow else None          # a child's run is an ordinary run on its own branch
            workflow_id = workflow["row"]["id"] if workflow else None
            reuse = workflow["row"]["design_branch"] if workflow and not child and workflow["row"]["design_branch"] and not workflow.get("new_branch") else None
            try:
                if reuse:          # a revision or a retry goes on the design branch, so the PR keeps one history (workflow.md 6.3)
                    branch = reuse
                    try:       # what the PR holds: the owner's own pushes are in it, an unpushed local commit is not
                        base = githost.rev(project.repo, f"refs/remotes/origin/{reuse}")
                    except githost.GitHostError:
                        base = githost.rev(project.repo, f"refs/heads/{reuse}")
                    last = self.store.runs_of(project.id, task.ref)
                    prior = next((r["worktree"] for r in last if r["workflow_id"] == workflow_id and os.path.isdir(r["worktree"])), None)
                    worktree = prior or worktree
                else:
                    base = githost.rev(project.repo, f"origin/{project.default_branch}")
            except githost.GitHostError as err:
                raise Refused("fetch", f"origin/{project.default_branch} or the design branch cannot be resolved: {err}") from None
            try:
                self.store.start_run(run_id, project.id, task.ref, asdict(task), author, worktree, branch, base, trigger,
                                     workflow_id=workflow_id, plan_id=child)
            except ActiveRun:
                raise Refused("claim", f"{task.key} already has an active run") from None
            self.active[run_id] = Active(author, run_id)
        return self.store.require_run(run_id)
