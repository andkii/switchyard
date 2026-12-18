"""Parse switchyard.toml into config dataclasses and reject invalid config at start.

Design: docs/designs/switchyard.md section 6.1. Keys the design defines for later phases are accepted
but their values are not yet validated; any other key is an error, so a typo does not pass silently.
"""
import os
import re
import string
import tomllib
from dataclasses import dataclass, field

from . import credentials, enforce
from .model import (AGENT_NAMES, AgentConfig, AutoRule, Caps, Dimension, Limits, Phase, Pipeline, Project, Rubric, RoleTools, StageSpec,
                    Workflow, WorkRow)

SECTIONS = {
    "server": {"port", "state_dir"},
    "usage": {"ceiling_pct", "max_age_s", "claude_snapshot"},
    "limits": {"max_parallel", "max_parallel_per_agent", "max_diff_bytes", "max_unreviewed", "max_auto_runs_per_day"},              # P2/P3
    "agents": None,          # one table per agent, AGENT_KEYS
    "trackers": None,        # one table per tracker, TRACKER_KEYS
    "projects": None,        # array of tables, PROJECT_KEYS
    "pipelines": None,       # P2
    "work": None,            # one table per kind of work, WORK_KINDS (workflow.md 5E)
    "rubrics": None,         # one table per rubric (workflow.md 6.4)
    "workflows": None,       # one table per kind (workflow.md 6.2)
    "laws": {"repo", "file"},                                                            # P4
    "ask": {"model", "max_turns", "seconds"},
    "term": {"max_open"},
}
DEFAULT_PATH = os.path.expanduser("~/.config/switchyard/switchyard.toml")
ASK_DEFAULTS = {"model": "sonnet", "max_turns": 15, "seconds": 180}    # section 6.1
TERM_MAX_OPEN = 4                  # open session terminals, docs/designs/workflow.md section 4.2
AGENT_KEYS = {"command", "roles", "guard_plugin", "plugins"}
TRACKER_KEYS = {"command", "env", "secrets"}
PROJECT_KEYS = {"id", "repo", "default_branch", "tracker", "tracker_project", "author", "worktree_setup",
                "auto_dispatch", "default_kind", "worktree_dir", "branch", "extra_allow",
                "state_in_progress", "state_in_review", "state_done"}
WINDOWS = ("five_hour", "seven_day")
ARGV_AGENTS = ("claude",)          # agents whose driver builds a stage argv (Codex: P4)
ROLES = ("write", "read")
WHEN = ("always", "on_findings", "after_fix")
STAGE_KEYS = {"name", "role", "agent", "prompt", "caps", "when", "asks", "model", "effort", "work"}
WORK_KINDS = ("design", "investigate", "implement", "fix", "review", "check")
WORK_KEYS = {"model", "effort", "auto", "plugins"}
AUTO_KEYS = {"low", "high", "low_at_pct", "high_at_criteria"}
EFFORTS = ("low", "medium", "high", "xhigh", "max")
MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@/\[\]-]*")      # no leading `-` and no space: a value is never read as another option
PIPELINE_KEYS = {"output", "run_caps", "stages", "proposals_from"}
PIPELINE_NAME = re.compile(r"[A-Za-z0-9_-]+")
BRANCH_FIELDS = {"key", "run8"}


class ConfigError(ValueError):
    pass


class Incomplete(ConfigError):
    """The config lacks a part that setup adds (no agent, no project); a wrong value is a plain ConfigError (workflow.md 5C.3)."""


@dataclass(frozen=True)
class ServerConfig:
    port: int
    state_dir: str                 # absolute; the Ask box runs in <state_dir>/ask


@dataclass(frozen=True)
class AskConfig:                   # the Ask box, section 9.5
    model: str
    max_turns: int
    seconds: int


@dataclass(frozen=True)
class UsageConfig:
    ceiling_pct: dict[str, float]
    max_age_s: int
    claude_snapshot: str | None    # path of a status-line usage snapshot, if the owner's status line writes one


