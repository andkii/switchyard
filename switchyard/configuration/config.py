"""Parse switchyard.toml into config dataclasses and reject invalid config at start.

Design: docs/designs/switchyard.md section 6.1. Keys the design defines for later phases are accepted
but their values are not yet validated; any other key is an error, so a typo does not pass silently.
"""
import os
import re
import tomllib
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from . import schema
from ..core import credentials, logs
from ..core.model import AGENT_NAMES, FINDINGS_FIX, AgentConfig, AutoRule, Caps, Check, Dimension, Limits, Phase, Pipeline, Project, Retention, Rubric, RoleTools, StageSpec, TestCommand, Workflow, WorkRow

SECTIONS = {
    "server": None,          # a model in schema.py, as usage, limits and term
    "usage": None,
    "limits": None,          # P2/P3
    "agents": None,          # one table per agent
    "trackers": None,        # one table per tracker
    "projects": None,        # array of tables
    "pipelines": None,       # P2
    "work": None,            # one table per kind of work, schema.WORK_KINDS (workflow.md 5E)
    "rubrics": None,         # one table per rubric (workflow.md 6.4)
    "workflows": None,       # one table per kind (workflow.md 6.2)
    "laws": {"repo", "file"},                                                            # P4
    "assistant": None,
    "term": None,
    "retention": None,       # what the sweep removes and what doctor warns about (observability.md 4.4)
}
DEFAULT_PATH = os.path.expanduser("~/.config/switchyard/switchyard.toml")
ARGV_AGENTS = ("claude",)          # agents whose driver builds a stage argv (Codex: P4)
PIPELINE_NAME = re.compile(schema.NAME_PATTERN)
LOG = logs.logger("web")


class ConfigError(ValueError):
    """A config that does not parse. `problems` is the list `[{path, message}]` of the settings that are wrong when the error names them (the page marks
    each one); it is empty for a rule that spans tables, whose message is the whole text."""
    def __init__(self, message="", problems=()):
        super().__init__(message)
        self.problems = list(problems)


class Incomplete(ConfigError):
    """The config lacks a part that setup adds (no agent, no project); a wrong value is a plain ConfigError (workflow.md 5C.3)."""


@dataclass(frozen=True)
class ServerConfig:
    port: int
    state_dir: str                 # absolute
    public_origin: str | None = None      # the https origin of remote access, accepted beside the loopback ones (S§9.2)
    local_network: bool = False           # listen on all interfaces and accept local network addresses (S§9.2)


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
    term_max_open: int             # [term].max_open
    assistant_model: str           # [assistant].model
    limits: Limits = Limits()
    pipelines: dict = field(default_factory=dict)     # {kind: Pipeline}
    work: dict = field(default_factory=dict)          # {kind of work: WorkRow}
    rubrics: dict = field(default_factory=dict)       # {name: Rubric}
    workflows: dict = field(default_factory=dict)     # {kind: Workflow}
    retention: Retention = Retention()


def check_keys(where, table, allowed):
    if not isinstance(table, dict):
        raise ConfigError(f"{where} must be a table")
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise ConfigError(f"{where}: unknown key(s) {', '.join(unknown)}")


def describe(err, where):
    """What a pydantic error says, worded as the other config errors are: `[table].key ...`, with the path of the field that is wrong."""
    first = err.errors()[0]
    message = first["msg"].removeprefix("Value error, ")
    def at(loc):
        return where + "".join(f".{part}" if isinstance(part, str) else f"[{part}]" for part in loc)
    parent = first["loc"][:-1]
    if first["type"] == "extra_forbidden":
        unknown = [e["loc"][-1] for e in err.errors() if e["type"] == "extra_forbidden" and e["loc"][:-1] == parent]
        return f"{at(parent)}: unknown key(s) {', '.join(sorted(map(str, unknown)))}"
    if first["type"] == "missing":
        return f"{at(parent)}: missing {first['loc'][-1]}"
    return f"{at(first['loc'])}: {message}"


