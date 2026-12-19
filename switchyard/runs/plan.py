"""The `switchyard-plan` block of a design (docs/designs/workflow.md section 6.2, W8). Pure functions."""
import hashlib
import json
import re

from ..core.model import PlanEntry

BLOCK = re.compile(r"^```switchyard-plan[ \t]*\n(.*?)^```[ \t]*$", re.M | re.S)
MAX_BYTES = 200_000
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")      # no ".": the id is part of the child's marker, which the adapters match on [A-Za-z0-9/_-]
KEYS = {"id", "title", "brief", "criteria", "depends_on"}
MAX_ENTRIES = 40


class PlanError(ValueError):
    pass


def parse(text):
    """The plan of a design document as a tuple of PlanEntry. PlanError says what is wrong: no block or more than one, not JSON,
    an unknown key, a duplicate or badly formed id, an entry with no title or no checkable criterion, a dependency that is not an
    entry, or a cycle."""
    blocks = BLOCK.findall(text.replace("\r\n", "\n"))
    if len(blocks) != 1:
        raise PlanError(f"the design must hold exactly one switchyard-plan block, it holds {len(blocks)}")
    if len(blocks[0]) > MAX_BYTES:
        raise PlanError(f"the switchyard-plan block is over {MAX_BYTES} characters")
    try:
        raw = json.loads(blocks[0])
    except (ValueError, RecursionError) as err:
        raise PlanError(f"the switchyard-plan block is not JSON: {err}") from None
    if not isinstance(raw, list) or not raw:
        raise PlanError("the switchyard-plan block must be a non-empty JSON list")
    if len(raw) > MAX_ENTRIES:
        raise PlanError(f"the plan has {len(raw)} entries, at most {MAX_ENTRIES}")
    entries = []
    for i, item in enumerate(raw, 1):
        where = f"plan entry {i}"
        if not isinstance(item, dict):
            raise PlanError(f"{where} must be an object")
        unknown = sorted(set(item) - KEYS)
        if unknown:
            raise PlanError(f"{where}: unknown key(s) {', '.join(unknown)}")
        for key in ("id", "title", "brief"):
            if not isinstance(item.get(key), str) or not item[key].strip():
                raise PlanError(f"{where}: {key} must be a non-empty string")
        if not ID.fullmatch(item["id"]):
            raise PlanError(f"{where}: id {item['id']!r} may use letters, digits, . _ - and at most 32 characters")
        criteria, depends = item.get("criteria"), item.get("depends_on", [])
        if not isinstance(criteria, list) or not criteria or not all(isinstance(c, str) and c.strip() for c in criteria):
            raise PlanError(f"{where} ({item['id']}): criteria must be a non-empty list of non-empty strings")
        if not isinstance(depends, list) or not all(isinstance(d, str) for d in depends) or len(set(depends)) != len(depends):
            raise PlanError(f"{where} ({item['id']}): depends_on must be a list of distinct ids")
        entries.append(PlanEntry(id=item["id"], title=item["title"].strip(), brief=item["brief"].strip(),
                                 criteria=tuple(c.strip() for c in criteria), depends_on=tuple(depends)))
    ids = [e.id for e in entries]
    if len(set(ids)) != len(ids):
        raise PlanError(f"duplicate plan id {next(i for i in ids if ids.count(i) > 1)!r}")
    for entry in entries:
        for dep in entry.depends_on:
            if dep not in ids:
                raise PlanError(f"{entry.id} depends on {dep!r}, which is not an entry of the plan")
            if dep == entry.id:
                raise PlanError(f"{entry.id} depends on itself")
    cycle = find_cycle(entries)
    if cycle:
        raise PlanError("the plan has a dependency cycle: " + " -> ".join(cycle))
    return tuple(entries)


def find_cycle(entries):
    """A list of ids that forms a cycle, or None."""
    graph = {e.id: e.depends_on for e in entries}
    state, path = {}, []

    def visit(node):
        state[node] = 1
        path.append(node)
        for dep in graph[node]:
            if state.get(dep) == 1:
                return path[path.index(dep):] + [dep]
            if dep not in state:
                found = visit(dep)
                if found:
                    return found
        path.pop()
        state[node] = 2
        return None

    for node in graph:
        if node not in state:
            found = visit(node)
            if found:
                return found
    return None


def entry_hash(entry):
    """sha256 of an entry's title, brief and criteria: what a child's tracker item shows (the `children.entry_hash` of 6.6)."""
    body = json.dumps([entry.title, entry.brief, list(entry.criteria)], sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()
