#!/usr/bin/env python3
"""Switchyard tracker adapter for Plane (REST API v1). Design: docs/designs/switchyard.md section 6.3 and
docs/designs/workflow.md section 5B.

Reads one JSON request on stdin, writes one JSON response on stdout. Exit 1 on failure, 2 on a
refused request; the reason goes to stderr. Never prints the API key.

Ops: `states`, `list` (by state category), `fetch`, `list_children`, `comment`, `set_state`, `projects`, `create` and `update`
(assistant.md 3.5).

Environment (required): PLANE_API_KEY, PLANE_BASE_URL, PLANE_WORKSPACE_SLUG.
Environment (optional, defaults in brackets): SWYD_PLANE_READY_LABEL [agent-ready],
SWYD_PLANE_KIND_PREFIX [kind:], SWYD_PLANE_TASK_URL [unset: url is ""], a template
with {base}, {workspace}, {project}, {id} and {key}.
The state names Switchyard sets are no longer here: they are `state_in_progress` and `state_in_review` of the
project in switchyard.toml. SWYD_PLANE_STATE_IN_PROGRESS and SWYD_PLANE_STATE_IN_REVIEW are refused, not ignored.

A task's `category` is its state's Plane group (backlog, unstarted, started, completed, cancelled); its
`plan_approved` is the presence of the ready label. `list_children` (workflow.md section 5A.3) lists the project's
work items and keeps those whose `parent` is the task. Plane's v1 docs document no parent filter, so the filter
runs here; that v1 items carry `parent` is not yet verified against the real API.

The request's `project` and `ref` are Plane ids (uuids); anything else is refused. A task with two or more
kind labels gets `kind` = the names joined by ",", which names no pipeline, so Switchyard refuses it.
"""
import concurrent.futures
import html
import http.client
import json
import os
import re
import sys
import threading
import time
import urllib.parse
import uuid
from html.parser import HTMLParser

if not __package__:     # run or imported as a file: the directory that holds the `switchyard` package may not be on the path
    sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from switchyard.adapters.common import MARKER, fields_problem, is_criteria_heading, scrub, scrubbed_criteria, update_problem  # noqa: E402

DESCRIPTION = {"name": "plane", "env": ["PLANE_BASE_URL", "PLANE_WORKSPACE_SLUG"], "secrets": ["PLANE_API_KEY"]}   # for the setup page
CATEGORIES = ("backlog", "unstarted", "started", "completed", "cancelled")   # Plane's state groups
CLOSED = ("completed", "cancelled")          # Switchyard sets no state in these (design workflow.md section 5B.3)
REMOVED_ENV = {"SWYD_PLANE_STATE_IN_PROGRESS": "state_in_progress", "SWYD_PLANE_STATE_IN_REVIEW": "state_in_review"}
PAGE = 100                                   # Plane's v1 page size (per_page)


def note(message):
    """A diagnostic line on stderr; Switchyard's tracker call logs it (switchyard/tracker.py)."""
    print(f"plane: {message}", file=sys.stderr, flush=True)


class Refused(Exception):
    pass


def setting(name, default):
    return os.environ.get(name) or default


HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")
BLOCKS = HEADINGS + ("p", "div", "pre", "blockquote", "tr", "ul", "ol")