@dataclass(frozen=True)
class Config:
    server: ServerConfig
    usage: UsageConfig
    agents: dict[str, AgentConfig]
    trackers: dict[str, tuple[str, ...]]
    projects: tuple[Project, ...]
    ask: AskConfig
    term_max_open: int             # [term].max_open
    limits: Limits = Limits()
    pipelines: dict = field(default_factory=dict)     # {kind: Pipeline}
    work: dict = field(default_factory=dict)          # {kind of work: WorkRow}
    rubrics: dict = field(default_factory=dict)       # {name: Rubric}
    workflows: dict = field(default_factory=dict)     # {kind: Workflow}


def check_keys(where, table, allowed):
    if not isinstance(table, dict):
        raise ConfigError(f"{where} must be a table")
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise ConfigError(f"{where}: unknown key(s) {', '.join(unknown)}")


def need(where, table, key, kind):
    if key not in table:
        raise ConfigError(f"{where}: missing {key}")
    value = table[key]
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        raise ConfigError(f"{where}.{key} must be {kind.__name__}")
    return value


def parse_server(raw):
    check_keys("[server]", raw, SECTIONS["server"])
    port = raw.get("port", 8790)
    if not isinstance(port, int) or isinstance(port, bool) or not 0 <= port <= 65535:
        raise ConfigError("[server].port must be an integer from 0 to 65535")
    state_dir = raw.get("state_dir", "~/.local/state/switchyard")
    if not isinstance(state_dir, str) or not state_dir:
        raise ConfigError("[server].state_dir must be a non-empty string")
    state_dir = os.path.realpath(os.path.expanduser(state_dir))        # the deny rule for agents must name the real path
    if "," in state_dir:
        raise ConfigError("[server].state_dir must not contain a comma (it is part of a comma-joined tool rule)")
    return ServerConfig(port=port, state_dir=state_dir)


def parse_ask(raw):
    check_keys("[ask]", raw, SECTIONS["ask"])
    values = dict(ASK_DEFAULTS, **raw)
    if not isinstance(values["model"], str) or not values["model"]:
        raise ConfigError("[ask].model must be a non-empty string")
    for key in ("max_turns", "seconds"):
        if not isinstance(values[key], int) or isinstance(values[key], bool) or values[key] <= 0:
            raise ConfigError(f"[ask].{key} must be a positive integer")
    return AskConfig(**values)


def parse_term(raw):
    check_keys("[term]", raw, SECTIONS["term"])
    value = raw.get("max_open", TERM_MAX_OPEN)
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ConfigError("[term].max_open must be a positive integer")
    return value


def parse_usage(raw):
    check_keys("[usage]", raw, SECTIONS["usage"])
    ceiling = need("[usage]", raw, "ceiling_pct", dict)
    check_keys("[usage].ceiling_pct", ceiling, set(WINDOWS))
    for window in WINDOWS:
        value = ceiling.get(window)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 < value <= 100:
            raise ConfigError(f"[usage].ceiling_pct.{window} must be a number above 0 and at most 100")
    max_age = need("[usage]", raw, "max_age_s", int)
    if max_age <= 0:
        raise ConfigError("[usage].max_age_s must be positive")
    snapshot = raw.get("claude_snapshot")
    if snapshot is not None and not isinstance(snapshot, str):
        raise ConfigError("[usage].claude_snapshot must be str")
    return UsageConfig(ceiling_pct={w: float(ceiling[w]) for w in WINDOWS}, max_age_s=max_age,
                       claude_snapshot=os.path.expanduser(snapshot) if snapshot else None)


def parse_agents(raw):
    if raw is None or raw == {}:
        raise Incomplete("[agents] must define at least one agent")
    if not isinstance(raw, dict):
        raise ConfigError("[agents] must be a table of agents")
    agents = {}
    for name, table in raw.items():
        if name not in AGENT_NAMES:
            raise ConfigError(f"[agents.{name}]: unknown agent; known: {', '.join(AGENT_NAMES)}")
        where = f"[agents.{name}]"
        check_keys(where, table, AGENT_KEYS)
        plugins = parse_plugin_map(where, table.get("plugins", {}))
        guard = table.get("guard_plugin")
        if guard is not None and (not isinstance(guard, str) or not guard):
            raise ConfigError(f"{where}.guard_plugin must be a non-empty string")
        agents[name] = AgentConfig(name=name, command=need(where, table, "command", str),
                                   roles=parse_roles(where, table.get("roles", {})), guard_plugin=guard, plugins=dict(plugins))
    return agents


