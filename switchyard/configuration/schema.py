"""The configuration's declared shape (docs/designs/settings.md): one pydantic model per table of `switchyard.toml`.

A model is the one place that says what a setting is: its type, its bounds, its default, the label and the hint the settings page
shows. `config.py` validates a table against its model; `json_schema` is what `GET /api/settings` sends to the page. A table that
has no model yet is named in `UNMODELLED` and is still checked by the hand-written code in `config.py`; the list shrinks as the
sections move here, and `tests/test_switchyard_schema.py` fails if a section is in both places or in neither.
"""
import copy
import dataclasses
import ipaddress
import re
import string
from typing import Annotated, Any, Literal, get_args

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, model_validator
from pydantic.json_schema import JsonDict

from ..core import enforce
from ..core.model import AgentName, AssistantAction, Limits as LimitDefaults, Project as ProjectDefaults, Retention as RetentionDefaults, TestCommand as TestDefaults

UNMODELLED = ("laws",)
NAME_PATTERN = r"[A-Za-z0-9_-]+"          # a pipeline's name, a project's default kind
BRANCH_FIELDS = {"key", "run8"}
MODEL_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:@/\[\]-]*$"          # no leading `-` and no space: a value is never read as another option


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


def _design_dir(path: str) -> str:
    if not path or "\\" in path or path.startswith("/") or any(not seg or seg.startswith(".") for seg in path.split("/")):
        raise ValueError("must be a relative path of plain segments inside the repository (no empty, dotted or backslash parts)")
    return path


def _https_origin(value: str) -> str:
    """An origin as a browser writes it in `Origin`, and its host in `Host`: both are compared as text (web/__init__.py)."""
    found = re.fullmatch(r"https://(?:([a-z0-9_-]+(?:\.[a-z0-9_-]+)*)|\[([0-9a-f:.]+)\])(?::([1-9][0-9]{0,4}))?", value)
    port = int(found[3]) if found and found[3] else None
    if (not found or (port is not None and (port == 443 or port > 65535)) or (found[1] and not _browser_name(found[1]))
            or (found[2] and not _browser_ipv6(found[2]))):
        raise ValueError("must be an https origin as the browser writes it: https://host or https://host:port, in lower case, "
                         "with no path (not even a final /), without the default port 443, and an IPv6 address in its shortest form")
    return value


def _browser_name(host: str) -> bool:
    """Whether a browser leaves `host` as it is. One whose last label is a number is read as an IPv4 address and rewritten unless it
    is already four decimal parts."""
    if not re.fullmatch(r"[0-9]+|0x[0-9a-f]*", host.rsplit(".", 1)[-1]):
        return True
    try:
        return str(ipaddress.IPv4Address(host)) == host
    except ValueError:
        return False


def _browser_ipv6(host: str) -> bool:
    """Whether `host` is an IPv6 address in the form a browser writes. An IPv4-mapped one is refused: Python versions differ in how
    they write it."""
    try:
        address = ipaddress.IPv6Address(host)
    except ValueError:
        return False
    return address.ipv4_mapped is None and address.compressed == host


Filled = Annotated[str, AfterValidator(_filled)]
HttpsOrigin = Annotated[str, AfterValidator(_https_origin)]
ModelName = Annotated[str, StringConstraints(pattern=MODEL_PATTERN)]
Role = Literal["write", "read"]
When = Literal["always", "on_findings", "after_fix"]
WorkKind = Literal["design", "investigate", "implement", "fix", "review", "check"]
Effort = Literal["low", "medium", "high", "xhigh", "max"]
Output = Literal["pr", "report", "design"]
WORK_KINDS = get_args(WorkKind)
ToolPattern = Annotated[str, AfterValidator(_not_forbidden)]                  # an entry of the fixed forbidden set (section 10) is refused
ReadToolPattern = Annotated[str, AfterValidator(_not_forbidden), AfterValidator(_read_only)]