class Sections(HTMLParser):
    """Splits a description into brief and criteria, one line per block element.

    Every block after a heading that starts with 'Acceptance criteria' is a criterion; a list item
    with a nested list is one criterion with the nested text appended. Everything else is the brief.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.brief, self.criteria = [], []
        self.in_criteria = False
        self.text = ""
        self.li_depth = 0

    def emit(self):
        line = " ".join(self.text.split())
        self.text = ""
        if line:
            (self.criteria if self.in_criteria else self.brief).append(line)

    def handle_starttag(self, tag, attrs):
        if tag == "li":
            if self.li_depth == 0:
                self.emit()
            else:
                self.text += " "
            self.li_depth += 1
        elif tag == "br":
            self.text += " "
        elif tag in BLOCKS and self.li_depth == 0:
            self.emit()

    def handle_endtag(self, tag):
        if tag == "li" and self.li_depth:
            self.li_depth -= 1
            if self.li_depth == 0:
                self.emit()
        elif tag in HEADINGS and self.li_depth == 0:
            heading = " ".join(self.text.split())
            self.text = ""
            self.in_criteria = is_criteria_heading(heading)
            if heading and not self.in_criteria:
                self.brief.append(heading)
        elif tag in BLOCKS and self.li_depth == 0:
            self.emit()

    def handle_data(self, data):
        self.text += data


def split_description(description_html):
    parser = Sections()
    parser.feed(description_html or "")
    parser.close()
    parser.li_depth = 0
    parser.emit()
    return "\n".join(parser.brief), tuple(parser.criteria)


MARKER_AT_END = re.compile(rf"\s*<p(?:\s[^>]*)?>\s*({MARKER.pattern})\s*</p>(?:\s*<p(?:\s[^>]*)?>\s*(?:<br\s*/?>)?\s*</p>)*\s*$")      # attributes on the paragraph and empty paragraphs after it are what an editor may add


def pull_marker(description_html):
    """(the description without its marker, the marker or None): Switchyard writes the marker as the description's last paragraph
    (workflow.md 5F.2); it is not part of the brief or the criteria."""
    text = description_html or ""
    m = MARKER_AT_END.search(text)
    return (text[:m.start()], m.group(1)) if m else (text, None)


def to_task(item, ctx):
    description, marker = pull_marker(item.get("description_html"))
    labels = [ctx["labels"].get(label_id, "") for label_id in item.get("labels") or []]
    prefix = setting("SWYD_PLANE_KIND_PREFIX", "kind:")
    kinds = sorted(name[len(prefix):] for name in labels if name.startswith(prefix))
    brief, criteria = split_description(description)
    key = f"{ctx['identifier']}-{item['sequence_id']}"
    template = os.environ.get("SWYD_PLANE_TASK_URL", "")
    return {
        "ref": item["id"],
        "key": key,
        "title": item["name"],
        "url": template.format(base=ctx["base"], workspace=ctx["workspace"], project=ctx["project"],
                               id=item["id"], key=key) if template else "",
        "state": ctx["states"][item["state"]]["name"],
        "category": ctx["states"][item["state"]]["group"],
        "parent_ref": item["parent"] if isinstance(item.get("parent"), str) else None,
        "kind": ",".join(kinds) or None,      # two or more kinds: a name no pipeline has
        "brief": brief,
        "criteria": list(criteria),
        "plan_approved": setting("SWYD_PLANE_READY_LABEL", "agent-ready") in labels,
        "marker": marker,
    }


def of_categories(items, categories, ctx, limit=None):
    """Tasks whose state's group is in `categories`; with `limit`, the newest by `updated_at` [U: that Plane work
    items carry it]."""
    chosen = [item for item in items if ctx["states"][item["state"]]["group"] in categories]
    if limit is not None:
        if any(not item.get("updated_at") for item in chosen):
            raise RuntimeError("a work item has no updated_at, so the newest cannot be chosen (design workflow.md section 9)")
        chosen = sorted(chosen, key=lambda item: (item.get("updated_at") or "", item.get("sequence_id") or 0), reverse=True)[:limit]
    return [to_task(item, ctx) for item in chosen]


def listed_states(ctx):
    return [{"name": s["name"], "category": s["group"]} for s in ctx["states"].values()]


class Plane:
    def __init__(self, project):
        self.base = os.environ["PLANE_BASE_URL"].rstrip("/")
        self.workspace = os.environ["PLANE_WORKSPACE_SLUG"]
        self.key = os.environ["PLANE_API_KEY"]
        self.project = project
        self.root = f"/api/v1/workspaces/{self.workspace}/projects/{project}"
        self.local = threading.local()

    def connection(self):
        """This thread's connection to Plane, kept open for the next call: a new TLS handshake per call cost about
        0.4 s each. http.client connections are not thread-safe, so each thread has its own."""
        conn = getattr(self.local, "conn", None)
        if conn is None:
            url = urllib.parse.urlsplit(self.base)
            cls = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
            conn = self.local.conn = cls(url.netloc, timeout=30)
        return conn

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"X-API-Key": self.key, "Content-Type": "application/json"}
        prefix = urllib.parse.urlsplit(self.base).path.rstrip("/")
        for attempt in (1, 2):
            try:
                conn = self.connection()
                conn.request(method, prefix + path, body=data, headers=headers)
                resp = conn.getresponse()
                raw = resp.read()
                break
            except (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError) as err:
                self.local.conn = None          # the server closed an idle connection: open a new one, once
                if attempt == 2:
                    raise RuntimeError(f"{method} {path}: {type(err).__name__}: {err}") from None
            except (OSError, http.client.HTTPException) as err:     # timeouts, refused connections, bad responses
                self.local.conn = None
                raise RuntimeError(f"{method} {path}: {type(err).__name__}: {err}") from None
        else:                                   # not reached: the second attempt either breaks or raises; this says so to the type checker
            raise RuntimeError(f"{method} {path}: no response")
        if resp.status >= 400:
            raise RuntimeError(f"{method} {path}: HTTP {resp.status}")
        return json.loads(raw) if raw else {}

    def pages(self, path):
        """Every result of a paged list. Plane's v1 list answers `total_count`, `total_pages` and cursors that read
        `<per_page>:<page>:0` (Plane's v1 docs, "Migrating from v1": `next_cursor` "20:1:0"). When the first page's
        own `next_cursor` matches that form, the other pages are asked for at the same time; a result count that
        differs from `total_count` falls back to following the cursors one by one."""
        started = time.monotonic()
        first = self.call("GET", f"{path}?per_page={PAGE}")
        results = list(first["results"])
        note(f"first page {time.monotonic() - started:.2f}s, total_pages={first.get('total_pages')!r}, "
             f"next_cursor={first.get('next_cursor')!r}")
        if not first.get("next_page_results"):
            return results
        pages = first.get("total_pages")
        if isinstance(pages, int) and pages >= 3 and first.get("next_cursor") == f"{PAGE}:1:0":
            cursors = [f"{PAGE}:{n}:0" for n in range(1, pages)]
            with concurrent.futures.ThreadPoolExecutor(min(len(cursors), 4)) as pool:
                rest = list(pool.map(lambda c: self.call("GET", self.page_path(path, c)), cursors))
            together = results + [r for page in rest for r in page["results"]]
            if len(together) == first.get("total_count"):
                note(f"{pages} pages, later ones at the same time, {time.monotonic() - started:.2f}s")
                return together
            note(f"count {len(together)} differs from total_count {first.get('total_count')!r}: one by one")
        cursor = first["next_cursor"]
        while True:
            page = self.call("GET", self.page_path(path, cursor))
            results.extend(page["results"])
            if not page.get("next_page_results"):
                return results
            cursor = page["next_cursor"]

    @staticmethod
    def page_path(path, cursor):
        return f"{path}?per_page={PAGE}&cursor={urllib.parse.quote(cursor, safe='')}"

    def context(self):
        """The project's identifier, states and labels: three independent reads, made at the same time."""
        with concurrent.futures.ThreadPoolExecutor(3) as pool:
            project = pool.submit(self.call, "GET", self.root + "/")
            states = pool.submit(self.pages, self.root + "/states/")
            labels = pool.submit(self.pages, self.root + "/labels/")
            return {
                "base": self.base, "workspace": self.workspace, "project": self.project,
                "identifier": project.result()["identifier"],
                "states": {s["id"]: {"name": s["name"], "group": known_group(s)}      # in Plane's `sequence` order
                           for s in ordered(states.result())},
                "labels": {label["id"]: label["name"] for label in labels.result()},
            }

    def together(self, *reads):
        """Results of independent reads (callables), made at the same time, in order. The first failure is raised."""
        with concurrent.futures.ThreadPoolExecutor(len(reads)) as pool:
            return [f.result() for f in [pool.submit(read) for read in reads]]


def ordered(states):
    """The project's states by Plane's `sequence`; a state without one fails, not guessed [U: section 9]."""
    for s in states:
        if not isinstance(s.get("sequence"), (int, float)):
            raise RuntimeError(f"state {s.get('name')!r} has no sequence, so the board order is unknown")
    return sorted(states, key=lambda s: s["sequence"])


def known_group(state):
    if state["group"] not in CATEGORIES:
        raise RuntimeError(f"state {state['name']!r} has the group {state['group']!r}, which is not one of {CATEGORIES}")
    return state["group"]


def text_to_html(body):
    """Plain text to Plane comment HTML: escaped, blank lines split paragraphs, newlines become <br>.
    Markdown is not rendered."""
    paragraphs = [p for p in body.split("\n\n") if p.strip()]
    return "".join("<p>" + html.escape(p).replace("\n", "<br>") + "</p>" for p in paragraphs)


def require_uuid(req, field):
    try:
        uuid.UUID(str(req.get(field)))
    except ValueError:
        raise Refused(f"{field} must be a Plane id (uuid)") from None


def handle(req):
    if not isinstance(req, dict):
        raise Refused("request must be a JSON object")
    for name, key in REMOVED_ENV.items():
        if os.environ.get(name):
            raise RuntimeError(f"{name} is no longer read: set {key} on the project in switchyard.toml and unset it")
    op = req.get("op")
    if op not in ("states", "list", "fetch", "comment", "set_state", "list_children", "mark_ready", "create_child", "update_child", "create",
                  "update", "projects"):
        raise Refused(f"unknown op {op!r}")
    if op == "projects":        # the workspace's projects, for the setup page; [U: that the v1 list answers `results` like the others]
        plane = Plane(None)
        found = plane.pages(f"/api/v1/workspaces/{plane.workspace}/projects/")
        if not all(isinstance(p, dict) and isinstance(p.get("id"), str) and isinstance(p.get("name"), str) for p in found):
            raise RuntimeError("projects: an entry has no id and name")
        return {"projects": [{"id": p["id"], "name": p["name"]} for p in found]}
    if op == "list":
        categories, limit = req.get("categories"), req.get("limit")
        if not isinstance(categories, list) or not categories or any(c not in CATEGORIES for c in categories):
            raise Refused(f"list: categories must be a non-empty list of {CATEGORIES}, not {categories!r}")
        if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or limit < 1):
            raise Refused(f"list: limit must be a positive integer, not {limit!r}")
    if op == "set_state" and not isinstance(req.get("state"), str):
        raise Refused(f"set_state: state must be a state name, not {req.get('state')!r}")
    require_uuid(req, "project")
    if op == "create_child":
        require_uuid(req, "parent_ref")
        check_fields(req)
    elif op == "create":
        check_fields(req)
    elif op not in ("list", "states"):
        require_uuid(req, "ref")
    if op == "update_child":
        check_fields(req)
    if op == "update" and update_problem(req):
        raise Refused(update_problem(req))
    if op == "comment" and not isinstance(req.get("body"), str):
        raise Refused("comment: body must be a string")
    if op == "mark_ready" and not isinstance(req.get("ready"), bool):
        raise Refused("mark_ready: ready must be true or false")
    plane = Plane(req["project"])
    if op == "mark_ready":
        return mark_ready(plane, req["ref"], req["ready"])
    if op in ("create_child", "create"):
        return create_child(plane, req)
    if op == "update_child":
        return update_child(plane, req)
    if op == "update":
        return update(plane, req)
    if op == "comment":
        plane.call("POST", f"{plane.root}/work-items/{req['ref']}/comments/", {"comment_html": text_to_html(req["body"])})
        return {}
    if op == "states":
        return {"states": listed_states(plane.context())}
    if op == "list":       # one read of the project answers the tasks and the states (design workflow.md section 5B.2)
        ctx, items = plane.together(plane.context, lambda: plane.pages(plane.root + "/work-items/"))
        return {"tasks": of_categories(items, req["categories"], ctx, req.get("limit")), "states": listed_states(ctx)}
    if op == "list_children":      # the project's items whose `parent` is the task; the filter is local [U]
        ctx, items = plane.together(plane.context, lambda: plane.pages(plane.root + "/work-items/"))
        return {"tasks": [to_task(item, ctx) for item in items if item.get("parent") == req["ref"]]}
    if op == "fetch":
        ctx, item = plane.together(plane.context, lambda: plane.call("GET", f"{plane.root}/work-items/{req['ref']}/"))
        return to_task(item, ctx)
    ctx = plane.context()
    ids = [sid for sid, s in ctx["states"].items() if s["name"] == req["state"]]
    if len(ids) != 1:
        raise Refused(f"set_state: expected one state named {req['state']!r} in this project, found {len(ids)}")
    if ctx["states"][ids[0]]["group"] in CLOSED and req.get("allow_closed") is not True:
        raise Refused(f"set_state: {req['state']!r} is a {ctx['states'][ids[0]]['group']} state; Switchyard never closes a task")
    plane.call("PATCH", f"{plane.root}/work-items/{req['ref']}/", {"state": ids[0]})
    return {}


