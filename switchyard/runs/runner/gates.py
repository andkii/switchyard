"""The gates a run passes before it starts (S§7.1): usage against the ceilings, the model chosen from it, concurrency, the task and the pipeline, and `dispatch`, which
checks them in order and starts the run.

A mixin of `Runner` (`runner/__init__.py`): its methods use the same `self` (store, config, projects, clock, active).
"""

import contextlib
import json
import os
import threading
import time
import uuid
from dataclasses import asdict
from typing import Any

from ...agents.drivers import claude
from ...core import logs
from ...core.model import act_record, assistant_act
from ...integrations import githost, tracker
from ..store import PR_OUTCOMES, ActiveRun
from . import sent_back
from .types import Active, Refused
from .base import RunnerBase, one_config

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
        """`readings` of `agent` without the full ones that the owner's Try now set aside (the usage gate, `auto` and an assistant's start share it). One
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
        """Why no session of `agent` may start while it is `limited`, else None: asked by a stage, a dispatch and an assistant's start."""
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

    @one_config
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
        return self.start_thread(run, project, task, pipeline, wait)

    def start_thread(self, run, project, task, pipeline, wait=False):
        """The thread of a run that was just claimed. {"run_id"} or {"refused", "message"}."""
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

    def gate_task(self, project, task_ref, ready=True, unstarted=False, state=True):
        """`ready` False: a design revision or retry of a task that is already in the owner's hands, so approval is not asked again. `state` False:
        a send-back, which does not ask the task's state either (docs/designs/send-back.md B5)."""
        try:
            task = tracker.fetch_task(self.tracker_command(project), project.tracker_project, task_ref)
        except tracker.TrackerError as err:
            raise Refused("is_ready", f"the task could not be read from the tracker: {err}") from None
        if state and not ready and task.category in ("completed", "cancelled"):
            raise Refused("is_ready", f"{task.key} is in a {task.category} state: its design cannot go on", task.key)
        if unstarted and task.category not in ("backlog", "unstarted"):         # a child: the owner's Approve is its approval, the tracker's state says whether it was taken
            raise Refused("is_ready", f"{task.key} is in state {task.state!r} (category {task.category}): only a child in a backlog or unstarted state runs", task.key)
        row = self.approvals.row(project.id, task.ref) if ready else None
        if ready and not tracker.is_ready(task, row):
            why = (f"is in state {task.state!r} (category {task.category})" if task.category not in ("backlog", "unstarted")
                   else "is not approved: its title, brief or criteria changed since it was approved (approve it again on the page)"
                   if tracker.lapsed(row, task.digest)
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
        child = workflow.get("plan_id") if workflow else None          # a child's run is an ordinary run on its own branch
        reuse = workflow["row"]["design_branch"] if workflow and not child and workflow["row"]["design_branch"] and not workflow.get("new_branch") else None
        # a reused worktree is one `remove_worktree` could be removing, which it does under `worktree_lock`
        with self.worktree_lock if reuse else contextlib.nullcontext(), self.lock:
            self.gate_slot(author)
            run_id = str(uuid.uuid4())
            branch = project.branch.format(key=task.key, run8=run_id[:8])
            worktree = os.path.join(project.repo, project.worktree_dir, f"run-{task.key}-{run_id[:8]}")
            workflow_id = workflow["row"]["id"] if workflow else None
            try:
                if reuse:          # a revision or a retry goes on the design branch, so the PR keeps one history (workflow.md 6.3)
                    branch = reuse
                    try:       # what the PR holds: the owner's own pushes are in it, an unpushed local commit is not
                        base = githost.rev(project.repo, f"refs/remotes/origin/{reuse}")
                    except githost.GitHostError:
                        base = githost.rev(project.repo, f"refs/heads/{reuse}")
                    last = self.store.runs_of(project.id, task.ref)
                    # only a worktree that is on the design branch: one of before a send-back is on the branch it replaced, and a commit made there
                    # is not in what is pushed. The order of the runs does not tell them apart, since two can start in one second.
                    # and git must list it: in a leftover directory that is no worktree, git answers for the checkout around it
                    listed = {path for path, on in githost.worktrees(project.repo) if on == reuse}
                    prior = next((r["worktree"] for r in last if r["workflow_id"] == workflow_id and os.path.isdir(r["worktree"])
                                  and os.path.realpath(r["worktree"]) in listed and githost.current_branch(r["worktree"]) == reuse), None)
                    worktree = prior or worktree
                else:
                    base = githost.rev(project.repo, f"origin/{project.default_branch}")
            except githost.GitHostError as err:
                raise Refused("fetch", f"origin/{project.default_branch} or the design branch cannot be resolved: {err}") from None
            self.gate_saved(project, task, run_id, workflow_id, child)
            # a start without a card is recorded with its row (assistant.md 8.3)
            events = [("policy_action", assistant_act("start", project.id, task.ref, run_id), run_id)] if trigger == "assistant" else []
            try:
                self.store.start_run(run_id, project.id, task.ref, asdict(task), author, worktree, branch, base, trigger,
                                     workflow_id=workflow_id, plan_id=child, events=events, reused_worktree=os.path.isdir(worktree))
            except ActiveRun:
                raise Refused("claim", f"{task.key} already has an active run") from None
            self.active[run_id] = Active(author, run_id, self.config)
        return self.store.require_run(run_id)

    def gate_saved(self, project, task, run_id, workflow_id, plan_id):
        """A save that landed while the gates ran, after which the run could not be answered (`stranded_claim`); asked under `lock`."""
        run = {"id": run_id, "project": project.id, "task_snapshot": json.dumps(asdict(task)), "workflow_id": workflow_id, "plan_id": plan_id,
               "sent_back_from": None}
        if self.stranded_claim(run):
            raise Refused("settings", "the settings were saved while the run was being started, and a question it may ask could not be answered "
                          "with them: start it again", task.key)

    def gate_slot(self, author):
        """What may not be so when a run of `author` is claimed; asked under `lock`, which the claim is made under."""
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

    # --- send back (docs/designs/send-back.md) --------------------------------------------------------------------

    @one_config
    def send_back(self, run_id: str, text: str, keep_changes: bool = False, by: str = "owner") -> dict:
        """A finished run sent back with the owner's findings: the gates of B5 to B7, then a new run on the same branch and worktree, in its own
        thread. {"run_id"} or {"refused", "message", "changes"?}; `changes` are the uncommitted paths that `keep_changes` hands to the agent.
        `by="assistant"`: the project's assistant, where it is permitted (assistant.md 8.3)."""
        run = self.store.run(run_id)
        if run is None:
            return self.refuse(None, run_id, "run", "no run with that id")
        try:
            project, task, url = self.gate_send_back(run, text)
            new = self.gate_send_back_start(run, project, task, url, text, keep_changes, by)
        except Refused as r:
            out = self.refuse(run["project"], run["task_ref"], r.gate, r.message, key=r.key or json.loads(run["task_snapshot"]).get("key"))
            return dict(out, changes=r.changes) if r.changes else out
        return self.start_thread(new, *self.context(new))

    def gate_newest(self, run):
        newest = self.store.newest_run(run["project"], run["task_ref"])
        if newest is None or newest["id"] != run["id"]:
            raise Refused("newest", "a newer run of this task exists: only the newest run can be sent back")

    def gate_child(self, run):
        """B14: a child is sent back only while its design workflow is implementing or ready and its plan entry stands."""
        if not run["plan_id"]:
            return
        state = self.store.require_workflow(run["workflow_id"])["state"]
        if state not in ("implementing", "ready"):
            raise Refused("workflow", f"the design workflow of this child is {state}: a child is sent back only while it is implementing or ready")
        child = next((c for c in self.store.children_of(run["workflow_id"]) if c["plan_id"] == run["plan_id"]), None)
        if child is None or child["dropped_at"]:
            raise Refused("workflow", f"{run['plan_id']} was dropped from the design: its run cannot be sent back")

    def gate_send_back_run(self, run):
        """The gates of a send-back that read the store only: what the page asks before it offers Send back, and a proposal before it waits."""
        if not run["ended_at"]:
            raise Refused("run", "that run has not ended")
        self.gate_newest(run)
        if run["workflow_id"] and not run["plan_id"]:
            raise Refused("pipeline", "a design run is not sent back this way: use Request changes on the design page")
        if run["outcome"] == "design_change":
            if run["workflow_id"] and self.store.require_workflow(run["workflow_id"])["state"] == "ready":        # it has no `rework` to send back from
                raise Refused("outcome", "that run found that the design is wrong; its workflow is ready and stays so: the change it names is on "
                                         "the ticket and the design pull request")
            raise Refused("outcome", "that run found that the design is wrong: use Send back to design on the design page")
        if not (run["outcome"] in PR_OUTCOMES or run["sent_back_from"] and run["outcome"] in ("failed", "stopped")):
            raise Refused("outcome", f"a run that ended {run['outcome']} cannot be sent back")
        self.gate_child(run)

    def gate_send_back_known(self, run):
        """What the store and the config say against a send-back, without asking the tracker or the host: what the page asks before it offers Send back,
        and a proposal before it waits. Refused when it is not a run to send back; the reason when its pipeline cannot run one, else None.
        `send_back` itself asks the host for the pull request: one closed and opened again can be sent back."""
        self.gate_send_back_run(run)
        if self.store.events(run["id"], "pr_closed"):
            raise Refused("pr", "the pull request of that run was seen as merged or closed")
        try:
            pipeline = self.configured(run)[2]
        except (LookupError, TypeError, ValueError, StopIteration):
            raise Refused("project", "the project or the pipeline of that run is gone from the config") from None
        return None if sent_back.derive(pipeline) is not None else "its pipeline has no write stage that runs on findings"

    def gate_send_back(self, run, text):
        """The gates that change nothing: (project, task, the open pull request's URL)."""
        if not isinstance(text, str) or not text.strip():
            raise Refused("text", "sending a run back needs the findings as text")
        self.gate_send_back_run(run)
        project = self.projects.get(run["project"])
        if project is None:
            raise Refused("project", f"{run['project']!r} is not a project of the config")
        task = self.gate_task(project, run["task_ref"], ready=False, state=False)
        phase = None
        if run["plan_id"]:                  # a child of a design workflow runs the workflow's implement pipeline (B14)
            flow = self.store.require_workflow(run["workflow_id"])
            workflow = self.config.workflows.get(flow["kind"])
            phase = next((p for p in workflow.phases if p.name == "implement"), None) if workflow else None
            if phase is None:
                raise Refused("pipeline", f"the workflow of {flow['kind']!r} has no implement phase in the config", task.key)
        if sent_back.derive(self.gate_pipeline(project, task, phase)) is None:
            raise Refused("pipeline", f"{task.key} cannot be sent back: its pipeline makes no pull request or has no write stage that runs on findings", task.key)
        try:
            githost.fetch_origin(project.repo)
        except githost.GitHostError as err:
            raise Refused("fetch", str(err), task.key) from None
        try:
            prs = githost.prs_of_branch(project.repo, run["branch"], self.gh)
        except githost.GitHostError as err:
            raise Refused("pr", f"the pull request could not be read: {err}", task.key) from None
        url = next((p["url"] for p in prs if p.get("state") == "OPEN" and p.get("url")), None)
        if url is None:
            raise Refused("pr", f"{run['branch']} has no open pull request: a send-back pushes to the open one", task.key)
        reason = self.usage_gate(project.author)
        if reason:
            raise Refused("usage", reason, task.key)
        return project, task, url

    def gate_send_back_start(self, run, project, task, url, text, keep_changes, by="owner"):
        """Under `worktree_lock`: a slot, the branch as the new run takes it, then, under `lock` too, the run's row, the owner's action and
        `pr_created` in one transaction. `lock` is not held while git works on the branch. For a child, the workflows' two locks are held over
        `gate_child` and the claim (B14): the owner's actions take `lock`, the move to `rework` at a sibling's end takes `rework_lock`. They are
        taken first, as a revision's dispatch takes `lock` before `worktree_lock`."""
        flows = [self.workflows.lock, self.workflows.rework_lock] if run["plan_id"] else [contextlib.nullcontext()] * 2
        with flows[0], flows[1], self.worktree_lock:
            self.gate_newest(run)                       # a second send-back of the run stops here, before it touches the branch
            self.gate_child(run)
            with self.lock:
                self.gate_slot(project.author)          # a refusal for a slot leaves the branch as it is
            tip, changes = self.gate_branch(project, run, keep_changes)
            try:                         # what the diff is taken against: a default branch the owner merged in is not in it
                base = githost.merge_base(project.repo, f"origin/{project.default_branch}", tip)
            except githost.GitHostError as err:
                raise Refused("fetch", f"the merge base of origin/{project.default_branch} and {run['branch']} was not found: {err}", task.key) from None
            run_id = str(uuid.uuid4())
            # the event that carries the findings (`send_back_of` reads it) says who sent them
            sent = {"action": "send_back", "run": run_id, "text": text, "changes": changes}
            kind, record = act_record(by, sent, "send_back", project.id, task.ref, run["id"])
            trigger = "send_back" if by == "owner" else "assistant"        # the latter counts against max_auto_runs_per_day
            sent = sent | record
            events = [(kind, sent, run["id"]), ("pr_created", {"url": url}, run_id)]
            with self.lock:
                self.gate_slot(project.author)          # again, as a dispatch may have taken the slot, or made a run of this task, while git worked
                self.gate_newest(run)
                self.gate_saved(project, task, run_id, run["workflow_id"], run["plan_id"])
                try:
                    self.store.start_run(run_id, project.id, task.ref, asdict(task), project.author, run["worktree"], run["branch"], base, trigger,
                                         workflow_id=run["workflow_id"], plan_id=run["plan_id"], start_commit=tip, sent_back_from=run["id"], events=events,
                                         reused_worktree=os.path.isdir(run["worktree"]))
                except ActiveRun:
                    raise Refused("claim", f"{task.key} already has an active run", task.key) from None
                self.active[run_id] = Active(project.author, run_id, self.config)
        return self.store.require_run(run_id)

    def gate_branch(self, project, run, keep_changes):
        """The branch as it is, a remote that is ahead fast-forwarded into it (B6, B7): (its tip, the uncommitted paths). Nothing is reset or deleted."""
        branch, worktree = run["branch"], run["worktree"]
        there = os.path.isdir(worktree)
        try:
            elsewhere = next((path for path, on in githost.worktrees(project.repo)
                              if on == branch and path != os.path.realpath(worktree) and os.path.isdir(path)), None)
            if elsewhere:
                raise Refused("branch", f"{branch} is checked out in {elsewhere}: switch that checkout to another branch first")
            if there and githost.current_branch(worktree) != branch:
                raise Refused("branch", f"the worktree {worktree} is not on {branch}: check that branch out there first")
            changes = githost.uncommitted_paths(worktree) if there else []
            if changes and not keep_changes:
                raise Refused("uncommitted", f"the worktree has uncommitted changes: {', '.join(changes)}. Commit or undo them, or send back again and "
                              "hand them to the agent", changes=changes)
            local = githost.find_rev(project.repo, f"refs/heads/{branch}")
            remote = githost.find_rev(project.repo, f"refs/remotes/origin/{branch}")
            if local is None:
                if remote is None:
                    raise Refused("branch", f"the branch {branch} is gone, here and on origin")
                githost.create_branch(project.repo, branch, remote)
                return remote, changes
            if remote is None or githost.is_ancestor(project.repo, remote, local):
                return local, changes
            if not githost.is_ancestor(project.repo, local, remote):
                raise Refused("branch", f"{branch} and origin/{branch} have diverged: merge or rebase one onto the other first")
            githost.fast_forward(project.repo, worktree, branch, local, remote)
            return remote, changes
        except githost.GitHostError as err:
            raise Refused("branch", f"{branch} could not be used: {err}") from None
