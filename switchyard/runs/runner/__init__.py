"""Runs: dispatch gates, the stage executor, outcomes, push and PR (design switchyard.md S§6.5, S§7; workflow.md P2c-3).

One `Runner` per server. `dispatch` checks the gates in order and, if all pass, starts a thread that runs the pipeline of the
task's kind; every step is written to the store (runs, stages, events). Agents never talk to the tracker or the git remote:
this module does, after the agents have finished (S§7.4).
"""
import dataclasses
import json
import os
import shlex
import subprocess
import threading
import time
import uuid

from ...core import credentials, enforce, logs
from ...integrations import githost, tracker
from ...agents import selftest
from .. import verdict
from ..approvals import Approvals
from ..proposals import Proposals
from ..workflow import Workflows
from ...agents.drivers import claude
from ...core.model import Task
from . import sent_back
from .finish import Finishing
from .gates import Gates
from .owner import OwnerActions
from .process import run_argv
from .recovery import CONTINUE_PROMPT, CUT_OFFS_MAX, LIMIT_MARGIN_S, LIMITED, LIMITED_PROMPT, Recovery
from .testing import Testing, did_not_pass
from .views import RunViews
from .types import Active, Refused, process_start  # noqa: F401  (Active and Refused are used by tests and callers as runner.Active)
from ..store import StoreError
from ...core.paths import PACKAGE_DIR, PROMPT_DIR

PLACEHOLDERS = ("task.key", "task.title", "task.brief", "task.criteria", "worktree", "branch", "default_branch", "diff", "commits", "findings", "kinds", "rubric", "owner_comments", "design_dir", "design_change_note", "test_output")
SETUP_STEPS = ("start_comment", "state_in_progress", "worktree", "worktree_setup")      # in order; `setup_<name>` is the method of each
SETUP_TIMEOUT_S = 900       # one worktree_setup command; the run cannot be stuck in an install for ever
LEFT = "left"               # what a stage and its run "end" with when the server stops while the stage waits at the usage gate: nothing is written, the next start goes on (never stored)
CUT = "cut_off"             # what a stage the usage limit cut off "ends" with: the run goes on to continue it (its row is `failed`)
LOG = logs.logger("runner")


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


def tool_name(entry):
    """A tool list entry as a stage prompt shows it: a shell rule as the command it matches (`:*` is Claude Code's other way to write a trailing ` *`)."""
    match = enforce.BASH.match(entry.strip())
    if not match or match.group(1) is None:
        return f"`{entry}`"
    command = match.group(1)
    return f"`{command[:-2] + ' *' if command.endswith(':*') else command}`"


def tools_text(allow, deny):
    """What a stage may run and what is refused, said from the lists its process gets, so that it does not spend turns on calls that are denied.
    File reads, `Grep` and the read-only commands need no allow rule inside the working directory, and the allow lists of Claude Code's settings files add to
    `--allowedTools` (code.claude.com/docs/en/permissions, "Read-only commands"; code.claude.com/docs/en/settings), so the text does not call those refused."""
    allow, deny = list(dict.fromkeys(allow)), list(dict.fromkeys(deny))
    commands = [e for e in allow if e.startswith("Bash")]
    lines = ["## Your tools", "This is the tool list this stage runs with. Nobody can approve a permission prompt: a call that would need one is refused.",
             f"- Tools: {', '.join(tool_name(e) for e in allow if e not in commands) or 'none'}",
             f"- Shell commands: {', '.join(map(tool_name, commands)) or 'none'}"]
    if commands:
        lines.append("  In a command, `*` stands for any text; a command without one runs only as written.")
    if deny:
        lines.append(f"- Denied, whatever else says: {', '.join(map(tool_name, deny))}")
    lines.append("Do not count on any other tool or shell command: it is refused unless Claude Code needs no approval for it or a Claude Code settings file "
                 "allows it. Inside the working directory, no approval is needed to read files, to use `Grep`, or for the read-only commands (`ls`, `cat`, "
                 "`echo`, `pwd`, `head`, `tail`, `grep`, `find`, `wc`, `which`, `diff`, `stat`, `du`, `cd` and read-only `git`). "
                 "This stage is given no general shell and no interpreter (`python3`, `node`, `sh`): do not try to run code another way.")
    names = {e.strip().split("(")[0] for e in allow}          # `Edit(src/**)` is `Edit` too
    edit = [f"`{t}`" for t in ("Edit", "Write") if t in names and t not in deny]
    if edit:
        lines.append(f"Change files with {' and '.join(edit)}, not with a shell command (`cat >`, `sed`).")
    return "\n".join(lines) + "\n\n---\n\n"


def criteria_text(task):
    return "\n".join(f"AC{i}: {c}" for i, c in enumerate(task.criteria, 1)) or "(none)"


