"""The configuration's declared shape (docs/designs/settings.md): one pydantic model per table of `switchyard.toml`.

A model is the one place that says what a setting is: its type, its bounds, its default, the label and the hint the settings page
shows. `config.py` validates a table against its model; `json_schema` is what `GET /api/settings` sends to the page. A table that
has no model yet is named in `UNMODELLED` and is still checked by the hand-written code in `config.py`; the list shrinks as the
sections move here, and `tests/test_switchyard_schema.py` fails if a section is in both places or in neither.
"""
import copy
import dataclasses
import string
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from ..core import enforce
from ..core.model import AgentName, Limits as LimitDefaults, Project as ProjectDefaults

UNMODELLED = ("pipelines", "work", "rubrics", "workflows", "laws")
NAME_PATTERN = r"[A-Za-z0-9_-]+"          # a pipeline's name, a project's default kind
BRANCH_FIELDS = {"key", "run8"}


class Model(BaseModel):
    """Every table: an unknown key is an error (a typo does not pass silently), and a value is the type it is written as
    (TOML and JSON have their own types, so `"8790"` is not a port and `true` is not a number)."""
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


Percent = Annotated[float, Field(gt=0, le=100)]
Positive = Annotated[int, Field(gt=0)]
NonEmpty = Annotated[str, Field(min_length=1)]