def check_fields(req):
    problem = fields_problem(req)
    if problem:
        raise Refused(problem)


def child_description(brief, criteria, marker):
    """The description of a child: the brief, the criteria as a list, and the marker as the last paragraph."""
    criteria = scrubbed_criteria(criteria)
    description = text_to_html(scrub(brief))
    if criteria:
        description += "<h2>Acceptance criteria</h2><ol>" + "".join(f"<li>{html.escape(c)}</li>" for c in criteria) + "</ol>"
    return description + (f"<p>{html.escape(marker)}</p>" if marker else "")


def paragraphs(brief):
    """A brief with each line a paragraph of its own: `split_description` reads a `<br>` as a space, so a line break inside one
    paragraph would be lost."""
    return "\n\n".join(brief.splitlines())


def update(plane, req):
    """New name, or description, for any item (assistant.md 3.5); a marker it carries is kept. The description is written from
    the brief and criteria, so what else the old one held is lost."""
    changed = {}
    if "title" in req:
        changed["name"] = " ".join(req["title"].split())
    if "brief" in req:
        item = plane.call("GET", f"{plane.root}/work-items/{req['ref']}/")
        marker = pull_marker(item.get("description_html"))[1]
        changed["description_html"] = child_description(paragraphs(req["brief"]), req["criteria"], marker)
    plane.call("PATCH", f"{plane.root}/work-items/{req['ref']}/", changed)
    return {}


