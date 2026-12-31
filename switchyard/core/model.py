"""Data types shared by the Switchyard modules. Design: docs/designs/switchyard.md section 6.2.

Only the types the current phase uses are defined here; later phases add theirs.
"""
from dataclasses import dataclass, field
from typing import Literal

AgentName = Literal["claude", "codex"]
AGENT_NAMES = ("claude", "codex")
AssistantAction = Literal["tasks", "approve", "runs", "done"]    # what `assistant_may` can permit (assistant.md 8.3); `merge` is not built
UsageWindowName = Literal["five_hour", "seven_day"]
UsageSource = Literal["claude_rate_limit_event", "claude_statusline", "codex_app_server"]
Checks = Literal["passing", "failing", "pending", "none"]
Role = Literal["write", "read"]                          # read: read-only tools
StageWhen = Literal["always", "on_findings", "after_fix"]
StageStatus = Literal["queued", "running", "succeeded", "needs_input", "capped", "failed", "stopped"]
Outcome = Literal["review_ready", "checks_failed", "capped", "failed", "stopped", "design_change"]
StateCategory = Literal["backlog", "unstarted", "started", "completed", "cancelled"]
CATEGORIES = ("backlog", "unstarted", "started", "completed", "cancelled")    # design workflow.md section 5B.1
OPEN_CATEGORIES = ("backlog", "unstarted", "started")
CLOSED_CATEGORIES = ("completed", "cancelled")
FINDINGS_FIX = "findings_fix"       # the stage a sent-back run adds (docs/designs/send-back.md B2); no configured stage may have this name


# The `action` of the `policy_action` of an act without a card -> the `assistant_may` entry that covers it
ASSISTANT_ACTS: dict[str, AssistantAction] = {"approve": "approve", "withdraw": "approve", "mark done": "done",
                                              "start": "runs", "stop": "runs", "answer": "runs", "send_back": "runs",
                                              "create task": "tasks", "update task": "tasks", "comment task": "tasks"}


def assistant_act(action: str, project: str, ref: str, run_id: str | None, **more) -> dict:
    """The data of the `policy_action` of an act without a card (assistant.md 8.3). `ref`: the task the target belongs to."""
    return {"action": action, "project": project, "ref": ref, "run_id": run_id, "by": "assistant",
            "reason": f"the project's assistant_may setting permits {ASSISTANT_ACTS[action]}", **more}


def act_record(by: str, owner: dict, action: str, project: str, ref: str, run_id: str | None, **more) -> tuple[str, dict]:
    """(kind, data) of the record of an act: the owner's click writes `owner`, the assistant's act a `policy_action`."""
    if by == "owner":
        return "owner_action", owner
    return "policy_action", assistant_act(action, project, ref, run_id, **more)


@dataclass(frozen=True)
class Check:
    """One more command of the test step, run after the tests (docs/designs/test-step.md section 12)."""
    name: str                               # unique in its list, not "tests"
    command: tuple[str, ...]                # argv, as TestCommand.command


@dataclass(frozen=True)
class TestCommand:
    """How a project's tests are run by Switchyard itself, outside the agent's session (docs/designs/test-step.md section 3.1)."""
    command: tuple[str, ...]                # argv, never a shell string
    cwd: str = "."                          # relative to the run's worktree, inside it
    timeout_s: int = 600                    # the process group is killed at the limit
    max_output_bytes: int = 20000           # the last bytes are kept
    env: tuple[str, ...] = ()               # names added to the stage environment allow list
    kind: Literal["process"] = "process"    # how the run is carried out; the only kind built
    sandbox: Literal["bwrap", "none"] = "bwrap"
    network: bool = False                   # with the sandbox: true leaves the host network in place
    checks: tuple[Check, ...] = ()          # run after `command`, in order, each with the settings above