def tool_list(where, value, role=None):
    if not isinstance(value, list):
        raise ConfigError(f"{where} must be a list of tool patterns")
    for entry in value:
        reason = enforce.forbidden(entry)
        if reason:
            raise ConfigError(f"{where}: {entry!r} {reason}; this is in the fixed forbidden set (design section 10)")
        if role == "read":
            reason = enforce.writes(entry)
            if reason:
                raise ConfigError(f"{where}: {entry!r} {reason}, and the read role is read-only")
    return tuple(value)


def parse_roles(where, raw):
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}.roles must be a table")
    check_keys(f"{where}.roles", raw, set(ROLES))
    roles = {}
    for role, table in raw.items():
        check_keys(f"{where}.roles.{role}", table, {"allow", "deny"})
        roles[role] = RoleTools(allow=tool_list(f"{where}.roles.{role}.allow", table.get("allow", []), role),
                                deny=tuple(table.get("deny", [])))
        if not all(isinstance(d, str) and d for d in roles[role].deny):
            raise ConfigError(f"{where}.roles.{role}.deny must be a list of non-empty strings")
    return roles


def positive(where, table, key):
    value = table.get(key)
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ConfigError(f"{where}.{key} must be a positive integer (a missing or zero cap is rejected)")
    return value


def parse_caps(where, raw):
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} must be a table with turns and seconds (a missing or zero cap is rejected)")
    check_keys(where, raw, {"turns", "seconds"})
    return Caps(turns=positive(where, raw, "turns"), seconds=positive(where, raw, "seconds"))


def parse_limits(raw):
    check_keys("[limits]", raw, SECTIONS["limits"])
    defaults = Limits()
    values = {}
    for key in ("max_parallel", "max_diff_bytes", "max_unreviewed", "max_auto_runs_per_day"):
        values[key] = positive("[limits]", raw, key) if key in raw else getattr(defaults, key)
    per_agent = raw.get("max_parallel_per_agent", defaults.max_parallel_per_agent)
    if not isinstance(per_agent, dict) or not all(k in AGENT_NAMES and isinstance(v, int) and not isinstance(v, bool) and v > 0
                                                  for k, v in per_agent.items()):
        raise ConfigError("[limits].max_parallel_per_agent must map agent names to positive integers")
    return Limits(max_parallel_per_agent=dict(per_agent), **values)


def check_value(where, key, value):
    """A model or an effort that will reach the CLI's argv (workflow.md 5E.1)."""
    if key == "model" and not MODEL_NAME.fullmatch(value):
        raise ConfigError(f"{where}.model must start with a letter or digit and hold only letters, digits and . _ : [ ] - (it is passed to the CLI)")
    if key == "effort" and value not in EFFORTS:
        raise ConfigError(f"{where}.effort must be one of {EFFORTS}")
    return value


def parse_choice(where, table):
    """{model?, effort?} of an auto.low or auto.high table."""
    if not isinstance(table, dict):
        raise ConfigError(f"{where} must be a table")
    check_keys(where, table, {"model", "effort"})
    return {k: check_value(where, k, need(where, table, k, str)) for k in ("model", "effort") if k in table}


def check_guard_stays_on(agents, work):
    """The guard plugin cannot be switched off, by an agent's map or by a kind of work's (workflow.md 5F.3)."""
    for agent in agents.values():
        if agent.guard_plugin and agent.plugins.get(agent.guard_plugin) is False:
            raise ConfigError(f"[agents.{agent.name}].plugins: the guard plugin {agent.guard_plugin} cannot be switched off")
        for kind, row in work.items():
            if agent.guard_plugin and row.plugins and row.plugins.get(agent.guard_plugin) is False:
                raise ConfigError(f"[work.{kind}].plugins: the guard plugin {agent.guard_plugin} of [agents.{agent.name}] cannot be switched off")


def parse_plugin_map(where, plugins):
    if not isinstance(plugins, dict) or not all(isinstance(k, str) and k and isinstance(v, bool) for k, v in plugins.items()):
        raise ConfigError(f"{where}.plugins must map plugin ids to true or false")
    return dict(plugins)