def update_child(plane, req):
    """New name, brief and criteria for an item that carries a marker (one `create_child` made); the marker is kept. [U: that an update accepts
    `name` and `description_html`.]"""
    ctx, item = plane.together(plane.context, lambda: plane.call("GET", f"{plane.root}/work-items/{req['ref']}/"))
    marker = to_task(item, ctx).get("marker")
    if not marker:
        raise Refused("update_child: that item was not made by Switchyard")
    plane.call("PATCH", f"{plane.root}/work-items/{req['ref']}/", {"name": " ".join(req["title"].split()),
                                                                  "description_html": child_description(req["brief"], req["criteria"], marker)})
    return {}


def create_child(plane, req):
    """A work item under `parent_ref` (the `create` op: with no parent), in the project's default state, with the kind's label and
    not the ready label; its description ends with the marker (workflow.md 5F.2). [U: that a create accepts `parent` and
    `labels`.] {ref, key, url}."""
    ctx = plane.context()
    labels = []
    if req["kind"] is not None:
        name = setting("SWYD_PLANE_KIND_PREFIX", "kind:") + req["kind"]
        ids = [label_id for label_id, label in ctx["labels"].items() if label == name]
        if len(ids) != 1:       # a task without its kind's label would run as the default kind: not created
            raise Refused(f"{req['op']}: expected one label named {name!r} in this project, found {len(ids)}: create it in Plane, then {'approve' if req['op'] == 'create_child' else 'propose it'} again")
        labels = ids
    child = req["op"] == "create_child"
    description = child_description(req["brief"] if child else paragraphs(req["brief"]), req["criteria"], req["marker"])
    item = plane.call("POST", f"{plane.root}/work-items/", {"name": " ".join(req["title"].split()), "description_html": description,
                                                            "labels": labels, **({"parent": req["parent_ref"]} if child else {})})
    key = f"{ctx['identifier']}-{item['sequence_id']}"
    template = os.environ.get("SWYD_PLANE_TASK_URL", "")
    return {"ref": item["id"], "key": key,
            "url": template.format(base=ctx["base"], workspace=ctx["workspace"], project=ctx["project"], id=item["id"], key=key) if template else ""}


