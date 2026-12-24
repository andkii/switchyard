"""`switchyard events` and `switchyard runs` (docs/designs/observability.md 4.7): what was recorded, read from the store
without the server. The store is opened, which applies its pending migrations, and never created.
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime

from ..core import logs
from ..runs import records
from ..runs.store import Store

UNIT_S = {"m": 60, "h": 3600, "d": 86400}
DURATION = re.compile(r"([0-9]+)([mhd])")
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}([T ][0-9]{2}:[0-9]{2})?")


def when(text):
    """The argparse type of `--since`: a duration back from now (`30m`, `2h`, `7d`) or a local date, or date and time, as epoch seconds."""
    try:
        duration = DURATION.fullmatch(text)
        if duration:
            return max(0, int(time.time()) - int(duration[1]) * UNIT_S[duration[2]])
        if DATE.fullmatch(text):
            return int(datetime.fromisoformat(text).timestamp())
    except (ValueError, OverflowError):        # the shape is right and the value is not (month 13)
        pass
    raise argparse.ArgumentTypeError(f"not a duration (30m, 2h, 7d) or a date (2026-12-18, 2026-12-18T10:00): {text!r}")


def run_id(text):
    """The argparse type of `--run`."""
    try:
        return records.check_run(text)
    except ValueError as err:
        raise argparse.ArgumentTypeError(str(err)) from None


def limit(text):
    """The argparse type of `--limit`: a count of 1 or more (`records` caps it at MAX_LIMIT)."""
    try:
        count = int(text)
    except ValueError:
        count = 0
    if count < 1:
        raise argparse.ArgumentTypeError(f"not a whole number of 1 or more: {text!r}")
    return count


def _stamp(at):
    return datetime.fromtimestamp(at).astimezone().strftime("%Y-%m-%d %H:%M:%S%z")


def _size(count):
    for unit in ("B", "KB", "MB"):
        if count < 1024:
            return f"{count} {unit}" if unit == "B" else f"{count:.1f} {unit}"
        count /= 1024
    return f"{count:.1f} GB"


def event_line(row):
    context = [f"run={row['run_id'][:8]}"] if row["run_id"] else []
    if row["task"]:
        context.append(f"task={row['task']}")
    return logs.one_line(" ".join([_stamp(row["at"]), row["level"], row["kind"], *context, row["message"]]))


def run_line(row):
    if row["logs_path"]:
        kept = f"{row['logs_path']} ({_size(row['logs_bytes'])})"
    else:
        kept = "removed" if row["ended_at"] else "none"
    columns = (row["id"][:8], records.run_task(row), row["project"], _stamp(row["started_at"]),
               _stamp(row["ended_at"]) if row["ended_at"] else "-", row["status"], kept,
               row["worktree"] if row["worktree_exists"] else "gone")
    return "  ".join(logs.one_line(column) for column in columns)


def _discard(stream):
    """Send what is left for a closed `stream` nowhere, so that the flush at exit does not fail too (Python's `signal` docs, SIGPIPE)."""
    null = os.open(os.devnull, os.O_WRONLY)
    os.dup2(null, stream.fileno())
    os.close(null)


def _say(text):
    """One line on stderr, which may be the same closed pipe as stdout (`2>&1 | head`): then nobody is there to read it."""
    try:
        print(text, file=sys.stderr, flush=True)
    except BrokenPipeError:
        _discard(sys.stderr)


def _encodable(text):
    """`text` with what the encoding of stdout does not have written as `\\u....`."""
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    return text.encode(encoding, "backslashreplace").decode(encoding)


def _report(state_dir, as_json, read, line):
    """Print the rows `read(store)` gives, one line each; 1 when there is no store (which is not made), when it cannot be
    read, or when the output is closed before the last line."""
    path = os.path.join(state_dir, "switchyard.sqlite3")
    if not os.path.isfile(path):
        _say(f"no store at {path}: nothing has been recorded yet")
        return 1
    try:
        store = Store(path)
        try:
            rows = read(store)
        finally:
            store.close()
    except sqlite3.Error as err:
        _say(logs.one_line(f"cannot read the store at {path}: {err}"))
        return 1
    try:
        for row in rows:
            print(json.dumps(row) if as_json else _encodable(line(row)))
        sys.stdout.flush()              # a short listing is still in the buffer: a closed pipe must show here, not at exit
    except BrokenPipeError:             # `head` and the like
        _discard(sys.stdout)
        _say("switchyard: the output was closed before the end of the listing")
        return 1
    return 0


def events(state_dir, args):
    return _report(state_dir, args.json, lambda store: records.query(
        store, run=args.run, task=args.task, kind=args.kind or (), since=args.since, errors=args.errors, limit=args.limit), event_line)


def runs(state_dir, args):
    return _report(state_dir, args.json, lambda store: records.runs_listing(
        store, state_dir, task=args.task, project=args.project, outcome=args.outcome, since=args.since, limit=args.limit), run_line)