def parse_work(raw):
    if not isinstance(raw, dict):
        raise ConfigError("[work] must be a table")
    out = {}
    for name, table in raw.items():
        where = f"[work.{name}]"
        if name not in WORK_KINDS:
            raise ConfigError(f"{where}: the kinds of work are {WORK_KINDS}")
        if not isinstance(table, dict):
            raise ConfigError(f"{where} must be a table")
        check_keys(where, table, WORK_KEYS)
        values = {k: check_value(where, k, need(where, table, k, str)) for k in ("model", "effort") if k in table}
        if "plugins" in table:
            values["plugins"] = parse_plugin_map(where, table["plugins"])
        auto = None
        if "auto" in table:
            a = table["auto"]
            if not isinstance(a, dict):
                raise ConfigError(f"{where}.auto must be a table")
            check_keys(f"{where}.auto", a, AUTO_KEYS)
            parts = {}
            for side in ("low", "high"):
                if side in a:
                    parts[side] = parse_choice(f"{where}.auto.{side}", a[side])
            if "low_at_pct" in a:
                v = a["low_at_pct"]
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not 1 <= v <= 100:
                    raise ConfigError(f"{where}.auto.low_at_pct must be a number from 1 to 100")
                parts["low_at_pct"] = float(v)
            if "high_at_criteria" in a:
                v = a["high_at_criteria"]
                if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                    raise ConfigError(f"{where}.auto.high_at_criteria must be an integer of 1 or more")
                parts["high_at_criteria"] = v
            auto = AutoRule(**parts)
        out[name] = WorkRow(auto=auto, **values)
    return out


def parse_stage(where, table, agents):
    if not isinstance(table, dict):
        raise ConfigError(f"{where} must be a table")
    check_keys(where, table, STAGE_KEYS)
    name = need(where, table, "name", str)
    where = f"{where} {name!r}"
    role = need(where, table, "role", str)
    if role not in ROLES:
        raise ConfigError(f"{where}.role must be one of {ROLES}")
    agent = need(where, table, "agent", str)
    if agent != "author" and agent not in AGENT_NAMES:
        raise ConfigError(f"{where}.agent must be \"author\" or one of {AGENT_NAMES}")
    if agent != "author" and agent not in ARGV_AGENTS:
        raise ConfigError(f"{where}.agent {agent!r} has a driver without argv: it runs no stages yet")
    if agent != "author" and agent not in agents:
        raise ConfigError(f"{where}.agent {agent!r} is not defined in [agents]")
    when = table.get("when", "always")
    if when not in WHEN:
        raise ConfigError(f"{where}.when must be one of {WHEN}")
    asks = table.get("asks", False)
    if not isinstance(asks, bool):
        raise ConfigError(f"{where}.asks must be true or false")
    optional = {}
    for key in ("model", "effort"):
        if key in table:
            optional[key] = check_value(where, key, need(where, table, key, str))
    if "work" in table:
        optional["work"] = need(where, table, "work", str)
        if optional["work"] not in WORK_KINDS:
            raise ConfigError(f"{where}.work must be one of {WORK_KINDS}")
    return StageSpec(name=name, role=role, agent=agent, prompt=need(where, table, "prompt", str),
                     caps=parse_caps(f"{where}.caps", table.get("caps")), when=when, asks=asks, **optional)