def mark_ready(plane, ref, ready):
    """Add or remove the ready label on one work item (workflow.md 5F.1). The label list is read and written whole, right
    after each other: an edit the owner makes to the item's labels in between is lost [U: that an update accepts `labels`]."""
    name = setting("SWYD_PLANE_READY_LABEL", "agent-ready")
    ctx, item = plane.together(plane.context, lambda: plane.call("GET", f"{plane.root}/work-items/{ref}/"))
    ids = [label_id for label_id, label in ctx["labels"].items() if label == name]
    if len(ids) != 1:
        raise Refused(f"mark_ready: expected one label named {name!r} in this project, found {len(ids)}")
    current = [label if isinstance(label, str) else label.get("id") for label in item.get("labels") or []
               if isinstance(label, str) or isinstance(label, dict)]      # ids, as the list answers; an object with an id is read as its id
    wanted = current if (ids[0] in current) == ready else ([*current, ids[0]] if ready else [i for i in current if i != ids[0]])
    if wanted != current:
        plane.call("PATCH", f"{plane.root}/work-items/{ref}/", {"labels": wanted})
    return {}


def main():
    try:
        print(json.dumps(handle(json.load(sys.stdin))))
    except Refused as err:
        print(f"plane adapter: refused: {err}", file=sys.stderr)
        return 2
    except (RuntimeError, KeyError, ValueError) as err:
        print(f"plane adapter: failed: {err!r}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
