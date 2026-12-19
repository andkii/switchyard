"""The configuration's declared shape (docs/designs/settings.md): one pydantic model per table of `switchyard.toml`.

A model is the one place that says what a setting is: its type, its bounds, its default, the label and the hint the settings page
shows. `config.py` validates a table against its model; `json_schema` is what `GET /api/settings` sends to the page. A table that
has no model yet is named in `UNMODELLED` and is still checked by the hand-written code in `config.py`; the list shrinks as the
sections move here, and `tests/test_switchyard_schema.py` fails if a section is in both places or in neither.
"""
import copy
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from ..core.model import AgentName, Limits as LimitDefaults

UNMODELLED = ("agents", "trackers", "projects", "pipelines", "work", "rubrics", "workflows", "laws")


class Model(BaseModel):
    """Every table: an unknown key is an error (a typo does not pass silently), and a value is the type it is written as
    (TOML and JSON have their own types, so `"8790"` is not a port and `true` is not a number)."""
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


Percent = Annotated[float, Field(gt=0, le=100)]
Positive = Annotated[int, Field(gt=0)]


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


class Settings(Model):
    """The tables that have a model. `config.parse` reads the file table by table; this is the document the page edits."""
    server: Server = Field(default_factory=Server)
    usage: Usage
    limits: Limits = Field(default_factory=Limits)
    ask: Ask = Field(default_factory=Ask)
    term: Term = Field(default_factory=Term)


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
