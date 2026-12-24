"""Reading the events and the runs (docs/designs/observability.md 4.2, 4.3 and 4.7): one query for every view of the events,
and the runs table of `switchyard runs`.

`query` is newest first and filtered in SQL; `unseen_errors` is the error events no `seen` mark names. The mark is an
`owner_action` event `{"action": "seen", "events": [ids]}` (written by the page's route), so nothing here writes.
"""
import json
import os
import string
from datetime import datetime

from .store import Store, message_of

MAX_LIMIT = 500
MIN_RUN_PREFIX = 4                      # hexadecimal digits of a run id that `run` must give


def _escape(text):
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _data(text):
    """The stored data of an event, or None when it is not a JSON object (a damaged row, which must not hide the others)."""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _row(event, seen):
    at = event["at"]
    data = _data(event["data"])
    message = "the stored data is not readable" if data is None else message_of(event["kind"], data)
    return {"id": event["id"], "at": at, "time": datetime.fromtimestamp(at).astimezone().isoformat(timespec="seconds"),
            "level": event["level"], "kind": event["kind"], "run_id": event["run_id"], "task": event["task"],
            "message": message, "data": data or {}, "seen": event["id"] in seen}


def check_run(run):
    """`run` when it can name a run (at least MIN_RUN_PREFIX hexadecimal digits, hyphens not counted), else ValueError."""
    if not isinstance(run, str) or len(run.replace("-", "")) < MIN_RUN_PREFIX or set(run) - set(string.hexdigits + "-"):
        raise ValueError(f"a run is given by at least {MIN_RUN_PREFIX} hexadecimal digits of its id, not {run!r}")
    return run


def seen_ids(store):
    """The ids named by the `seen` marks (`owner_action` events with the action `seen`). A mark that cannot be read names none, so
    its errors count as unseen."""
    ids = set()
    for row in store.db.execute("SELECT data FROM events WHERE kind = 'owner_action' AND data LIKE '%\"seen\"%'").rows:
        data = _data(row["data"]) or {}
        named = data.get("events")
        if data.get("action") == "seen" and isinstance(named, list):
            ids.update(i for i in named if isinstance(i, int) and not isinstance(i, bool))
    return ids


def query(store, *, run=None, task=None, kind=(), since=None, errors=False, limit=50):
    """Events newest first (by id). `run`: a full run id or a prefix with at least MIN_RUN_PREFIX hexadecimal digits (ValueError for another
    text); `task`: the task column, whatever the case; `kind`: one kind or several; `since`: epoch seconds, compared with `at`;
    `errors`: level `error` only; `limit`: at most MAX_LIMIT. Each row is {id, at, time, level, kind, run_id, task, message, data, seen}."""
    clauses, args = [], []
    if run is not None:
        clauses.append("run_id LIKE ? ESCAPE '\\'")
        args.append(_escape(check_run(run).lower()) + "%")
    if task is not None:
        clauses.append("task = ? COLLATE NOCASE")
        args.append(task)
    kinds = (kind,) if isinstance(kind, str) else tuple(kind)
    if kinds:
        clauses.append(f"kind IN ({', '.join('?' for _ in kinds)})")
        args.extend(kinds)
    if since is not None:
        clauses.append("at >= ?")
        args.append(int(since))
    if errors:
        clauses.append("level = 'error'")
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = store.db.execute(f"SELECT * FROM events{where} ORDER BY id DESC LIMIT ?", [*args, max(0, min(int(limit), MAX_LIMIT))]).rows
    seen = seen_ids(store)
    return [_row(r, seen) for r in rows]


def error_ids(store, ids):
    """Those of `ids` (at most MAX_LIMIT integers) that name an error event, in order: what a `seen` mark may record."""
    if not ids:
        return []
    marks = ", ".join("?" for _ in ids)
    return [r["id"] for r in store.db.execute(f"SELECT id FROM events WHERE level = 'error' AND id IN ({marks}) ORDER BY id", list(ids)).rows]


def unseen_errors(store, limit=5):
    """{"count": the error events no `seen` mark names, "events": the newest `limit` of them (rows as `query` gives them)}."""
    seen = seen_ids(store)
    unseen = [r["id"] for r in store.db.execute("SELECT id FROM events WHERE level = 'error' ORDER BY id DESC").rows if r["id"] not in seen]
    newest = unseen[:max(0, min(int(limit), MAX_LIMIT))]
    rows = store.db.execute(f"SELECT * FROM events WHERE id IN ({', '.join('?' for _ in newest)}) ORDER BY id DESC", newest).rows if newest else []
    return {"count": len(unseen), "events": [_row(r, seen) for r in rows]}


def run_task(run):
    """What names the task of a run row: the key in its task snapshot, else the ref it was started with."""
    return Store._snapshot_key(run["task_snapshot"]) or run["task_ref"]


def _directory_bytes(path):
    total = 0
    for where, _, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(where, name)).st_size
            except OSError:             # gone between the listing and the stat (a run that is writing): it takes no space
                continue
    return total


def runs_listing(store, state_dir, *, task=None, project=None, outcome=None, since=None, limit=20):
    """Runs newest first (by start). `task`: the key (`run_task`), whatever the case; `project`: the id; `since`: epoch seconds, compared with
    `started_at`; `outcome`: matches `status`; `limit`: at most MAX_LIMIT. Each row is the run row's columns plus `status` (the outcome,
    or for a run without one `waiting` when its last stage is `needs_input` and no answer is on its way, else `running`), `logs_path` and `logs_bytes` (None
    when `state_dir/logs/<id>` does not exist) and `worktree_exists`."""
    clauses, args = [], []
    if project is not None:
        clauses.append("project = ?")
        args.append(project)
    if since is not None:
        clauses.append("started_at >= ?")
        args.append(int(since))
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    limit = max(0, min(int(limit), MAX_LIMIT))
    out = []
    for row in store.db.execute(f"SELECT * FROM runs{where} ORDER BY started_at DESC, id DESC", args).rows:
        if len(out) == limit:
            break
        run = dict(row)
        if task is not None and run_task(run).lower() != task.lower():
            continue
        status = run["outcome"]
        if not status:                  # the last stage, as the runner reads it: an answered question leaves its `needs_input` row behind
            stages = store.stages(run["id"])
            asked = run["pending_answer"] is None and stages and stages[-1]["status"] == "needs_input"       # an answer on its way: it does not wait
            status = "waiting" if asked else "running"
        if outcome is not None and status != outcome:
            continue
        logs_path = os.path.join(state_dir, "logs", run["id"])
        if not os.path.isdir(logs_path):
            logs_path = None
        out.append(dict(run, status=status, logs_path=logs_path, logs_bytes=None if logs_path is None else _directory_bytes(logs_path),
                        worktree_exists=os.path.isdir(run["worktree"])))
    return out