@dataclass(frozen=True)
class Project:
    id: str
    repo: str                      # absolute path of the main checkout
    default_branch: str
    tracker: str                   # key of [trackers.<name>]
    tracker_project: str           # passed through to the tracker command
    author: AgentName = "claude"
    state_in_progress: str | None = None    # the tracker's name for work started (section 5B.3)
    state_in_review: str | None = None      # the tracker's name for a PR open
    state_done: str | None = None           # the state the owner's Mark done sets after a merge (workflow.md 5D.7); no name, no button
    worktree_setup: tuple[tuple[str, ...], ...] = ()
    auto_dispatch: bool = False
    auto_done: bool = False                 # after a merge the task is moved to `state_done` without a click (docs/designs/automation.md)
    auto_approve: bool = False              # unstarted, trusted tasks with criteria are approved without a click (automation.md section 3)
    trust_tracker: bool = False             # the owner's statement that only people they trust write tasks there (automation.md section 3)
    auto_merge: bool = False                # a reviewed, green pull request is merged without a click (automation.md section 4)
    default_kind: str = "deliver"           # pipeline for tasks the tracker does not tag with a kind
    worktree_dir: str = ".claude/worktrees"  # relative to repo
    branch: str = "agent/{key}-{run8}"       # must contain {run8}: every run, re-runs included, gets a new branch
    extra_allow: dict = field(default_factory=dict)   # {Role: tuple of tool patterns}, added to the role's allow list
    tests: TestCommand | None = None        # none: no test step, and the stages are told so
    public_comments: Literal["limited", "full"] = "limited"   # what run and design comments say on a tracker anyone can read
    assistant_may: tuple[AssistantAction, ...] = ()     # what this project's assistant does without a card (assistant.md 8.3)

    def public_text(self, limited: str) -> str | None:
        """The `public_body` of a ticket comment that says `limited` where anyone can read it; None: the whole comment goes."""
        return None if self.public_comments == "full" else limited


@dataclass(frozen=True)
class RoleTools:
    allow: tuple[str, ...]
    deny: tuple[str, ...] = ()


@dataclass(frozen=True)
class AgentConfig:
    name: AgentName
    command: str
    roles: dict = field(default_factory=dict)       # {Role: RoleTools}; empty for an agent that runs no stages
    guard_plugin: str | None = None                 # Claude: required in every stage's init line
    plugins: dict = field(default_factory=dict)     # {plugin id: bool}, written into the stage settings file


@dataclass(frozen=True)
class Caps:
    turns: int                     # Claude --max-turns
    seconds: int                   # wall clock of the stage process; run caps sum stage values only


@dataclass(frozen=True)
class StageSpec:
    name: str
    role: Role
    agent: str                     # "author" = the project's author agent, or an AgentName
    prompt: str                    # template path
    caps: Caps
    when: StageWhen = "always"
    asks: bool = False             # may stop with questions for the owner; only such stages are resumed by an answer
    model: str | None = None
    effort: str | None = None
    work: str | None = None        # the kind of work, one of schema.WORK_KINDS: takes model and effort from [work.<kind>] (workflow.md 5E)
    continues: str | None = None   # an earlier write stage of this pipeline, of the same agent: its session is resumed (author-loop.md L4, L8)
    since: str | None = None       # an earlier stage: `when` and `{findings}` are judged on it and the stages after it only; None: on the whole run


@dataclass(frozen=True)
class AutoRule:                    # [work.<kind>].auto (workflow.md 5E.2); a missing part never applies
    low: dict | None = None            # {model?, effort?} taken when a fresh usage window is at or over low_at_pct
    high: dict | None = None           # {model?, effort?} taken when the task has at least high_at_criteria criteria
    low_at_pct: float | None = None
    high_at_criteria: int | None = None


@dataclass(frozen=True)
class WorkRow:                     # one [work.<kind>] table
    model: str | None = None
    effort: str | None = None
    auto: AutoRule | None = None
    plugins: dict | None = None        # plugin id -> on or off, merged over the agent's map (workflow.md 5F.3)


@dataclass(frozen=True)
class Pipeline:                    # one per task kind, from [pipelines.<kind>]
    output: Literal["pr", "report", "design"]    # pr: at least one write stage; report: read stages only; design: a pr whose one file is a design (6.2)
    run_caps: Caps
    stages: tuple[StageSpec, ...]
    proposals_from: str | None = None  # the stage whose output may end with `## Follow-ups` (workflow.md 5F.2); None: the first stage

    @property
    def opens_pr(self):
        """A run of it ends with a pull request, so `gh` must be able to read the project's repository."""
        return self.output in ("pr", "design")


