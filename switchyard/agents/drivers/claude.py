"""Claude Code driver. P1: hand-started sessions and the status-line usage snapshot.

Shapes read from Claude Code 2.1.347 (docs/research/agent-orchestrators.md section 1.3 and section 7).
"""
import datetime
import glob
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass
from typing import IO, Callable

from ...configuration.config import DEFAULT_PATH
from ...core import enforce, logs, sandbox
from ...core.model import HandSession, UsageReading

LOG = logs.logger("collector")          # session_activity is read by the collector
ACTIVITY_WARN_S = 600                   # one WARN line per exception type in this many seconds
_activity_warned = {}                   # exception type name -> time.monotonic() of its last line; two callers at once could at worst write two

WINDOWS = ("five_hour", "seven_day")
# ECMA-48 escape sequences, in this order: OSC (ESC ] ... BEL or ESC \), CSI (ESC [ parameters, intermediates,
# final byte), nF (ESC, intermediates 0x20-0x2F, final 0x30-0x7E; e.g. charset designation ESC ( B), and the
# two-byte Fp, Fe and Fs escapes (ESC, final 0x30-0x7E).
TERMINAL_ESCAPES = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[ -/]+[0-~]|\x1b[0-~]")
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


class ClaudeError(RuntimeError):
    pass


def parse_hand_sessions(data):
    """Entries of `claude agents --json --all`: background sessions carry id and state, interactive ones status."""
    if not isinstance(data, list):
        raise ClaudeError("claude agents: output is not a list")
    sessions = []
    for entry in data:
        try:
            sessions.append(HandSession(agent="claude", session_id=entry["sessionId"], id=entry.get("id"),
                                        kind=entry["kind"], cwd=entry["cwd"], name=entry.get("name"),
                                        state=entry.get("state"), status=entry.get("status"),
                                        waiting_for=entry.get("waitingFor"),
                                        started_at=int(entry["startedAt"])))
        except (KeyError, TypeError, ValueError) as err:
            raise ClaudeError(f"claude agents: unexpected entry: {err!r}") from None
    return sessions


