"""Claude Code driver. P1: hand-started sessions and the status-line usage snapshot.

Shapes read from Claude Code 2.1.347 (docs/research/agent-orchestrators.md section 1.3 and section 7).
"""
import glob
import json
import os
import re
import subprocess

from ..model import HandSession, UsageReading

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