def _filled(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be empty")
    return value


def _not_forbidden(entry: str) -> str:
    reason = enforce.forbidden(entry)
    if reason:
        raise ValueError(f"{entry!r} {reason}; this is in the fixed forbidden set (design section 10)")
    return entry


def _read_only(entry: str) -> str:
    reason = enforce.writes(entry)
    if reason:
        raise ValueError(f"{entry!r} {reason}, and the read role is read-only")
    return entry


def _inside_the_repository(path: str) -> str:
    if path.startswith("/") or ".." in path.split("/"):
        raise ValueError("must be relative to the repository and stay inside it")
    return path


def _branch_template(template: str) -> str:
    try:
        parts = list(string.Formatter().parse(template))
    except ValueError as err:
        raise ValueError(f"is not a valid template: {err}") from None
    fields = {f for _, f, _, _ in parts if f is not None}
    if "run8" not in fields or not fields <= BRANCH_FIELDS or any(spec or conv for _, f, spec, conv in parts if f is not None):
        raise ValueError("must contain {run8} and use only plain {key} and {run8}, so every run gets a new branch")
    return template


Filled = Annotated[str, AfterValidator(_filled)]
ToolPattern = Annotated[str, AfterValidator(_not_forbidden)]                  # an entry of the fixed forbidden set (section 10) is refused
ReadToolPattern = Annotated[str, AfterValidator(_not_forbidden), AfterValidator(_read_only)]


class Server(Model):
    port: Annotated[int, Field(ge=0, le=65535)] = Field(8790, title="Port", description="The port the page and the API listen on, on 127.0.0.1 only.")
    state_dir: Annotated[str, Field(min_length=1)] = Field("~/.local/state/switchyard", title="State directory",
                                                           description="Where Switchyard keeps its database, logs and the settings overlay.")


class Ask(Model):
    model: Annotated[str, Field(min_length=1)] = Field("sonnet", title="Model", description="Passed as --model.")
    max_turns: Positive = Field(15, title="Turn limit", description="Passed as --max-turns.")
    seconds: Positive = Field(180, title="Time limit (seconds)", description="Wall clock; the process is killed after it.")


class Term(Model):
    max_open: Positive = Field(4, title="Open terminals", description="Session terminals that may be open at once.")


class Ceiling(Model):
    five_hour: Percent = Field(title="Ceiling, five-hour window (%)", description="No new stage starts at or above this.")
    seven_day: Percent = Field(title="Ceiling, seven-day window (%)", description="No new stage starts at or above this.")


class Usage(Model):
    ceiling_pct: Ceiling = Field(title="Usage ceilings")
    max_age_s: Positive = Field(title="Oldest usage reading used (seconds)", description="An older reading counts as unknown.")
    claude_snapshot: str | None = Field(None, title="Claude usage snapshot file", description="Optional: a file your status line writes.")


_LIMITS = LimitDefaults()            # the dataclass in core/model.py holds the defaults; `Config` uses them too


class Limits(Model):
    max_parallel: Positive = Field(_LIMITS.max_parallel, title="Stages at once, all projects", description="Stages running at once, all projects.")
    max_parallel_per_agent: dict[AgentName, Positive] = Field(default_factory=lambda: dict(_LIMITS.max_parallel_per_agent), title="Stages at once, per agent",
                                                              description="The most stages one agent runs at once.")
    max_diff_bytes: Positive = Field(_LIMITS.max_diff_bytes, title="Largest diff a review reads (bytes)",
                                     description="Review stages get the diff inline; a larger diff fails the stage.")
    max_unreviewed: Positive = Field(_LIMITS.max_unreviewed, title="Runs awaiting you before the scheduler stops",
                                     description="The scheduler starts nothing while this many runs await the owner.")
    max_auto_runs_per_day: Positive = Field(_LIMITS.max_auto_runs_per_day, title="Runs the scheduler may start in 24 hours")


class WriteRole(Model):
    allow: list[ToolPattern] = Field([], title="Allowed tools", description="Passed as --allowedTools.")
    deny: list[NonEmpty] = Field([], title="Denied tools", description="Passed as --disallowedTools, after the fixed rules of section 10.")


class ReadRole(Model):
    allow: list[ReadToolPattern] = Field([], title="Allowed tools", description="Passed as --allowedTools. A tool that writes is refused: the read role is read-only.")
    deny: list[NonEmpty] = Field([], title="Denied tools", description="Passed as --disallowedTools, after the fixed rules of section 10.")


class Roles(Model):
    write: WriteRole | None = Field(None, title="Write role", description="For the stages that change files.")
    read: ReadRole | None = Field(None, title="Read role", description="For the review and check stages.")


class Agent(Model):
    command: str = Field(title="Command", description="Path or name on PATH.")
    guard_plugin: NonEmpty | None = Field(None, title="Guard plugin", description="Must appear in every stage's init line, or the stage is killed.")
    plugins: dict[NonEmpty, bool] = Field({}, title="Other plugins", description="Plugins to enable or disable in stage sessions.")
    roles: Roles = Field(default_factory=Roles, title="Tool lists per role")


class Tracker(Model):
    command: Annotated[list[NonEmpty], Field(min_length=1)] = Field(title="Command", description="The command, then its arguments; Switchyard speaks JSON to it.")
    env: list[str] = Field([], title="Environment variables", description="Names the adapter reads from its environment; each begins with the tracker's id.")
    secrets: list[str] = Field([], title="Secrets", description="Names the adapter reads as secrets; each begins with the tracker's id.")


class ExtraAllow(Model):
    write: list[ToolPattern] = Field([], title="Write role")
    read: list[ReadToolPattern] = Field([], title="Read role")


_PROJECT = {f.name: f.default for f in dataclasses.fields(ProjectDefaults)}      # the dataclass in core/model.py holds the defaults


def refers_to(table: str, *also: str) -> dict[str, Any]:
    """The kind of a setting that names an entry of another table: the page offers the entries that exist (and `also`, fixed names) instead of a box."""
    return {"refers_to": table, **({"also": list(also)} if also else {})}


IDENTITY = {"identity": True}          # a name that other settings and the program refer to: chosen when the entry is made, read-only after (design S10)


class Project(Model):
    id: str = Field(title="Id", description="Other settings and the run history refer to a project by this; it cannot be changed once saved.", json_schema_extra=IDENTITY)
    repo: str = Field(title="Repository", description="The main checkout: an absolute path to an existing directory.")
    default_branch: str = Field(title="Default branch")
    tracker: str = Field(title="Tracker", description="One of the trackers defined in [trackers].", json_schema_extra=refers_to("trackers"))
    tracker_project: str = Field(title="Tracker project", description="Passed through to the tracker adapter.")
    author: AgentName = Field(_PROJECT["author"], title="Author agent", description="One of the agents defined in [agents].", json_schema_extra=refers_to("agents"))
    state_in_progress: Filled | None = Field(None, title="State while a run works", description="The tracker's name for work started.")
    state_in_review: Filled | None = Field(None, title="State while a pull request is open")
    state_done: Filled | None = Field(None, title="State after a merge", description="What Mark done sets; with no name there is no button.")
    worktree_setup: list[Annotated[list[NonEmpty], Field(min_length=1)]] = Field([], title="Worktree setup", description="Commands (argument lists) run in a new worktree, for example an install.")
    auto_dispatch: bool = Field(False, title="Auto dispatch", description="On: the scheduler starts ready, approved tasks without a click.")
    default_kind: Annotated[str, Field(pattern=NAME_PATTERN)] = Field(_PROJECT["default_kind"], title="Default kind", description="The pipeline for tasks the tracker does not tag with a kind.",
                                                                                 json_schema_extra=refers_to("pipelines"))
    worktree_dir: Annotated[NonEmpty, AfterValidator(_inside_the_repository)] = Field(_PROJECT["worktree_dir"], title="Worktree directory", description="Relative to the repository.")
    branch: Annotated[NonEmpty, AfterValidator(_branch_template)] = Field(_PROJECT["branch"], title="Branch name", description="Placeholders {key} and {run8}; it must contain {run8} so every run gets a new branch.")
    extra_allow: ExtraAllow | None = Field(None, title="Extra tools", description="Added to the agent's tool list for each role.")

    @model_validator(mode="after")
    def states_are_consistent(self) -> "Project":
        if self.auto_dispatch and not (self.state_in_progress and self.state_in_review):
            raise ValueError("auto_dispatch needs state_in_progress and state_in_review, or an unattended run is invisible in the tracker")
        if self.state_in_progress is not None and self.state_in_progress == self.state_in_review:
            raise ValueError("state_in_progress and state_in_review must be different states")
        if self.state_done is not None and self.state_done in (self.state_in_progress, self.state_in_review):
            raise ValueError("state_done must differ from state_in_progress and state_in_review")
        return self


class Settings(Model):
    """The tables that have a model. `config.parse` reads the file table by table; this is the document the page edits."""
    server: Server = Field(default_factory=Server)
    usage: Usage
    limits: Limits = Field(default_factory=Limits)
    ask: Ask = Field(default_factory=Ask)
    term: Term = Field(default_factory=Term)
    agents: dict[AgentName, Agent] = Field({}, title="Agents")
    trackers: dict[NonEmpty, Tracker] = Field({}, title="Trackers")
    projects: list[Project] = Field([], title="Projects")


def inlined(schema: dict[str, Any]) -> dict[str, Any]:
    """A JSON Schema with every `$ref` replaced by the definition it names, so the page reads one tree and resolves nothing."""
    defs = schema.get("$defs", {})

    def walk(node: Any) -> Any:
        if isinstance(node, list):
            return [walk(n) for n in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            name = node["$ref"].rsplit("/", 1)[-1]
            return walk({**copy.deepcopy(defs[name]), **{k: v for k, v in node.items() if k != "$ref"}})
        return {k: walk(v) for k, v in node.items() if k != "$defs"}

    return walk(schema)


def json_schema() -> dict[str, Any]:
    return inlined(Settings.model_json_schema())