def parse_pipelines(raw, agents):
    if not isinstance(raw, dict):
        raise ConfigError("[pipelines] must be a table")
    pipelines = {}
    for kind, table in raw.items():
        where = f"[pipelines.{kind}]"
        if not PIPELINE_NAME.fullmatch(kind):
            raise ConfigError(f"{where}: a pipeline name may use only letters, digits, _ and -")
        if not isinstance(table, dict):
            raise ConfigError(f"{where} must be a table")
        check_keys(where, table, PIPELINE_KEYS)
        output = need(where, table, "output", str)
        if output not in ("pr", "report", "design"):
            raise ConfigError(f"{where}.output must be \"pr\", \"report\" or \"design\"")
        stages = need(where, table, "stages", list)
        if not stages:
            raise ConfigError(f"{where}.stages must not be empty")
        specs = tuple(parse_stage(f"{where}.stages", t, agents) for t in stages)
        for spec in specs:
            if spec.agent != "author" and spec.role not in agents[spec.agent].roles:
                raise ConfigError(f"{where}.stages {spec.name!r}: [agents.{spec.agent}] has no roles.{spec.role}")
        if len({s.name for s in specs}) != len(specs):
            raise ConfigError(f"{where}.stages: duplicate stage name")
        writes = any(s.role == "write" for s in specs)
        if output == "report" and writes:
            raise ConfigError(f"{where}: a report pipeline has read stages only")
        if output in ("pr", "design") and not writes:
            raise ConfigError(f"{where}: a {output} pipeline needs a write stage")
        source = table.get("proposals_from")
        if source is not None and (not isinstance(source, str) or source not in {s.name for s in specs}):
            raise ConfigError(f"{where}.proposals_from must name one of the pipeline's stages")
        pipelines[kind] = Pipeline(output=output, run_caps=parse_caps(f"{where}.run_caps", table.get("run_caps")), stages=specs,
                                   proposals_from=source)
    return pipelines


def parse_project_extras(where, table):
    """The S§6.1 project keys beyond the tracker's: worktree setup, dispatch, branch and extra tools."""
    out = {}
    if "worktree_setup" in table:
        setup = table["worktree_setup"]
        if not isinstance(setup, list) or not all(isinstance(a, list) and a and all(isinstance(w, str) and w for w in a) for a in setup):
            raise ConfigError(f"{where}.worktree_setup must be a list of non-empty argv lists")
        out["worktree_setup"] = tuple(tuple(a) for a in setup)
    if "auto_dispatch" in table:
        out["auto_dispatch"] = need(where, table, "auto_dispatch", bool)
        if out["auto_dispatch"] and not (table.get("state_in_progress") and table.get("state_in_review")):
            raise ConfigError(f"{where}: auto_dispatch needs state_in_progress and state_in_review, or an unattended run is invisible in the tracker")
    for key in ("default_kind", "worktree_dir", "branch"):
        if key in table:
            out[key] = need(where, table, key, str)
            if not out[key]:
                raise ConfigError(f"{where}.{key} must not be empty")
    if "default_kind" in out and not PIPELINE_NAME.fullmatch(out["default_kind"]):
        raise ConfigError(f"{where}.default_kind may use only letters, digits, _ and -")
    if "worktree_dir" in out and (os.path.isabs(out["worktree_dir"]) or ".." in out["worktree_dir"].split("/")):
        raise ConfigError(f"{where}.worktree_dir must be relative to the repository and stay inside it")
    if "branch" in out:
        try:
            parts = list(string.Formatter().parse(out["branch"]))
        except ValueError as err:
            raise ConfigError(f"{where}.branch is not a valid template: {err}") from None
        fields = {f for _, f, _, _ in parts if f is not None}
        if "run8" not in fields or not fields <= BRANCH_FIELDS or any(spec or conv for _, f, spec, conv in parts if f is not None):
            raise ConfigError(f"{where}.branch must contain {{run8}} and use only plain {{key}} and {{run8}}, so every run gets a new branch")
    if "extra_allow" in table:
        extra = table["extra_allow"]
        if not isinstance(extra, dict):
            raise ConfigError(f"{where}.extra_allow must be a table")
        check_keys(f"{where}.extra_allow", extra, set(ROLES))
        out["extra_allow"] = {role: tool_list(f"{where}.extra_allow.{role}", value, role) for role, value in extra.items()}
    return out


class Command(tuple):
    """A tracker's command, still a tuple of strings for every caller, with the names of the variables it is declared to take
    (design workflow.md 5C.1). `tracker.run` reads the attributes with `getattr`, so a bare tuple works too."""

    def __new__(cls, parts, env=(), secrets=(), state_dir=None):
        self = super().__new__(cls, parts)
        self.env, self.secrets, self.state_dir = tuple(env), tuple(secrets), state_dir
        return self


def parse_names(where, tracker, table, key, claimed):
    names = table.get(key, [])
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise ConfigError(f"{where}.{key} must be a list of strings")
    for n in names:
        problem = credentials.check_name(f"{where}.{key}", tracker, n)
        if problem:
            raise ConfigError(problem)
        if n in claimed:
            raise ConfigError(f"{where}.{key}: {n!r} is already declared ({claimed[n]})")
        claimed[n] = f"{where}.{key}"
    return names


