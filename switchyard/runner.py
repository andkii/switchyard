"""Runs: dispatch gates, the stage executor, outcomes, push and PR (design switchyard.md S§6.5, S§7; workflow.md P2c-3).

One `Runner` per server. `dispatch` checks the gates in order and, if all pass, starts a thread that runs the pipeline of the
task's kind; every step is written to the store (runs, stages, events). Agents never talk to the tracker or the git remote:
this module does, after the agents have finished (S§7.4).
"""
import json
import os
import signal
import subprocess
import threading
import time
import uuid
from dataclasses import asdict

from . import enforce, githost, selftest, tracker, verdict
from .drivers import claude
from .model import Task
from .store import ActiveRun, Store

PROMPT_DIR = os.path.join(os.path.dirname(__file__), "prompts")
PLACEHOLDERS = ("task.key", "task.title", "task.brief", "task.criteria", "worktree", "branch", "default_branch", "diff", "findings")
TERMINAL = ("succeeded", "capped", "failed", "stopped")
GATES = ("is_ready", "selftest", "hooks_path", "pipeline", "criteria", "fetch", "usage", "concurrency", "claim")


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
        self.settings_path = os.path.join(config.server.state_dir, "stage-settings.json")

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
        for e in self.store.events(kind="usage"):
            r = e["data"]
            if r.get("agent") == agent and (r["window"] not in newest or r["observed_at"] >= newest[r["window"]]["observed_at"]):
                newest[r["window"]] = r
        if self.collector is not None:
            _, state = self.collector.state()
            for r in state["usage"]:
                if r["agent"] == agent and (r["window"] not in newest or r["observed_at"] > newest[r["window"]]["observed_at"]):
                    newest[r["window"]] = r
        return newest

    def usage_gate(self, agent):
        """None when a stage of `agent` may start; else the reason. D11: at or over the ceiling refuses; with no reading, or only
        old ones, at most one stage of the agent runs at a time (that stage's own rate_limit_event is the next reading)."""
        usage, now = self.config.usage, self.clock()
        readings = self.usage_readings(agent)
        fresh = {w: r for w, r in readings.items() if now - r["observed_at"] <= usage.max_age_s}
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

    def refuse(self, project_id, task_ref, gate, message):
        self.event("dispatch_refused", {"project": project_id, "task_ref": task_ref, "gate": gate, "message": message})
        return {"refused": gate, "message": message}

    def dispatch(self, project_id, task_ref, wait=False):
        """Gates in order (workflow.md P2c adjustments), then a run in its own thread. {"run_id"} or {"refused", "message"}."""
        project = self.projects.get(project_id)
        if project is None:
            return {"refused": "project", "message": f"{project_id!r} is not a project of the config"}
        try:
            task = self.gate_task(project, task_ref)
            pipeline = self.gate_pipeline(project, task)
            run = self.gate_start(project, task, pipeline)
        except Refused as r:
            return self.refuse(project_id, task_ref, r.gate, r.message)
        thread = threading.Thread(target=self.execute, args=(run, project, task, pipeline), name=f"run-{run['id'][:8]}", daemon=True)
        with self.lock:
            self.threads[run["id"]] = thread
        thread.start()
        if wait:
            thread.join()
        return {"run_id": run["id"]}

    def gate_task(self, project, task_ref):
        try:
            task = tracker.fetch_task(self.tracker_command(project), project.tracker_project, task_ref)
        except tracker.TrackerError as err:
            raise Refused("is_ready", f"the task could not be read from the tracker: {err}") from None
        if not tracker.is_ready(task):
            why = "is not marked plan_approved" if not task.plan_approved else f"is in state {task.state!r} (category {task.category})"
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

    def gate_pipeline(self, project, task):
        kind = task.kind or project.default_kind
        pipeline = self.config.pipelines.get(kind)
        if pipeline is None:
            raise Refused("pipeline", f"the task's kind {kind!r} names no pipeline (configured: {', '.join(sorted(self.config.pipelines)) or 'none'})")
        if not task.criteria:
            raise Refused("criteria", f"{task.key} has no acceptance criteria: nothing to check the work against")
        return pipeline

    def gate_start(self, project, task, pipeline):
        try:
            githost.fetch_origin(project.repo)
        except githost.GitHostError as err:
            raise Refused("fetch", str(err)) from None
        author = project.author
        reason = self.usage_gate(author)
        if reason:
            raise Refused("usage", reason)
        with self.lock:
            active = [r for r in self.store.runs(active_only=True) if r["id"] in self.active]
            if len(active) >= self.config.limits.max_parallel:
                raise Refused("concurrency", f"{len(active)} runs are active (max_parallel {self.config.limits.max_parallel})")
            per_agent = self.config.limits.max_parallel_per_agent.get(author)
            if per_agent is not None and sum(1 for r in active if r["author"] == author) >= per_agent:
                raise Refused("concurrency", f"{author} already has {per_agent} active runs (max_parallel_per_agent)")
            run_id = str(uuid.uuid4())
            branch = project.branch.format(key=task.key, run8=run_id[:8])
            worktree = os.path.join(project.repo, project.worktree_dir, f"run-{task.key}-{run_id[:8]}")
            try:
                base = githost.rev(project.repo, f"origin/{project.default_branch}")
            except githost.GitHostError as err:
                raise Refused("fetch", f"origin/{project.default_branch} cannot be resolved: {err}") from None
            try:
                self.store.start_run(run_id, project.id, task.ref, asdict(task), author, worktree, branch, base)
            except ActiveRun:
                raise Refused("claim", f"{task.key} already has an active run") from None
            self.active[run_id] = Active(author)
        return self.store.run(run_id)

    # --- the run ------------------------------------------------------------------------------------------------

    def spec_of(self, pipeline, row):
        """The stage spec of a stored row; an answer stage is named `answer:<stage>` and uses its asking stage's spec."""
        name = row["name"].split(":", 1)[1] if row["name"].startswith("answer:") else row["name"]
        return next(s for s in pipeline.stages if s.name == name)

    def execute(self, run, project, task, pipeline, answer=None):
        run_id = run["id"]
        outcome, summary = "failed", {}
        try:
            outcome, summary = self.run_pipeline(run, project, task, pipeline, answer)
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

    def run_pipeline(self, run, project, task, pipeline, answer=None):
        """(outcome, summary) for the run, or ("needs_input", summary) when a stage asked. The tracker's end-of-run update is
        `finish`'s."""
        run_id, active = run["id"], self.active[run["id"]]
        if answer is not None:
            return self.run_answer(run, project, task, pipeline, active, answer)
        if not self.tracker_step(project, run_id, "comment run started", tracker.comment, task.ref,
                                 f"Switchyard: run {run_id[:8]} started on branch {run['branch']}"):
            return "failed", {"error": "the tracker refused the start comment; the run stopped"}
        if not self.set_state(project, run_id, project.state_in_progress, task.ref, "in_progress"):
            return "failed", {"error": "the tracker refused to set the in-progress state; the run stopped"}
        try:
            githost.add_worktree(project.repo, run["worktree"], run["branch"], run["base_commit"])
        except githost.GitHostError as err:
            return "failed", {"error": f"worktree: {err}"}
        for command in project.worktree_setup:
            proc = subprocess.run(list(command), cwd=run["worktree"], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                  env=claude.stage_env(os.environ))
            if proc.returncode != 0:
                return "failed", {"error": f"worktree_setup {' '.join(command)}: exit {proc.returncode}: {proc.stderr.strip()[-200:]}"}
        return self.run_stages(run, project, task, pipeline, active, start_index=0)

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
        deny = [*tools.deny, *enforce.deny_rules(project.repo, run["worktree"], githost.hooks_path(project.repo) or "")]
        return allow, deny

    def stage_prompt(self, run, project, task, pipeline, spec):
        path = spec.prompt if os.path.isabs(spec.prompt) else os.path.join(os.path.dirname(__file__), spec.prompt)
        with open(path, encoding="utf-8") as f:
            template = f.read()
        values = {"task.key": task.key, "task.title": task.title, "task.brief": task.brief, "task.criteria": criteria_text(task),
                  "worktree": run["worktree"], "branch": run["branch"], "default_branch": project.default_branch}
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

    def wait_for_usage(self, agent, run_id, spec, active):
        """A refused stage waits without using the run caps (S§7.2); the owner can stop the run meanwhile. True when it may start."""
        reason = self.usage_gate(agent)
        if not reason:
            return True
        self.event("dispatch_refused", {"gate": "usage", "stage": spec.name, "message": reason}, run_id)
        while self.usage_gate(agent):
            if active.stop.wait(self.usage_wait_s):
                return False
        return True

    def run_stage(self, run, project, task, pipeline, spec, active, resume=None):
        """One stage process; writes the store row and events. Returns {"status", "output"}. `resume` is (session id, text)."""
        run_id = run["id"]
        agent_name = project.author if spec.agent == "author" else spec.agent
        agent = self.config.agents[agent_name]
        seq = len(self.store.stages(run_id)) + 1
        session_id = resume[0] if resume else str(uuid.uuid4())
        name = f"answer:{spec.name}" if resume else spec.name
        self.store.add_stage(run_id, seq, name, agent_name, "queued", session_id)

        def fail(message):
            self.store.update_stage(run_id, seq, status="failed", ended_at=self.store.now(), output=message)
            self.event("stage_ended", {"seq": seq, "name": name, "status": "failed", "error": message}, run_id)
            return {"status": "failed", "output": message}
        try:
            if not self.wait_for_usage(agent_name, run_id, spec, active):
                self.store.update_stage(run_id, seq, status="stopped", ended_at=self.store.now())
                return {"status": "stopped", "output": ""}
            prompt = resume[1] if resume else self.stage_prompt(run, project, task, pipeline, spec)
            allow, deny = self.role_lists(run, project, agent_name, spec.role)
            os.makedirs(os.path.dirname(self.settings_path), exist_ok=True)
            with open(self.settings_path, "w") as f:
                json.dump(claude.stage_settings(agent.guard_plugin, agent.plugins), f)
            argv = claude.stage_argv(agent.command, spec, allow, deny, self.settings_path, session_id, resume=bool(resume))
        except Exception as err:
            return fail(f"stage not started: {err}")
        self.store.update_stage(run_id, seq, status="running", started_at=self.store.now())
        self.event("stage_started", {"seq": seq, "name": name, "agent": agent_name, "session_id": session_id}, run_id)
        log_dir = os.path.join(self.config.server.state_dir, "logs", run_id)
        os.makedirs(log_dir, exist_ok=True)
        lines = []
        active.killed_for = None
        with open(os.path.join(log_dir, f"{seq}.jsonl"), "a") as log, open(os.path.join(log_dir, f"{seq}.stderr"), "a") as errlog:
            try:
                proc = subprocess.Popen(argv, cwd=run["worktree"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errlog,
                                        text=True, env=claude.stage_env(os.environ), start_new_session=True)
            except OSError as err:
                return fail(f"cannot start {agent.command}: {err}")
            active.proc = proc
            try:
                proc.stdin.write(prompt)
                proc.stdin.close()
            except OSError:
                pass
            reader = threading.Thread(target=self.read_lines, args=(proc, lines, log, agent.guard_plugin, active, run_id), daemon=True)
            reader.start()
            deadline = time.monotonic() + spec.caps.seconds
            while proc.poll() is None:
                if active.stop.is_set():
                    active.kill()
                elif time.monotonic() > deadline:
                    active.killed_for = active.killed_for or "wall_clock"
                    active.kill()
                time.sleep(self.poll_s)
            reader.join(timeout=5)
            proc.stdout.close()
        code = proc.returncode
        read = claude.read_stage(lines, observed_at=self.clock())
        for r in read.readings:
            self.event("usage", r, run_id)
        status, output = self.stage_status(spec, read, code, active)
        self.store.update_stage(run_id, seq, status=status, ended_at=self.store.now(), turns=read.turns, exit_code=code, output=output,
                                cli_version=read.cli_version, **({"session_id": read.session_id} if read.session_id else {}))
        self.event("stage_ended", {"seq": seq, "name": name, "status": status, "turns": read.turns, "exit_code": code}, run_id)
        active.proc = None
        return {"status": status, "output": output}

    def read_lines(self, proc, lines, log, guard, active, run_id):
        """Copy the stage's stdout to the log and to `lines`; the init line must list the guard plugin, or the process group is
        killed at once and a `guard_missing` event is written (S§7.2)."""
        checked = False
        for line in proc.stdout:
            log.write(line)
            log.flush()
            lines.append(line)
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
        if pipeline.output == "pr" and outcome in ("review_ready", "checks_failed") and commits:
            try:
                githost.push_branch(project.repo, run["branch"], project.default_branch)
                pr_url = githost.create_pr(project.repo, run["branch"], project.default_branch, f"{task.title} [{task.key}]",
                                           self.pr_body(run, project, task, pipeline, stages, outcome), command=self.gh)
            except githost.GitHostError as err:
                notes.append(f"push or pull request failed: {err}")
                outcome = "failed"
                self.event("tracker_error", {"what": "push or pr create", "error": str(err)}, run_id)
        elif pipeline.output == "pr" and outcome in ("review_ready", "checks_failed"):
            notes.append("the run made no commits: no branch pushed, no pull request")
        body = self.summary_comment(run, project, task, pipeline, stages, outcome, pr_url, notes, summary)
        self.tracker_step(project, run_id, "comment summary", tracker.comment, task.ref, body)
        self.set_state(project, run_id, project.state_in_review, task.ref, "in_review")
        self.audit(run, project, task)
        self.store.end_run(run_id, outcome)

    def post_questions(self, run, project, task, summary):
        self.tracker_step(project, run["id"], "comment questions", tracker.comment, task.ref,
                          f"Switchyard: run {run['id'][:8]} is waiting for your answer.\n\n{summary.get('questions', '')}")

    def pr_body(self, run, project, task, pipeline, stages, outcome):
        agents = sorted({s["agent"] for s in stages})
        last = self.last_verdict(pipeline, stages)
        lines = [f"Delegation record for {task.key}: {task.title}", "",
                 f"- Delegated: the task's acceptance criteria, to {', '.join(agents)} in a worktree on `{run['branch']}` (run {run['id'][:8]}).",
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
        return project, task, self.config.pipelines[task.kind or project.default_kind]

    def stop(self, run_id):
        with self.lock:
            active = self.active.get(run_id)
        if active is not None:
            self.event("owner_action", {"action": "stop"}, run_id)
            active.stop.set()
            active.kill()
            return {"stopping": run_id}
        run = self.waiting_run(run_id)
        if run is None:
            return {"error": "no active run with that id"}
        self.event("owner_action", {"action": "stop (waiting run)"}, run_id)
        project, task, pipeline = self.context(run)
        self.finish(run, project, task, pipeline, "stopped", {})
        return {"stopped": run_id}

    def answer(self, run_id, text, wait=False):
        """Run one stage of the asking agent with `--resume` and the owner's text, then go on (S§7.5). Only a stage with
        `asks = true` is ever resumed: a waiting run only exists after one."""
        if not isinstance(text, str) or not text.strip():
            return {"error": "an answer needs text"}
        with self.lock:
            run = self.waiting_run(run_id)
            if run is None:
                return {"error": "that run is not waiting for an answer"}
            project, task, pipeline = self.context(run)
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
            project, task, pipeline = self.context(run)
            self.event("run_error", {"error": "the server stopped while this run was active"}, run["id"])
            self.finish(run, project, task, pipeline, "failed", {"error": "the server stopped while this run was active"})

    def join(self, run_id, timeout=None):
        thread = self.threads.get(run_id)
        if thread:
            thread.join(timeout)