class Server(Model):
    port: Annotated[int, Field(ge=0, le=65535)] = Field(8790, title="Port", description="The port the page and the API listen on, on 127.0.0.1 only unless Local network is on.")
    state_dir: Annotated[str, Field(min_length=1)] = Field("~/.local/state/switchyard", title="State directory",
                                                           description="Where Switchyard keeps its database, logs and the settings overlay.")
    public_origin: HttpsOrigin | None = Field(None, title="Public origin (remote access)",
                                              description="Optional: the https address another device uses, for example the one Tailscale Serve gives. "
                                                          "Its Host and Origin are accepted beside the loopback ones; the token is still needed.")
    local_network: bool = Field(False, title="Local network",
                                description="On: listen on all interfaces and accept this computer's private addresses and name. Plain http: "
                                            "anyone on the network who can capture traffic can read the login code and the token.")


class Assistant(Model):
    model: ModelName = Field("sonnet", title="Model", description="Passed as --model when an assistant is started.")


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
    stall_seconds: Positive = Field(_LIMITS.stall_seconds, title="Quiet time before a stage is flagged (seconds)",
                                    description="A running stage whose agent has written nothing for this long is shown as possibly stuck. Nothing is stopped: the stage's own caps decide.")


_RETENTION = RetentionDefaults()


class Retention(Model):
    run_files_days: Annotated[int, Field(ge=0, le=3650)] = Field(
        _RETENTION.run_files_days, title="Keep a run's files (days)",
        description="The agent output of a run that ended longer ago is removed; the run itself stays. 0 means never.")
    events_days: Annotated[int, Field(ge=0, le=3650)] = Field(
        _RETENTION.events_days, title="Keep diagnostic events (days)",
        description="Older diagnostic events are deleted, errors included; the record of runs and your decisions stays. 0 means never.")
    log_max_mb: Annotated[int, Field(ge=0, le=100000)] = Field(
        _RETENTION.log_max_mb, title="Warn when the log file is over (MB)",
        description="Doctor warns when a log that is a file passes this; the file is never touched. 0 means no check.")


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


_TESTS: dict[str, Any] = {f.name: f.default for f in dataclasses.fields(TestDefaults) if f.default is not dataclasses.MISSING}
EnvName = Annotated[str, StringConstraints(pattern=r"^[A-Z_][A-Z0-9_]*$")]
IDENTITY: JsonDict = {"identity": True}          # a name that other settings and the program refer to: chosen when the entry is made, read-only after (design S10)


def _not_the_tests(name: str) -> str:
    if name == "tests":
        raise ValueError("'tests' is the name of the command itself; choose another")
    return name


class Check(Model):
    name: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,31}$"), AfterValidator(_not_the_tests)] = Field(title="Name", description="Lower-case letters, digits, _ and -, at most 32; unique in the list. The row and the stages name the check by it.",
                                                                                                                       json_schema_extra=IDENTITY)
    command: Annotated[list[NonEmpty], Field(min_length=1)] = Field(title="Command", description="The command, then its arguments; never a shell string.")


def _named_once(checks: list[Check]) -> list[Check]:
    seen: set[str] = set()
    for i, check in enumerate(checks):
        if check.name in seen:
            raise ValueError(f"[{i}].name {check.name!r} is used twice; each check has its own name")
        seen.add(check.name)
    return checks