def parse_trackers(raw, state_dir=None):
    if not isinstance(raw, dict):
        raise ConfigError("[trackers] must be a table")
    trackers, claimed = {}, {}
    for name, table in raw.items():
        check_keys(f"[trackers.{name}]", table, TRACKER_KEYS)
        command = need(f"[trackers.{name}]", table, "command", list)
        if not command or not all(isinstance(part, str) and part for part in command):
            raise ConfigError(f"[trackers.{name}].command must be a non-empty list of strings")
        where = f"[trackers.{name}]"
        env = parse_names(where, name, table, "env", claimed)
        secrets = parse_names(where, name, table, "secrets", claimed)
        trackers[name] = Command(command, env, secrets, state_dir)
    return trackers


def parse_projects(raw, agents, trackers):
    if raw is None or raw == []:
        raise Incomplete("[[projects]] must list at least one project")
    if not isinstance(raw, list):
        raise ConfigError("[[projects]] must be a list of tables")
    projects, seen = [], set()
    for i, table in enumerate(raw):
        where = f"[[projects]] #{i + 1}"
        if not isinstance(table, dict):
            raise ConfigError(f"{where} must be a table")
        pid = need(where, table, "id", str)
        where = f"[[projects]] {pid!r}"
        check_keys(where, table, PROJECT_KEYS)
        if pid in seen:
            raise ConfigError(f"{where}: duplicate id")
        seen.add(pid)
        repo = need(where, table, "repo", str)
        if not os.path.isabs(repo) or not os.path.isdir(repo):
            raise ConfigError(f"{where}.repo must be an absolute path to an existing directory")
        tracker = need(where, table, "tracker", str)
        if tracker not in trackers:
            raise ConfigError(f"{where}.tracker {tracker!r} is not defined in [trackers]")
        author = table.get("author", "claude")
        if author not in agents:
            raise ConfigError(f"{where}.author {author!r} is not defined in [agents]")
        names = {}
        for key in ("state_in_progress", "state_in_review", "state_done"):
            if key in table:
                names[key] = need(where, table, key, str)
                if not names[key].strip():
                    raise ConfigError(f"{where}.{key} must not be empty")
        if names.get("state_in_progress") is not None and names.get("state_in_progress") == names.get("state_in_review"):
            raise ConfigError(f"{where}: state_in_progress and state_in_review must be different states")
        if names.get("state_done") is not None and names["state_done"] in (names.get("state_in_progress"), names.get("state_in_review")):
            raise ConfigError(f"{where}: state_done must differ from state_in_progress and state_in_review")
        projects.append(Project(id=pid, repo=os.path.realpath(repo), default_branch=need(where, table, "default_branch", str),
                                tracker=tracker, tracker_project=need(where, table, "tracker_project", str), author=author,
                                **names, **parse_project_extras(where, table)))
    return tuple(projects)


def check_pipelines_against_projects(projects, pipelines, agents):
    """What needs both: `author` stages resolve per project to an agent that can run them, and a project's
    default_kind names a pipeline once pipelines are configured."""
    for project in projects:
        if project.default_kind in pipelines and pipelines[project.default_kind].output == "design":
            raise ConfigError(f"[[projects]] {project.id!r}.default_kind {project.default_kind!r} is a design pipeline: it runs only as the design phase of a workflow")
        if pipelines and project.default_kind not in pipelines:
            raise ConfigError(f"[[projects]] {project.id!r}.default_kind {project.default_kind!r} is not a pipeline in [pipelines]")
        for kind, pipeline in pipelines.items():
            for spec in pipeline.stages:
                if spec.agent != "author":
                    continue
                where = f"[pipelines.{kind}] stage {spec.name!r} (agent \"author\") for project {project.id!r}"
                if project.author not in ARGV_AGENTS:
                    raise ConfigError(f"{where}: author {project.author!r} has a driver without argv: it runs no stages yet")
                if spec.role not in agents[project.author].roles:
                    raise ConfigError(f"{where}: [agents.{project.author}] has no roles.{spec.role}")


