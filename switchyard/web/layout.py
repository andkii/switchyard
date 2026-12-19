"""The owner's page layout (SWYD-55): a tree of splits whose leaves are the panels, so any arrangement of rows and columns can be made.
Kept in `layout.json` in the state directory, so every browser that opens the page shows the same one. The file holds nothing secret.

A node is `{"panel": name}` or `{"split": "row" | "column", "children": [node, ...], "sizes": [fr, ...]}`: a row puts its children side by side,
a column stacks them, `sizes` is one relative size per child. The page keeps the tree in one form (a split has at least two children and no child of
the same kind as itself); `parse` checks what it is told and does not rewrite it.
"""
import json
import os

PANELS = ("work", "prs", "tasks")
FILE = "layout.json"
MAX_DEPTH = 4
MIN_SIZE, MAX_SIZE = 0.15, 20.0          # relative sizes (CSS fr units)
DEFAULT = {"split": "row", "children": [{"panel": "work"}, {"panel": "prs"}, {"panel": "tasks"}], "sizes": [1, 1.15, 1.6]}
# The panels of the first layout format that are sections of Work now.
OLD_WORK = ("needs", "runs", "flows", "sessions")


def default():
    return json.loads(json.dumps(DEFAULT))


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def parse(raw):
    """The layout a request or file names, checked strictly and returned as clean data: ValueError saying what is wrong."""
    seen = []

    def node(value, depth):
        if not isinstance(value, dict):
            raise ValueError("every node of the layout must be an object")
        if "panel" in value:
            if set(value) != {"panel"} or value["panel"] not in PANELS:
                raise ValueError(f"a panel node is {{\"panel\": name}} with a name from {', '.join(PANELS)}")
            seen.append(value["panel"])
            return {"panel": value["panel"]}
        if depth >= MAX_DEPTH:
            raise ValueError(f"the layout nests at most {MAX_DEPTH} levels of splits")
        kind, children, sizes = value.get("split"), value.get("children"), value.get("sizes")
        if set(value) != {"split", "children", "sizes"} or kind not in ("row", "column"):
            raise ValueError("a split node is {split: row or column, children, sizes}")
        if not isinstance(children, list) or not 2 <= len(children) <= len(PANELS):
            raise ValueError(f"a split has 2 to {len(PANELS)} children")
        if not isinstance(sizes, list) or len(sizes) != len(children) or not all(is_number(s) and MIN_SIZE <= s <= MAX_SIZE for s in sizes):
            raise ValueError(f"sizes must be one number from {MIN_SIZE} to {MAX_SIZE} per child")
        return {"split": kind, "children": [node(c, depth + 1) for c in children], "sizes": [float(s) for s in sizes]}

    clean = node(raw, 0)
    if sorted(seen) != sorted(PANELS):
        raise ValueError(f"the layout must hold each of {', '.join(PANELS)} exactly once")
    return clean


def from_columns(raw):
    """The first layout format, `{columns: [[panel]], widths: [fr]}`, as a tree; None when it is not that."""
    columns, widths = raw.get("columns"), raw.get("widths")
    if not isinstance(columns, list) or not all(isinstance(c, list) for c in columns):
        return None
    cells, sizes = [], []
    for i, column in enumerate(columns):
        names = []
        for name in column:
            name = "work" if name in OLD_WORK else name
            if name in PANELS and name not in names and not any(name in other for other in [c for c, _ in cells]):
                names.append(name)
        if names:
            cells.append((names, widths[i] if isinstance(widths, list) and i < len(widths) and is_number(widths[i]) and MIN_SIZE <= widths[i] <= MAX_SIZE else 1.0))
    if not cells:
        return None
    nodes = [{"panel": names[0]} if len(names) == 1 else {"split": "column", "children": [{"panel": n} for n in names], "sizes": [1.0] * len(names)} for names, _ in cells]
    return nodes[0] if len(nodes) == 1 else {"split": "row", "children": nodes, "sizes": [float(w) for _, w in cells]}


def repair(raw):
    """A stored layout made sense of when it does not parse: the first format is converted, a panel that no longer exists is dropped, a panel the
    layout lacks (one a later release added) is added at the end of the top level, and anything else falls back to the default. Never raises."""
    try:
        return parse(raw)
    except ValueError:
        pass
    tree = from_columns(raw) if isinstance(raw, dict) and "columns" in raw else None
    if tree is None:
        return default()
    try:
        return parse(tree)
    except ValueError:
        pass
    present = []

    def walk(node):
        if "panel" in node:
            present.append(node["panel"])
        else:
            for child in node["children"]:
                walk(child)
    walk(tree)
    missing = [p for p in PANELS if p not in present]
    children = [tree] if "panel" in tree or tree["split"] != "row" else list(tree["children"])
    sizes = [1.0] if "panel" in tree or tree["split"] != "row" else list(tree["sizes"])
    children += [{"panel": p} for p in missing]
    sizes += [1.0] * len(missing)
    try:
        return parse({"split": "row", "children": children, "sizes": sizes}) if len(children) > 1 else default()
    except ValueError:
        return default()


def load(state_dir):
    """The saved layout (repaired if need be), or the default when there is none or the file cannot be read."""
    try:
        with open(os.path.join(state_dir, FILE), encoding="utf-8") as f:
            return repair(json.load(f))
    except (OSError, ValueError):
        return default()


def save(state_dir, layout):
    """Check `layout` and replace the file atomically (mode 0600). ValueError if it does not parse; the stored layout is then unchanged."""
    clean = parse(layout)
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    target = os.path.join(state_dir, FILE)
    temp = f"{target}.{os.getpid()}.tmp"
    fd = os.open(temp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(clean, f)
        os.replace(temp, target)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    return clean


def reset(state_dir):
    try:
        os.unlink(os.path.join(state_dir, FILE))
    except FileNotFoundError:
        pass
    return default()