class TestCommand(Model):
    __test__ = False          # a test runner must not take this model for a test case
    kind: Literal["process"] = Field(_TESTS["kind"], title="Kind", description="How the tests are run. Only a process is built.")
    command: Annotated[list[NonEmpty], Field(min_length=1)] = Field(title="Command", description="The command, then its arguments; never a shell string. Switchyard runs it in the run's worktree after each stage that writes, outside the agent's session.")
    cwd: Annotated[NonEmpty, AfterValidator(_inside_the_repository)] = Field(_TESTS["cwd"], title="Working directory", description="Relative to the run's worktree.")
    timeout_s: int = Field(_TESTS["timeout_s"], title="Time limit (s)", ge=1, le=3600, description="The command and everything it started are killed at this limit.")
    max_output_bytes: int = Field(_TESTS["max_output_bytes"], title="Output kept (bytes)", ge=1000, le=200000, description="The last bytes of the output go to the stages.")
    env: list[EnvName] = Field([], title="Environment variables", description="Names passed to the command in addition to HOME, PATH, LANG, TERM and USER.")
    sandbox: Literal["bwrap", "none"] = Field(_TESTS["sandbox"], title="Sandbox", description="bwrap: the root is read-only, the home is empty and only the worktree is writable. none: the command runs as you, with nothing between it and your files.")
    network: bool = Field(_TESTS["network"], title="Network", description="With the sandbox: on leaves the host network in place; off gives the command none.")
    checks: Annotated[list[Check], AfterValidator(_named_once)] = Field([], title="Checks", description="More commands (a type check, a lint), run in order after the tests with the same working directory, environment, sandbox and network; the time limit applies to each.")


class ExtraAllow(Model):
    write: list[ToolPattern] = Field([], title="Write role", description="Tools added for the stages that change files.")
    read: list[ReadToolPattern] = Field([], title="Read role", description="Tools added for the review and check stages; a tool that writes is refused.")


_PROJECT: dict[str, Any] = {f.name: f.default for f in dataclasses.fields(ProjectDefaults)}      # the dataclass in core/model.py holds the defaults


def refers_to(table: str, *also: str, here: bool = False) -> JsonDict:
    """The kind of a setting that names an entry of another table: the page offers the entries that exist (and `also`, fixed names) instead of a box.
    `here`: the table is the one inside the same entry (a pipeline's own stages), not a table of the config."""
    return {"refers_to": table, **({"also": list(also)} if also else {}), **({"here": True} if here else {})}


