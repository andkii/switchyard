"""Switchyard tracker adapter over a JSON file: the `local` tracker. Design: docs/designs/workflow.md section 7 (P2c-1).

For tests and for trying Switchyard without a tracker. Same protocol as every tracker command (docs/designs/switchyard.md
section 6.3 and workflow.md 5A.3, 5B.2): one JSON request on stdin, one JSON response on stdout, exit 1 on failure and 2 on
a refused request, the reason on stderr. The file is the first argument:

    {"states": [{"name": "Todo", "category": "unstarted"}, ...],            # in the order the board shows them
     "tasks":  [{"ref": "t1", "key": "L-1", "title": "...", "state": "Todo", "plan_approved": true, ...}],
     "comments": {"t1": ["body", ...]}}

A task needs `ref`, `key`, `title` and `state`; `url`, `kind`, `brief`, `criteria`, `plan_approved`, `parent_ref` and
`updated_at` default to "", null, "", [], false, null and "". `category` is the category of its state.
"""
import fcntl
import json
import os
import re
import stat
import sys
import tempfile

DESCRIPTION = {"name": "local", "env": [], "secrets": [],      # what the setup page asks for (workflow.md 5C.3)
               "arguments": [{"name": "file", "kind": "file", "label": "JSON file of tasks and states (the format above)"}]}
CATEGORIES = ("backlog", "unstarted", "started", "completed", "cancelled")
CLOSED = ("completed", "cancelled")


class Refused(Exception):
    pass


def load(path):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data.get("states"), list) or not isinstance(data.get("tasks"), list):
        raise Refused(f"{path}: needs `states` and `tasks` lists")
    for s in data["states"]:
        if s.get("category") not in CATEGORIES or not isinstance(s.get("name"), str):
            raise Refused(f"{path}: invalid state {s!r}")
    data.setdefault("comments", {})
    return data


def save(path, data):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        os.chmod(tmp, stat.S_IMODE(os.stat(path).st_mode))     # keep the file's own mode, not mkstemp's 0600
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def to_task(t, data):
    category = {s["name"]: s["category"] for s in data["states"]}.get(t["state"])
    if category is None:
        raise Refused(f"task {t.get('key')!r} is in state {t['state']!r}, which the file does not list")
    return {"ref": t["ref"], "key": t["key"], "title": t["title"], "url": t.get("url", ""), "state": t["state"],
            "category": category, "kind": t.get("kind"), "brief": t.get("brief", ""), "criteria": t.get("criteria", []),
            "plan_approved": bool(t.get("plan_approved", False)), "parent_ref": t.get("parent_ref"), "marker": t.get("marker")}


def find(data, ref):
    for t in data["tasks"]:
        if t["ref"] == ref:
            return t
    raise Refused(f"no task {ref!r}")


MARKER = re.compile(r"switchyard-[a-z]+ [A-Za-z0-9/_-]+")


def create_child(req, data, path):
    """A task under `parent_ref` in the project's first backlog or unstarted state, not marked ready (workflow.md 5F.2)."""
    find(data, req.get("parent_ref"))
    title, brief, criteria, kind, marker = (req.get(k) for k in ("title", "brief", "criteria", "kind", "marker"))
    if not isinstance(title, str) or not title.strip() or not isinstance(brief, str):
        raise Refused("create_child: title and brief must be strings, and the title not empty")
    if not isinstance(criteria, list) or not all(isinstance(c, str) for c in criteria):
        raise Refused("create_child: criteria must be a list of strings")
    if kind is not None and not isinstance(kind, str):
        raise Refused("create_child: kind must be a string or null")
    if not isinstance(marker, str) or not MARKER.fullmatch(marker):
        raise Refused("create_child: marker must look like `switchyard-proposal <run id>/<proposal id>`")
    start = next((s["name"] for s in data["states"] if s["category"] in ("backlog", "unstarted")), None)
    if start is None:
        raise Refused("create_child: the project has no backlog or unstarted state")
    refs = {t["ref"] for t in data["tasks"]}
    n = len(refs) + 1
    while f"c{n}" in refs:
        n += 1
    scrub = lambda text: "\n".join(line for line in text.splitlines() if not MARKER.fullmatch(line.strip()))     # noqa: E731
    task = {"ref": f"c{n}", "key": f"L-c{n}", "title": " ".join(title.split()), "state": start, "plan_approved": False,
            "brief": scrub(brief), "criteria": [scrub(c).strip() for c in criteria if scrub(c).strip()], "parent_ref": req["parent_ref"],
            "kind": kind, "marker": marker}
    data["tasks"].append(task)
    save(path, data)
    return {"ref": task["ref"], "key": task["key"], "url": ""}