def parse(raw):
    check_keys("config", raw, set(SECTIONS))
    check_keys("[laws]", raw.get("laws", {}), SECTIONS["laws"])
    server = parse_server(raw.get("server", {}))
    agents = parse_agents(raw.get("agents"))
    trackers = parse_trackers(raw.get("trackers", {}), server.state_dir)
    projects = parse_projects(raw.get("projects"), agents, trackers)
    pipelines = parse_pipelines(raw.get("pipelines", {}), agents)
    check_pipelines_against_projects(projects, pipelines, agents)
    work = parse_work(raw.get("work", {}))
    check_guard_stays_on(agents, work)
    rubrics = parse_rubrics(raw.get("rubrics", {}))
    workflows = parse_workflows(raw.get("workflows", {}), pipelines, rubrics)
    return Config(rubrics=rubrics, workflows=workflows, server=server, usage=parse_usage(raw.get("usage", {})),
                  agents=agents, trackers=trackers, projects=projects,
                  ask=parse_ask(raw.get("ask", {})), term_max_open=parse_term(raw.get("term", {})),
                  limits=parse_limits(raw.get("limits", {})), pipelines=pipelines, work=work)


USAGE_DEFAULTS = {"ceiling_pct": {"five_hour": 80, "seven_day": 85}, "max_age_s": 900}      # S§14.2, as `init` writes them


RUBRIC_KEYS, DIMENSION_KEYS, WORKFLOW_KEYS, PHASE_KEYS = {"dimensions"}, {"id", "question", "high_means"}, {"phases", "design_dir", "max_revisions"}, {"name", "pipeline", "rubric"}
DIMENSION_ID = re.compile(r"[a-z][a-z0-9_]*")


def parse_rubrics(raw):
    """[rubrics.<name>] (workflow.md 6.4): dimensions, each with an id, the question and what a 10 means."""
    if not isinstance(raw, dict):
        raise ConfigError("[rubrics] must be a table")
    out = {}
    for name, table in raw.items():
        where = f"[rubrics.{name}]"
        if not PIPELINE_NAME.fullmatch(name):
            raise ConfigError(f"{where}: a rubric name may use only letters, digits, _ and -")
        check_keys(where, table, RUBRIC_KEYS)
        listed = need(where, table, "dimensions", list)
        if not listed:
            raise ConfigError(f"{where}.dimensions must not be empty")
        dims = []
        for entry in listed:
            check_keys(f"{where}.dimensions", entry, DIMENSION_KEYS)
            dim = Dimension(id=need(f"{where}.dimensions", entry, "id", str), question=need(f"{where}.dimensions", entry, "question", str),
                            high_means=need(f"{where}.dimensions", entry, "high_means", str))
            if not DIMENSION_ID.fullmatch(dim.id):
                raise ConfigError(f"{where}.dimensions: id {dim.id!r} may use only lower-case letters, digits and _")
            if not dim.question.strip() or not dim.high_means.strip():
                raise ConfigError(f"{where}.dimensions {dim.id!r}: question and high_means must not be empty")
            dims.append(dim)
        if len({d.id for d in dims}) != len(dims):
            raise ConfigError(f"{where}.dimensions: duplicate id")
        out[name] = Rubric(name=name, dimensions=tuple(dims))
    return out