def problems_of(err, raw, path):
    """The settings a pydantic error names, as `{path, message}` for the page: `path` is where the table sits in the config, and an entry of a list that
    the overlay merges by a key (a pipeline's stages) is named by that key, as the page names it. A missing or unknown key marks the table it is in."""
    from . import settings                     # settings imports this module at load, so not at the top
    out, seen = [], set()
    for e in err.errors():
        loc = e["loc"]
        if e["type"] in ("extra_forbidden", "missing"):
            loc, message = loc[:-1], (f"unknown key {e['loc'][-1]}" if e["type"] == "extra_forbidden" else f"missing {e['loc'][-1]}")
        else:
            message = e["msg"].removeprefix("Value error, ")
        node, where = raw, tuple(path)
        for part in loc:
            if isinstance(part, int) and isinstance(node, list):
                element = node[part] if part < len(node) else None
                key = settings.key_of(where)
                node, part = element, (element[key] if key and isinstance(element, dict) and isinstance(element.get(key), str) else part)
            elif isinstance(node, dict):
                node = node.get(part)
            else:
                node = None
            where += (part,)
        if (where, message) not in seen:
            seen.add((where, message))
            out.append({"path": list(where), "message": message})
    return out


def validate(model, raw, where, path=()):
    """A table of the config as its model in `schema.py`; a ConfigError that names the field when it does not fit. `path` is where the table sits in the config."""
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} must be a table", [{"path": list(path), "message": "must be a table"}] if path else ())
    try:
        return model.model_validate(raw)
    except ValidationError as err:
        raise ConfigError(describe(err, where), problems_of(err, raw, path) if path else ()) from None


def parse_server(raw):
    table = validate(schema.Server, raw, "[server]", ("server",))
    state_dir = os.path.realpath(os.path.expanduser(table.state_dir))        # the deny rule for agents must name the real path
    if "," in state_dir:
        raise ConfigError("[server].state_dir must not contain a comma (it is part of a comma-joined tool rule)")
    return ServerConfig(port=table.port, state_dir=state_dir, public_origin=table.public_origin, local_network=table.local_network)


def parse_assistant(raw):
    return validate(schema.Assistant, raw, "[assistant]", ("assistant",)).model


def parse_term(raw):
    return validate(schema.Term, raw, "[term]", ("term",)).max_open


def parse_usage(raw):
    table = validate(schema.Usage, raw, "[usage]", ("usage",))
    return UsageConfig(ceiling_pct=table.ceiling_pct.model_dump(), max_age_s=table.max_age_s,
                       claude_snapshot=os.path.expanduser(table.claude_snapshot) if table.claude_snapshot else None)


def parse_agents(raw):
    if raw is None or raw == {}:
        raise Incomplete("[agents] must define at least one agent")
    if not isinstance(raw, dict):
        raise ConfigError("[agents] must be a table of agents")
    agents = {}
    for name, table in raw.items():
        if name not in AGENT_NAMES:
            raise ConfigError(f"[agents.{name}]: unknown agent; known: {', '.join(AGENT_NAMES)}")
        entry = validate(schema.Agent, table, f"[agents.{name}]", ("agents", name))
        roles = {role: RoleTools(allow=tuple(tools.allow), deny=tuple(tools.deny)) for role, tools in entry.roles if tools is not None}
        agents[name] = AgentConfig(name=name, command=entry.command, roles=roles, guard_plugin=entry.guard_plugin, plugins=dict(entry.plugins))
    return agents


def parse_limits(raw):
    return Limits(**validate(schema.Limits, raw, "[limits]", ("limits",)).model_dump())


def parse_retention(raw):
    return Retention(**validate(schema.Retention, raw, "[retention]", ("retention",)).model_dump())


def check_guard_stays_on(agents, work):
    """The guard plugin cannot be switched off, by an agent's map or by a kind of work's (workflow.md 5F.3)."""
    for agent in agents.values():
        if agent.guard_plugin and agent.plugins.get(agent.guard_plugin) is False:
            raise ConfigError(f"[agents.{agent.name}].plugins: the guard plugin {agent.guard_plugin} cannot be switched off")
        for kind, row in work.items():
            if agent.guard_plugin and row.plugins and row.plugins.get(agent.guard_plugin) is False:
                raise ConfigError(f"[work.{kind}].plugins: the guard plugin {agent.guard_plugin} of [agents.{agent.name}] cannot be switched off")


