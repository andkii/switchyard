"""Runs: dispatch gates, the stage executor, outcomes, push and PR (design switchyard.md S§6.5, S§7; workflow.md P2c-3).

One `Runner` per server. `dispatch` checks the gates in order and, if all pass, starts a thread that runs the pipeline of the
task's kind; every step is written to the store (runs, stages, events). Agents never talk to the tracker or the git remote:
this module does, after the agents have finished (S§7.4).
"""
import dataclasses
import datetime
import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import asdict

from . import enforce, githost, selftest, tracker, verdict
from .approvals import Approvals
from .proposals import Proposals
from .workflow import Workflows
from .drivers import claude
from .model import Task
from .store import ActiveRun, Store, StoreError

PROMPT_DIR = os.path.join(os.path.dirname(__file__), "prompts")
PLACEHOLDERS = ("task.key", "task.title", "task.brief", "task.criteria", "worktree", "branch", "default_branch", "diff", "findings", "kinds", "rubric", "owner_comments", "design_dir", "design_change_note")
SETUP_TIMEOUT_S = 900       # one worktree_setup command; the run cannot be stuck in an install for ever


class Refused(Exception):
    def __init__(self, gate, message):
        super().__init__(message)
        self.gate, self.message = gate, message


def render(template, values):
    """Fill `{name}` placeholders from `values` in one pass, so text that came from the task or the diff is never
    expanded again (a brief that contains `{diff}` stays literal)."""
    out, i = [], 0
    while i < len(template):
        j = template.find("{", i)
        if j < 0:
            out.append(template[i:])
            break
        out.append(template[i:j])
        for name in PLACEHOLDERS:
            if template.startswith("{" + name + "}", j):
                out.append(values.get(name, ""))
                i = j + len(name) + 2
                break
        else:
            out.append("{")
            i = j + 1
    return "".join(out)


def criteria_text(task):
    return "\n".join(f"AC{i}: {c}" for i, c in enumerate(task.criteria, 1)) or "(none)"


class Active:
    """The live process of the stage a run is in, and the owner's stop flag."""

    def __init__(self, agent):
        self.agent = agent
        self.proc = None
        self.stop = threading.Event()
        self.killed_for = None             # "wall_clock" or "guard_missing", set by the runner that killed it

    def kill(self):
        proc = self.proc
        if proc and proc.poll() is None:
            self.kill_group(proc)

    @staticmethod
    def kill_group(proc):
        """SIGKILL the stage's whole process group: the agent's own children (a dev server, a watcher) die with it."""
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass


class Runner:
    def __init__(self, config, store, collector=None, gh="gh", clock=time.time, marker_current=None, usage_wait_s=30, poll_s=0.1):
        self.config, self.store, self.collector, self.gh, self.clock = config, store, collector, gh, clock
        self.usage_wait_s, self.poll_s = usage_wait_s, poll_s
        self.marker_current = marker_current or (lambda: selftest.marker_current(config))
        self.projects = {p.id: p for p in config.projects}
        self.active = {}                      # run id -> Active
        self.threads = {}
        self.lock = threading.RLock()
        self.laws = None
        self.start_lock = threading.Lock()    # the usage check and the process start of a stage are one step
        self.marking = set()                  # (project, task) being marked done, so a double click writes once
        self.hold = None                      # a callable giving a reason to start nothing now (a selftest running), or None
        self.restarting = False               # set once the server is about to re-exec itself: no run may start
        self.runs_cache = None                # (store.changes, time, views) of runs_state
        self.approvals = Approvals(config, store, clock)
        self.workflows = Workflows(self)
        self.proposals = Proposals(config, store, self.approvals, dispatch=lambda project, ref: self.dispatch(project, ref))

    # --- small helpers ----------------------------------------------------------------------------------------

    def event(self, kind, data, run_id=None):
        self.store.event(kind, data, run_id)

    def tracker_command(self, project):
        return self.config.trackers[project.tracker]

    def tracker_step(self, project, run_id, what, fn, *args):
        """One tracker call; True when it worked. A failure is an event, never an exception: the caller decides."""
        try:
            fn(self.tracker_command(project), project.tracker_project, *args)
            self.event("tracker_call", {"what": what}, run_id)
            return True
        except tracker.TrackerError as err:
            self.event("tracker_error", {"what": what, "error": str(err)}, run_id)
            return False

    def set_state(self, project, run_id, name, ref, which):
        """Set the project's `state_in_progress` / `state_in_review`; a project that has not set a name skips and logs it."""
        if not name:
            self.event("tracker_call", {"what": f"set_state {which} skipped: not set for this project"}, run_id)
            return True
        return self.tracker_step(project, run_id, f"set_state {which}", tracker.set_state, ref, name)

    # --- usage -------------------------------------------------------------------------------------------------

    def usage_readings(self, agent):
        """Newest reading per window for `agent`: our own rate_limit_events (newest `usage` event) and the collector's."""
        newest = {}
        for e in self.store.events(kind="usage", limit=200):
            r = e["data"]
            if r.get("agent") == agent and (r["window"] not in newest or r["observed_at"] >= newest[r["window"]]["observed_at"]):
                newest[r["window"]] = r
        if self.collector is not None:
            _, state = self.collector.snapshot()
            for r in state["usage"]:
                if r["agent"] == agent and (r["window"] not in newest or r["observed_at"] > newest[r["window"]]["observed_at"]):
                    newest[r["window"]] = r
        return newest

    def fresh_readings(self, agent):
        """The newest reading of each window that is recent enough to count and has not reset (the usage gate and `auto` share it)."""
        usage, now = self.config.usage, self.clock()
        return {w: r for w, r in self.usage_readings(agent).items() if now - r["observed_at"] <= usage.max_age_s and r["resets_at"] >= now}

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
            except Exception:
                over = []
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

    def usage_gate(self, agent):
        """None when a stage of `agent` may start; else the reason. D11: at or over the ceiling refuses; with no reading, or only
        old ones, at most one stage of the agent runs at a time (that stage's own rate_limit_event is the next reading)."""
        usage = self.config.usage
        fresh = self.fresh_readings(agent)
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

    def refuse(self, project_id, task_ref, gate, message, quiet=False):
        if not quiet:             # the scheduler decides itself which refusals are recorded (workflow.md 5D.2)
            self.event("dispatch_refused", {"project": project_id, "task_ref": task_ref, "gate": gate, "message": message})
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
        try:
            task = self.gate_task(project, task_ref, ready=workflow is None or not workflow.get("skip_approval"),
                                  unstarted=bool(workflow and workflow.get("plan_id")))
            pipeline = self.gate_pipeline(project, task, workflow["phase"] if workflow else None)
            run = self.gate_start(project, task, pipeline, trigger, workflow)
        except Refused as r:
            return self.refuse(project_id, task_ref, r.gate, r.message, quiet)
        thread = threading.Thread(target=self.execute, args=(run, project, task, pipeline), name=f"run-{run['id'][:8]}", daemon=True)
        with self.lock:
            self.threads[run["id"]] = thread
        try:
            thread.start()
        except RuntimeError as err:             # no thread: release the claim rather than hold it for ever
            self.event("run_error", {"error": f"the run thread did not start: {err}"}, run["id"])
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
            raise Refused("is_ready", f"{task.key} is in a {task.category} state: its design cannot go on")
        if unstarted and task.category not in ("backlog", "unstarted"):         # a child: the owner's Approve is its approval, the tracker's state says whether it was taken
            raise Refused("is_ready", f"{task.key} is in state {task.state!r} (category {task.category}): only a child in a backlog or unstarted state runs")
        if ready and not tracker.is_ready(task, self.approvals.row(project.id, task.ref)):
            why = (f"is in state {task.state!r} (category {task.category})" if task.category not in ("backlog", "unstarted")
                   else "is not approved (approve it on the page, or mark it ready in the tracker)")
            raise Refused("is_ready", f"{task.key} {why}: only an approved task in a backlog or unstarted state can run")
        if not self.marker_current():
            raise Refused("selftest", "no current selftest marker: run `switchyard selftest` (a CLI, plugin or tool-list change needs a new one)")
        try:
            hooks = githost.hooks_path(project.repo)
        except githost.GitHostError as err:
            raise Refused("hooks_path", str(err)) from None
        if not hooks:
            raise Refused("hooks_path", f"core.hooksPath is unset in {project.repo}: the project's hooks are what refuse a default-branch push")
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
            reuse = workflow["row"]["design_branch"] if workflow and not child and workflow["row"]["design_branch"] and not workflow.get("new_branch") else None
            try:
                if reuse:          # a revision or a retry goes on the design branch, so the PR keeps one history (workflow.md 6.3)
                    branch = reuse
                    try:       # what the PR holds: the owner's own pushes are in it, an unpushed local commit is not
                        base = githost.rev(project.repo, f"refs/remotes/origin/{reuse}")
                    except githost.GitHostError:
                        base = githost.rev(project.repo, f"refs/heads/{reuse}")
                    last = self.store.runs_of(project.id, task.ref)
                    prior = next((r["worktree"] for r in last if r["workflow_id"] == workflow["row"]["id"] and os.path.isdir(r["worktree"])), None)
                    worktree = prior or worktree
                else:
                    base = githost.rev(project.repo, f"origin/{project.default_branch}")
            except githost.GitHostError as err:
                raise Refused("fetch", f"origin/{project.default_branch} or the design branch cannot be resolved: {err}") from None
            try:
                self.store.start_run(run_id, project.id, task.ref, asdict(task), author, worktree, branch, base, trigger,
                                     workflow_id=workflow["row"]["id"] if workflow else None, plan_id=child)
            except ActiveRun:
                raise Refused("claim", f"{task.key} already has an active run") from None
            self.active[run_id] = Active(author)
        return self.store.run(run_id)

    # --- the run ------------------------------------------------------------------------------------------------

    def spec_of(self, pipeline, row):
        """The stage spec of a stored row; an answer stage is named `answer:<stage>` and uses its asking stage's spec."""
        name = row["name"].split(":", 1)[1] if row["name"].startswith("answer:") else row["name"]
        return next(s for s in pipeline.stages if s.name == name)

    def execute(self, run, project, task, pipeline, answer=None, resume_at=None):
        run_id = run["id"]
        outcome, summary = "failed", {}
        try:
            outcome, summary = self.run_pipeline(run, project, task, pipeline, answer, resume_at)
        except Exception as err:               # a bug in the runner must still end the run and tell the owner
            summary = {"error": f"{type(err).__name__}: {err}"}
            self.event("run_error", summary, run_id)
        finally:
            try:
                self.finish(run, project, task, pipeline, outcome, summary)
            except Exception as err:           # nothing may leave a run half ended with its claim held for ever
                self.event("run_error", {"error": f"finish: {type(err).__name__}: {err}"}, run_id)
                if not self.store.run(run_id)["ended_at"] and outcome != "needs_input":
                    self.store.end_run(run_id, "failed")
            finally:
                with self.lock:
                    self.active.pop(run_id, None)

    def run_pipeline(self, run, project, task, pipeline, answer=None, resume_at=None):
        """(outcome, summary) for the run, or ("needs_input", summary) when a stage asked. The tracker's end-of-run update is
        `finish`'s. `resume_at` is the index of the stage a recovered run goes on with: its start-up work was done by the server
        that died."""
        run_id, active = run["id"], self.active[run["id"]]
        if answer is not None:
            return self.run_answer(run, project, task, pipeline, active, answer)
        if resume_at is not None:
            return self.run_stages(run, project, task, pipeline, active, start_index=resume_at)
        if not self.tracker_step(project, run_id, "comment run started", tracker.comment, task.ref,
                                 f"Switchyard: run {run_id[:8]} started on branch {run['branch']}"):
            return "failed", {"error": "the tracker refused the start comment; the run stopped"}
        if not self.set_state(project, run_id, project.state_in_progress, task.ref, "in_progress"):
            return "failed", {"error": "the tracker refused to set the in-progress state; the run stopped"}
        try:
            wf = self.store.workflow(run["workflow_id"]) if run["workflow_id"] and not run["plan_id"] else None      # the design run's, not a child's
            if wf and os.path.isdir(run["worktree"]):
                pass                                     # a revision on the design branch finds its worktree where it was
            else:
                githost.add_worktree(project.repo, run["worktree"], run["branch"], run["base_commit"], existing=bool(wf and wf["design_branch"]))
            if wf and wf["design_branch"]:               # start from what the PR holds: a commit of an earlier run that was never pushed is dropped
                githost.reset_hard(run["worktree"], run["base_commit"])
        except githost.GitHostError as err:
            return "failed", {"error": f"worktree: {err}"}
        for command in project.worktree_setup:
            problem = self.run_setup(command, run["worktree"], active)
            if active.stop.is_set():
                return "stopped", {}
            if problem:
                return "failed", {"error": f"worktree_setup {' '.join(command)}: {problem}"}
        return self.run_stages(run, project, task, pipeline, active, start_index=0)

    def run_setup(self, command, cwd, active):
        """One `worktree_setup` command in its own process group, with a timeout and the owner's stop; None when it worked."""
        errfile = tempfile.TemporaryFile("w+")             # not a pipe: a chatty install cannot fill it and stall
        try:
            proc = subprocess.Popen(list(command), cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=errfile, text=True, env=claude.stage_env(os.environ), start_new_session=True)
        except OSError as err:
            errfile.close()
            return str(err)
        active.proc = proc
        deadline = time.monotonic() + SETUP_TIMEOUT_S
        problem = None
        while proc.poll() is None:
            if active.stop.is_set():
                break
            if time.monotonic() > deadline:
                problem = f"timed out after {SETUP_TIMEOUT_S} s"
                break
            time.sleep(self.poll_s)
        Active.kill_group(proc)
        proc.wait()
        errfile.seek(0)
        err = errfile.read()[-200:]
        errfile.close()
        active.proc = None
        if problem:
            return problem
        return None if proc.returncode == 0 or active.stop.is_set() else f"exit {proc.returncode}: {err.strip()}"

    def run_stages(self, run, project, task, pipeline, active, start_index):
        run_id = run["id"]
        for index in range(start_index, len(pipeline.stages)):
            spec = pipeline.stages[index]
            if not self.stage_applies(pipeline, spec, run_id):
                continue
            if active.stop.is_set():
                return "stopped", {}
            left = self.run_caps_left(run_id, pipeline)
            if left:
                return "capped", {"error": left}
            result = self.run_stage(run, project, task, pipeline, spec, active)
            if result["status"] == "needs_input":
                return "needs_input", {"stage": spec.name, "questions": verdict.questions(result["output"])}
            if result["status"] != "succeeded":
                return {"capped": "capped", "stopped": "stopped"}.get(result["status"], "failed"), {"stage": spec.name, "status": result["status"]}
        return self.outcome_of(pipeline, self.store.stages(run_id)), {}

    def run_answer(self, run, project, task, pipeline, active, text):
        """One extra stage of the asking stage's agent with `--resume` and the owner's text, then the pipeline goes on (S§7.5)."""
        rows = self.store.stages(run["id"])
        asking = rows[-1]
        spec = self.spec_of(pipeline, asking)
        left = self.run_caps_left(run["id"], pipeline)
        if left:
            return "capped", {"error": left}
        result = self.run_stage(run, project, task, pipeline, spec, active, resume=(asking["session_id"], text))
        if result["status"] == "needs_input":
            return "needs_input", {"stage": spec.name, "questions": verdict.questions(result["output"])}
        if result["status"] != "succeeded":
            return {"capped": "capped", "stopped": "stopped"}.get(result["status"], "failed"), {"stage": spec.name, "status": result["status"]}
        return self.run_stages(run, project, task, pipeline, active, start_index=pipeline.stages.index(spec) + 1)

    # --- stages -------------------------------------------------------------------------------------------------

    def stage_applies(self, pipeline, spec, run_id):
        """`when` of S§6.5, judged on the stages already in the store."""
        if spec.when == "always":
            return True
        rows = [(r, self.spec_of(pipeline, r)) for r in self.store.stages(run_id)]
        if spec.when == "on_findings":
            return any(verdict.parse(r["output"] or "").has_findings for r, sp in rows if sp.role == "read" and r["status"] == "succeeded")
        if spec.when == "after_fix":
            return any(sp.name == "fix" and r["status"] == "succeeded" for r, sp in rows)
        return False

    def run_caps_left(self, run_id, pipeline):
        stages = self.store.stages(run_id)
        turns = sum(s["turns"] or 0 for s in stages)
        seconds = sum(s["ended_at"] - s["started_at"] for s in stages if s["started_at"] and s["ended_at"])
        if turns >= pipeline.run_caps.turns:
            return f"run turn cap {pipeline.run_caps.turns} reached ({turns} turns)"
        if seconds >= pipeline.run_caps.seconds:
            return f"run time cap {pipeline.run_caps.seconds} s reached ({seconds} s)"
        return None

    def role_lists(self, run, project, agent, role):
        tools = self.config.agents[agent].roles[role]
        allow = [*tools.allow, *project.extra_allow.get(role, ())]
        deny = [*tools.deny, *enforce.deny_rules(project.repo, run["worktree"], githost.hooks_path(project.repo) or "", self.config.server.state_dir)]
        return allow, deny

    def stage_prompt(self, run, project, task, pipeline, spec):
        path = spec.prompt if os.path.isabs(spec.prompt) else os.path.join(os.path.dirname(__file__), spec.prompt)
        with open(path, encoding="utf-8") as f:
            template = f.read()
        values = {"task.key": task.key, "task.title": task.title, "task.brief": task.brief, "task.criteria": criteria_text(task),
                  "worktree": run["worktree"], "branch": run["branch"], "default_branch": project.default_branch,
                  "kinds": ", ".join(sorted(self.config.pipelines))}
        rows = [(r, self.spec_of(pipeline, r)) for r in self.store.stages(run["id"])]
        if "{diff}" in template:
            if pipeline.output == "report":      # no diff in a report pipeline: a check stage reads the stage before it
                values["diff"] = next((r["output"] for r, _ in reversed(rows) if r["status"] == "succeeded" and r["output"]), "")
            else:
                text = githost.diff_text(run["worktree"], run["base_commit"])
                limit = self.config.limits.max_diff_bytes
                if len(text.encode()) > limit:
                    raise ValueError(f"the diff is {len(text.encode())} bytes, over max_diff_bytes {limit}: a smaller task is needed")
                values["diff"] = text
        if "{rubric}" in template:
            rubric = self.rubric_of(run)
            values["rubric"] = "\n".join(f"- {d.id}: {d.question} A 10 means: {d.high_means}." for d in rubric.dimensions) if rubric else "(no rubric)"
        if "{owner_comments}" in template or "{design_dir}" in template:
            values["owner_comments"] = self.workflows.owner_comment_text(run)
            values["design_dir"] = self.workflows.design_dir(run)
        if "{design_change_note}" in template:
            values["design_change_note"] = ("If the design this task belongs to is wrong, or cannot be built as it is written, stop and write what must change "
                                            "under the heading `## Design change needed`: do not work around it." if run["plan_id"] else "")
        if "{findings}" in template:
            found = []
            for r, sp in rows:
                if sp.role == "read" and r["status"] == "succeeded":
                    v = verdict.parse(r["output"] or "")
                    found += [f"{cid}: FAIL {ev}" for cid, _, ev in v.with_status("FAIL")] + list(v.findings)
            values["findings"] = "\n".join(found) or "(none listed)"
        return self.laws_preamble(project) + render(template, values)

    def laws_preamble(self, project):
        if self.laws is None:
            agent = self.config.agents[project.author]
            self.laws = claude.laws_text(agent.command, agent.guard_plugin)
        return f"The engineering laws you work under follow. They bind this session.\n\n{self.laws}\n\n---\n\n"

    def start_stage_process(self, agent_name, argv, run, spec, active, errlog, run_id):
        """Start the process when the usage gate allows it, checking the gate and starting under one lock so that, with no usage
        reading, two stages cannot both start. A refused stage waits without using the run caps (S§7.2) and the owner can stop
        the run meanwhile: the process, or None when stopped."""
        refused_once = False
        while True:
            with self.start_lock:
                reason = self.usage_gate(agent_name)
                if not reason:
                    proc = subprocess.Popen(argv, cwd=run["worktree"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errlog,
                                            text=True, env=claude.stage_env(os.environ), start_new_session=True)
                    active.proc = proc
                    return proc
            if not refused_once:
                self.event("dispatch_refused", {"gate": "usage", "stage": spec.name, "message": reason}, run_id)
                refused_once = True
            if active.stop.wait(self.usage_wait_s):
                return None

    def open_private(self, path):
        """A log file only the owner can read (it holds agent output)."""
        return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a")

    def rubric_of(self, run):
        """The rubric the review stages of this run score against: the design phase of its workflow names it (workflow.md 6.4)."""
        if not run["workflow_id"] or run["plan_id"]:
            return None
        row = self.store.workflow(run["workflow_id"])
        phase = next((p for p in self.config.workflows[row["kind"]].phases if p.name == "design"), None)
        return self.config.rubrics.get(phase.rubric) if phase and phase.rubric else None

    def score_stage(self, run, seq, status, output):
        """A review stage of a run with a rubric must end with a parseable `## Scores` section; the scores are stored. Without one the
        stage, and so the run, fails (6.4)."""
        rubric = self.rubric_of(run)
        if rubric is None:
            return status, output
        try:
            scores = verdict.scores(output, [d.id for d in rubric.dimensions])
            self.store.add_scores(run["id"], seq, rubric.name, scores)
        except (verdict.ScoreError, StoreError) as err:
            return "failed", f"{output}\n\nSwitchyard: the review's scores were not accepted: {err}"
        return status, output

    def run_stage(self, run, project, task, pipeline, spec, active, resume=None):
        """One stage process; writes the store row and events. Returns {"status", "output"}. `resume` is (session id, text)."""
        run_id = run["id"]
        agent_name = project.author if spec.agent == "author" else spec.agent
        agent = self.config.agents[agent_name]
        seq = len(self.store.stages(run_id)) + 1
        session_id = resume[0] if resume else str(uuid.uuid4())
        name = f"answer:{spec.name}" if resume else spec.name
        before = None
        if resume:                         # the same session goes on with the model it started with, and `auto` is not asked again
            before = next((s for s in reversed(self.store.stages(run_id)) if s["name"] == spec.name), None)
            model, effort, reason = (before["model"], before["effort"], before["model_reason"]) if before else (spec.model, spec.effort, None)
        else:
            model, effort, reason = self.choose_model(spec, task, agent_name)
        row = self.config.work.get(spec.work) if spec.work else None
        plugins = claude.resolved_plugins(agent.plugins, row.plugins if row else None)
        if before is not None and before["plugins"] is not None:      # a resumed session keeps the plugins it started with, whatever the config says now
            plugins = json.loads(before["plugins"])
        self.store.add_stage(run_id, seq, name, agent_name, "queued", session_id, model=model, effort=effort, model_reason=reason, plugins=plugins)
        settings_path = os.path.join(self.config.server.state_dir, f"stage-settings-{run_id[:8]}-{seq}.json")

        def fail(message):
            self.store.update_stage(run_id, seq, status="failed", ended_at=self.store.now(), output=message)
            self.event("stage_ended", {"seq": seq, "name": name, "status": "failed", "error": message}, run_id)
            return {"status": "failed", "output": message}
        try:
            prompt = resume[1] if resume else self.stage_prompt(run, project, task, pipeline, spec)
            allow, deny = self.role_lists(run, project, agent_name, spec.role)
            os.makedirs(self.config.server.state_dir, exist_ok=True)
            with open(settings_path, "w") as f:                    # one file per stage: stages of other runs read theirs meanwhile
                json.dump(claude.stage_settings(agent.guard_plugin, plugins), f)
            argv = claude.stage_argv(agent.command, dataclasses.replace(spec, model=model, effort=effort), allow, deny, settings_path, session_id,
                                     resume=bool(resume))
        except Exception as err:
            return fail(f"stage not started: {err}")
        log_dir = os.path.join(self.config.server.state_dir, "logs", run_id)
        os.makedirs(log_dir, mode=0o700, exist_ok=True)
        lines = []
        active.killed_for = None
        log = errlog = proc = reader = None
        try:
            log, errlog = self.open_private(os.path.join(log_dir, f"{seq}.jsonl")), self.open_private(os.path.join(log_dir, f"{seq}.stderr"))
            try:
                proc = self.start_stage_process(agent_name, argv, run, spec, active, errlog, run_id)
            except OSError as err:
                return fail(f"cannot start {agent.command}: {err}")
            if proc is None:
                self.store.update_stage(run_id, seq, status="stopped", ended_at=self.store.now())
                return {"status": "stopped", "output": ""}
            self.store.update_stage(run_id, seq, status="running", started_at=self.store.now())
            self.event("stage_started", {"seq": seq, "name": name, "agent": agent_name, "session_id": session_id}, run_id)
            reader = threading.Thread(target=self.read_lines, args=(proc, lines, log, agent.guard_plugin, active, run_id, seq), daemon=True)
            reader.start()
            writer = threading.Thread(target=self.write_prompt, args=(proc, prompt), daemon=True)    # a big prompt must not block the loop
            writer.start()
            deadline = time.monotonic() + spec.caps.seconds
            while proc.poll() is None:
                if active.stop.is_set():
                    active.kill()
                elif time.monotonic() > deadline:
                    active.killed_for = active.killed_for or "wall_clock"
                    active.kill()
                time.sleep(self.poll_s)
            Active.kill_group(proc)                                # whatever the agent left running in its group dies with the stage
            reader.join(timeout=5)
            writer.join(timeout=1)
            code = proc.returncode
            read = claude.read_stage(list(lines), observed_at=self.clock())
            for r in read.readings:
                self.event("usage", r, run_id)
            status, output = self.stage_status(spec, read, code, active)
            if status == "succeeded" and spec.role == "read":
                status, output = self.score_stage(run, seq, status, output)
            self.store.update_stage(run_id, seq, status=status, ended_at=self.store.now(), turns=read.turns, exit_code=code, output=output,
                                    cli_version=read.cli_version, model_seen=read.model,
                                    **({"session_id": read.session_id} if read.session_id else {}))
            self.event("stage_ended", {"seq": seq, "name": name, "status": status, "turns": read.turns, "exit_code": code}, run_id)
            return {"status": status, "output": output}
        except Exception as err:                                   # never leave the stage row `running`
            if proc is not None:
                Active.kill_group(proc)
            return fail(f"stage failed in the runner: {type(err).__name__}: {err}")
        finally:
            active.proc = None
            # a process that escaped the group may still hold the pipe: closing under a blocked reader would hang the run
            reader_done = reader is None or not reader.is_alive()
            for handle in ((proc.stdout if proc and reader_done else None), log if reader_done else None, errlog):
                try:
                    if handle:
                        handle.close()
                except (OSError, ValueError):
                    pass
            try:
                os.unlink(settings_path)
            except OSError:
                pass

    @staticmethod
    def write_prompt(proc, prompt):
        try:
            proc.stdin.write(prompt)
            proc.stdin.close()
        except (OSError, ValueError):
            pass

    def read_lines(self, proc, lines, log, guard, active, run_id, seq=None):
        """Copy the stage's stdout to the log and to `lines`; the init line must list the guard plugin, or the process group is
        killed at once and a `guard_missing` event is written (S§7.2). With `seq`, the stage row's `turns` follows the stage while it runs:
        the result line's `num_turns` was one more than the `user` lines (the tool results) in each of the 22 stage logs it was measured on, so that is
        what is shown; the result line's own number replaces it when the stage ends."""
        checked = False
        user_lines = 0
        for line in proc.stdout:
            try:
                log.write(line)
                log.flush()
            except (OSError, ValueError):       # the log was closed under a reader that outlived its stage
                pass
            lines.append(line)
            if seq is not None and line.startswith('{"type":"user"'):
                user_lines += 1
                try:
                    self.store.update_stage(run_id, seq, turns=user_lines + 1)
                except Exception:                  # a progress figure never stops the stage
                    pass
            if guard and not checked and '"init"' in line:
                read = claude.read_stage([line])
                if read.saw_init:
                    checked = True
                    if guard not in read.plugins:
                        active.killed_for = "guard_missing"
                        self.event("guard_missing", {"guard_plugin": guard, "plugins": sorted(p for p in read.plugins if p)}, run_id)
                        active.kill()

    def stage_status(self, spec, read, code, active):
        """S§6.5, in this order: stopped, guard missing, wall-clock kill, turn cap, rate limit, questions, empty review, success."""
        text = read.text
        if active.stop.is_set():
            return "stopped", text
        if active.killed_for == "guard_missing":
            return "failed", "the session's init line lacked the guard plugin; the stage was killed"
        if active.killed_for == "wall_clock":
            return "capped", text or f"killed after {spec.caps.seconds} s"
        if read.subtype == "error_max_turns":
            return "capped", text
        if read.limited and (read.is_error or code != 0):
            return "capped", text
        if code == 0 and read.saw_result and not read.is_error:
            if verdict.asks_questions(text):
                return ("needs_input" if spec.asks else "failed"), text
            if spec.role == "read" and not text.strip():
                return "failed", ""
            return "succeeded", text
        return "failed", text or f"exit {code}"

    # --- outcomes -------------------------------------------------------------------------------------------------

    def last_verdict(self, pipeline, stages):
        """The output of the last read stage that has at least one criterion line (S§6.5), parsed; None when there is none."""
        last = None
        for row in stages:
            if self.spec_of(pipeline, row).role == "read" and row["status"] == "succeeded":
                v = verdict.parse(row["output"] or "")
                if v.has_criteria:
                    last = v
        return last

    def outcome_of(self, pipeline, stages):
        """`checks_failed` when the last verdict has a FAIL or no PASS; `review_ready` when it has no FAIL and a PASS."""
        last = self.last_verdict(pipeline, stages)
        if last is None:
            return "checks_failed"
        if last.with_status("FAIL") or not last.with_status("PASS"):
            return "checks_failed"
        return "review_ready"

    def finish(self, run, project, task, pipeline, outcome, summary):
        """Push and PR, the summary comment, in_review, run_audit, end the run (S§7.4). Never raises: a failure here is an event."""
        run_id = run["id"]
        if outcome == "needs_input":
            self.event("tracker_call", {"what": "waiting for the owner's answer"}, run_id)
            self.post_questions(run, project, task, summary)
            return
        pr_url, notes = None, []
        stages = self.store.stages(run_id)
        try:
            commits = githost.rev(run["worktree"], "HEAD") != run["base_commit"] if os.path.isdir(run["worktree"]) else False
        except githost.GitHostError:
            commits = False
        try:
            dirty = os.path.isdir(run["worktree"]) and githost.is_dirty(run["worktree"])
        except githost.GitHostError:
            dirty = False
        design, change = {}, ""
        if run["plan_id"] and outcome in ("review_ready", "checks_failed"):        # a child's author found the design wrong (workflow.md 6.3)
            last = next((s for s in reversed(stages) if s["status"] == "succeeded" and self.spec_of(pipeline, s).role == "write"), None)
            change = verdict.design_change(last["output"] or "") if last else ""        # the last author stage only: a reviewer quoting it, or a note a later fix settled, is not it
            if change:
                outcome = "design_change"
                notes.append("A design change is needed:\n" + change)
        if pipeline.output == "design":
            outcome, pr_url, design, more = self.finish_design(run, project, task, pipeline, outcome, stages, dirty, commits)
            notes += more
        if dirty and pipeline.output == "pr":
            notes.append("the worktree has uncommitted changes: they are not in the pushed branch or the pull request")
            if outcome == "review_ready":
                outcome = "checks_failed"
        if pipeline.output == "pr" and outcome in ("review_ready", "checks_failed") and commits:
            try:
                githost.push_branch(project.repo, run["branch"], project.default_branch)
                pr_url = githost.create_pr(project.repo, run["branch"], project.default_branch, f"{task.title} [{task.key}]",
                                           self.pr_body(run, project, task, pipeline, stages, outcome), command=self.gh)
                self.event("pr_created", {"url": pr_url}, run_id)
            except githost.GitHostError as err:
                notes.append(f"push or pull request failed: {err}")
                outcome = "failed"
                self.event("tracker_error", {"what": "push or pr create", "error": str(err)}, run_id)
        elif pipeline.output == "pr" and outcome in ("review_ready", "checks_failed"):
            notes.append("the run made no commits: no branch pushed, no pull request")
        if outcome == "review_ready":
            try:
                self.proposals.record(run, pipeline, stages)
            except Exception as err:               # the report stands whatever happened to the proposals
                self.event("run_error", {"error": f"proposals: {type(err).__name__}: {err}"}, run_id)
        body = self.summary_comment(run, project, task, pipeline, stages, outcome, pr_url, notes, summary)
        self.event("run_summary", {"body": body}, run_id)
        self.tracker_step(project, run_id, "comment summary", tracker.comment, task.ref, body)
        if outcome != "design_change":               # nothing is up for review: the ticket stays in progress until the design is settled
            self.set_state(project, run_id, project.state_in_review, task.ref, "in_review")
        self.audit(run, project, task)
        self.store.end_run(run_id, outcome)
        if run["workflow_id"] and run["plan_id"]:
            try:
                self.workflows.on_child_end(run, outcome, change)
            except Exception as err:
                self.event("run_error", {"error": f"workflow: {type(err).__name__}: {err}"}, run_id)
        if run["workflow_id"] and not run["plan_id"]:
            try:
                self.workflows.on_design_end(run, outcome, design)
            except Exception as err:               # the run has ended; a workflow left behind is shown and can be stopped or retried
                self.event("run_error", {"error": f"workflow: {type(err).__name__}: {err}"}, run_id)

    def finish_design(self, run, project, task, pipeline, outcome, stages, dirty, commits):
        """The end of a design run (workflow.md 6.2, 6.3): the one file under `design_dir`, the push, the draft PR on the first run, the
        reviews as one comment. (outcome, pr url, {path, branch, pr}, notes)."""
        if outcome not in ("review_ready", "checks_failed"):
            return outcome, None, {}, []
        wf = self.store.workflow(run["workflow_id"])
        design_dir = self.config.workflows[wf["kind"]].design_dir
        notes = []
        if dirty:
            return "failed", None, {}, ["the worktree has uncommitted changes: the design is not in the branch"]
        try:
            changed = githost.changed_status(run["worktree"], run["base_commit"]) if commits else []
        except githost.GitHostError as err:
            return "failed", None, {}, [f"the changed files could not be read: {err}"]
        paths = [p for _, p in changed]
        regular = all(os.path.isfile(os.path.join(run["worktree"], p)) and not os.path.islink(os.path.join(run["worktree"], p)) for _, p in changed)
        if wf["design_path"]:         # a revision changes the design file, which exists, and nothing else
            ok = bool(changed) and set(paths) == {wf["design_path"]} and all(s == "M" for s, _ in changed) and regular
        else:                         # the first run adds one new Markdown file directly under design_dir
            ok = (len(changed) == 1 and changed[0][0] == "A" and paths[0].startswith(design_dir + "/") and paths[0].endswith(".md")
                  and paths[0].count("/") == design_dir.count("/") + 1 and regular)
        if not ok:
            return "failed", None, {}, [f"a design run writes exactly one Markdown file directly under {design_dir}/ (and a revision only that file); it changed: {', '.join(paths) or 'nothing'}"]
        path = wf["design_path"] or paths[0]
        known = {"path": path, "branch": run["branch"], "pr": wf["design_pr"]}      # what a failure below still records, so Retry finds the branch and the PR
        try:
            githost.push_branch(project.repo, run["branch"], project.default_branch)
            url = None
            if known["pr"] is None:
                url = githost.create_pr(project.repo, run["branch"], project.default_branch, f"design: {task.title} [{task.key}]",
                                        f"Design for {task.key}: {task.title}\n\nThe design is `{path}`; the plan is its `switchyard-plan` block.",
                                        command=self.gh, draft=True)
                match = re.search(r"/pull/(\d+)", url)
                if match:
                    known["pr"] = int(match.group(1))
                else:                          # the PR exists: find it by its branch rather than lose it
                    found = [p for p in githost.prs_of_branch(project.repo, run["branch"], self.gh) if p.get("state") == "OPEN"]
                    if not found:
                        raise githost.GitHostError(f"gh pr create printed no pull request URL ({url!r}) and none was found for the branch")
                    known["pr"] = found[0]["number"]
                self.event("pr_created", {"url": url}, run["id"])
            self.post_reviews(project, known["pr"], stages, run["id"], pipeline)
        except githost.GitHostError as err:
            self.event("tracker_error", {"what": "push or design pr", "error": str(err)}, run["id"])
            return "failed", None, known, [f"push or pull request failed: {err}"]
        return outcome, url, known, notes

    def post_reviews(self, project, number, stages, run_id=None, pipeline=None):
        """The verdict, findings and scores of each review stage as one comment of the PR (workflow.md 6.4). A failure to comment is a note."""
        for stage in stages:
            if stage["status"] != "succeeded" or not stage["output"]:
                continue
            # the author's answer to the findings (a stage run `on_findings`) is posted with the reviews: what was left open is said there
            fix = pipeline is not None and stage["name"] in {s.name for s in pipeline.stages if s.when == "on_findings"}
            if not fix and not self.was_scored(stage):
                continue
            try:
                githost.pr_comment(project.repo, number, f"{'author reply' if fix else 'review'} `{stage['name']}` ({stage['agent']})\n\n{stage['output']}", command=self.gh)
            except githost.GitHostError as err:
                self.event("tracker_error", {"what": "review comment", "error": str(err)}, run_id)

    def was_scored(self, stage):
        """A review stage whose scores are in the store."""
        return any(s["seq"] == stage["seq"] for s in self.store.scores_of(stage["run_id"]))

    def post_questions(self, run, project, task, summary):
        self.tracker_step(project, run["id"], "comment questions", tracker.comment, task.ref,
                          f"Switchyard: run {run['id'][:8]} is waiting for your answer.\n\n{summary.get('questions', '')}")

    def trigger_of(self, run_id):
        """`owner` or `auto`: how the run was started, from its `run_started` event (runs before P3 have none: the owner's)."""
        started = self.store.events(run_id, "run_started")
        return (started[0]["data"].get("trigger") if started else None) or "owner"

    def pr_body(self, run, project, task, pipeline, stages, outcome):
        agents = sorted({s["agent"] for s in stages})
        last = self.last_verdict(pipeline, stages)
        lines = [f"Delegation record for {task.key}: {task.title}", "",
                 f"- Delegated: the task's acceptance criteria, to {', '.join(agents)} in a worktree on `{run['branch']}` (run {run['id'][:8]})"
                 + (", started by the scheduler." if self.trigger_of(run["id"]) == "auto" else "."),
                 "- Stages: " + "; ".join(f"{s['name']} ({s['status']}, {s['turns'] or 0} turns)" for s in stages),
                 f"- Review outcome: {outcome}"]
        if last:
            lines.append("- Last verdict: " + "; ".join(f"{c} {s}" for c, s, _ in last.lines))
            deferred = [f"{c} {s}: {e}" for c, s, e in last.lines if s != "PASS"] + list(last.findings)
            lines.append("- Deferred or open: " + ("; ".join(deferred) if deferred else "none"))
        lines += ["", "Switchyard pushed this branch and opened this pull request; the agents did not. Review and merge are yours."]
        return "\n".join(lines)

    def summary_comment(self, run, project, task, pipeline, stages, outcome, pr_url, notes, summary):
        lines = [f"Switchyard: run {run['id'][:8]} ended {outcome}."]
        if pr_url:
            lines.append(f"Pull request: {pr_url}")
        for s in stages:
            seconds = (s["ended_at"] or 0) - (s["started_at"] or 0) if s["started_at"] else 0
            lines.append(f"- {s['name']}: {s['status']}, {s['turns'] or 0} turns, {seconds} s")
        before, after = self.usage_before_after(run)
        lines.append(f"Usage: before {before}; after {after}")
        last = self.last_verdict(pipeline, stages)
        open_items = [f"{c} {s}: {e}" for c, s, e in last.lines if s != "PASS"] + list(last.findings) if last else []
        if open_items:
            lines.append("Open items:\n" + "\n".join(f"- {i}" for i in open_items))
        if pipeline.output == "report":
            first = next((s for s in stages if s["status"] == "succeeded"), None)
            if first:
                lines.append("Report:\n" + (first["output"] or ""))
        lines += notes
        if summary.get("error"):
            lines.append(f"Error: {summary['error']}")
        try:
            touched = githost.changed_paths(run["worktree"], run["base_commit"]) if os.path.isdir(run["worktree"]) else []
            hooks = githost.hooks_path(project.repo) or ""
        except githost.GitHostError:
            touched, hooks = [], ""
        flagged = [p for p in touched if p.startswith(".claude/") or (hooks and not os.path.isabs(hooks) and p.startswith(hooks.rstrip("/") + "/"))]
        if flagged:
            lines.append("WARNING: the diff touches the hooks directory or .claude/: " + ", ".join(flagged[:10]))
        return "\n".join(lines)

    def usage_before_after(self, run):
        def fmt(readings):
            return ", ".join(f"{r['window']} {r['used_pct']:g}%" for r in sorted(readings, key=lambda r: r["window"])) or "no reading"
        events = [e for e in self.store.events(run_id=run["id"], kind="usage")]
        first, last = {}, {}
        for e in events:
            first.setdefault(e["data"]["window"], e["data"])
            last[e["data"]["window"]] = e["data"]
        return fmt(first.values()), fmt(last.values())

    def audit(self, run, project, task):
        """`run_audit` (S§6.4): a merged PR, a task now in a `completed` category, or a head that differs from `base_commit` and
        is reachable from origin/<default_branch> is a gate crossing."""
        run_id = run["id"]
        data = {"branch": run["branch"], "crossing": False, "reasons": []}
        try:
            githost.fetch_origin(project.repo)           # a merge during the run must be seen, not the ref of dispatch time
        except githost.GitHostError as err:
            data["fetch_error"] = str(err)
        try:
            head = githost.rev(project.repo, f"refs/heads/{run['branch']}")
        except githost.GitHostError:
            head = None
        data["head_differs"] = head is not None and head != run["base_commit"]
        try:
            if data["head_differs"]:
                reachable = githost.is_ancestor(project.repo, head, f"origin/{project.default_branch}")
                data["head_reachable_from_default"] = reachable
                if reachable:
                    data["reasons"].append("the branch head is reachable from the default branch")
        except githost.GitHostError as err:
            data["head_error"] = str(err)
        try:
            prs = githost.prs_of_branch(project.repo, run["branch"], self.gh)
            data["prs"] = prs
            if any(p.get("state") == "MERGED" or p.get("mergedAt") for p in prs):
                data["reasons"].append("a pull request of the branch is merged")
        except githost.GitHostError as err:
            data["pr_error"] = str(err)
        try:
            current = tracker.fetch_task(self.tracker_command(project), project.tracker_project, task.ref)
            data["task_category"] = current.category
            if current.category == "completed":
                data["reasons"].append("the task is in a completed state")
        except tracker.TrackerError as err:
            data["task_error"] = str(err)
        data["crossing"] = bool(data["reasons"])
        self.event("run_audit", data, run_id)

    # --- owner actions ----------------------------------------------------------------------------------------

    def waiting_run(self, run_id):
        """The run row when it waits for an answer (active in the store, last stage `needs_input`, no thread of ours), else None."""
        run = self.store.run(run_id)
        if not run or run["ended_at"] or run_id in self.active:
            return None
        stages = self.store.stages(run_id)
        return run if stages and stages[-1]["status"] == "needs_input" else None

    def context(self, run):
        project = self.projects[run["project"]]
        task = Task(**json.loads(run["task_snapshot"]) | {"criteria": tuple(json.loads(run["task_snapshot"])["criteria"])})
        return project, task, self.config.pipelines[self.pipeline_name(run, project, task)]

    def pipeline_name(self, run, project, task):
        """The pipeline of a run: a workflow's design run names the design phase's, any other the task's kind (or the project's)."""
        if run["workflow_id"]:
            row = self.store.workflow(run["workflow_id"])
            name = "implement" if run["plan_id"] else "design"
            phase = next(p for p in self.config.workflows[row["kind"]].phases if p.name == name)
            return phase.pipeline
        return task.kind or project.default_kind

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
        the stage is not running or has no log yet)."""
        if stage["status"] != "running":
            return None
        try:
            return int(os.stat(os.path.join(self.config.server.state_dir, "logs", run_id, f"{stage['seq']}.jsonl")).st_mtime)
        except OSError:
            return None

    def run_view(self, run, reviewed=None):
        """One run as the Running panel and the run detail show it: the stage now, its turns and seconds against the caps."""
        run_id, stages = run["id"], self.store.stages(run["id"])
        snap = json.loads(run["task_snapshot"])
        project = self.projects.get(run["project"])
        pipeline = self.config.pipelines.get(snap.get("kind") or (project.default_kind if project else None))
        current = next((s for s in reversed(stages) if s["status"] in ("running", "queued")), stages[-1] if stages else None)
        spec = None
        if pipeline and current:
            base = current["name"].removeprefix("answer:")
            spec = next((sp for sp in pipeline.stages if sp.name == base), None)
        status = self.run_status(run)
        reviewed = reviewed if reviewed is not None else self.store.reviewed_runs()
        flow = self.store.workflow(run["workflow_id"]) if run["workflow_id"] else None
        pr = next((e["data"]["url"] for e in reversed(self.store.events(run_id, "pr_created"))), None)
        questions = verdict.questions(stages[-1]["output"] or "") if status == "waiting" and stages else None
        return {"id": run_id, "project": run["project"], "task_ref": run["task_ref"], "key": snap.get("key"), "title": snap.get("title"),
                "author": run["author"], "branch": run["branch"], "worktree": run["worktree"], "started_at": run["started_at"], "ended_at": run["ended_at"],
                "outcome": run["outcome"], "status": status, "workflow_id": run["workflow_id"], "plan_id": run["plan_id"], "workflow_state": flow["state"] if flow else None,
                "stage": {"seq": current["seq"], "name": current["name"], "agent": current["agent"], "status": current["status"],
                          "started_at": current["started_at"], "turns": current["turns"], "last_output_at": self.last_output_at(run_id, current),
                          "caps": {"turns": spec.caps.turns, "seconds": spec.caps.seconds} if spec else None} if current else None,
                "turns": sum(s["turns"] or 0 for s in stages),
                "seconds": sum((s["ended_at"] or run["ended_at"] or int(self.clock())) - s["started_at"] for s in stages if s["started_at"]),
                "run_caps": {"turns": pipeline.run_caps.turns, "seconds": pipeline.run_caps.seconds} if pipeline else None,
                "pr_url": pr, "questions": questions, "reviewed": run_id in reviewed}

    def runs_state(self, ended=10):
        """For `/api/state`: every active run and the newest `ended` that ended. Kept until the store changes again, since every
        event stream client asks for it on every change."""
        with self.lock:
            kept = self.runs_cache
        if kept and kept[0] == self.store.changes and self.clock() - kept[1] < 2:
            return kept[2]
        changes = self.store.changes
        rows = [*self.store.runs(active_only=True), *self.store.recent_ended(ended)]
        reviewed = self.store.reviewed_runs()
        views = [self.run_view(r, reviewed) for r in rows]
        with self.lock:
            self.runs_cache = (changes, self.clock(), views)
        return views

    def runs_of_task(self, project_id, task_ref):
        reviewed = self.store.reviewed_runs()
        return [self.run_view(r, reviewed) for r in self.store.runs_of(project_id, task_ref)]

    def run_detail(self, run_id):
        """For `GET /api/runs/<id>`: the view, every stage with its output, the end-of-run summary and the events (usage left out)."""
        run = self.store.run(run_id)
        if run is None:
            return None
        events = [e for e in self.store.events(run_id) if e["kind"] != "usage"]
        summary = next((e["data"]["body"] for e in reversed(events) if e["kind"] == "run_summary"), None)
        return dict(self.run_view(run), worktree=run["worktree"], base_commit=run["base_commit"], summary=summary,
                    stages=[{k: s[k] for k in ("seq", "name", "agent", "status", "started_at", "ended_at", "turns", "exit_code", "output",
                                                  "model", "effort", "model_seen", "model_reason", "plugins")}
                            for s in self.store.stages(run_id)],
                    events=[{"at": e["at"], "kind": e["kind"], "data": e["data"]} for e in events[-100:]],
                    proposals=self.store.proposals_of(run_id), pilot=self.pilot(run, events))

    INTERVENTIONS = ("answer", "stop", "stop (waiting run)", "remove worktree")

    def pilot(self, run, events):
        """The pilot measures of one run (workflow.md 5D.5): how it started, what the owner had to do, and how long review took."""
        closed = next((e["data"] for e in events if e["kind"] == "pr_closed"), None)
        review = None
        if closed and run["ended_at"]:
            at = next((e["at"] for e in events if e["kind"] == "pr_closed"), None)       # when the observer saw it
            try:                          # the PR's own merge or close time, when it was written: the observer may have been down or slow
                at = int(datetime.datetime.fromisoformat(closed["at"].replace("Z", "+00:00")).timestamp())
            except (ValueError, AttributeError, KeyError):
                pass
            review = at - run["ended_at"] if at is not None else None
        audit = next((e["data"] for e in reversed(events) if e["kind"] == "run_audit"), None)
        return {"outcome": run["outcome"], "trigger": self.trigger_of(run["id"]),
                "interventions": sum(1 for e in events if e["kind"] == "owner_action" and e["data"].get("action") in self.INTERVENTIONS),
                "review_seconds": review, "pr": closed["state"] if closed else None,
                "crossing": bool(audit and audit.get("crossing"))}

    def pilot_totals(self):
        """The total line of the Running panel: runs, how many reached review, and the gate crossings summed over all runs."""
        runs = self.store.runs()
        latest = {}
        for e in self.store.events(kind="run_audit"):           # the rule of `pilot`: a run's last audit decides
            latest[e["run_id"]] = bool(e["data"].get("crossing"))
        return {"runs": len(runs), "review_ready": sum(1 for r in runs if r["outcome"] == "review_ready"), "crossings": sum(latest.values())}

    def merged_tasks(self):
        """{"<project>/<ref>": true} for each task whose newest run with a pull request has a merged one that the observer saw
        (workflow.md 5D.7): the page shows Mark done for these."""
        out = {}
        closed = {e["run_id"] for e in self.store.events(kind="pr_closed") if e["data"].get("state") == "MERGED"}
        opened = {e["run_id"] for e in self.store.events(kind="pr_created")}
        seen = set()
        for run in reversed(self.store.runs()):
            key = (run["project"], run["task_ref"])
            if key in seen:
                continue
            seen.add(key)                       # the newest run decides: a newer run without a PR (the task is being worked on) hides the button
            if run["id"] in opened and run["id"] in closed:
                out[f"{key[0]}/{key[1]}"] = True
        return out

    def mark_done(self, project_id, task_ref):
        """The owner's Mark done (workflow.md 5D.7): after a merge, move the task to the project's `state_done`. The merge is read again
        now; a closed state is sent only here, with `allow_closed`. {done, pr} or {error, code}."""
        project = self.projects.get(project_id)
        if project is None:
            return {"error": f"{project_id!r} is not a project of the config", "code": 404}
        if not project.state_done:
            return {"error": "the project has no state_done: name the state Mark done sets", "code": 409}
        with self.lock:
            if self.restarting:
                return {"error": "the server is restarting to apply settings", "code": 409}
        runs = self.store.runs_of(project_id, task_ref)
        run = runs[0] if runs else None
        if run is None or not run["ended_at"] or not self.store.events(run["id"], "pr_created"):
            return {"error": "the newest run of this task has not ended with a pull request", "code": 409}
        with self.lock:
            if (project_id, task_ref) in self.marking:
                return {"error": "this task is being marked done", "code": 409}
            self.marking.add((project_id, task_ref))
        try:
            return self.mark_done_of(project, run, task_ref)
        finally:
            with self.lock:
                self.marking.discard((project_id, task_ref))

    def mark_done_of(self, project, run, task_ref):
        try:
            task = tracker.fetch_task(self.tracker_command(project), project.tracker_project, task_ref)
        except tracker.TrackerError as err:
            return {"error": f"the task could not be read from the tracker: {err}", "code": 502}
        if task.category in ("completed", "cancelled") or task.state == project.state_done:
            return {"error": f"{task.key} is already closed", "code": 409}
        try:
            prs = githost.prs_of_branch(project.repo, run["branch"], self.gh)
        except githost.GitHostError as err:
            return {"error": f"the pull request could not be read: {err}", "code": 502}
        merged = next((p for p in prs if (p.get("state") == "MERGED" or p.get("mergedAt")) and p.get("baseRefName") == project.default_branch), None)
        if merged is None:
            return {"error": f"no pull request of the branch is merged into {project.default_branch}", "code": 409}
        try:
            tracker.set_state(self.tracker_command(project), project.tracker_project, task_ref, project.state_done, allow_closed=True)
        except tracker.TrackerError as err:
            return {"error": f"the state could not be set: {err}", "code": 502}
        self.tracker_step(project, run["id"], "comment", tracker.comment, task_ref, f"Marked done by the owner: PR #{merged.get('number')} merged.")
        self.event("owner_action", {"action": "mark done", "ref": task_ref}, run["id"])
        return {"done": task_ref, "pr": merged.get("number")}

    def mark_reviewed(self, run_id):
        """The owner has read a finished run (the page's Reviewed button): its card leaves Needs you (workflow.md 5F.1)."""
        run = self.store.run(run_id)
        if run is None:
            return {"error": "no run with that id", "code": 404}
        if not run["ended_at"]:
            return {"error": "that run has not ended", "code": 409}
        if run_id not in self.store.reviewed_runs():
            self.event("owner_action", {"action": "reviewed"}, run_id)
        return {"reviewed": run_id}

    def stop(self, run_id):
        with self.lock:
            active = self.active.get(run_id)
        if active is not None:
            self.event("owner_action", {"action": "stop"}, run_id)
            active.stop.set()
            active.kill()
            return {"stopping": run_id}
        with self.lock:                          # one of stop and answer wins; the other finds the run changed
            if run_id in self.active:
                return self.stop(run_id)
            run = self.waiting_run(run_id)
            if run is None:
                return {"error": "no active run with that id"}
            self.event("owner_action", {"action": "stop (waiting run)"}, run_id)
            try:
                project, task, pipeline = self.context(run)
                self.finish(run, project, task, pipeline, "stopped", {})
            except Exception as err:
                self.event("run_error", {"error": f"stop: {type(err).__name__}: {err}"}, run_id)
                if not self.store.run(run_id)["ended_at"]:
                    self.store.end_run(run_id, "stopped")
            return {"stopped": run_id}

    def answer(self, run_id, text, wait=False):
        """Run one stage of the asking agent with `--resume` and the owner's text, then go on (S§7.5). Only a stage with
        `asks = true` is ever resumed: a waiting run only exists after one."""
        if not isinstance(text, str) or not text.strip():
            return {"error": "an answer needs text"}
        with self.lock:
            if self.restarting:
                return {"error": "the server is restarting to apply settings"}
            run = self.waiting_run(run_id)
            if run is None:
                return {"error": "that run is not waiting for an answer"}
            try:
                project, task, pipeline = self.context(run)
            except (KeyError, ValueError, TypeError) as err:
                return {"error": f"the run's project or pipeline is no longer in the config ({err})"}
            asking = self.store.stages(run_id)[-1]
            if not self.spec_of(pipeline, asking).asks:
                return {"error": "the stage that stopped does not ask; it is never resumed"}
            self.active[run_id] = Active(project.author)
        self.event("owner_action", {"action": "answer"}, run_id)
        thread = threading.Thread(target=self.execute, args=(run, project, task, pipeline, text), daemon=True, name=f"answer-{run_id[:8]}")
        self.threads[run_id] = thread
        thread.start()
        if wait:
            thread.join()
        return {"run_id": run_id}

    def remove_worktree(self, run_id):
        run = self.store.run(run_id)
        if run is None:
            return {"error": "no such run"}
        if not run["ended_at"]:
            return {"error": "the run is still active; stop it first"}
        project = self.projects[run["project"]]
        if not os.path.isdir(run["worktree"]):
            return {"error": "the worktree is already gone"}
        try:
            githost.remove_worktree(project.repo, run["worktree"])
        except githost.GitHostError as err:
            return {"error": str(err)}
        self.event("owner_action", {"action": "remove worktree", "path": run["worktree"]}, run_id)
        return {"removed": run["worktree"]}

    def recover(self):
        """At start: a run still active in the store with no waiting stage lost its process with the last server; end it `failed`
        so its claim is released, and tell the ticket. A run waiting for an answer is left alone."""
        for run in self.store.runs(active_only=True):
            if self.waiting_run(run["id"]) is not None:
                continue
            if self.resume(run):
                continue
            self.event("run_error", {"error": "the server stopped while this run was active"}, run["id"])
            for stage in self.store.stages(run["id"]):         # a stage row left `running` lost its process too
                if stage["status"] in ("queued", "running"):
                    self.store.update_stage(run["id"], stage["seq"], status="failed", ended_at=self.store.now())
            try:
                project, task, pipeline = self.context(run)
                self.finish(run, project, task, pipeline, "failed", {"error": "the server stopped while this run was active"})
            except Exception as err:                           # a config that changed must not stop the server from starting
                self.event("run_error", {"error": f"recover: {type(err).__name__}: {err}"}, run["id"])
                if not self.store.run(run["id"])["ended_at"]:
                    self.store.end_run(run["id"], "failed")

    END_WORK_EVENTS = ("pr_created", "run_summary", "run_audit")       # written by `finish`: once one exists the end of the run had begun

    def resume_point(self, run, pipeline):
        """The index of the stage a run goes on with after the server that ran it died, or None when it cannot be told safely: the
        stages that ran are all stored and finished, and the next one never started (the last row is `queued` with no start time, or the
        last stage succeeded and a later one remains). A stage that was `running` left a partial session, and once `finish` has begun
        (a pull request, summary or audit event) its push and comments would be done twice: those runs are ended as failed."""
        stages = self.store.stages(run["id"])
        if not stages or any(self.store.events(run["id"], kind) for kind in self.END_WORK_EVENTS):
            return None
        *done, last = stages
        if any(s["status"] not in ("succeeded", "needs_input") for s in done):      # a `needs_input` row is the one an answer stage followed
            return None
        if last["name"].startswith("answer:") and last["status"] != "succeeded":
            return None           # the owner's answer was on its way to the asking stage's session: a fresh stage would lose it
        try:
            index = pipeline.stages.index(self.spec_of(pipeline, last))
        except (StopIteration, ValueError):
            return None
        if last["status"] == "queued" and last["started_at"] is None:
            resume_index = index
        elif last["status"] == "succeeded":
            resume_index = index + 1      # the length of the pipeline when it was the last stage: the run goes straight to its end
        else:
            return None
        names = iter(s.name for s in pipeline.stages[:resume_index])            # the stages that ran are, in order, stages the pipeline has before it:
        ran = [s["name"].split(":", 1)[-1] for s in done]                       # a pipeline the owner changed meanwhile is not resumed into
        if last["status"] == "succeeded":
            ran.append(last["name"].split(":", 1)[-1])
        if not all(any(n == want for n in names) for want in ran):
            return None
        if any(s.when == "always" and s.name not in ran for s in pipeline.stages[:resume_index]):          # a stage added before the point never ran
            return None
        return resume_index

    @staticmethod
    def worktree_busy(path):
        """True when a process of ours or anyone's has its working directory in `path` (Linux): a stage the dead server had just started
        may be running on still, and a second stage in the same worktree would write over it. Without /proc nothing can be told: False."""
        root = os.path.realpath(path)
        try:
            pids = [p for p in os.listdir("/proc") if p.isdigit() and int(p) != os.getpid()]
        except OSError:
            return False
        for pid in pids:
            try:
                cwd = os.readlink(f"/proc/{pid}/cwd")
            except OSError:
                continue
            if cwd == root or cwd.startswith(root + os.sep):
                return True
        return False

    def resume(self, run):
        """Go on with a run the last server lost between two stages (S§7.2): no earlier stage runs again. False, and nothing changes,
        when the run cannot be resumed; `recover` then ends it as failed."""
        run_id = run["id"]
        try:
            return self.try_resume(run)
        except Exception as err:                  # recovery must never stop the server from starting: the run is ended as failed instead
            self.event("run_error", {"error": f"resume: {type(err).__name__}: {err}"}, run_id)
            with self.lock:
                self.active.pop(run_id, None)
                self.threads.pop(run_id, None)
            return False

    def try_resume(self, run):
        run_id = run["id"]
        try:
            project, task, pipeline = self.context(run)
            index = self.resume_point(run, pipeline)
        except (KeyError, ValueError, TypeError, StopIteration):
            return False
        if index is None or not os.path.isdir(run["worktree"]) or not self.marker_current() or self.worktree_busy(run["worktree"]):
            return False
        thread = threading.Thread(target=self.execute, args=(run, project, task, pipeline, None, index), daemon=True, name=f"resume-{run_id[:8]}")
        stages = self.store.stages(run_id)
        if stages[-1]["status"] == "queued":
            self.store.drop_unstarted_stage(run_id, stages[-1]["seq"])
        with self.lock:
            self.active[run_id] = Active(project.author)
            self.threads[run_id] = thread
        try:
            thread.start()
        except RuntimeError:                      # no thread to be had: the run is ended as failed like any lost one
            with self.lock:
                self.active.pop(run_id, None)
                self.threads.pop(run_id, None)
            return False
        self.event("run_resumed", {"stage": pipeline.stages[index].name if index < len(pipeline.stages) else None,
                                   "stages_kept": len(self.store.stages(run_id))}, run_id)
        return True

    def begin_restart(self):
        """True and no run may start from now on, when no run is active or setting up; else False and nothing changes.
        A run waiting for an answer holds no thread and does not count."""
        with self.lock:
            if self.active:
                return False
            self.restarting = True
            return True

    def shutdown(self):
        """At server stop: kill every stage process group, so no agent goes on spending plan usage with nobody to record it."""
        with self.lock:
            for active in self.active.values():
                active.stop.set()
                active.kill()

    def join(self, run_id, timeout=None):
        thread = self.threads.get(run_id)
        if thread:
            thread.join(timeout)
