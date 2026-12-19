"""The owner's page layout (SWYD-55): which panel is in which column, how wide each column is, and how tall a panel was dragged.
Kept in `layout.json` in the state directory, so every browser that opens the page shows the same one. The file holds nothing secret."""
import json
import os

PANELS = ("needs", "runs", "flows", "sessions", "prs", "tasks")
FILE = "layout.json"
MAX_COLUMNS = 4
MIN_WIDTH, MAX_WIDTH = 0.3, 8.0          # relative widths (CSS fr units)
MIN_HEIGHT, MAX_HEIGHT = 60, 4000        # pixels
DEFAULT = {"columns": [["needs", "runs", "flows", "sessions"], ["prs"], ["tasks"]], "widths": [1, 1.15, 1.6], "heights": {}}


def default():
    return json.loads(json.dumps(DEFAULT))


def parse(raw):
    """The layout a request or file names, checked strictly: ValueError saying what is wrong. Every panel is in exactly one column."""
    if not isinstance(raw, dict):
        raise ValueError("the layout must be an object")
    columns, widths, heights = raw.get("columns"), raw.get("widths"), raw.get("heights", {})
    if not isinstance(columns, list) or not 1 <= len(columns) <= MAX_COLUMNS or not all(isinstance(c, list) for c in columns):
        raise ValueError(f"columns must be 1 to {MAX_COLUMNS} lists of panel names")
    flat = [p for c in columns for p in c]
    if sorted(flat, key=str) != sorted(PANELS):
        raise ValueError(f"the columns must hold each of {', '.join(PANELS)} exactly once")
    if not isinstance(widths, list) or len(widths) != len(columns) or not all(isinstance(w, (int, float)) and not isinstance(w, bool) and MIN_WIDTH <= w <= MAX_WIDTH for w in widths):
        raise ValueError(f"widths must be one number from {MIN_WIDTH} to {MAX_WIDTH} per column")
    if not isinstance(heights, dict) or not all(k in PANELS and isinstance(v, (int, float)) and not isinstance(v, bool) and MIN_HEIGHT <= v <= MAX_HEIGHT for k, v in heights.items()):
        raise ValueError(f"heights must map panel names to pixels from {MIN_HEIGHT} to {MAX_HEIGHT}")
    return {"columns": [list(c) for c in columns], "widths": [float(w) for w in widths], "heights": {k: float(v) for k, v in heights.items()}}


def repair(raw):
    """A stored layout made sense of when it does not parse: a panel that no longer exists is dropped, a panel it lacks (one a later release added) is
    put at the end of the column the default layout has it in (the first column if that one is gone), and bad widths or heights fall back. Never raises."""
    base = default()
    try:
        return parse(raw)
    except ValueError:
        pass
    if not isinstance(raw, dict) or not isinstance(raw.get("columns"), list):
        return base
    columns = [[p for p in c if p in PANELS] if isinstance(c, list) else [] for c in raw["columns"][:MAX_COLUMNS]] or [[]]
    seen = set()
    for c in columns:                                  # a panel named twice stays where it is first named
        c[:] = [p for p in c if not (p in seen or seen.add(p))]
    for panel in PANELS:
        if panel not in seen:
            home = next((i for i, c in enumerate(base["columns"]) if panel in c), 0)
            columns[min(home, len(columns) - 1)].append(panel)
    widths = raw.get("widths")
    ok = isinstance(widths, list) and len(widths) == len(columns) and all(isinstance(w, (int, float)) and not isinstance(w, bool) and MIN_WIDTH <= w <= MAX_WIDTH for w in widths)
    heights = raw.get("heights")
    kept = {k: float(v) for k, v in heights.items() if k in PANELS and isinstance(v, (int, float)) and not isinstance(v, bool) and MIN_HEIGHT <= v <= MAX_HEIGHT} if isinstance(heights, dict) else {}
    return {"columns": columns, "widths": [float(w) for w in widths] if ok else [1.0] * len(columns), "heights": kept}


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