@dataclass(frozen=True)
class Limits:                      # [limits]; initial values of design section 14.2, not measurements
    max_parallel: int = 2
    max_parallel_per_agent: dict = field(default_factory=lambda: {"claude": 2})
    max_diff_bytes: int = 200000
    max_unreviewed: int = 3               # the scheduler starts nothing while this many runs await the owner (workflow.md 5D.4)
    max_auto_runs_per_day: int = 6        # runs the scheduler may start in 24 hours (5D.4)
    stall_seconds: int = 300              # a running stage whose agent has written nothing for this long is shown as possibly stuck (a display aid, nothing is stopped)


@dataclass(frozen=True)
class Retention:                   # [retention] (docs/designs/observability.md 4.4); 0 switches a rule off
    run_files_days: int = 30           # logs/<run id>/ of a run that ended longer ago is removed
    events_days: int = 180             # events of a kind with keep = false older than this are deleted
    log_max_mb: int = 50               # a log that is a regular file over this size makes doctor warn; the file is never touched


@dataclass(frozen=True)
class Task:                        # from the tracker command, section 6.3
    ref: str
    key: str
    title: str
    url: str
    state: str
    kind: str | None
    brief: str
    criteria: tuple[str, ...]
    plan_approved: bool
    category: StateCategory                  # of `state` (section 5B.1); every tracker answer carries it
    parent_ref: str | None = None            # the ref of the parent task, when it has one
    marker: str | None = None                # the idempotence marker Switchyard wrote when it created the task (workflow.md 5F.2)
    digest: str | None = None                # of the title, brief and criteria (5F.1); None when the answer left the brief or criteria out
    trusted: bool | None = None              # the adapter's answer: only the owner's people can write it; None: it does not say (automation.md section 3)


@dataclass(frozen=True)
class TrackerState:                # one workflow state of one tracker project, in the tracker's own order
    name: str
    category: StateCategory


@dataclass(frozen=True)
class UsageReading:
    agent: AgentName
    window: UsageWindowName
    used_pct: float
    resets_at: int                 # unix seconds
    source: UsageSource
    observed_at: int               # unix seconds


@dataclass(frozen=True)
class HandSession:                 # one entry of `claude agents --json --all` (research R§1.3, R§7.3)
    agent: AgentName
    session_id: str
    id: str | None                 # background sessions only; the id for `claude attach` / `claude stop`
    kind: str                      # "background" or "interactive"
    cwd: str
    name: str | None
    state: str | None              # background sessions: working, blocked, done, failed, stopped
    status: str | None             # while the process lives: busy, waiting, idle
    waiting_for: str | None        # while the process lives, e.g. "permission prompt"
    started_at: int                # unix milliseconds


@dataclass(frozen=True)
class PullRequest:                 # one entry of `gh pr list`
    number: int
    title: str
    url: str
    branch: str
    draft: bool
    review: str                    # gh reviewDecision, "" when none
    checks: Checks
    updated_at: str
    failing: tuple[str, ...] = ()  # the names of the failing checks


# --- the task workflow (docs/designs/workflow.md section 6.2) -----------------------------------------------------------

WORKFLOW_STATES = ("designing", "awaiting_owner", "revising", "approved", "implementing", "rework", "ready", "stopped", "failed")
ACTORS = ("owner", "switchyard")


@dataclass(frozen=True)
class Dimension:
    id: str                  # e.g. "scope"
    question: str            # shown to the reviewer and the owner
    high_means: str          # what 10 means


@dataclass(frozen=True)
class Rubric:                # from [rubrics.<name>]; the scale is always 1..10
    name: str
    dimensions: tuple[Dimension, ...]


@dataclass(frozen=True)
class Phase:
    name: Literal["design", "implement"]
    pipeline: str            # a [pipelines.<name>] entry
    rubric: str | None = None    # the rubric its review stages score against


@dataclass(frozen=True)
class Workflow:              # from [workflows.<kind>]; a kind with no workflow runs one pipeline
    kind: str
    phases: tuple[Phase, ...]
    design_dir: str = "docs/designs"
    max_revisions: int = 3


@dataclass(frozen=True)
class PlanEntry:             # one item of the switchyard-plan block of a design
    id: str
    title: str
    brief: str
    criteria: tuple[str, ...]
    depends_on: tuple[str, ...] = ()


@dataclass(frozen=True)
class Score:
    dimension: str
    value: int               # 1..10
    reason: str