class Project(Model):
    id: str = Field(title="Id", description="Other settings and the run history refer to a project by this; it cannot be changed once saved.", json_schema_extra=IDENTITY)
    repo: str = Field(title="Repository", description="The main checkout: an absolute path to an existing directory.")
    default_branch: str = Field(title="Default branch")
    tracker: str = Field(title="Tracker", description="One of the trackers defined in [trackers].", json_schema_extra=refers_to("trackers"))
    tracker_project: str = Field(title="Tracker project", description="Passed through to the tracker adapter.")
    author: AgentName = Field(_PROJECT["author"], title="Author agent", description="One of the agents defined in [agents].", json_schema_extra=refers_to("agents"))
    state_in_progress: Filled | None = Field(None, title="State while a run works", description="The tracker's name for work started.")
    state_in_review: Filled | None = Field(None, title="State while a pull request is open", description="The tracker's name for work that waits for review.")
    state_done: Filled | None = Field(None, title="State after a merge", description="What Mark done sets; with no name there is no button.")
    worktree_setup: list[Annotated[list[NonEmpty], Field(min_length=1)]] = Field([], title="Worktree setup", description="Commands (argument lists) run in a run's worktree, for example an install. They must be repeatable, since a send back, and a design revision or retry, run them again in the same worktree, and so does a restart during this step: use python3 -m venv --clear .venv, not python3 -m venv .venv.")
    auto_dispatch: bool = Field(False, title="Auto dispatch", description="On: the scheduler starts ready, approved tasks without a click.")
    auto_merge: bool = Field(False, title="Auto merge", description="On: the scheduler merges (squash), without a click, the pull request of a run that ended ready for review, while it is not paused: only when the pipeline has a second review, nothing is left open, the project's tests (if any) passed, GitHub reports it clean with passing checks 10 minutes after the push, and it changes nothing in .claude/, the hooks directory or .github/. A design's pull request is never merged. Also pull requests of runs that ended before this was on. Why one is not merged is on the run's card.")
    auto_done: bool = Field(False, title="Auto done", description="On: after a merge into the default branch the scheduler moves the task to the state after a merge, without a click, while it is not paused. Merges recorded before this was on are left alone.")
    auto_approve: bool = Field(False, title="Auto approve", description="On: the scheduler approves, without a click, tasks that are not started (not the backlog), have acceptance criteria and are trusted (GitHub Issues: a private repository; Plane and local: only with Trust the tracker's authors on), while it is not paused. A task Switchyard created from a proposal or a design is not approved. A trusted task it does not approve gets a ticket comment that says why.")
    trust_tracker: bool = Field(False, title="Trust the tracker's authors", description="On: you state that only people you trust can create or edit tasks in this tracker project, and Auto approve treats its tasks as trusted. No effect on a tracker that answers itself whether a task is trusted: GitHub Issues always does, so its repository visibility and author checks stay.")
    assistant_may: list[AssistantAction] = Field([], title="Assistant may", description="What this project's assistant does for this project's own tasks and runs without a card; anything else stays a card. tasks: create a task, change a task's title, brief and criteria, and comment on it; only you approve what it wrote. A new or changed task's text goes to the tracker as written, so in a public repository anyone can read it. approve: approve (a trusted task with acceptance criteria) and withdraw. runs: start, stop, answer and send back; a start or send back counts as automatic, so the daily cap, the runs awaiting you and the scheduler's pause hold it. done: Mark done. Tickets and logs are written by others: with approve and runs, planted text could start work nobody looked at. Applies at a restart.")
    default_kind: Annotated[str, Field(pattern=NAME_PATTERN)] = Field(_PROJECT["default_kind"], title="Default kind", description="The pipeline for tasks the tracker does not tag with a kind.",
                                                                                 json_schema_extra=refers_to("pipelines"))
    worktree_dir: Annotated[NonEmpty, AfterValidator(_inside_the_repository)] = Field(_PROJECT["worktree_dir"], title="Worktree directory", description="Relative to the repository.")
    branch: Annotated[NonEmpty, AfterValidator(_branch_template)] = Field(_PROJECT["branch"], title="Branch name", description="Placeholders {key} and {run8}; it must contain {run8} so every run gets a new branch.")
    extra_allow: ExtraAllow | None = Field(None, title="Extra tools", description="Added to the agent's tool list for each role.")
    public_comments: Literal["limited", "full"] = Field(_PROJECT["public_comments"], title="Ticket comments on a public repository", description="GitHub Issues only; a private repository and other trackers always get the whole comment. limited: the outcome and the pull request link of a run, that it waits or is paused, and the step of a design workflow. full: also reports, findings, questions, errors, paths and your own texts, which anyone can then read.")
    tests: TestCommand | None = Field(None, title="Tests", description="How Switchyard runs this project's tests. None: it runs no tests and tells the stages so.")

    @model_validator(mode="after")
    def states_are_consistent(self) -> "Project":
        if self.auto_dispatch and not (self.state_in_progress and self.state_in_review):
            raise ValueError("auto_dispatch needs state_in_progress and state_in_review, or an unattended run is invisible in the tracker")
        if self.auto_merge and not (self.state_in_progress and self.state_in_review):
            raise ValueError("auto_merge needs state_in_progress and state_in_review, as auto_dispatch does")
        if self.auto_done and self.state_done is None:
            raise ValueError("auto_done needs state_done, the state a merged task is moved to")
        if self.state_in_progress is not None and self.state_in_progress == self.state_in_review:
            raise ValueError("state_in_progress and state_in_review must be different states")
        if self.state_done is not None and self.state_done in (self.state_in_progress, self.state_in_review):
            raise ValueError("state_done must differ from state_in_progress and state_in_review")
        return self


class Caps(Model):
    turns: Positive = Field(title="Turns", description="Passed as --max-turns.")
    seconds: Positive = Field(title="Seconds", description="Wall clock of the stage process.")


