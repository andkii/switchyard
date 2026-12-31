"""Run a tracker command and validate its JSON (design section 6.3)."""
import hashlib
import json
import os
import subprocess
import time

from ..core import credentials, logs
from ..core.model import CATEGORIES, CLOSED_CATEGORIES, Task, TrackerState

LOG = logs.logger("tracker")


class TrackerError(RuntimeError):
    pass


def call(command, request, timeout=60):
    started = time.monotonic()
    try:
        return run(command, request, timeout)
    finally:      # how long each tracker call takes, so a slow one is seen in the log and not guessed
        LOG.info(f"{request.get('op')} {request.get('project')}: {time.monotonic() - started:.2f}s", task=request.get("ref"))


def run(command, request, timeout):
    """Run the adapter with the server's environment plus its own declared credentials. Everything that leaves this function
    (an error text, a log line) has the declared secrets replaced by `***`, the whole text before any truncation."""
    op = request.get("op")

    try:
        env = credentials.env_for(command)
    except credentials.CredentialsError as err:
        raise TrackerError(f"{op}: {err}") from None

    def clean(text):                                # with the values this very call was given, not a second read of the file
        return credentials.scrub(text, command, env)
    try:
        proc = subprocess.run(list(command), input=json.dumps(request), capture_output=True, text=True, timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired) as err:
        raise TrackerError(clean(f"{op}: {err}")) from None
    stderr = clean(proc.stderr).strip()
    if proc.returncode != 0:
        raise TrackerError(f"{op}: exit {proc.returncode}: {stderr[-300:]}")
    for line in stderr.splitlines()[-5:]:      # an adapter's diagnostics, kept in the log
        LOG.info(f"{op} {request.get('project')}: {line[:200]}", task=request.get("ref"))
    try:
        out = json.loads(proc.stdout)
    except ValueError as err:
        raise TrackerError(clean(f"{op}: output is not JSON: {err}")) from None
    if not isinstance(out, dict):
        raise TrackerError(f"{op}: output is not a JSON object")
    return out


def reads(command):
    """What a tracker command reads, however it is spelled: the adapter's name and its arguments, existing paths resolved."""
    for i, part in enumerate(command):
        if part == "-m" and i + 1 < len(command):
            name, args = command[i + 1].rsplit(".", 1)[-1], command[i + 2:]
            break
        if part.endswith(".py"):
            name, args = os.path.basename(part)[:-3], command[i + 1:]
            break
    else:
        name, args = os.path.realpath(command[0]), command[1:]
    return name, tuple(os.path.realpath(a) if os.path.exists(a) else a for a in args)


def sharing(config, project):
    """The ids of the projects that read the same tasks as `project`, itself first: the same tracker command with the same tracker
    project, or the local tracker's one file, whose `tracker_project` nothing reads."""
    command = reads(config.trackers[project.tracker])
    local = command[0] == "local"
    return [project.id] + [other.id for other in config.projects
                           if other.id != project.id and reads(config.trackers[other.tracker]) == command
                           and (local or other.tracker_project.casefold() == project.tracker_project.casefold())]


def to_task(d):
    """A task from a `list`, `fetch` or `list_children` response; `list` may leave out brief and criteria (design section 6.3)."""
    try:
        criteria = d.get("criteria", [])
        if not isinstance(criteria, list) or not all(isinstance(c, str) for c in criteria):
            raise TypeError("criteria must be a list of strings")
        kind = d.get("kind")
        if kind is not None and not isinstance(kind, str):
            raise TypeError("kind must be a string or null")
        fields = {k: d[k] for k in ("ref", "key", "title", "url", "state")} | {"brief": d.get("brief", "")}
        if not all(isinstance(v, str) for v in fields.values()):
            raise TypeError("ref, key, title, url, state and brief must be strings")
        if not isinstance(d["plan_approved"], bool):
            raise TypeError("plan_approved must be a boolean")
        if d["category"] not in CATEGORIES:
            raise TypeError(f"category must be one of {CATEGORIES}, not {d['category']!r}")
        parent = d.get("parent_ref")
        if parent is not None and not isinstance(parent, str):
            raise TypeError("parent_ref must be a string or null")
        marker = d.get("marker")
        if marker is not None and not isinstance(marker, str):
            raise TypeError("marker must be a string or null")
        trusted = d.get("trusted")
        if "trusted" in d and not isinstance(trusted, bool):
            raise TypeError("trusted must be a boolean")
        digest = content_digest(fields["title"], fields["brief"], criteria) if "brief" in d and "criteria" in d else None
        return Task(**fields, kind=kind, criteria=tuple(criteria), plan_approved=d["plan_approved"],
                    category=d["category"], parent_ref=parent, marker=marker, digest=digest, trusted=trusted)
    except (KeyError, TypeError, AttributeError) as err:
        raise TrackerError(f"invalid task {d.get('key', d.get('ref')) if isinstance(d, dict) else d!r}: {err}") from None