def hand_sessions(command="claude", timeout=30):
    try:
        proc = subprocess.run([command, "agents", "--json", "--all"], capture_output=True, text=True,
                              timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as err:
        raise ClaudeError(f"claude agents: {err}") from None
    if proc.returncode != 0:
        raise ClaudeError(f"claude agents: exit {proc.returncode}: {proc.stderr.strip()[-300:]}")
    try:
        return parse_hand_sessions(json.loads(proc.stdout))
    except ValueError as err:
        raise ClaudeError(f"claude agents: output is not JSON: {err}") from None


def strip_terminal(text):
    """Plain text from raw terminal output: escapes removed, and within a line only the text after its last
    carriage return kept, as a terminal would show it."""
    lines = []
    for line in TERMINAL_ESCAPES.sub("", text).split("\n"):
        line = line.rstrip("\r").rsplit("\r", 1)[-1]
        lines.append(CONTROL_CHARS.sub("", line))
    return "\n".join(lines)


def session_logs(session_id, command="claude", timeout=30):
    """Recent terminal output of a background session (`claude logs <id>`), as plain text. The CLI reads it
    from the background-session daemon, so it fails for a session whose process is gone."""
    try:
        # Bytes, not text=True: text mode turns every carriage return into a newline (subprocess
        # _translate_newlines), and strip_terminal needs them to drop overwritten progress lines.
        proc = subprocess.run([command, "logs", session_id], capture_output=True, timeout=timeout,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as err:
        raise ClaudeError(f"claude logs: {err}") from None
    stdout = proc.stdout.decode("utf-8", "replace")
    if proc.returncode != 0:
        message = (proc.stderr.decode("utf-8", "replace").strip() or stdout.strip())[-300:]
        raise ClaudeError(f"claude logs: exit {proc.returncode}: {strip_terminal(message)}")
    return strip_terminal(stdout)


def stop_session(session_id, command="claude", timeout=30):
    """`claude stop <id>`: stops a background session; its conversation is kept (`claude stop --help`, 2.1.347)."""
    try:
        proc = subprocess.run([command, "stop", session_id], capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as err:
        raise ClaudeError(f"claude stop: {err}") from None
    if proc.returncode != 0:
        message = (proc.stderr.strip() or proc.stdout.strip())[-300:]
        raise ClaudeError(f"claude stop: exit {proc.returncode}: {strip_terminal(message)}")


def read_statusline_snapshot(path):
    """Usage from a file the owner's status line writes: {"updated_at": <ms>, "rate_limits": {<window>:
    {"used_percentage": <0-100>, "resets_at": <unix s>}}}, the status line's rate_limits field as given."""
    try:
        with open(path) as f:
            snap = json.load(f)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as err:
        raise ClaudeError(f"status-line snapshot {path}: {err}") from None
    limits = snap.get("rate_limits") if isinstance(snap, dict) else None
    if not isinstance(snap, dict) or not isinstance(limits, (dict, type(None))):
        raise ClaudeError(f"status-line snapshot {path}: unexpected shape")
    limits = limits or {}
    try:
        observed_at = int(snap["updated_at"] / 1000)
        return [UsageReading(agent="claude", window=w, used_pct=float(limits[w]["used_percentage"]),
                             resets_at=int(limits[w]["resets_at"]), source="claude_statusline", observed_at=observed_at)
                for w in WINDOWS if limits.get(w)]
    except (KeyError, TypeError, ValueError) as err:
        raise ClaudeError(f"status-line snapshot {path}: unexpected shape: {err!r}") from None


# Session transcripts: observed in Claude Code 2.1.347, not documented (docs/designs/workflow.md section 9). One
# JSON object per line; `user` and `assistant` lines carry `message.content`, a string or a list of blocks.
PROJECTS_DIR = os.path.expanduser("~/.claude/projects")
TRANSCRIPT_TAIL = 2 * 1024 * 1024  # a first read starts this far from the end: transcripts reach 60 MB
TOOL_TEXT = 300                    # characters kept of a tool call's input or a tool result


def transcript_path(session_id):
    """The transcript of a session: PROJECTS_DIR/<directory named after its cwd>/<session id>.jsonl. Found by
    the session id, which comes from `claude agents`, rather than by rebuilding the directory name."""
    found = glob.glob(os.path.join(glob.escape(PROJECTS_DIR), "*", glob.escape(session_id) + ".jsonl"))
    return found[0] if len(found) == 1 else None


def clip(text, n):
    return text if len(text) <= n else text[:n] + "…"


def block_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


# User lines Claude Code writes itself, not the person: (test on the record, label shown). Checked in order; a
# user line none of them match is the person's. Older versions and `claude -p` prompts carry no `origin`, so
# the person is the default, and only a known mark makes a line a note.
def origin_kind(record):
    origin = record.get("origin")
    return origin.get("kind") if isinstance(origin, dict) else None


NOTE_KINDS = (
    (lambda r, text: r.get("isCompactSummary"), "summary"),
    (lambda r, text: origin_kind(r) == "task-notification", "task"),
    (lambda r, text: origin_kind(r) == "peer", "agent"),
    (lambda r, text: text.lstrip().startswith(("<command-name>", "<local-command-")), "command"),
    (lambda r, text: text.startswith("[Request interrupted"), "interrupt"),
    (lambda r, text: origin_kind(r) not in (None, "human") or r.get("isMeta"), "system"),
)


def note_kind(record, text):
    """The label of a user line Claude Code wrote itself, or None for the person's own."""
    return next((label for test, label in NOTE_KINDS if test(record, text)), None)


def transcript_messages(record):
    """What one transcript line shows: user and assistant text, notes (user lines Claude Code wrote itself),
    tool calls and tool results. Thinking blocks, subagent lines and bookkeeping lines show nothing."""
    kind, message = record.get("type"), record.get("message")
    if kind not in ("user", "assistant") or record.get("isSidechain") or not isinstance(message, dict):
        return []
    content, at = message.get("content"), record.get("timestamp")

    def text_message(text):
        note = note_kind(record, text) if kind == "user" else None
        return {"role": "note", "kind": note, "text": text, "at": at} if note else {"role": kind, "text": text, "at": at}

    if isinstance(content, str):
        return [text_message(content)]
    out = []
    for b in content if isinstance(content, list) else []:
        t = b.get("type") if isinstance(b, dict) else None
        if t == "text" and b.get("text"):
            out.append(text_message(b["text"]))
        elif t == "tool_use":
            out.append({"role": "tool", "name": str(b.get("name")), "id": b.get("id"), "at": at,
                        "text": clip(json.dumps(b.get("input"), ensure_ascii=False), TOOL_TEXT)})
        elif t == "tool_result":
            out.append({"role": "tool_result", "tool_use_id": b.get("tool_use_id"), "error": bool(b.get("is_error")),
                        "at": at, "text": clip(block_text(b.get("content")), TOOL_TEXT)})
    return out


def read_transcript(path, since=None):
    """Messages of the complete lines after byte offset `since`, and the offset to ask for next. With no
    offset, the last TRANSCRIPT_TAIL bytes are read, from their first line start."""
    with open(path, "rb") as f:
        size = f.seek(0, os.SEEK_END)
        start = max(0, size - TRANSCRIPT_TAIL) if since is None else min(since, size)
        f.seek(start)
        data = f.read(size - start)
    if since is None and start > 0:
        cut = data.find(b"\n") + 1
        data, start = data[cut:], start + cut
    end = data.rfind(b"\n") + 1               # a line still being written waits for the next read
    messages = []
    for line in data[:end].splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            messages.extend(transcript_messages(record))
    return {"messages": messages, "next": start + end, "truncated": since is None and start > 0}


# --- activity line (design workflow.md section 4.5) ----------------------------------------------------------

ACTIVITY_WINDOW = 64 * 1024        # first read from the end of a transcript; chosen, not measured
ACTIVITY_WINDOW_MAX = 4 * 1024 * 1024
ACTIVITY_TEXT = 80
ACTIVITY_COMMAND = 40


TOOL_NAME_MAX = 80


def tool_in_use(line):
    """The name of the last tool the agent calls in one `assistant` line of the stage stream, or None (a line of thinking or text, or one that is not JSON).
    Only the name is read: the call's input is never kept."""
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return None
    content = record.get("message", {}).get("content") if isinstance(record, dict) and isinstance(record.get("message"), dict) else None
    names = [b.get("name") for b in content if isinstance(b, dict) and b.get("type") == "tool_use" and isinstance(b.get("name"), str)] if isinstance(content, list) else []
    return names[-1][:TOOL_NAME_MAX] if names else None


def message_tokens(line):
    """(message id, input, cache write, cache read) of one `assistant` line of the stage stream, or None (not JSON, no id, or no counts). Numbers only. A message
    is written once per content block with the same id, so the caller keeps the last of each id; the counts of the messages then add up to the `result`
    line's, which measured exactly on a real log. The output count of these lines is not used: it was 26 against 2574 on the same log (SWYD-35)."""
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return None
    message = record.get("message") if isinstance(record, dict) else None
    if not isinstance(message, dict):
        return None
    usage = message.get("usage")
    if not isinstance(usage, dict) or not isinstance(message.get("id"), str):
        return None
    count = lambda key: usage[key] if isinstance(usage.get(key), int) and not isinstance(usage.get(key), bool) and usage[key] >= 0 else 0
    return message["id"], count("input_tokens"), count("cache_creation_input_tokens"), count("cache_read_input_tokens")


def last_block(path, opener: Callable[..., IO[bytes]] = open):
    """The last message of the complete lines at the end of a transcript, as (message, tool input or None); None
    when there is none. Reads the last ACTIVITY_WINDOW bytes; a first partial line is dropped, and when the window
    holds no complete line it doubles, up to ACTIVITY_WINDOW_MAX. The tool input comes from the raw tool_use block,
    since a transcript message carries it only as JSON cut to TOOL_TEXT characters."""
    window = ACTIVITY_WINDOW
    while True:
        with opener(path, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            start = max(0, size - window)
            f.seek(start)
            data = f.read(size - start)
        if start > 0:
            data = data[data.find(b"\n") + 1:] if b"\n" in data else b""
        lines = data[:data.rfind(b"\n") + 1].splitlines()
        if lines:
            break
        if start == 0 or window >= ACTIVITY_WINDOW_MAX:
            return None
        window *= 2
    for line in reversed(lines):
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):      # not JSON, or nested too deep for the parser
            continue
        messages = transcript_messages(record) if isinstance(record, dict) else []
        if not messages:
            continue
        tool_input = None
        if messages[-1]["role"] == "tool":
            blocks = [b for b in record["message"]["content"] if isinstance(b, dict) and b.get("type") == "tool_use"]
            tool_input = blocks[-1].get("input") if blocks else None
        return messages[-1], tool_input
    return None


def cut(text, n):
    return text if len(text) <= n else text[:n - 1] + "…"


def text_input(tool_input, key):
    value = tool_input.get(key) if isinstance(tool_input, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def activity_text(message, tool_input, status):
    role = message["role"]
    if role == "tool":
        name = message["name"]
        path = text_input(tool_input, "file_path")
        base = os.path.basename(path.rstrip("/")) if path else ""
        command = next((l.strip() for l in (text_input(tool_input, "command") or "").splitlines() if l.strip()), "")
        if name in ("Edit", "Write") and base:
            return "editing " + base
        if name == "Read" and base:
            return "reading " + base
        if name == "Bash" and command:
            return "running " + cut(command, ACTIVITY_COMMAND)
        if name == "Agent":
            return "waiting for a subagent"
        return "using " + name
    if role == "assistant":
        return "waiting for your answer" if status == "idle" else "writing"
    return "thinking"                  # a tool result, the person's message, or a note


def activity(path, status, waiting_for, opener=open):
    """What a live session is doing, from the table of section 4.5, or None. `path` is its transcript (or None)."""
    if isinstance(waiting_for, str) and waiting_for:
        text = "waiting for you: " + waiting_for
    elif status == "waiting":
        text = "waiting for you"
    else:
        found = last_block(path, opener) if path else None
        if not found:
            return None
        text = activity_text(found[0], found[1], status)
    return cut(text, ACTIVITY_TEXT)


def session_activity(session):
    """The activity line of a HandSession; None for one that is not live (no `status`)."""
    if session.status is None:
        return None
    try:
        return activity(transcript_path(session.session_id), session.status, session.waiting_for)
    except Exception as err:           # best effort: one odd session must not fail the whole refresh
        kind, now = type(err).__name__, time.monotonic()
        if now - _activity_warned.get(kind, float("-inf")) >= ACTIVITY_WARN_S:
            _activity_warned[kind] = now
            LOG.warn(f"session activity: {kind}: {err}")
        return None


# --- stage processes (design section 7.2); the runner of P2c-3 starts them, nothing here does ---------------------

STAGE_ENV = ("HOME", "PATH", "LANG", "TERM", "USER")     # the only variables a stage inherits


def stage_env(environ):
    """The environment of a stage: the allow-list of section 7.2, never Switchyard's own, so the tracker adapter's
    credentials never reach an agent."""
    return {k: environ[k] for k in STAGE_ENV if k in environ}


def resolved_plugins(agent_plugins, row_plugins=None):
    """A stage's plugin map before the guard is forced on: the agent's, then its kind of work's (workflow.md 5F.3)."""
    return {**agent_plugins, **(row_plugins or {})}


def stage_settings(guard_plugin, plugins, sandbox=None):
    """The `--settings` file's content: the guard plugin on, and the agent's `plugins` map, so the guard does not
    depend on where the owner enabled it (research doc section 7.1). `sandbox` is the block of a stage with a shell
    (core/sandbox.settings)."""
    enabled = dict(plugins)
    if guard_plugin:
        enabled[guard_plugin] = True
    return {"enabledPlugins": enabled, **({"sandbox": sandbox} if sandbox else {})}


def shell_sandbox(config, repo, worktree, hooks_path, state_dir, environ=os.environ):
    """The `sandbox` block of a stage with a shell, for `config`: what a run's stage and the selftest both give the CLI."""
    # the worktree directories too: a configuration directory inside a repository that holds one would deny the run's own worktree
    trees = [tree for p in config.projects for tree in (p.repo, os.path.join(p.repo, p.worktree_dir))]
    directories = sandbox.config_paths(config.path, DEFAULT_PATH, trees)
    return sandbox.settings(repo, worktree, hooks_path, state_dir, directories, environ)


def stage_argv(command, spec, allow, deny, settings_path, session_id, resume=False):
    """`claude -p` for one stage, prompt on stdin. `allow` and `deny` are the role's lists with the project's extra
    entries and the rules of enforce.deny_rules already added by the caller. Never `--bare` (it would leave the
    subscription), never a permission-mode override. An entry of the fixed forbidden set, or a comma, in `allow` is
    refused here too, so the guarantee does not rest on config.parse alone."""
    for entry in allow:
        reason = enforce.forbidden(entry)
        if reason:
            raise ValueError(f"allow entry {entry!r} {reason}")
    if any("," in d for d in deny):
        raise ValueError("a deny entry contains a comma, which would split it in the comma-joined --disallowedTools")
    argv = [command, "-p", "--output-format", "stream-json", "--verbose", "--max-turns", str(spec.caps.turns),
            "--resume" if resume else "--session-id", session_id,
            "--strict-mcp-config", "--permission-prompts", "none",
            "--allowedTools", ",".join(allow), "--disallowedTools", ",".join(deny),
            "--settings", settings_path]
    if spec.model:
        argv += ["--model", spec.model]
    if spec.effort:
        argv += ["--effort", spec.effort]
    return argv


# --- reading a stage's stream (design S§6.5, S§7.2) ----------------------------------------------------------------

@dataclass
class StageRead:
    session_id: str | None = None
    cli_version: str | None = None
    model: str | None = None             # the `model` field of the init line: what the CLI chose
    plugins: frozenset = frozenset()     # `source` ids (name@marketplace) from the init line
    saw_init: bool = False
    saw_result: bool = False
    is_error: bool = False
    subtype: str | None = None
    turns: int | None = None
    text: str = ""
    limited: bool = False                # a rate_limit_event refused the call (see rate_limited below)
    limited_window: str | None = None    # rateLimitType of the refusal, known window or not
    limited_until: int | None = None     # its resetsAt (unix s); None: no refusal, or no usable time
    readings: tuple = ()                 # UsageReading dicts from the newest rate_limit_event
    input_tokens: int | None = None      # the counts and the cost of the result line (SWYD-36); None when the line does not say
    output_tokens: int | None = None
    cache_write_tokens: int | None = None
    cache_read_tokens: int | None = None
    cost_usd: float | None = None


def usage_readings(message, observed_at):
    """UsageReading dicts from one `rate_limit_event` line. `utilization` is a fraction (R§7.1): 0.63 is 63 %. `observed_at` is when the stage was
    read, at its end; `printed_at`, there when the line says when it was written, is how old the figure is: which of two is the newer is told by it."""
    info = message.get("rate_limit_info")
    printed = printed_at(message)
    windows = info.get("unifiedWindows") if isinstance(info, dict) else None
    out = []
    for name in WINDOWS:
        w = windows.get(name) if isinstance(windows, dict) else None
        if not isinstance(w, dict):
            continue
        try:
            out.append({"agent": "claude", "window": name, "used_pct": round(float(w["utilization"]) * 100, 4),
                        "resets_at": int(w["resetsAt"]), "source": "claude_rate_limit_event", "observed_at": int(observed_at), **({} if printed is None else {"printed_at": printed})})
        except (KeyError, TypeError, ValueError):
            continue
    return out


def printed_at(message):
    """The unix time of a line's `written_at` (ISO 8601; every `rate_limit_event` of Claude Code 2.1.349 to 2.1.358 has one), or None."""
    try:
        return int(datetime.datetime.fromisoformat(message["written_at"]).timestamp())
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def rate_limited(message):
    """A `rate_limit_event` that is neither `allowed` nor `allowed_warning`. [U] design S§15: what a run that hits the plan
    limit prints was not induced, so any other status is taken as a refusal, and counts only together with an error result."""
    info = message.get("rate_limit_info")
    status = info.get("status") if isinstance(info, dict) else None
    return isinstance(status, str) and status not in ("allowed", "allowed_warning")


def allowed_again(info, window):
    """Whether a later `rate_limit_info` says that the refused `window` is allowed: as the window the line is about, or in `unifiedWindows`."""
    if info.get("status") not in ("allowed", "allowed_warning"):
        return False
    windows = info.get("unifiedWindows")
    entry = windows.get(window) if isinstance(windows, dict) else None
    return info.get("rateLimitType") == window or (isinstance(entry, dict) and entry.get("status") in ("allowed", "allowed_warning"))


def refusal(info):
    """(window, reset time) of a refusing `rate_limit_info` (its `rateLimitType` and `resetsAt`, R§7.1); either is None when the line does not say."""
    window, until = info.get("rateLimitType"), info.get("resetsAt")
    usable = isinstance(until, (int, float)) and not isinstance(until, bool) and 0 < until < float("inf")
    return window if isinstance(window, str) else None, int(until) if usable else None


def read_stage(lines, observed_at=None):
    """Everything a stage's stdout says that the runner needs; lines that are not JSON objects are skipped."""
    now = observed_at if observed_at is not None else time.time()
    read = StageRead()
    for line in lines:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        kind, subtype = message.get("type"), message.get("subtype")
        if kind == "system" and subtype == "init":
            plugins = message.get("plugins")
            read.saw_init = True
            read.session_id = message.get("session_id") if isinstance(message.get("session_id"), str) else read.session_id
            read.cli_version = message.get("claude_code_version") if isinstance(message.get("claude_code_version"), str) else None
            read.model = message.get("model") if isinstance(message.get("model"), str) and message.get("model") else None
            read.plugins = frozenset(p.get("source") for p in plugins if isinstance(p, dict)) if isinstance(plugins, list) else frozenset()
        elif kind == "rate_limit_event":
            readings = usage_readings(message, now)
            if readings:
                read.readings = tuple(readings)
            if rate_limited(message):                  # the newest refusal is the one that is waited for
                read.limited = True
                read.limited_window, read.limited_until = refusal(message["rate_limit_info"])
            elif read.limited and isinstance(message.get("rate_limit_info"), dict) and allowed_again(message["rate_limit_info"], read.limited_window):
                read.limited, read.limited_window, read.limited_until = False, None, None       # the session went on: an error after this is another one
        elif kind == "result":
            read.saw_result = True
            read.subtype = subtype if isinstance(subtype, str) else None
            read.is_error = bool(message.get("is_error"))
            read.turns = message.get("num_turns") if isinstance(message.get("num_turns"), int) else None
            read.text = message.get("result") if isinstance(message.get("result"), str) else ""
            usage = message.get("usage") if isinstance(message.get("usage"), dict) else {}
            count = lambda key: usage[key] if isinstance(usage.get(key), int) and not isinstance(usage.get(key), bool) and usage[key] >= 0 else None      # only numbers are taken, nothing else of the line
            read.input_tokens, read.output_tokens = count("input_tokens"), count("output_tokens")
            read.cache_write_tokens, read.cache_read_tokens = count("cache_creation_input_tokens"), count("cache_read_input_tokens")
            cost = message.get("total_cost_usd")
            read.cost_usd = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0 else None
    return read


def version_key(version):
    """Sort key of a plugin version: numbers compare as numbers (0.1.10 after 0.1.5), anything else after them as text."""
    return tuple((0, int(part), "") if part.isdigit() else (1, 0, part) for part in re.split(r"[.\-+]", str(version)))


def laws_text(command, plugin_id, timeout=30):
    """The laws file (ENGINEERING_LAWS.md) of the installed plugin, found through `claude plugin list --json`
    `installPath`; ClaudeError when the plugin is not installed or has no such file. The same plugin is listed once per
    scope and project it is installed for, at whatever version that install has: the newest version's file is the one used."""
    try:
        proc = subprocess.run([command, "plugin", "list", "--json"], capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL)
        listed = json.loads(proc.stdout) if proc.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError) as err:
        raise ClaudeError(f"claude plugin list --json: {err}") from None
    if not isinstance(listed, list):
        raise ClaudeError("claude plugin list --json did not print a list")
    entries = [e for e in listed if isinstance(e, dict) and e.get("id") == plugin_id and isinstance(e.get("installPath"), str)]
    for entry in sorted(entries, key=lambda e: version_key(e.get("version", "")), reverse=True):
        path = os.path.join(entry["installPath"], "ENGINEERING_LAWS.md")
        try:
            with open(path, encoding="utf-8") as f:
                return f.read()
        except OSError:
            continue
    raise ClaudeError(f"no ENGINEERING_LAWS.md under an installPath of {plugin_id} in `claude plugin list --json`")