def update_child(req, data, path):
    """New title, brief and criteria for a task made by `create_child`; its marker and the rest are kept (workflow.md 6.5)."""
    task = find(data, req.get("ref"))
    title, brief, criteria = (req.get(k) for k in ("title", "brief", "criteria"))
    if not task.get("marker"):
        raise Refused("update_child: that task was not made by Switchyard")
    if not isinstance(title, str) or not title.strip() or not isinstance(brief, str):
        raise Refused("update_child: title and brief must be strings, and the title not empty")
    if not isinstance(criteria, list) or not all(isinstance(c, str) for c in criteria):
        raise Refused("update_child: criteria must be a list of strings")
    scrub = lambda text: "\n".join(line for line in text.splitlines() if not MARKER.fullmatch(line.strip()))     # noqa: E731
    task.update(title=" ".join(title.split()), brief=scrub(brief), criteria=[scrub(c).strip() for c in criteria if scrub(c).strip()])
    save(path, data)
    return {}


def handle(req, path):
    if not isinstance(req, dict):
        raise Refused("request must be a JSON object")
    op, data = req.get("op"), load(path)
    if op == "projects":        # this tracker has one project, which every request names but nothing reads
        return {"projects": [{"id": "local", "name": os.path.basename(path)}]}
    if op == "states":
        return {"states": data["states"]}
    if op == "list":
        categories, limit = req.get("categories"), req.get("limit")
        if not isinstance(categories, list) or not categories or any(c not in CATEGORIES for c in categories):
            raise Refused(f"list: categories must be a non-empty list of {CATEGORIES}")
        if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or limit < 1):
            raise Refused("list: limit must be a positive integer")
        named = {s["name"]: s["category"] for s in data["states"]}
        wanted = [t for t in data["tasks"] if named.get(t.get("state")) in categories]     # a task in an unlisted state is skipped here
        chosen = [to_task(t, data) | {"_at": t.get("updated_at", "")} for t in wanted]
        if limit is not None:
            chosen = sorted(chosen, key=lambda t: t["_at"], reverse=True)[:limit]
        return {"tasks": [{k: v for k, v in t.items() if k != "_at"} for t in chosen], "states": data["states"]}
    if op == "fetch":
        return to_task(find(data, req.get("ref")), data)
    if op == "list_children":
        find(data, req.get("ref"))
        return {"tasks": [to_task(t, data) for t in data["tasks"] if t.get("parent_ref") == req["ref"]]}
    if op == "comment":
        find(data, req.get("ref"))
        if not isinstance(req.get("body"), str):
            raise Refused("comment: body must be a string")
        data["comments"].setdefault(req["ref"], []).append(req["body"])
        save(path, data)
        return {}
    if op == "create_child":
        return create_child(req, data, path)
    if op == "update_child":
        return update_child(req, data, path)
    if op == "mark_ready":
        task = find(data, req.get("ref"))
        if not isinstance(req.get("ready"), bool):
            raise Refused("mark_ready: ready must be true or false")
        task["plan_approved"] = req["ready"]
        save(path, data)
        return {}
    if op == "set_state":
        task, named = find(data, req.get("ref")), {s["name"]: s for s in data["states"]}
        state = req.get("state")
        if not isinstance(state, str) or state not in named:
            raise Refused(f"set_state: {state!r} is not a state of this project")
        if named[state]["category"] in CLOSED and req.get("allow_closed") is not True:
            raise Refused(f"set_state: {state!r} is a {named[state]['category']} state; Switchyard never closes a task")
        task["state"] = state
        save(path, data)
        return {}
    raise Refused(f"unknown op {op!r}")


def main():
    if len(sys.argv) != 2:
        print("usage: python3 -m switchyard.adapters.local <file>", file=sys.stderr)
        return 1
    try:
        request = json.load(sys.stdin)
        with open(sys.argv[1] + ".lock", "w") as lock:        # one adapter process at a time reads, changes and writes
            fcntl.flock(lock, fcntl.LOCK_EX)
            out = handle(request, sys.argv[1])
    except Refused as err:
        print(f"refused: {err}", file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError) as err:
        print(f"{type(err).__name__}: {err}", file=sys.stderr)
        return 1
    json.dump(out, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