def parse_workflows(raw, pipelines, rubrics):
    """[workflows.<kind>] (workflow.md 6.2): a design phase first when present, then the implement phase run once per child."""
    if not isinstance(raw, dict):
        raise ConfigError("[workflows] must be a table")
    out = {}
    for kind, table in raw.items():
        where = f"[workflows.{kind}]"
        if not PIPELINE_NAME.fullmatch(kind):
            raise ConfigError(f"{where}: a kind may use only letters, digits, _ and -")
        check_keys(where, table, WORKFLOW_KEYS)
        listed = need(where, table, "phases", list)
        phases = []
        for entry in listed:
            check_keys(f"{where}.phases", entry, PHASE_KEYS)
            phase = Phase(name=need(f"{where}.phases", entry, "name", str), pipeline=need(f"{where}.phases", entry, "pipeline", str),
                          rubric=need(f"{where}.phases", entry, "rubric", str) if "rubric" in entry else None)
            if phase.name not in ("design", "implement"):
                raise ConfigError(f"{where}.phases: name must be \"design\" or \"implement\"")
            if phase.pipeline not in pipelines:
                raise ConfigError(f"{where}.phases {phase.name!r}: {phase.pipeline!r} is not a pipeline in [pipelines]")
            if phase.rubric is not None and phase.rubric not in rubrics:
                raise ConfigError(f"{where}.phases {phase.name!r}: {phase.rubric!r} is not a rubric in [rubrics]")
            if phase.name == "design" and pipelines[phase.pipeline].output != "design":
                raise ConfigError(f"{where}.phases \"design\": [pipelines.{phase.pipeline}].output must be \"design\"")
            if phase.name == "implement" and pipelines[phase.pipeline].output != "pr":
                raise ConfigError(f"{where}.phases \"implement\": [pipelines.{phase.pipeline}].output must be \"pr\"")
            phases.append(phase)
        names = [p.name for p in phases]
        if not phases or len(set(names)) != len(names) or ("design" in names and names[0] != "design"):
            raise ConfigError(f"{where}.phases must list each of design and implement at most once, design first")
        design_dir = need(where, table, "design_dir", str) if "design_dir" in table else "docs/designs"
        if not design_dir or "\\" in design_dir or os.path.isabs(design_dir) or any(not seg or seg.startswith(".") for seg in design_dir.split("/")):
            raise ConfigError(f"{where}.design_dir must be a relative path of plain segments inside the repository (no empty, dotted or backslash parts)")
        revisions = positive(where, table, "max_revisions") if "max_revisions" in table else 3
        out[kind] = Workflow(kind=kind, phases=tuple(phases), design_dir=design_dir, max_revisions=revisions)
    return out


def parse_partial(raw):
    """The config of what is set so far, for setup mode (workflow.md 5C.3): agents, trackers and projects are parsed when
    present and empty when not, `[usage]` takes the S§14.2 values when absent. A wrong value is still a ConfigError."""
    server = parse_server(raw.get("server", {}))
    agents = parse_agents(raw["agents"]) if raw.get("agents") not in (None, {}) else {}
    trackers = parse_trackers(raw.get("trackers", {}), server.state_dir)
    projects = parse_projects(raw["projects"], agents, trackers) if raw.get("projects") not in (None, []) else ()
    pipelines = parse_pipelines(raw.get("pipelines", {}), agents)
    rubrics = parse_rubrics(raw.get("rubrics", {}))
    return Config(server=server, usage=parse_usage(raw.get("usage", USAGE_DEFAULTS)), agents=agents, trackers=trackers,
                  projects=projects, ask=parse_ask(raw.get("ask", {})), term_max_open=parse_term(raw.get("term", {})),
                  limits=parse_limits(raw.get("limits", {})), pipelines=pipelines, work=parse_work(raw.get("work", {})),
                  rubrics=rubrics, workflows=parse_workflows(raw.get("workflows", {}), pipelines, rubrics))


def load_layers(path):
    """(the file's raw config, the settings overlay, the two merged). The overlay is found in the state_dir the file names.
    A file that does not exist is an empty config (setup mode, workflow.md 5C.3); one that exists and does not parse is an error."""
    from . import settings
    try:
        with open(path, "rb") as f:
            file_raw = tomllib.load(f)
    except FileNotFoundError:
        file_raw = {}
    except (OSError, tomllib.TOMLDecodeError) as err:
        raise ConfigError(f"{path}: {err}") from None
    overlay = settings.read(parse_server(file_raw.get("server", {})).state_dir)
    return file_raw, overlay, settings.effective(file_raw, overlay)


def load(path):
    file_raw, overlay, merged = load_layers(path)
    try:
        return parse(merged)
    except Incomplete:
        raise
    except ConfigError as err:
        if overlay:                    # say where the cause may be, and that the file alone is checked separately
            from . import settings
            try:
                parse(file_raw)
                alone = f"{path} alone is valid"
            except ConfigError:
                alone = f"{path} is not valid either"
            where = settings.path(parse_server(file_raw.get("server", {})).state_dir)
            raise ConfigError(f"{err} (the settings overlay {where} is merged over {path}; {alone}. "
                              f"Fix or delete the overlay to start again)") from None
        raise