class Stage(Model):
    name: str = Field(title="Name", description="Run history and other settings refer to a stage by its name (a stage named fix decides whether an after_fix stage with no 'Judged from stage' runs); it cannot be changed once saved.", json_schema_extra=IDENTITY)
    role: Role = Field(title="Role", description="write: may change files; read: reviews and checks.")
    agent: Literal["author", "claude", "codex"] = Field(title="Agent", description="author: the project's author agent; or one of the agents defined in [agents].", json_schema_extra=refers_to("agents", "author"))
    prompt: str = Field(title="Prompt", description="Path of the prompt template.")
    caps: Caps = Field(title="Caps", description="A missing or zero cap is refused.")
    when: When = Field("always", title="Runs", description="always; on_findings: when a read stage found something; after_fix: after the fix stage succeeded.")
    since: str | None = Field(None, title="Judged from stage", description="An earlier stage, for a stage that runs on findings or after a fix: only that stage and those after it are judged, and a fix is given only their findings. after_fix then means that a write stage of them that runs on findings succeeded. Unset: the whole run.",
                              json_schema_extra=refers_to("stages", here=True))
    asks: bool = Field(False, title="May ask you", description="May stop with questions for the owner; only such stages are resumed by an answer.")
    model: ModelName | None = Field(None, title="Model", description="Unset means the CLI's default (or the kind of work's).")
    effort: Effort | None = Field(None, title="Effort", description="Unset means the CLI's default (or the kind of work's).")
    work: WorkKind | None = Field(None, title="Kind of work", description="Takes model and effort from [work.<kind>].")
    continues: str | None = Field(None, title="Continues the session of", description="Write stages only: an earlier write stage of the same agent. This stage resumes its session, with this stage's prompt and that stage's model, effort and plugins; a run that has no such stage (a send back) starts a new session. Unset: a new session.",
                                  json_schema_extra=refers_to("stages", here=True))


class Pipeline(Model):
    output: Output = Field(title="Output", description="pr and design: must contain a write stage, and Switchyard pushes and opens the pull request; report: read stages only. It is what the pipeline is for, so it is chosen when the pipeline is made and not changed after.", json_schema_extra=IDENTITY)
    run_caps: Caps = Field(title="Run caps", description="For the whole run.")
    stages: Annotated[list[Stage], Field(min_length=1)] = Field(title="Stages")
    proposals_from: str | None = Field(None, title="Follow-ups read from", description="The stage whose output may end with a Follow-ups section; unset: the first stage.",
                                       json_schema_extra=refers_to("stages", here=True))

    @model_validator(mode="after")
    def stages_agree_with_the_output(self) -> "Pipeline":
        names = [stage.name for stage in self.stages]
        if len(set(names)) != len(names):
            raise ValueError("stages: duplicate stage name")
        writes = any(stage.role == "write" for stage in self.stages)
        if self.output == "report" and writes:
            raise ValueError("a report pipeline has read stages only")
        if self.output in ("pr", "design") and not writes:
            raise ValueError(f"a {self.output} pipeline needs a write stage")
        if self.proposals_from is not None and self.proposals_from not in names:
            raise ValueError("proposals_from must name one of the pipeline's stages")
        for index, stage in enumerate(self.stages):
            if stage.since is not None:
                where = f"stages {stage.name!r}.since {stage.since!r}"
                if stage.when == "always":
                    raise ValueError(f"{where}: only a stage that runs on findings or after a fix takes it")
                if stage.since not in names[:index]:
                    raise ValueError(f"{where}: must name an earlier stage")
                if stage.when == "after_fix" and not any(s.role == "write" and s.when == "on_findings"
                                                         for s in self.stages[names.index(stage.since):index]):
                    raise ValueError(f"{where}: no write stage that runs on findings is between them, so this stage would never run")
            if stage.continues is None:
                continue
            where = f"stages {stage.name!r}.continues {stage.continues!r}"
            if stage.role != "write":
                raise ValueError(f"{where}: only a write stage may continue a session")
            if stage.continues not in names:
                raise ValueError(f"{where}: the pipeline has no stage of that name")
            if stage.continues not in names[:index]:
                raise ValueError(f"{where}: must name an earlier stage")
            named = self.stages[names.index(stage.continues)]
            if named.role != "write":
                raise ValueError(f"{where}: must name a write stage")
            if named.agent != stage.agent:
                raise ValueError(f"{where}: must name a stage of the same agent ({stage.agent!r}, not {named.agent!r})")
        return self


