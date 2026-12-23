"""Reading the events (docs/designs/observability.md 4.2 and 4.3): one query for every view of them.

`query` is newest first and filtered in SQL; `unseen_errors` is the error events no `seen` mark names. The mark is an
`owner_action` event `{"action": "seen", "events": [ids]}` (written by the page's route), so nothing here writes.
"""
import json
import string
from datetime import datetime

from .store import message_of

MAX_LIMIT = 500
MIN_RUN_PREFIX = 4                      # hexadecimal digits of a run id that `run` must give


def _escape(text):
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _row(event, seen):
    at = event["at"]
    data = json.loads(event["data"])
    return {"id": event["id"], "at": at, "time": datetime.fromtimestamp(at).astimezone().isoformat(timespec="seconds"),
            "level": event["level"], "kind": event["kind"], "run_id": event["run_id"], "task": event["task"],
            "message": message_of(event["kind"], data), "data": data, "seen": event["id"] in seen}


def seen_ids(store):
    """The ids named by the `seen` marks (`owner_action` events with the action `seen`)."""
    ids = set()
    for row in store.db.execute("SELECT data FROM events WHERE kind = 'owner_action' AND data LIKE '%\"seen\"%'").rows:
        data = json.loads(row["data"])
        if data.get("action") == "seen":
            ids.update(i for i in data.get("events", ()) if isinstance(i, int) and not isinstance(i, bool))
    return ids


def query(store, *, run=None, task=None, kind=(), since=None, errors=False, limit=50):
    """Events newest first (by id). `run`: a full run id or a prefix with at least MIN_RUN_PREFIX hexadecimal digits (ValueError for another
    text); `task`: the task column, whatever the case; `kind`: one kind or several; `since`: epoch seconds, compared with `at`;
    `errors`: level `error` only; `limit`: at most MAX_LIMIT. Each row is {id, at, time, level, kind, run_id, task, message, data, seen}."""
    clauses, args = [], []
    if run is not None:
        if not isinstance(run, str) or len(run.replace("-", "")) < MIN_RUN_PREFIX or set(run) - set(string.hexdigits + "-"):
            raise ValueError(f"a run is given by at least {MIN_RUN_PREFIX} hexadecimal digits of its id, not {run!r}")
        clauses.append("run_id LIKE ? ESCAPE '\\'")
        args.append(_escape(run.lower()) + "%")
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
    rows = store.db.execute(f"SELECT * FROM events{where} ORDER BY id DESC LIMIT ?", [*args, max(1, min(int(limit), MAX_LIMIT))]).rows
    seen = seen_ids(store)
    return [_row(r, seen) for r in rows]


def unseen_errors(store, limit=5):
    """{"count": the error events no `seen` mark names, "events": the newest `limit` of them (rows as `query` gives them)}."""
    seen = seen_ids(store)
    unseen = [r["id"] for r in store.db.execute("SELECT id FROM events WHERE level = 'error' ORDER BY id DESC").rows if r["id"] not in seen]
    newest = unseen[:max(0, min(int(limit), MAX_LIMIT))]
    rows = store.db.execute(f"SELECT * FROM events WHERE id IN ({', '.join('?' for _ in newest)}) ORDER BY id DESC", newest).rows if newest else []
    return {"count": len(unseen), "events": [_row(r, seen) for r in rows]}
