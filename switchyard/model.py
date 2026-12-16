"""Data types shared by the Switchyard modules. Design: docs/designs/switchyard.md section 6.2.

Only the types the current phase uses are defined here; later phases add theirs.
"""
from dataclasses import dataclass
from typing import Literal

AgentName = Literal["claude", "codex"]
AGENT_NAMES = ("claude", "codex")
UsageWindowName = Literal["five_hour", "seven_day"]
UsageSource = Literal["claude_rate_limit_event", "claude_statusline", "codex_app_server"]
Checks = Literal["passing", "failing", "pending", "none"]
StateCategory = Literal["backlog", "unstarted", "started", "completed", "cancelled"]
CATEGORIES = ("backlog", "unstarted", "started", "completed", "cancelled")    # design workflow.md section 5B.1
OPEN_CATEGORIES = ("backlog", "unstarted", "started")
CLOSED_CATEGORIES = ("completed", "cancelled")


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


@dataclass(frozen=True)
class AgentConfig:                 # P1 reads only the command; roles, guard_plugin and plugins come with P2
    name: AgentName
    command: str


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