def fetch_task(command, project, ref):
    return to_task(call(command, {"op": "fetch", "project": project, "ref": ref}))


def to_state(d):
    if not isinstance(d, dict) or not isinstance(d.get("name"), str) or not d["name"] or d.get("category") not in CATEGORIES:
        raise TrackerError(f"invalid state {d!r}: needs a name and a category of {CATEGORIES}")
    return TrackerState(name=d["name"], category=d["category"])


def to_states(out, op):
    states = out.get("states")
    if not isinstance(states, list):
        raise TrackerError(f"{op}: states must be a list")
    return [to_state(s) for s in states]


def list_states(command, project):
    """The project's workflow states in the tracker's own order (design workflow.md section 5B.2)."""
    return to_states(call(command, {"op": "states", "project": project}), "states")


def list_projects(command):
    """The tracker's projects the credentials can see, [{id, name}] (workflow.md 5C.3), from the `projects` op."""
    out = call(command, {"op": "projects"})
    projects = out.get("projects")
    if not isinstance(projects, list) or not all(isinstance(p, dict) and isinstance(p.get("id"), str) and p["id"]
                                                  and isinstance(p.get("name"), str) for p in projects):
        raise TrackerError("projects: needs a list of {id, name}, both strings")
    return [{"id": p["id"], "name": p["name"]} for p in projects]


def list_tasks(command, project, categories, limit=None):
    """Tasks whose state is in one of `categories`, and the project's states: ([Task, ...], [TrackerState, ...]).
    `limit` keeps only the newest tasks by update time (section 5B.2)."""
    if not categories or any(c not in CATEGORIES for c in categories):
        raise ValueError(f"categories must be a non-empty subset of {CATEGORIES}, not {categories!r}")
    request = {"op": "list", "project": project, "categories": list(categories)}
    if limit is not None:
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError(f"limit must be a positive integer, not {limit!r}")
        request["limit"] = limit
    out = call(command, request)
    tasks = out.get("tasks")
    if not isinstance(tasks, list):
        raise TrackerError("list: tasks must be a list")
    return [to_task(t) for t in tasks], to_states(out, "list")


def content_digest(title, brief, criteria):
    """What an approval was given for (workflow.md 5F.1): a digest of the title, brief and criteria."""
    return hashlib.sha256(json.dumps([title, brief, list(criteria)]).encode()).hexdigest()


def lapsed(approval, digest):
    """Whether an approval was given for another text than the task has now (`digest`). A record without a digest (made before
    digests were stored) does not lapse, and neither does one judged against a read that left the text out (`digest` None)."""
    return bool(approval and approval["state"] == "approved" and digest and approval.get("digest") and approval["digest"] != digest)


def ready(plan_approved, category, approval=None, digest=None):
    """Ready for an agent (workflow.md 5F.1): a task not yet started that Switchyard's own record approves, or that has no
    record and that the tracker marks (`plan_approved`). A withdrawn record withdraws whatever the tracker's mark says: the
    mark may be a copy not yet removed, or a read some seconds old. A lapsed one (`lapsed`) does too. `approval` is the
    store's row."""
    if category not in ("backlog", "unstarted"):
        return False
    if approval:
        return approval["state"] == "approved" and not lapsed(approval, digest)
    return bool(plan_approved)


def is_ready(task, approval=None):
    return ready(task.plan_approved, task.category, approval, task.digest)


def with_approval(task, row):
    """A task as the page reads it (a dict) with `ready` decided and `approval` (what of the row the page shows, or null)."""
    category, digest = task.get("category"), task.get("digest")
    approval = None
    if row:
        approval = {k: row[k] for k in ("state", "by", "mirror", "run_id", "rule", "tries")}
        approval["lapsed"] = category in ("backlog", "unstarted") and lapsed(row, digest)
    return dict(task, ready=ready(task.get("plan_approved"), category, row, digest), approval=approval)


