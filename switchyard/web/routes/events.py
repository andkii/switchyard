"""The events for the page (docs/designs/observability.md 4.8): reading them and marking errors seen.

A mixin of `Handler` (`web/__init__.py`): its methods use the same `self` (request, server, send_json).
`/api/eventlog`, because `/api/events` is the server-sent event stream.
"""
import re
from typing import Any

from ...runs import records
from ...runs.store import EVENT_KINDS
from .base import RouteBase

SINCE = re.compile(r"[0-9]{1,12}")             # epoch seconds
LIMIT = re.compile(r"[1-9][0-9]{0,8}")         # 1 or more; `records.query` caps it at MAX_LIMIT


def filters(query):
    """The keyword arguments of `records.query` that a parsed query string names; ValueError for a value that is not one.
    An absent filter is left to `records.query`'s own default. `run` is checked by `records.query` itself."""
    last = {name: values[-1] for name, values in query.items()}
    out: dict[str, Any] = {name: last[name] for name in ("run", "task") if name in last}
    if "kind" in query:
        out["kind"] = tuple(query["kind"])
    for name, form, meaning in (("since", SINCE, "epoch seconds"), ("limit", LIMIT, "a whole number of 1 or more")):
        if name in last:
            if not form.fullmatch(last[name]):
                raise ValueError(f"{name} is {meaning}")
            out[name] = int(last[name])
    if "errors" in last:
        if last["errors"] not in ("0", "1"):
            raise ValueError("errors is 0 or 1")
        out["errors"] = last["errors"] == "1"
    return out


class EventRoutes(RouteBase):
    def show_eventlog(self):
        """GET /api/eventlog?run=&task=&kind=&since=&errors=1&limit=: the rows of `records.query`, newest first, and the
        kinds there are (the page's kind filter)."""
        if self.server.runner is None:
            return self.send_json(*self.no_runner())
        try:
            rows = records.query(self.server.runner.store, **filters(self.query))
        except ValueError as err:
            return self.send_json(400, {"error": str(err)})
        return self.send_json(200, {"events": rows, "kinds": sorted(EVENT_KINDS)})

    def mark_seen(self):
        """POST /api/eventlog/seen {ids}: the owner has seen these errors. Ids that name no error event are left out."""
        asked = self.owner_body()
        if asked is None:
            return
        runner, body = asked
        ids = body.get("ids")
        if not (isinstance(ids, list) and len(ids) <= records.MAX_LIMIT and all(type(i) is int and 0 < i < 2 ** 63 for i in ids)):
            return self.send_json(400, {"error": f"ids is a list of at most {records.MAX_LIMIT} event ids"})
        marked = records.error_ids(runner.store, ids)
        if marked:
            runner.store.event("owner_action", {"action": "seen", "events": marked})
        self.log_message("events marked seen: %s of %s", len(marked), len(ids))
        return self.send_json(200, {"seen": marked})
