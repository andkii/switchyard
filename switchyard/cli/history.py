"""`switchyard events` and `switchyard runs` (docs/designs/observability.md 4.7): what was recorded, read from the store
without the server. The store is opened, which applies its pending migrations, and never created.
"""
import argparse
import json
import os
import re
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


def _report(state_dir, as_json, read, line):
    """Print the rows `read(store)` gives, one line each; 1 when there is no store, which is not made."""
    path = os.path.join(state_dir, "switchyard.sqlite3")
    if not os.path.isfile(path):
        print(f"no store at {path}: nothing has been recorded yet", file=sys.stderr)
        return 1
    store = Store(path)
    try:
        for row in read(store):
            print(json.dumps(row) if as_json else line(row))
    finally:
        store.close()
    return 0


def events(state_dir, args):
    return _report(state_dir, args.json, lambda store: records.query(
        store, run=args.run, task=args.task, kind=args.kind or (), since=args.since, errors=args.errors, limit=args.limit), event_line)


def runs(state_dir, args):
    return _report(state_dir, args.json, lambda store: records.runs_listing(
        store, state_dir, task=args.task, project=args.project, outcome=args.outcome, since=args.since, limit=args.limit), run_line)