def create_child(command, project, parent_ref, title, brief, criteria, kind, marker):
    """Create a task under `parent_ref` (workflow.md 5F.2); it is not marked ready. `kind` None: the project's default kind.
    `marker` is written as the last line of its description and comes back on the task, so a retry finds it. {ref, key, url}."""
    out = call(command, {"op": "create_child", "project": project, "parent_ref": parent_ref, "title": title, "brief": brief,
                         "criteria": list(criteria), "kind": kind, "marker": marker})
    if not all(isinstance(out.get(k), str) and out[k] for k in ("ref", "key")) or not isinstance(out.get("url", ""), str):
        raise TrackerError("create_child: the answer needs a ref and a key")
    return {"ref": out["ref"], "key": out["key"], "url": out.get("url", "")}


def update_child(command, project, ref, title, brief, criteria):
    """Change the title, brief and criteria of a child that has no run yet (workflow.md 6.5); its marker stays."""
    call(command, {"op": "update_child", "project": project, "ref": ref, "title": title, "brief": brief, "criteria": list(criteria)})


def create_task(command, project, title, brief, criteria, kind, marker):
    """Create a task with no parent (assistant.md 3.5); it is not marked ready. `kind` and `marker` as `create_child`'s. {ref, key, url}."""
    out = call(command, {"op": "create", "project": project, "title": title, "brief": brief, "criteria": list(criteria), "kind": kind,
                         "marker": marker})
    if not all(isinstance(out.get(k), str) and out[k] for k in ("ref", "key")) or not isinstance(out.get("url", ""), str):
        raise TrackerError("create: the answer needs a ref and a key")
    return {"ref": out["ref"], "key": out["key"], "url": out.get("url", "")}


def update_task(command, project, ref, title=None, brief=None, criteria=None):
    """Change the title, or the brief and criteria, or all three, of any task; what is None is left as it is, and a marker stays.
    The brief and criteria are one text in the tracker, so they are given together."""
    if (brief is None) != (criteria is None):
        raise ValueError("update: brief and criteria are given together")
    request = {"op": "update", "project": project, "ref": ref}
    if title is not None:
        request["title"] = title
    if brief is not None:
        request |= {"brief": brief, "criteria": list(criteria or ())}
    call(command, request)


def mark_ready(command, project, ref, is_ready_now):
    """Set or remove the tracker's ready mark (the label, for Plane): the tracker's copy of Switchyard's approval."""
    if not isinstance(is_ready_now, bool):
        raise ValueError("mark_ready: ready must be true or false")
    call(command, {"op": "mark_ready", "project": project, "ref": ref, "ready": is_ready_now})


def comment(command, project, ref, body, public_body=None):
    """Post a plain-text comment on a task. `public_body`: the text an adapter posts instead where anyone can read the task
    (docs/designs/github-tracker.md section 6); None: `body` everywhere."""
    request = {"op": "comment", "project": project, "ref": ref, "body": body}
    if public_body is not None:
        request["public_body"] = public_body
    call(command, request)


def set_state(command, project, ref, state, allow_closed=False):
    """Set a task's state by the tracker's name for it. Refuses a name that is not among the project's states and
    one whose category is closed, so Switchyard cannot send Done or cancelled (S§1), whatever the adapter does.
    `allow_closed` is sent only by the owner's Mark done route (workflow.md 5D.7) and, only under the project's `auto_done` setting, after
    a merge (docs/designs/automation.md section 5)."""
    states = list_states(command, project)
    named = {s.name: s for s in states}
    if len(named) != len(states):
        raise TrackerError("set_state: two states of this project share a name; refusing to guess which")
    if state not in named:
        raise TrackerError(f"set_state: {state!r} is not a state of this project")
    if named[state].category in CLOSED_CATEGORIES and not allow_closed:
        raise TrackerError(f"set_state: {state!r} is a {named[state].category} state; Switchyard never closes a task")
    request = {"op": "set_state", "project": project, "ref": ref, "state": state}
    if allow_closed:
        request["allow_closed"] = True
    call(command, request)


def list_children(command, project, ref):
    """The child tasks of one task, from `list_children`: [Task, ...] (design workflow.md section 5A.3)."""
    out = call(command, {"op": "list_children", "project": project, "ref": ref})
    tasks = out.get("tasks")
    if not isinstance(tasks, list):
        raise TrackerError("list_children: tasks must be a list")
    return [to_task(t) for t in tasks]