def parse_work(raw):
    if not isinstance(raw, dict):
        raise ConfigError("[work] must be a table")
    out = {}
    for name, table in raw.items():
        where = f"[work.{name}]"
        if name not in schema.WORK_KINDS:
            raise ConfigError(f"{where}: the kinds of work are {schema.WORK_KINDS}")
        row = validate(schema.Work, table, where, ("work", name))
        auto = AutoRule(**row.auto.model_dump(exclude_none=True)) if row.auto is not None else None
        out[name] = WorkRow(model=row.model, effort=row.effort, auto=auto, plugins=row.plugins)
    return out


def parse_pipelines(raw, agents):
    if not isinstance(raw, dict):
        raise ConfigError("[pipelines] must be a table")
    pipelines = {}
    for kind, table in raw.items():
        where = f"[pipelines.{kind}]"
        if not PIPELINE_NAME.fullmatch(kind):
            raise ConfigError(f"{where}: a pipeline name may use only letters, digits, _ and -")
        entry = validate(schema.Pipeline, table, where, ("pipelines", kind))
        stage_fields: list[dict[str, Any]] = [{**stage.model_dump(), "caps": Caps(**stage.caps.model_dump())} for stage in entry.stages]
        specs = tuple(StageSpec(**fields) for fields in stage_fields)
        for spec in specs:
            if spec.name == FINDINGS_FIX:
                raise ConfigError(f"{where}.stages {spec.name!r}: this name is the stage a sent-back run adds; choose another")
            if spec.agent != "author" and spec.agent not in ARGV_AGENTS:
                raise ConfigError(f"{where}.stages {spec.name!r}.agent {spec.agent!r} has a driver without argv: it runs no stages yet")
            if spec.agent != "author" and spec.agent not in agents:
                raise ConfigError(f"{where}.stages {spec.name!r}.agent {spec.agent!r} is not defined in [agents]")
            if spec.agent != "author" and spec.role not in agents[spec.agent].roles:
                raise ConfigError(f"{where}.stages {spec.name!r}: [agents.{spec.agent}] has no roles.{spec.role}")
        pipelines[kind] = Pipeline(output=entry.output, run_caps=Caps(**entry.run_caps.model_dump()), stages=specs, proposals_from=entry.proposals_from)
    return pipelines


class Command(tuple):
    """A tracker's command, still a tuple of strings for every caller, with the names of the variables it is declared to take
    (design workflow.md 5C.1). `tracker.run` reads the attributes with `getattr`, so a bare tuple works too."""

    env: tuple
    secrets: tuple
    state_dir: str | None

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
        where = f"[trackers.{name}]"
        entry = validate(schema.Tracker, table, where, ("trackers", name))
        env = parse_names(where, name, {"env": entry.env}, "env", claimed)
        secrets = parse_names(where, name, {"secrets": entry.secrets}, "secrets", claimed)
        trackers[name] = Command(entry.command, env, secrets, state_dir)
    return trackers


def parse_projects(raw, agents, trackers):
    if raw is None or raw == []:
        raise Incomplete("[[projects]] must list at least one project")
    if not isinstance(raw, list):
        raise ConfigError("[[projects]] must be a list of tables")
    projects, seen = [], set()
    for i, table in enumerate(raw):
        pid = table.get("id") if isinstance(table, dict) else None
        where = f"[[projects]] {pid!r}" if isinstance(pid, str) else f"[[projects]] #{i + 1}"
        entry = validate(schema.Project, table, where, ("projects", pid) if isinstance(pid, str) else ())
        if entry.id in seen:
            raise ConfigError(f"{where}: duplicate id")
        seen.add(entry.id)
        if not os.path.isabs(entry.repo) or not os.path.isdir(entry.repo):
            raise ConfigError(f"{where}.repo must be an absolute path to an existing directory")
        if entry.tracker not in trackers:
            raise ConfigError(f"{where}.tracker {entry.tracker!r} is not defined in [trackers]")
        if entry.author not in agents:
            raise ConfigError(f"{where}.author {entry.author!r} is not defined in [agents]")
        values = entry.model_dump(exclude={"extra_allow", "worktree_setup", "tests", "assistant_may"})
        extra = entry.extra_allow
        projects.append(Project(**{**values, "repo": os.path.realpath(entry.repo)},
                                worktree_setup=tuple(tuple(argv) for argv in entry.worktree_setup),
                                assistant_may=tuple(entry.assistant_may),
                                tests=test_command(entry.tests) if entry.tests else None,
                                extra_allow={role: tuple(tools) for role, tools in extra if tools is not None} if extra else {}))
    return tuple(projects)


