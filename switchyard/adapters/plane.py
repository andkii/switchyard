#!/usr/bin/env python3
"""Switchyard tracker adapter for Plane (REST API v1). Design: docs/designs/switchyard.md section 6.3.

Reads one JSON request on stdin, writes one JSON response on stdout. Exit 1 on failure, 2 on a
refused request; the reason goes to stderr. Never prints the API key.

Environment (required): PLANE_API_KEY, PLANE_BASE_URL, PLANE_WORKSPACE_SLUG.
Environment (optional, defaults in brackets): SWYD_PLANE_READY_LABEL [agent-ready],
SWYD_PLANE_KIND_PREFIX [kind:], SWYD_PLANE_STATE_IN_PROGRESS [In Progress],
SWYD_PLANE_STATE_IN_REVIEW [Blocked/In Review], SWYD_PLANE_TASK_URL [unset: url is ""], a template
with {base}, {workspace}, {project}, {id} and {key}.

`list_children` (design workflow.md section 5A.3) lists the project's work items and keeps those whose `parent` is
the task. Plane's v1 docs document no parent filter, so the filter runs here; that v1 items carry `parent` is not
yet verified against the real API.

The request's `project` and `ref` are Plane ids (uuids); anything else is refused. `ready` means:
the ready label is present and the state's group is backlog or unstarted. A task with two or more
kind labels gets `kind` = the names joined by ",", which names no pipeline, so Switchyard refuses it.
"""
import concurrent.futures
import html
import http.client
import json
import os
import sys
import threading
import time
import urllib.parse
import uuid
from html.parser import HTMLParser

SETTABLE = ("in_progress", "in_review")      # no Done, no closed: Switchyard cannot send them
READY_GROUPS = ("backlog", "unstarted")      # plus the ready label; in_progress/in_review are by name
PAGE = 100                                   # Plane's v1 page size (per_page)
CRITERIA_HEADING = "acceptance criteria"     # matched case-insensitively at the start of a heading


def note(message):
    """A diagnostic line on stderr; Switchyard's tracker call logs it (switchyard/tracker.py)."""
    print(f"plane: {message}", file=sys.stderr, flush=True)


class Refused(Exception):
    pass


def setting(name, default):
    return os.environ.get(name) or default


def state_names():
    return {"in_progress": setting("SWYD_PLANE_STATE_IN_PROGRESS", "In Progress"),
            "in_review": setting("SWYD_PLANE_STATE_IN_REVIEW", "Blocked/In Review")}


HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")
BLOCKS = HEADINGS + ("p", "div", "pre", "blockquote", "tr", "ul", "ol")


def is_criteria_heading(text):
    return text.lower().rstrip(" :").startswith(CRITERIA_HEADING)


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


def to_task(item, ctx):
    labels = [ctx["labels"].get(label_id, "") for label_id in item.get("labels") or []]
    prefix = setting("SWYD_PLANE_KIND_PREFIX", "kind:")
    kinds = sorted(name[len(prefix):] for name in labels if name.startswith(prefix))
    brief, criteria = split_description(item.get("description_html"))
    key = f"{ctx['identifier']}-{item['sequence_id']}"
    template = os.environ.get("SWYD_PLANE_TASK_URL", "")
    return {
        "ref": item["id"],
        "key": key,
        "title": item["name"],
        "url": template.format(base=ctx["base"], workspace=ctx["workspace"], project=ctx["project"],
                               id=item["id"], key=key) if template else "",
        "state": ctx["states"][item["state"]]["name"],
        "kind": ",".join(kinds) or None,      # two or more kinds: a name no pipeline has
        "brief": brief,
        "criteria": list(criteria),
        "plan_approved": setting("SWYD_PLANE_READY_LABEL", "agent-ready") in labels,
    }


def select(items, state, ctx):
    """Tasks in an abstract state: ready, in_progress or in_review."""
    names = state_names()
    out = []
    for item in items:
        task = to_task(item, ctx)
        if state == "ready":
            if task["plan_approved"] and ctx["states"][item["state"]]["group"] in READY_GROUPS:
                out.append(task)
        elif task["state"] == names[state]:
            out.append(task)
    return out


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
                "states": {s["id"]: {"name": s["name"], "group": s["group"]} for s in states.result()},
                "labels": {label["id"]: label["name"] for label in labels.result()},
            }

    def together(self, *reads):
        """Results of independent reads (callables), made at the same time, in order. The first failure is raised."""
        with concurrent.futures.ThreadPoolExecutor(len(reads)) as pool:
            return [f.result() for f in [pool.submit(read) for read in reads]]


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
    op = req.get("op")
    if op == "set_state" and req.get("state") not in SETTABLE:
        raise Refused(f"set_state: state {req.get('state')!r} is not one of {SETTABLE}")
    if op == "list" and (not isinstance(req.get("states"), list) or not req["states"]
                         or any(s not in ("ready",) + SETTABLE for s in req["states"])):
        raise Refused(f"list: states must be a non-empty list of ready, in_progress, in_review, not {req.get('states')!r}")
    if op not in ("list", "fetch", "comment", "set_state", "list_children"):
        raise Refused(f"unknown op {op!r}")
    require_uuid(req, "project")
    if op != "list":
        require_uuid(req, "ref")
    if op == "comment" and not isinstance(req.get("body"), str):
        raise Refused("comment: body must be a string")
    plane = Plane(req["project"])
    if op == "comment":
        plane.call("POST", f"{plane.root}/work-items/{req['ref']}/comments/", {"comment_html": text_to_html(req["body"])})
        return {}
    if op == "list":       # one read of the project for every requested state (design section 6.3)
        ctx, items = plane.together(plane.context, lambda: plane.pages(plane.root + "/work-items/"))
        return {"tasks": {state: select(items, state, ctx) for state in req["states"]}}
    if op == "list_children":      # the project's items whose `parent` is the task; the filter is local [U]
        ctx, items = plane.together(plane.context, lambda: plane.pages(plane.root + "/work-items/"))
        return {"tasks": [to_task(item, ctx) for item in items if item.get("parent") == req["ref"]]}
    if op == "fetch":
        ctx, item = plane.together(plane.context, lambda: plane.call("GET", f"{plane.root}/work-items/{req['ref']}/"))
        return to_task(item, ctx)
    ctx = plane.context()
    target = state_names()[req["state"]]
    ids = [sid for sid, s in ctx["states"].items() if s["name"] == target]
    if len(ids) != 1:
        raise RuntimeError(f"set_state: expected one Plane state named {target!r}, found {len(ids)}")
    plane.call("PATCH", f"{plane.root}/work-items/{req['ref']}/", {"state": ids[0]})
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
