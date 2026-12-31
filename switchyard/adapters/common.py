"""What the tracker adapters share (docs/designs/github-tracker.md section 5): the marker a child task carries, the
test for a criteria heading, the scrub of marker-shaped lines and the check of a child's fields. It has no `DESCRIPTION`,
so the setup page does not offer it as a tracker."""
import re

MARKER = re.compile(r"switchyard-[a-z]+ [A-Za-z0-9/_-]+")
CRITERIA_HEADING = "acceptance criteria"     # matched case-insensitively at the start of a heading


def is_criteria_heading(text):
    return text.lower().rstrip(" :").startswith(CRITERIA_HEADING)


def scrub(text):
    """Text without any line shaped like a marker, so that a brief written by a model cannot imitate one."""
    return "\n".join(line for line in text.splitlines() if not MARKER.fullmatch(line.strip()))


def scrubbed_criteria(criteria):
    """The criteria without marker-shaped lines; one with nothing left is dropped."""
    return [c for c in (scrub(c).strip() for c in criteria) if c]


def fields_problem(req):
    """What is wrong with the fields of a `create_child`, `update_child` or `create` request, as the message to refuse it
    with, or None."""
    op = req.get("op")
    title, brief, criteria, kind, marker = (req.get(k) for k in ("title", "brief", "criteria", "kind", "marker"))
    if not isinstance(title, str) or not title.strip() or not isinstance(brief, str):
        return f"{op}: title and brief must be strings, and the title not empty"
    if not isinstance(criteria, list) or not all(isinstance(c, str) for c in criteria):
        return f"{op}: criteria must be a list of strings"
    if op in ("create_child", "create") and kind is not None and not isinstance(kind, str):
        return f"{op}: kind must be a string or null"
    if op in ("create_child", "create") and (not isinstance(marker, str) or not MARKER.fullmatch(marker)):
        return f"{op}: marker must look like `switchyard-proposal <run id>/<proposal id>`"
    return None


def update_problem(req):
    """What is wrong with the fields of an `update` request, which holds a title, or brief and criteria, or all three."""
    if not set(req) & {"title", "brief", "criteria"}:
        return "update: nothing to change"
    if ("brief" in req) != ("criteria" in req):
        return "update: brief and criteria are given together"
    if "title" in req and (not isinstance(req["title"], str) or not req["title"].strip()):
        return "update: the title must be a string that is not empty"
    if "brief" in req and not isinstance(req["brief"], str):
        return "update: the brief must be a string"
    if "criteria" in req and (not isinstance(req["criteria"], list) or not all(isinstance(c, str) for c in req["criteria"])):
        return "update: criteria must be a list of strings"
    return None