def test_command(entry):
    """The runtime form of a project's `tests` table."""
    return TestCommand(command=tuple(entry.command), cwd=entry.cwd, timeout_s=entry.timeout_s, max_output_bytes=entry.max_output_bytes,
                       env=tuple(entry.env), kind=entry.kind, sandbox=entry.sandbox, network=entry.network,
                       checks=tuple(Check(name=c.name, command=tuple(c.command)) for c in entry.checks))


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
                  term_max_open=parse_term(raw.get("term", {})),
                  assistant_model=parse_assistant(raw.get("assistant", {})),
                  limits=parse_limits(raw.get("limits", {})), pipelines=pipelines, work=work, retention=parse_retention(raw.get("retention", {})))


USAGE_DEFAULTS = {"ceiling_pct": {"five_hour": 80, "seven_day": 85}, "max_age_s": 900}      # S§14.2, as `init` writes them


def parse_rubrics(raw):
    """[rubrics.<name>] (workflow.md 6.4): dimensions, each with an id, the question and what a 10 means."""
    if not isinstance(raw, dict):
        raise ConfigError("[rubrics] must be a table")
    out = {}
    for name, table in raw.items():
        where = f"[rubrics.{name}]"
        if not PIPELINE_NAME.fullmatch(name):
            raise ConfigError(f"{where}: a rubric name may use only letters, digits, _ and -")
        entry = validate(schema.Rubric, table, where, ("rubrics", name))
        out[name] = Rubric(name=name, dimensions=tuple(Dimension(**d.model_dump()) for d in entry.dimensions))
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
        entry = validate(schema.Workflow, table, where, ("workflows", kind))
        for phase in entry.phases:
            if phase.pipeline not in pipelines:
                raise ConfigError(f"{where}.phases {phase.name!r}: {phase.pipeline!r} is not a pipeline in [pipelines]")
            if phase.rubric is not None and phase.rubric not in rubrics:
                raise ConfigError(f"{where}.phases {phase.name!r}: {phase.rubric!r} is not a rubric in [rubrics]")
            if phase.name == "design" and pipelines[phase.pipeline].output != "design":
                raise ConfigError(f"{where}.phases \"design\": [pipelines.{phase.pipeline}].output must be \"design\"")
            if phase.name == "implement" and pipelines[phase.pipeline].output != "pr":
                raise ConfigError(f"{where}.phases \"implement\": [pipelines.{phase.pipeline}].output must be \"pr\"")
        out[kind] = Workflow(kind=kind, phases=tuple(Phase(**p.model_dump()) for p in entry.phases), design_dir=entry.design_dir, max_revisions=entry.max_revisions)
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
                  projects=projects, term_max_open=parse_term(raw.get("term", {})),
                  assistant_model=parse_assistant(raw.get("assistant", {})),
                  limits=parse_limits(raw.get("limits", {})), pipelines=pipelines, work=parse_work(raw.get("work", {})),
                  rubrics=rubrics, workflows=parse_workflows(raw.get("workflows", {}), pipelines, rubrics),
                  retention=parse_retention(raw.get("retention", {})))


_ask_warned = set()          # config paths already warned about: the page reads the layers on many requests


def load_layers(path):
    """(the file's raw config, the settings overlay, the two merged). The overlay is found in the state_dir the file names.
    A file that does not exist is an empty config (setup mode, workflow.md 5C.3); one that exists and does not parse is an error.
    An [ask] section, of the removed Ask box, is left out of all three and warned about once in a process."""
    from . import settings
    try:
        with open(path, "rb") as f:
            file_raw = tomllib.load(f)
    except FileNotFoundError:
        file_raw = {}
    except (OSError, tomllib.TOMLDecodeError) as err:
        raise ConfigError(f"{path}: {err}") from None
    overlay = settings.read(parse_server(file_raw.get("server", {})).state_dir)
    held = [name for name, layer in ((path, file_raw), ("the settings saved on the page", overlay)) if layer.pop("ask", None) is not None]
    if held and path not in _ask_warned:
        _ask_warned.add(path)
        LOG.warn(f"[ask] is ignored (in {' and '.join(held)}): the Ask box was removed, and the assistants replace it ([assistant]). "
                 "Delete it from the file; a saved setting is dropped at the next save")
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