class Runner(Gates, Finishing, RunViews, OwnerActions, Recovery, Testing):
    def __init__(self, config, store, collector=None, gh="gh", clock=time.time, marker_current=None, usage_wait_s=30, poll_s=0.1):
        self.pins = threading.local()
        self.config, self.store, self.collector, self.gh, self.clock = config, store, collector, gh, clock
        self.usage_wait_s, self.poll_s = usage_wait_s, poll_s
        self.marker_current = marker_current or (lambda: selftest.marker_current(self.config))
        self.projects = {p.id: p for p in config.projects}
        self.active = {}                      # run id -> Active
        self.threads = {}
        self.lock = threading.RLock()
        self.worktree_lock = threading.Lock() # one send-back or worktree removal at a time, held across git; taken before `lock`, never while holding it
        self.laws = {}                        # (command, guard plugin) of an author agent -> the laws its plugin gives
        self.start_lock = threading.Lock()    # the usage check and the process start of a stage are one step
        self.marking = set()                  # (project, task) being marked done, so a double click writes once
        self.hold = None                      # a callable giving a reason to start nothing now (a selftest running), or None
        self.restarting = False               # set once the server is about to re-exec itself: no run may start
        self.runs_cache = None                # (store.changes, time, views, the pull request lists they show) of runs_state
        self.approvals = Approvals(config, store, clock)
        self.workflows = Workflows(self)
        self.proposals = Proposals(config, store, self.approvals, dispatch=lambda project, ref: self.dispatch(project, ref))

    # --- a saved config -----------------------------------------------------------------------------------------

    def reconfigure(self, config, saved=None):
        """Take a saved config (S§6.1). A run that is going reads on in the one it started with (`pinned`). With `saved`, the whole saved config,
        `stranded_waiting` of it is asked again under the lock that runs are claimed under, so that no claim lands between the question and the
        swap: the reason, and then nothing is taken."""
        with self.lock:
            why = None if saved is None else self.stranded_waiting(saved)
            if why:
                return why
            self.projects = {p.id: p for p in config.projects}
            self.config = config
        self.approvals.reconfigure(config)
        self.proposals.reconfigure(config)
        self.runs_cache = None
        self.store.changed()
        return None

    def stranded_waiting(self, saved):
        """Why a run that waits for an answer, or is going and may come to wait for one, could not be answered with the config `saved`, or
        None: its project, pipeline or asking stage is gone."""
        for run in self.store.runs(active_only=True):
            active = self.active.get(run["id"])
            if active is not None:
                why = self.stranded_going(run, active.config, saved)
                if why:
                    return why
                continue
            if self.waiting_run(run["id"]) is None:
                continue
            why = self.stranded(run, saved)
            if why:
                return why
            try:
                asks = self.spec_of(self.context(run, saved)[2], self.store.stages(run["id"])[-1]).asks
            except (LookupError, TypeError, ValueError, StopIteration):
                asks = False
            if not asks:            # `answer` would refuse it
                return (f"run {run['id'][:8]} waits for an answer, but the stage that asked is not in the saved config, or no longer asks: "
                        "answer or stop it first")
        return None

    def stranded_claim(self, run):
        """Asked under `lock`, where a run is claimed or taken up again. The thread reads the config it began with (`one_config`), and a save may
        have swapped it since `stranded_waiting` looked: why a question the run asks could then not be answered, else None."""
        held = getattr(self.pins, "held", None)
        if held is None or held[0] is self._config:
            return None
        return self.stranded_going(run, held[0], self._config)

    def stranded_going(self, run, own, saved):
        """`stranded_waiting` for a run with a thread: it reads on in its own config (`own`), but a question it asks is answered with the newest,
        so each stage of its pipeline that may ask has to be in `saved`."""
        try:
            asks = {s.name for s in self.context(run, own)[2].stages if s.asks}
        except (LookupError, TypeError, ValueError, StopIteration) as err:          # its own config cannot name its pipeline: nothing to compare
            LOG.warn(f"the pipeline of a going run is not known: {type(err).__name__}: {err}", run=run["id"])
            return None
        if not asks:
            return None
        try:
            kept = {s.name for s in self.context(run, saved)[2].stages if s.asks}
        except (LookupError, TypeError, ValueError, StopIteration):
            kept = set()
        if asks <= kept:
            return None
        return (f"run {run['id'][:8]} is going and may ask a question that could not be answered with the saved config (its project, pipeline "
                "or asking stage is gone): wait for it or stop it first")

    # --- small helpers ----------------------------------------------------------------------------------------

    def event(self, kind, data, run_id=None, *, task=None):
        self.store.event(kind, data, run_id, task=task)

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


    # --- the run ------------------------------------------------------------------------------------------------

    def spec_of(self, pipeline, row):
        """The stage spec of a stored row; an answer stage is named `answer:<stage>` and uses its asking stage's spec."""
        name = row["name"].split(":", 1)[1] if row["name"].startswith("answer:") else row["name"]
        return next(s for s in pipeline.stages if s.name == name)

    def execute(self, run, project, task, pipeline, ending=None):
        """The thread of a run, for a start, an answer and a restart alike (docs/designs/durable-runs.md R2): `advance` until it says how the
        run ends, then `finish`. Where the run is comes from its stored row, not from arguments. `ending` is the (outcome, summary) of a run
        that had begun to end. A run LEFT at the usage gate by the server's stop does not end: the thread ends without `finish`. The thread reads
        the config the run was claimed with, whatever is saved meanwhile (S§6.1)."""
        held = self.active.get(run["id"])
        with self.pinned(held.config if held else None):
            self.execute_pinned(run, project, task, pipeline, ending)

    def execute_pinned(self, run, project, task, pipeline, ending):
        run_id = run["id"]
        outcome, summary = "failed", {}
        try:
            if ending is not None:             # a run that had begun to end: it goes on with its end, no stage runs
                outcome, summary = ending
            else:
                active, ended = self.active[run_id], None
                while ended is None:
                    ended = self.advance(run, project, task, pipeline, active)
                outcome, summary = ended
        except Exception as err:               # a bug in the runner must still end the run and tell the owner
            summary = {"error": f"{type(err).__name__}: {err}"}
            self.store.failure("run_error", summary, run_id)
        finally:
            try:
                if outcome not in ("needs_input", LEFT):
                    self.store.set_position(run_id, "finishing", pending=(outcome, summary))
            except Exception as err:           # the position is a record; a run that cannot be recorded still ends
                self.store.failure("run_error", {"error": f"position: {type(err).__name__}: {err}"}, run_id)
            try:
                if outcome != LEFT:
                    self.finish(run, project, task, pipeline, outcome, summary)
            except Exception as err:           # nothing may leave a run half ended with its claim held for ever
                self.store.failure("run_error", {"error": f"finish: {type(err).__name__}: {err}"}, run_id)
                if not self.store.require_run(run_id)["ended_at"] and outcome != "needs_input":
                    self.store.end_run(run_id, "failed")
            finally:
                with self.lock:
                    self.active.pop(run_id, None)

    def advance(self, run, project, task, pipeline, active):
        """The next unit of work of a run, read from what the run stored (docs/designs/durable-runs.md R2): the first setup step with no record, the
        owner's answer waiting for its stage, or the stage at the stored position (one that does not apply is passed). None while the run has more to
        do, else the (outcome, summary) it ends with, which is ("needs_input", summary) when a stage asked. The tracker's end-of-run update is
        `finish`'s."""
        run_id = run["id"]
        row = self.store.require_run(run_id)
        if row["phase"] == "setup":
            step = next((name for name in SETUP_STEPS if not self.store.step_done(run_id, name)), None)
            if step is None:
                self.store.set_position(run_id, "stages", 0)
                return None
            stopped = getattr(self, "setup_" + step)(run, project, task, active)
            if stopped:
                return stopped
            self.store.done_step(run_id, step)
            return None
        if row["pending_answer"] is not None:
            return self.answer_unit(run, project, task, pipeline, active, row["pending_answer"])
        due = self.tests_due(run_id, project, pipeline)           # the tests of a write stage that has ended, before anything else is done (docs/designs/test-step.md 4.1)
        if due is not None:
            return self.run_tests(run, project, pipeline, due, active)
        index = row["next_stage"]
        if index >= len(pipeline.stages):
            outcome, unverified = self.outcome_of(pipeline, self.store.stages(run_id)), self.tests_unverified(run_id, project, pipeline)
            if outcome == "review_ready" and unverified:           # a green review is not a pass when the project's own tests did not pass (docs/designs/test-step.md T5)
                return "checks_failed", {"tests": unverified["status"]}
            return outcome, {}
        spec = pipeline.stages[index]
        if not self.stage_applies(pipeline, spec, run_id, project):
            self.store.set_position(run_id, "stages", index + 1)              # a stage that does not apply is passed, and the position says so
            return None
        if active.stop.is_set():
            return "stopped", {}
        left = self.run_caps_left(run_id, pipeline)
        if left:
            return "capped", {"error": left}
        return self.after_stage(spec, self.run_stage(run, project, task, pipeline, spec, active))

    @staticmethod
    def after_stage(spec, result):
        """None when the run goes on (the stage succeeded, or was cut off and is continued), else the (outcome, summary) the run ends, waits or is left with."""
        if result["status"] == CUT:
            return None
        if result["status"] == LEFT:
            return LEFT, {}
        if result["status"] == "needs_input":
            return "needs_input", {"stage": spec.name, "questions": verdict.questions(result["output"])}
        if result["status"] != "succeeded":
            return {"capped": "capped", "stopped": "stopped"}.get(result["status"], "failed"), {"stage": spec.name, "status": result["status"]}
        return None

    # The setup steps of a run (docs/designs/durable-runs.md R4): each returns None when it worked, or the (outcome, summary) the run ends with.
    # A server that dies in the middle of the setup goes on at the first step with no record.

    def setup_start_comment(self, run, project, task, active):
        """At-most-once (Q2): the comment adds nothing the run row does not say, so a repeat after a restart does not post it again."""
        run_id = run["id"]
        if self.store.begin_step(run_id, "start_comment"):
            return None
        if not self.tracker_step(project, run_id, "comment run started", tracker.comment, task.ref,
                                 f"Switchyard: run {run_id[:8]} started on branch {run['branch']}"):
            return "failed", {"error": "the tracker refused the start comment; the run stopped"}
        return None

    def setup_state_in_progress(self, run, project, task, active):
        if not self.set_state(project, run["id"], project.state_in_progress, task.ref, "in_progress"):
            return "failed", {"error": "the tracker refused to set the in-progress state; the run stopped"}
        return None

    def setup_worktree(self, run, project, task, active):
        """The worktree on the run's branch. A directory that is already there is the one an earlier start of this step made (or a design
        revision's, which finds its worktree where it was): it is used, not made again."""
        try:
            wf = self.store.workflow(run["workflow_id"]) if run["workflow_id"] and not run["plan_id"] else None      # the design run's, not a child's
            if not os.path.isdir(run["worktree"]):
                again = bool(run["sent_back_from"])      # a removed worktree is made again on the branch as it is (docs/designs/send-back.md B6)
                # git refuses a path or a branch that it still lists for a directory that is gone: `gate_branch` let those through, so the add is forced
                listed = again and any(path == os.path.realpath(run["worktree"]) or on == run["branch"] and not os.path.isdir(path)
                                       for path, on in githost.worktrees(project.repo))
                githost.add_worktree(project.repo, run["worktree"], run["branch"], run["base_commit"],
                                     existing=again or bool(wf and wf["design_branch"]), force=listed)
            if wf and wf["design_branch"]:               # start from what the PR holds: a commit of an earlier run that was never pushed is dropped
                githost.reset_hard(run["worktree"], run["base_commit"])
        except githost.GitHostError as err:
            self.store.failure("git_error", {"what": "worktree", "error": str(err)}, run["id"])
            return "failed", {"error": f"worktree: {err}"}
        return None

    def setup_worktree_setup(self, run, project, task, active):
        """The project's `worktree_setup` commands. They must be repeatable: a send back, and a design revision or retry, run them again in the
        worktree they reuse, and so does a restart in the middle of this step (`python3 -m venv --clear .venv`: without `--clear` a second run
        can fail)."""
        for command in project.worktree_setup:
            problem = self.run_setup(command, run["worktree"], active)
            if active.stop.is_set():
                return "stopped", {}
            if problem:
                error = f"worktree_setup {' '.join(command)}: {problem}"
                if self.store.step_begun(run["id"], "worktree_reused"):            # the directory was there when the run was claimed
                    error += ("\nThis run reused the worktree of an earlier run, so every worktree_setup command must work a second time "
                              "there (for a virtual environment: python3 -m venv --clear .venv).")
                self.store.failure("run_error", {"error": error}, run["id"])
                return "failed", {"error": error}
        return None

    def run_setup(self, command, cwd, active):
        """One `worktree_setup` command in its own process group, with a timeout and the owner's stop; None when it worked."""
        ran = run_argv(command, cwd, claude.stage_env(os.environ), SETUP_TIMEOUT_S, active, self.poll_s)
        if ran.start_error:
            return ran.start_error
        if ran.timed_out:
            return f"timed out after {SETUP_TIMEOUT_S} s"
        return None if ran.exit_code == 0 or ran.stopped else f"exit {ran.exit_code}: {ran.output.decode('utf-8', 'replace').strip()}"

    def answer_unit(self, run, project, task, pipeline, active, text):
        """One extra stage of the asking stage's agent with `--resume` and the owner's text (S§7.5); the pipeline goes on after it."""
        rows = self.store.stages(run["id"])
        asking = rows[-1]
        spec = self.spec_of(pipeline, asking)
        self.store.set_position(run["id"], "stages", pipeline.stages.index(spec))      # the answer stage is the asking stage's turn again
        left = self.run_caps_left(run["id"], pipeline)
        if left:
            return "capped", {"error": left}
        return self.after_stage(spec, self.run_stage(run, project, task, pipeline, spec, active, resume=(asking["session_id"], text)))

    # --- stages -------------------------------------------------------------------------------------------------

    def stage_applies(self, pipeline, spec, run_id, project):
        """`when` of S§6.5, judged on the stages already in the store, and for `on_findings` on the test run too: a red run is a finding."""
        if spec.when == "always":
            return True
        rows = self.judged_rows(pipeline, spec, run_id)
        if spec.when == "on_findings":
            return (any(verdict.parse(r["output"] or "").has_findings for r, sp in rows if sp.role == "read" and r["status"] == "succeeded")
                    or self.tests_failing(run_id, project, pipeline) is not None)
        if spec.when == "after_fix":
            if spec.since:
                return any(sp.role == "write" and sp.when == "on_findings" and r["status"] == "succeeded" for r, sp in rows)
            return any(sp.name == "fix" and r["status"] == "succeeded" for r, sp in rows)
        return False

    def judged_rows(self, pipeline, spec, run_id):
        """[(row, its stage spec)] that `spec` is judged on: the run's rows of stage `since` and of those after it in the pipeline, and all of them
        with no `since`, or when the pipeline has no stage of that name (a sent-back run's, whose author stage is gone)."""
        names = [s.name for s in pipeline.stages]
        first = names.index(spec.since) if spec.since in names else 0
        rows = [(r, self.spec_of(pipeline, r)) for r in self.store.stages(run_id)]
        return [(r, sp) for r, sp in rows if names.index(sp.name) >= first]

    def run_caps_left(self, run_id, pipeline):
        stages = self.store.stages(run_id)
        turns = sum(s["turns"] or 0 for s in stages)
        seconds = sum(s["ended_at"] - s["started_at"] for s in stages if s["started_at"] and s["ended_at"])
        if turns >= pipeline.run_caps.turns:
            return f"run turn cap {pipeline.run_caps.turns} reached ({turns} turns)"
        if seconds >= pipeline.run_caps.seconds:
            return f"run time cap {pipeline.run_caps.seconds} s reached ({seconds} s)"
        return None

    def configured_lists(self, project, agent, role):
        """The allow and deny lists the config gives a stage: the agent's role, and the project's extra entries."""
        tools = self.config.agents[agent].roles[role]
        return [*tools.allow, *project.extra_allow.get(role, ())], list(tools.deny)

    def role_lists(self, run, project, agent, role):
        allow, deny = self.configured_lists(project, agent, role)
        deny += enforce.deny_rules(project.repo, run["worktree"], githost.hooks_path(project.repo) or "", self.config.server.state_dir)
        return allow, deny

    def stage_prompt(self, run, project, task, pipeline, spec):
        path = spec.prompt if os.path.isabs(spec.prompt) else os.path.join(PACKAGE_DIR, spec.prompt)
        with open(path, encoding="utf-8") as f:
            template = f.read()
        if spec.name == sent_back.FINDINGS_FIX and "{findings}" not in template:      # a configured prompt must not lose the owner's text
            template += "\n\n## Findings to address\n{findings}\n"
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
        if "{commits}" in template:
            values["commits"] = githost.commits_text(run["worktree"], run["base_commit"])
        if "{rubric}" in template:
            rubric = self.rubric_of(run)
            values["rubric"] = "\n".join(f"- {d.id}: {d.question} A 10 means: {d.high_means}." for d in rubric.dimensions) if rubric else "(no rubric)"
        if "{owner_comments}" in template or "{design_dir}" in template:
            values["owner_comments"] = self.workflows.owner_comment_text(run)
            values["design_dir"] = self.workflows.design_dir(run)
        if "{design_change_note}" in template:
            values["design_change_note"] = ("If the design this task belongs to is wrong, or cannot be built as it is written, stop and write what must change "
                                            "under the heading `## Design change needed`: do not work around it." if run["plan_id"] else "")
        if "{test_output}" in template:
            values["test_output"] = self.test_text(run["id"], project, pipeline, writes=spec.role == "write")
        if "{findings}" in template:
            failed = self.tests_failing(run["id"], project, pipeline)
            found = []
            if failed:
                how = "exited " + str(failed["exit_code"]) if failed["status"] == "failed" else "was killed at the time limit"
                found.append(f"tests: {did_not_pass(failed) or f'`{shlex.join(project.tests.command)}` {how}'}: see the test output")
            for r, sp in self.judged_rows(pipeline, spec, run["id"]):
                if sp.role == "read" and r["status"] == "succeeded":
                    v = verdict.parse(r["output"] or "")
                    found += [f"{cid}: FAIL {ev}" for cid, _, ev in v.with_status("FAIL")] + list(v.findings)
            values["findings"] = "\n".join(found) or "(none listed)"
            if spec.name == sent_back.FINDINGS_FIX:          # its findings are the owner's text, and the changes the owner handed over (B2, B7)
                back = self.send_back_of(run)
                sender = "The owner sent this finished run back with these findings:"
                if back.get("by") == "assistant":           # a model's text must not reach the stage with the owner's authority
                    sender = ("The project's assistant, a model, sent this finished run back with these findings, as the owner's assistant_may "
                              "setting permits. The owner did not write or confirm them:")
                values["findings"] = f"{sender}\n{back['text']}"
                if back["changes"]:
                    values["findings"] += ("\n\nThe worktree had uncommitted changes when this run started. The owner hands them to you: commit or undo "
                                           "each of them.\n" + "\n".join(f"- {p}" for p in back["changes"]))
        agent = project.author if spec.agent == "author" else spec.agent
        return self.laws_preamble(project) + tools_text(*self.configured_lists(project, agent, spec.role)) + render(template, values)

    def laws_preamble(self, project):
        agent = self.config.agents[project.author]
        key = (agent.command, agent.guard_plugin)
        if key not in self.laws:
            self.laws[key] = claude.laws_text(agent.command, agent.guard_plugin)
        return f"The engineering laws you work under follow. They bind this session.\n\n{self.laws[key]}\n\n---\n\n"

    def start_stage_process(self, agent_name, argv, run, spec, active, errlog, run_id):
        """Start the process when the usage gate allows it, checking the gate and starting under one lock so that, with no usage
        reading, two stages cannot both start. A refused stage waits without using the run caps (S§7.2) and the owner can stop
        the run meanwhile: the process, or None when `active.stop` is set (by the owner, or by the server's stop: `active.closed`). Once a
        restart has begun no stage leaves the gate (docs/designs/usage-limit.md U8)."""
        refused_once = told = False
        while True:
            with self.start_lock:
                if active.stop.is_set():
                    return None
                reason = "the server is restarting" if self.restarting else self.usage_gate(agent_name)
                active.at_gate = bool(reason)
                if not reason:
                    proc = subprocess.Popen(argv, cwd=run["worktree"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errlog,
                                            text=True, env=claude.stage_env(os.environ), start_new_session=True)
                    active.proc = proc
                    return proc
            if not refused_once:
                self.event("dispatch_refused", {"gate": "usage", "stage": spec.name, "message": reason}, run_id)
                refused_once = True
            if not told and not self.restarting:
                try:
                    told = self.tell_limit_wait(run, active)
                except Exception as err:         # the comment only informs: whatever stops it, the stage goes on waiting
                    told = True
                    self.store.failure("background_error", {"where": "runner.tell_limit_wait", "error_type": type(err).__name__, "error": str(err)}, run_id)
            active.stop.wait(self.usage_wait_s)

    def tell_limit_wait(self, run, active):
        """One ticket comment for each wait at a usage limit (docs/designs/usage-limit.md U7): True when this wait needs no more telling. A wait is
        that of one stage row's `seq`, which the row keeps when a restart drops and remakes it; the event `limit_wait` says it was told. A comment
        the tracker refused is not marked: the next start tries again. `active.telling` is held from before the comment until it is marked, so
        neither a restart nor the server's orderly stop comes between the two and posts it twice."""
        run_id = run["id"]
        rows = self.store.stages(run_id)
        wait = self.limit_wait(run_id, rows[-1] if rows else None)
        if wait is None:                 # it waits for something else: the limit may be what holds it later
            return False
        seq = rows[-1]["seq"]
        if any(e["data"]["seq"] == seq for e in self.store.events(run_id, "limit_wait")):
            return True
        project = self.projects.get(run["project"])
        if project is None:
            LOG.warn(f"the ticket was not told of the wait: {run['project']!r} is not a project of the config", run=run_id)
            return True
        until = time.strftime("%Y-%m-%d %H:%M", time.localtime(wait["until"]))
        with self.start_lock:           # `begin_restart` and `shutdown` take it too: they see `telling` held, or this sees that they came first
            if active.stop.is_set() or self.restarting:
                return False
            active.telling.acquire()
        try:
            if self.tracker_step(project, run_id, "comment usage limit wait", tracker.comment, run["task_ref"],
                                 f"Switchyard: run {run_id[:8]} {wait['text']}, until {until}.",
                                 project.public_text(f"Switchyard: run {run_id[:8]} paused.")):
                self.event("limit_wait", {"seq": seq, "agent": wait["agent"], "window": wait["window"], "until": wait["until"]}, run_id)
        finally:
            active.telling.release()
        return True

    def open_private(self, path):
        """A log file only the owner can read (it holds agent output)."""
        return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a")

    def rubric_of(self, run):
        """The rubric the review stages of this run score against: the design phase of its workflow names it (workflow.md 6.4)."""
        if not run["workflow_id"] or run["plan_id"]:
            return None
        row = self.store.require_workflow(run["workflow_id"])
        phase = next((p for p in self.config.workflows[row["kind"]].phases if p.name == "design"), None)
        return self.config.rubrics.get(phase.rubric) if phase and phase.rubric else None

    def score_stage(self, run, seq, status, output):
        """A review stage of a run with a rubric must end with a parseable `## Scores` section; the scores are stored. Without one the
        stage, and so the run, fails (6.4). (status, output, why the scores were not accepted or None)."""
        rubric = self.rubric_of(run)
        if rubric is None:
            return status, output, None
        try:
            scores = verdict.scores(output, [d.id for d in rubric.dimensions])
            self.store.add_scores(run["id"], seq, rubric.name, scores)
        except (verdict.ScoreError, StoreError) as err:
            problem = f"the review's scores were not accepted: {err}"
            return "failed", f"{output}\n\nSwitchyard: {problem}", problem
        return status, output, None

    def continued_row(self, run_id, spec):
        """The newest row of the stage whose session `spec` continues (its answer rows too), or None when it continues none, or when the named
        stage did not run in this run, as in a sent-back run's pipeline, which has no such stage (docs/designs/author-loop.md L4, L8)."""
        if not spec.continues:
            return None
        rows = [r for r in self.store.stages(run_id) if r["name"].removeprefix("answer:") == spec.continues]
        if not rows:
            LOG.info(f"stage {spec.name} continues {spec.continues}, which did not run in this run: it starts a new session", run=run_id)
            return None
        return rows[-1]

    def run_stage(self, run, project, task, pipeline, spec, active, resume=None):
        """One stage process; writes the store row and events. Returns {"status", "output"}. `resume` is (session id, text). A stage with `continues`
        and no `resume` resumes the named stage's session with its own prompt."""
        run_id = run["id"]
        agent_name = project.author if spec.agent == "author" else spec.agent
        agent = self.config.agents[agent_name]
        seq = len(self.store.stages(run_id)) + 1
        earlier = None if resume else self.continued_row(run_id, spec)
        session_id = resume[0] if resume else earlier["session_id"] if earlier else str(uuid.uuid4())
        name = f"answer:{spec.name}" if resume else spec.name
        before = earlier
        if resume:
            before = next((s for s in reversed(self.store.stages(run_id)) if s["name"] == spec.name), None)
        if resume or earlier:              # the same session goes on with the model it started with, and `auto` is not asked again
            model, effort, reason = (before["model"], before["effort"], before["model_reason"]) if before else (spec.model, spec.effort, None)
        else:
            model, effort, reason = self.choose_model(spec, task, agent_name)
        row = self.config.work.get(spec.work) if spec.work else None
        plugins = claude.resolved_plugins(agent.plugins, row.plugins if row else None)
        if before is not None and before["plugins"] is not None:      # a resumed session keeps the plugins it started with, whatever the config says now
            plugins = json.loads(before["plugins"])
        self.store.add_stage(run_id, seq, name, agent_name, "queued", session_id, model=model, effort=effort, model_reason=reason, plugins=plugins)
        settings_path = os.path.join(self.config.server.state_dir, f"stage-settings-{run_id[:8]}-{seq}.json")

        def leave_queue(**fields):
            """The row is `queued` no more: its process has started, or the stage ended without one. Only then does the stored text of a continuation
            go, in the same transaction: a server that dies while the stage waits leaves the text (docs/designs/usage-limit.md section 5)."""
            with self.store.transaction():
                self.store.update_stage(run_id, seq, **fields)
                if resume:
                    self.store.clear_answer(run_id)

        def fail(message):
            leave_queue(status="failed", ended_at=self.store.now(), output=message)
            self.event("stage_ended", {"seq": seq, "name": name, "status": "failed", "error": message}, run_id)
            return {"status": "failed", "output": message}
        try:
            prompt = resume[1] if resume else self.stage_prompt(run, project, task, pipeline, spec)
            if resume and resume[1] in (CONTINUE_PROMPT, LIMITED_PROMPT) and self.continued_row(run_id, spec):
                # the session is older than this stage: a stage cut off before its prompt arrived would otherwise go on with the earlier stage's task
                try:
                    prompt = f"{resume[1]}\n\nThe task of this step, in case it did not reach you:\n\n{self.stage_prompt(run, project, task, pipeline, spec)}"
                except Exception as err:         # the repeat is a help, not a need: the stage's own commits can have put the diff over its limit
                    LOG.warn(f"the prompt of stage {name} was not built again, so its session is continued without it: {err}", run=run_id)
            allow, deny = self.role_lists(run, project, agent_name, spec.role)
            os.makedirs(self.config.server.state_dir, exist_ok=True)
            with open(settings_path, "w") as f:                    # one file per stage: stages of other runs read theirs meanwhile
                json.dump(claude.stage_settings(agent.guard_plugin, plugins), f)
            argv = claude.stage_argv(agent.command, dataclasses.replace(spec, model=model, effort=effort), allow, deny, settings_path, session_id,
                                     resume=bool(resume or earlier))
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
            if proc is None and active.closed:
                LOG.info(f"stage {seq} ({name}) waits at the usage gate and the server stops: the next start goes on with it", run=run_id)
                return {"status": LEFT, "output": ""}
            if proc is None:
                leave_queue(status="stopped", ended_at=self.store.now())
                return {"status": "stopped", "output": ""}
            leave_queue(status="running", started_at=self.store.now(), pid=proc.pid, pid_started=process_start(proc.pid))
            self.event("stage_started", {"seq": seq, "name": name, "agent": agent_name, "session_id": session_id}, run_id)
            reader = threading.Thread(target=self.read_lines, args=(proc, lines, log, agent.guard_plugin, active, run_id, seq), daemon=True)
            reader.start()
            writer = threading.Thread(target=self.write_prompt, args=(proc, prompt, run_id), daemon=True)    # a big prompt must not block the loop
            writer.start()
            deadline = time.monotonic() + spec.caps.seconds
            while proc.poll() is None:
                if active.stop.is_set():
                    active.kill()
                elif time.monotonic() > deadline:
                    active.killed_for = active.killed_for or "wall_clock"
                    active.kill()
                time.sleep(self.poll_s)
            Active.kill_group(proc, run_id)                        # whatever the agent left running in its group dies with the stage
            reader.join(timeout=5)
            writer.join(timeout=1)
            code = proc.returncode
            read = claude.read_stage(list(lines), observed_at=self.clock())
            for r in read.readings:
                self.event("usage", r, run_id)
            status, output = self.end_stage(run, pipeline, spec, seq, name, read, code, active, code)
            return {"status": status, "output": output}
        except Exception as err:                                   # never leave the stage row `running`
            if proc is not None:
                Active.kill_group(proc, run_id)
            return fail(f"stage failed in the runner: {type(err).__name__}: {err}")
        finally:
            active.proc, active.at_gate = None, False
            # a process that escaped the group may still hold the pipe: closing under a blocked reader would hang the run
            reader_done = reader is None or not reader.is_alive()
            for handle in ((proc.stdout if proc and reader_done else None), log if reader_done else None, errlog):
                try:
                    if handle:
                        handle.close()
                except (OSError, ValueError) as err:       # the stage has ended and is recorded
                    LOG.warn(f"a handle of stage {seq} was not closed: {err}", run=run_id)
            try:
                os.unlink(settings_path)
            except OSError as err:
                LOG.warn(f"the settings file of stage {seq} was not deleted: {err}", run=run_id)

    def end_stage(self, run, pipeline, spec, seq, name, read, code, active, exit_code):
        """What a stage's end writes, for a stage that ended in this server and for one finalised from its log after a restart: its status and
        output from what it said (`code` is the exit code the status is judged by, `exit_code` the one stored), the scores of a review, and the
        row and the run's new position in one transaction. A stage the usage limit cut off (docs/designs/usage-limit.md U1, U2) ends `failed`
        with LIMITED, and the same transaction puts the run back at it with the prompt that continues its session and writes `stage_limited`.
        Returns (status, output); the status of a cut-off stage is CUT."""
        run_id = run["id"]
        status, output = self.stage_status(spec, read, code, active)
        limit = self.cut_off(run_id, spec, seq, read, active) if status == "capped" else None
        if limit:
            status, output = "failed", LIMITED
        problem = None
        if status == "succeeded" and spec.role == "read":
            status, output, problem = self.score_stage(run, seq, status, output)
        with self.store.transaction():             # the stage's end and the run's new position together: a restart finds both or neither
            self.store.update_stage(run_id, seq, status=status, ended_at=self.store.now(), turns=read.turns, exit_code=exit_code, output=output,
                                    cli_version=read.cli_version, model_seen=read.model,
                                    **({"session_id": read.session_id} if read.session_id else {}),
                                    **{k: v for k, v in (("input_tokens", read.input_tokens), ("output_tokens", read.output_tokens), ("cache_write_tokens", read.cache_write_tokens),
                                                         ("cache_read_tokens", read.cache_read_tokens), ("cost_usd", read.cost_usd)) if v is not None})
            index = pipeline.stages.index(spec)
            if limit:
                self.store.set_position(run_id, "stages", index, answer=LIMITED_PROMPT)
                self.event("stage_limited", limit, run_id)
            else:
                self.store.set_position(run_id, *(("stages", index + 1) if status == "succeeded" else ("waiting",) if status == "needs_input" else ("finishing",)))
        ended = {"seq": seq, "name": name, "status": status, "turns": read.turns, "exit_code": exit_code}
        try:                                       # the commit the stage left: what its tests or its verdict are of (docs/designs/usage-limit.md U10)
            ended["head"] = githost.rev(run["worktree"], "HEAD")
        except githost.GitHostError as err:
            LOG.warn(f"the commit stage {seq} ended at was not read: {err}", run=run_id)
        if status == "capped":
            ended["cap"] = self.cap_reached(spec, read, code, active)
        if problem:                                # scrubbed before the cut: half a secret would not be recognised
            ended["error"] = credentials.scrub_values(problem, logs.known_secrets())[:300]
        self.event("stage_ended", ended, run_id)
        return CUT if limit else status, output

    def cut_off(self, run_id, spec, seq, read, active):
        """The data of the `stage_limited` event when the `capped` stage `seq` is to be continued after the reset, else None and it stays `capped`
        (docs/designs/usage-limit.md U1, U2, U5): the usage limit ended it (not the wall-clock kill or the turn cap), its result is an error, the
        refusal names a reset time, and it is not the CUT_OFFS_MAX-th cut-off of this stage in the run since the owner's last Try now: the bound is
        there for a loop nobody foresaw, and a refusal the owner asked for is not one."""
        if active.killed_for == "wall_clock" or read.subtype == "error_max_turns" or not (read.limited and read.is_error) or read.limited_until is None:
            return None
        rows = self.store.stages(run_id)
        row = next(r for r in rows if r["seq"] == seq)
        tried = self.store.tried_now(row["agent"])
        before = sum(1 for e in self.store.events(run_id, "stage_limited")
                     if e["data"]["name"].removeprefix("answer:") == spec.name and (tried is None or e["id"] > tried["id"]))
        if before + 1 >= CUT_OFFS_MAX:
            return None
        return {"seq": seq, "name": row["name"], "agent": row["agent"], "window": read.limited_window, "resets_at": read.limited_until,
                "until": max(read.limited_until, int(self.clock())) + LIMIT_MARGIN_S}

    @staticmethod
    def write_prompt(proc, prompt, run_id):
        try:
            proc.stdin.write(prompt)
            proc.stdin.close()
        except (OSError, ValueError) as err:       # the process died before reading it: the stage ends by its exit status
            LOG.warn(f"the prompt was not written to process {proc.pid}: {err}", run=run_id)

    def read_lines(self, proc, lines, log, guard, active, run_id, seq=None):
        """Copy the stage's stdout to the log and to `lines`; the init line must list the guard plugin, or the process group is
        killed at once and a `guard_missing` event is written (S§7.2). With `seq`, the stage row's `turns` follows the stage while it runs:
        the result line's `num_turns` was one more than the `user` lines (the tool results) in each of the 22 stage logs it was measured on, so that is
        what is shown; the result line's own number replaces it when the stage ends."""
        checked = False
        log_lost = False
        user_lines = 0
        messages = {}                           # message id -> its counts: the last line of an id says the most
        for line in proc.stdout:
            try:
                log.write(line)
                log.flush()
            except (OSError, ValueError) as err:       # the log was closed under a reader that outlived its stage
                if not log_lost:                       # once, not for every line that follows
                    log_lost = True
                    LOG.warn(f"the log of stage {seq} was not written, its lines stay in memory: {err}", run=run_id)
            lines.append(line)
            if seq is not None and line.startswith('{"type":"assistant"'):
                active.tool = claude.tool_in_use(line) or active.tool       # a line with no tool call (thinking, text) leaves the last one as it was
                counted = claude.message_tokens(line)
                if counted:
                    messages[counted[0]] = counted[1:]
                    active.tokens = tuple(sum(m[i] for m in messages.values()) for i in range(3))
            if seq is not None and line.startswith('{"type":"user"'):
                active.tool = None                                        # a tool result: the call is over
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

    @staticmethod
    def cap_reached(spec, read, code, active):
        """The cap that ended a stage, in words for the owner, or None: the wall-clock kill, the turn cap, then the plan's usage limit."""
        if active.killed_for == "wall_clock":
            return f"the time cap of stage {spec.name} ({spec.caps.seconds} s)"
        if read.subtype == "error_max_turns":
            return f"the turn cap of stage {spec.name} ({spec.caps.turns} turns)"
        if read.limited and (read.is_error or code != 0):
            return f"the plan's usage limit, in stage {spec.name}"
        return None

    def stage_status(self, spec, read, code, active):
        """S§6.5, in this order: stopped, guard missing, wall-clock kill, turn cap, rate limit, questions, empty review, success."""
        text = read.text
        if active.stop.is_set():
            return "stopped", text
        if active.killed_for == "guard_missing":
            return "failed", "the session's init line lacked the guard plugin; the stage was killed"
        if self.cap_reached(spec, read, code, active):
            return "capped", text or (f"killed after {spec.caps.seconds} s" if active.killed_for == "wall_clock" else "")
        if code == 0 and read.saw_result and not read.is_error:
            if verdict.asks_questions(text):
                return ("needs_input" if spec.asks else "failed"), text
            if spec.role == "read" and not text.strip():
                return "failed", ""
            return "succeeded", text
        return "failed", text or f"exit {code}"

    # --- outcomes -------------------------------------------------------------------------------------------------

    def verdict_row(self, pipeline, stages):
        """The last read stage that has at least one criterion line (S§6.5), as (row, its output parsed); None when there is none."""
        last = None
        for row in stages:
            if self.spec_of(pipeline, row).role == "read" and row["status"] == "succeeded":
                v = verdict.parse(row["output"] or "")
                if v.has_criteria:
                    last = row, v
        return last

    def last_verdict(self, pipeline, stages):
        """The output of the last read stage that has at least one criterion line (S§6.5), parsed; None when there is none."""
        found = self.verdict_row(pipeline, stages)
        return found[1] if found else None

    def open_design_change(self, pipeline, stages):
        """The `## Design change needed` note of a succeeded write stage that no later one settled. A later write stage settles it by not
        repeating it, but one with `since` only settles a note made from that stage on: it is not given what came before."""
        names = [s.name for s in pipeline.stages]
        change, noted = "", 0
        for row in stages:
            spec = self.spec_of(pipeline, row)
            if row["status"] != "succeeded" or spec.role != "write":
                continue
            note = verdict.design_change(row["output"] or "")
            if note:
                change, noted = note, names.index(spec.name)
            elif spec.since not in names or noted >= names.index(spec.since):
                change = ""
        return change

    def open_items(self, pipeline, stages):
        """What a run leaves open, for its summary and its pull request: the last verdict's lines that are not PASS and its findings, and, for a
        fix stage that did not succeed or has `since`, what the other read stages it is judged on had (S§6.5): their FAILs and findings when no verdict follows a
        succeeded fix, else their findings, which the check after the fix is not given."""
        found = self.verdict_row(pipeline, stages)
        items = [f"{c} {s}: {e}" for c, s, e in found[1].lines if s != "PASS"] + list(found[1].findings) if found else []
        listed = set(items)
        rows = [(r, self.spec_of(pipeline, r)) for r in stages]
        names = [s.name for s in pipeline.stages]
        for end, spec in enumerate(pipeline.stages):
            if spec.role != "write" or spec.when != "on_findings":
                continue
            first = names.index(spec.since) if spec.since in names else 0
            fix = next((r for r, sp in rows if sp.name == spec.name and r["status"] == "succeeded"), None)
            if fix and not spec.since:        # a fix of the whole run so far, which the check after it settles
                continue
            checked = bool(fix and found and found[0]["seq"] > fix["seq"])
            for row, sp in rows:
                if sp.role != "read" or row["status"] != "succeeded" or not first <= names.index(sp.name) < end:
                    continue
                v = verdict.parse(row["output"] or "")
                fails = [] if checked else [f"{c} {s}: {e}" for c, s, e in v.with_status("FAIL")]
                why = f"given to {spec.name}, not checked one by one" if checked else "not fixed and checked"
                for item in [*fails, *v.findings]:
                    if item not in listed:
                        listed.add(item)
                        items.append(f"{item} (from {sp.name}: {why})")
        return items

    def outcome_of(self, pipeline, stages):
        """`checks_failed` when the last verdict has a FAIL or no PASS; `review_ready` when it has no FAIL and a PASS."""
        last = self.last_verdict(pipeline, stages)
        if last is None:
            return "checks_failed"
        if last.with_status("FAIL") or not last.with_status("PASS"):
            return "checks_failed"
        return "review_ready"


    # --- owner actions ----------------------------------------------------------------------------------------

    def waiting_run(self, run_id):
        """The run row when it waits for an answer (active in the store, last stage `needs_input`, no thread of ours), else None."""
        run = self.store.run(run_id)
        if not run or run["ended_at"] or run_id in self.active or run["pending_answer"] is not None:       # an answer is on its way: it does not wait
            return None
        stages = self.store.stages(run_id)
        return run if stages and stages[-1]["status"] == "needs_input" else None

    def configured(self, run, config=None):
        """The project, task and pipeline of a run as the config names them: what a sent-back run's task and pipeline are made from."""
        config = config or self.config
        project = {p.id: p for p in config.projects}[run["project"]]
        task = Task(**json.loads(run["task_snapshot"]) | {"criteria": tuple(json.loads(run["task_snapshot"])["criteria"])})
        return project, task, config.pipelines[self.pipeline_name(run, project, task, config)]

    def context(self, run, config=None):
        """The project, task and pipeline of a run, in the running config or in `config` (a saved one that a restart would run)."""
        project, task, pipeline = self.configured(run, config)
        if run["sent_back_from"]:                  # docs/designs/send-back.md section 3: the one place that gives such a run its task and pipeline
            name = self.pipeline_name(run, project, task, config or self.config)
            pipeline = sent_back.derive(pipeline)
            if pipeline is None:
                raise KeyError(f"the pipeline {name!r} can no longer run a send-back")
            back = self.send_back_of(run)
            task = sent_back.with_findings(task, back["text"], back.get("by", "owner"))
        return project, task, pipeline

    def send_back_of(self, run):
        """The data of the event that made this sent-back run, which is written on the run it goes on from: an `owner_action`, or a
        `policy_action` when the project's assistant sent it back."""
        for kind in ("owner_action", "policy_action"):
            for event in self.store.events(run["sent_back_from"], kind):
                if event["data"].get("action") == "send_back" and event["data"].get("run") == run["id"]:
                    return event["data"]
        raise KeyError(f"no send_back event of run {run['sent_back_from']} names run {run['id']}")

    def pipeline_name(self, run, project, task, config):
        """The pipeline of a run: a workflow's design run names the design phase's, any other the task's kind (or the project's)."""
        if run["workflow_id"]:
            row = self.store.require_workflow(run["workflow_id"])
            name = "implement" if run["plan_id"] else "design"
            phase = next(p for p in config.workflows[row["kind"]].phases if p.name == name)
            return phase.pipeline
        return task.kind or project.default_kind