class Choice(Model):
    model: ModelName | None = Field(None, title="Model")
    effort: Effort | None = Field(None, title="Effort")


class Auto(Model):
    low: Choice | None = Field(None, title="When usage is high", description="Taken when a fresh usage window is at or over the percentage below.")
    high: Choice | None = Field(None, title="When the task is big", description="Taken when the task has at least this many acceptance criteria.")
    low_at_pct: Annotated[float, Field(ge=1, le=100)] | None = Field(None, title="Usage at or over (%)")
    high_at_criteria: Annotated[int, Field(ge=1)] | None = Field(None, title="Criteria at least")


class Work(Model):
    model: ModelName | None = Field(None, title="Model", description="Unset means the CLI's default.")
    effort: Effort | None = Field(None, title="Effort", description="Unset means the CLI's default.")
    auto: Auto | None = Field(None, title="Choose by usage and size")
    plugins: dict[NonEmpty, bool] | None = Field(None, title="Plugins", description="Plugin ids to turn on or off for this kind of work, over the agent's.")


class Dimension(Model):
    id: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")] = Field(title="Id", description="Lower-case letters, digits and _. Scores are recorded under it, so it cannot be changed once saved.", json_schema_extra=IDENTITY)
    question: Filled = Field(title="Question", description="Shown to the reviewer and to you.")
    high_means: Filled = Field(title="What a 10 means")


class Rubric(Model):
    dimensions: Annotated[list[Dimension], Field(min_length=1)] = Field(title="Dimensions", description="The scale is always 1 to 10.")

    @model_validator(mode="after")
    def ids_are_unique(self) -> "Rubric":
        ids = [d.id for d in self.dimensions]
        if len(set(ids)) != len(ids):
            raise ValueError("dimensions: duplicate id")
        return self


class Phase(Model):
    name: Literal["design", "implement"] = Field(title="Phase", description="design first when present, then implement once per child task; a phase is added or removed, not renamed.", json_schema_extra=IDENTITY)
    pipeline: str = Field(title="Pipeline", description="One of the pipelines defined in [pipelines].", json_schema_extra=refers_to("pipelines"))
    rubric: str | None = Field(None, title="Rubric", description="The rubric its review stages score against.", json_schema_extra=refers_to("rubrics"))


class Workflow(Model):
    phases: Annotated[list[Phase], Field(min_length=1)] = Field(title="Phases")
    design_dir: Annotated[str, AfterValidator(_design_dir)] = Field("docs/designs", title="Design directory", description="Relative to the repository.")
    max_revisions: Positive = Field(3, title="Revisions you may ask for", description="Owner requests beyond this are refused with a message.")

    @model_validator(mode="after")
    def phases_are_in_order(self) -> "Workflow":
        names = [p.name for p in self.phases]
        if len(set(names)) != len(names) or ("design" in names and names[0] != "design"):
            raise ValueError("phases must list each of design and implement at most once, design first")
        return self


class Settings(Model):
    """The tables that have a model. `config.parse` reads the file table by table; this is the document the page edits."""
    server: Server = Field(default_factory=Server)
    usage: Usage
    limits: Limits = Field(default_factory=Limits)
    assistant: Assistant = Field(default_factory=Assistant)
    term: Term = Field(default_factory=Term)
    retention: Retention = Field(default_factory=Retention)
    agents: dict[AgentName, Agent] = Field({}, title="Agents")
    trackers: dict[NonEmpty, Tracker] = Field({}, title="Trackers")
    projects: list[Project] = Field([], title="Projects")
    pipelines: dict[str, Pipeline] = Field({}, title="Pipelines")
    work: dict[WorkKind, Work] = Field({}, title="Models and effort per kind of work")
    rubrics: dict[str, Rubric] = Field({}, title="Review rubrics")
    workflows: dict[str, Workflow] = Field({}, title="Design workflow")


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
