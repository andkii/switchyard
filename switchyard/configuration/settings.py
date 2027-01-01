"""The settings overlay (docs/designs/workflow.md section 5C.2).

The owner's `switchyard.toml` is never written. The page writes `state_dir/settings.json`, a JSON document in the shape of the
config, which is merged over the file before `config.parse`. `merge` is the one place that defines how.
"""
import copy
import hashlib
import json
import os

from ..core import credentials
from .config import ConfigError

FILE = "settings.json"
KEYED = {("projects",): "id", ("pipelines", "*", "stages"): "name"}        # lists merged by a key, as their path says
FREE_TOP = {"usage", "limits", "assistant", "term", "work", "retention"}        # free to change without confirmation
GUARDED_UNDER_FREE = {("usage", "claude_snapshot"), ("work", "review"), ("work", "check")}   # a file the server reads: a path, so guarded; work.review and work.check: the models of the quality gates
FREE_PROJECT = {"tracker_project", "state_in_progress", "state_in_review", "default_kind"}
OVERLAY_SERVER = {"public_origin", "local_network"}          # the only [server] settings the overlay may hold (guarded, as everything under `server` is)
LIVE_USAGE = ("ceiling_pct", "max_age_s")          # the [usage] settings the usage gate reads: a save applies them to runs that are going too (S§6.1)
RESTART_ONLY = ("port", "state_dir")               # the [server] settings a save cannot apply to the running server (S§6.1); both are set in the file only
RUN_SECTIONS = ("projects", "pipelines", "agents", "trackers", "work", "rubrics", "workflows")        # what a run is made of: they apply together, or wait together


def path(state_dir):
    return os.path.join(state_dir, FILE)


def read(state_dir):
    """The overlay on disk: {} when there is none; a ConfigError when it cannot be used."""
    try:
        with open(path(state_dir)) as f:
            overlay = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as err:
        raise ConfigError(f"{path(state_dir)}: {err}") from None
    check(overlay)
    return overlay


def write(state_dir, overlay):
    credentials.write_private(state_dir, FILE, overlay)


def check(overlay):
    if not isinstance(overlay, dict):
        raise ConfigError("the settings overlay must be a JSON object")
    if "server" in overlay:
        server = overlay["server"]
        if not isinstance(server, dict) or not server or not set(server) <= OVERLAY_SERVER:
            raise ConfigError("of `server` only `public_origin` and `local_network` are set on the page: the rest is set in the config file only, "
                              "since it holds the state_dir where the overlay is found")


def key_of(where):
    for pattern, key in KEYED.items():
        if len(pattern) == len(where) and all(p == "*" or p == w for p, w in zip(pattern, where)):
            return key
    return None


def drop_nulls(value):
    """An overlay value as it is added: a null inside a new table is just absent."""
    if isinstance(value, dict):
        return {k: drop_nulls(v) for k, v in value.items() if v is not None}
    return copy.deepcopy(value)


def merge_value(base, over, where):
    key = key_of(where)
    if key is not None and isinstance(over, list):
        return merge_keyed(base if isinstance(base, list) else [], over, key, where)
    if isinstance(base, dict) and isinstance(over, dict):
        out = dict(base)
        for k, v in over.items():
            if v is None:
                out.pop(k, None)                    # the default applies again; for a required key `parse` fails
            elif k in out:
                out[k] = merge_value(out[k], v, where + (k,))
            else:
                out[k] = drop_nulls(v)
        return out
    return drop_nulls(over)


def merge_keyed(base, over, key, where):
    out = [copy.deepcopy(e) for e in base]
    seen = set()
    for element in over:
        if not isinstance(element, dict) or not isinstance(element.get(key), str) or not element[key]:
            raise ConfigError(f"{'.'.join(where)}: every element needs a `{key}`")
        if element[key] in seen:
            raise ConfigError(f"{'.'.join(where)}: two elements have the {key} {element[key]!r}")
        seen.add(element[key])
        at = next((i for i, e in enumerate(out) if isinstance(e, dict) and e.get(key) == element[key]), None)
        if element.get("_remove") is True:
            if at is not None:
                del out[at]
            continue
        element = {k: v for k, v in element.items() if k != "_remove"}
        if at is None:
            out.append(drop_nulls(element))
        else:
            out[at] = merge_value(out[at], element, where + (element[key],))
    return out


def merge(file_raw, overlay):
    """The config the server runs: the file with the overlay over it. Neither argument is changed."""
    check(overlay)
    return merge_value(copy.deepcopy(file_raw), overlay, ())


def effective(file_raw, overlay):
    """The config the server runs: `merge`, with what is built in (`defaults.built_in`) where the owner has set nothing of that name."""
    from . import defaults
    base = defaults.built_in(file_raw, merge(file_raw, overlay))
    return merge_value(merge_value(base, file_raw, ()), overlay, ())


def compose(overlay, changes, where=()):
    """The overlay with `changes` (its own shape) laid over it, for a model's proposal (assistant.md section 3.5). Unlike `merge`, the
    result is an overlay again: a null and a `_remove` are kept, since they say something about the file under it."""
    key = key_of(where)
    if key is not None and isinstance(changes, list):
        return compose_keyed(overlay if isinstance(overlay, list) else [], changes, key, where)
    if isinstance(overlay, dict) and isinstance(changes, dict):
        out = dict(overlay)
        for k, v in changes.items():
            out[k] = compose(out.get(k), v, where + (k,))
        return out
    return copy.deepcopy(changes)


def compose_keyed(overlay, changes, key, where):
    out = [copy.deepcopy(e) for e in overlay]
    seen = set()
    for element in changes:
        if not isinstance(element, dict) or not isinstance(element.get(key), str) or not element[key]:
            raise ConfigError(f"{'.'.join(where)}: every element needs a `{key}`")
        if element[key] in seen:
            raise ConfigError(f"{'.'.join(where)}: two elements have the {key} {element[key]!r}")
        seen.add(element[key])
        at = next((i for i, e in enumerate(out) if isinstance(e, dict) and e.get(key) == element[key]), None)
        if at is None:
            out.append(copy.deepcopy(element))
        elif element.get("_remove") is True:
            out[at] = copy.deepcopy(element)
        else:                                      # an element the overlay removed and these changes give again is there again
            kept = {k: v for k, v in out[at].items() if k != "_remove"}
            out[at] = compose(kept, element, where + (element[key],))
    return out


def needed(file_raw, overlay, changes):
    """`changes` without what alters nothing in the config in effect: a card lists what alters it, so anything else would be saved
    unseen, and would mask a later edit of the file. Each value, table and element is left out in turn, the innermost first, and stays
    out when the result is the same without it. `changes` must compose over `overlay` without an error."""
    kept = copy.deepcopy(changes)
    wanted = effective(file_raw, compose(overlay, changes))

    def same():
        return effective(file_raw, compose(overlay, kept)) == wanted

    def visit(node, where, named_by=None):
        if isinstance(node, dict):
            for k in list(node):
                if k == named_by:                  # an element is left out whole, never its key alone
                    continue
                visit(node[k], where + (k,))
                before = list(node.items())
                del node[k]
                if not same():
                    node.clear()
                    node.update(before)            # in the order it had
        elif isinstance(node, list) and (key := key_of(where)):
            for element in list(node):
                visit(element, where + (element[key],), key)
                at = node.index(element)
                del node[at]
                if not same():
                    node.insert(at, element)

    visit(kept, ())
    return kept


def base_digest(file_raw, overlay):
    """SHA-256 of the file's values and the overlay: what a proposal's card, or the page's Settings, were made from."""
    material = json.dumps([file_raw, overlay], sort_keys=True, separators=(",", ":"), default=str)          # TOML has dates, JSON has not
    return hashlib.sha256(material.encode()).hexdigest()


def flatten(raw, where=()):
    """Every value of a config as {path: value}: tables go down, keyed lists go down by their key, other lists are one value."""
    out = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            out.update(flatten(v, where + (k,)))
        if not raw and where:
            out[where] = {}
    elif isinstance(raw, list) and key_of(where) and all(isinstance(e, dict) for e in raw):
        for e in raw:
            out.update(flatten(e, where + (str(e.get(key_of(where))),)))
    else:
        out[where] = raw
    return out


def is_guarded(where):
    if where[:2] in GUARDED_UNDER_FREE or (where[0] == "work" and len(where) >= 3 and where[2] == "plugins"):    # a plugin map changes what a session loads
        return True
    if where[0] in FREE_TOP:
        return False
    return not (where[0] == "projects" and len(where) >= 3 and where[2] in FREE_PROJECT)


def changes(old_raw, new_raw):
    """What a save changes: [{path, old, new, guarded}], by path. A value that is not there is None (a config value never is)."""
    old, new = flatten(old_raw), flatten(new_raw)
    # `trust_tracker` is the owner's statement about one tracker project: while it is on, pointing the project at another is confirmed
    vouched = {("projects", w[1], "tracker_project") for w, v in new.items() if w[0] == "projects" and w[2:] == ("trust_tracker",) and v is True}
    out = []
    for where in sorted(set(old) | set(new), key=lambda w: [str(p) for p in w]):
        if old.get(where) != new.get(where):
            out.append({"path": list(where), "old": old.get(where), "new": new.get(where), "guarded": is_guarded(where) or where in vouched})
    return out


def digest(guarded):
    """SHA-256 of the canonical list of guarded changes: what the page shows is what it confirms."""
    material = json.dumps([[c["path"], c["old"], c["new"]] for c in guarded], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(material.encode()).hexdigest()


def sources(overlay):
    """The paths the overlay sets: those values come from it, the rest from the file."""
    return sorted(list(w) for w in flatten(overlay))


def plan(config_path, new_overlay, running=None):
    """What saving `new_overlay` would do, from the file and overlay as they are on disk now. Raises ConfigError with the
    parser's own message when the merged result is not a valid config; nothing is written here.
    Returns {file, overlay, merged, new_merged, config, changes, guarded, digest}.
    `running`, of a server, gives (the config it runs, the one the save would put into it) for (new_merged, config): a guarded value
    that the save would put into use is confirmed also when the save does not change it, an edit of the file for one (S§6.1)."""
    from . import config as config_module
    file_raw, overlay, merged = config_module.load_layers(config_path)
    check(new_overlay)
    new_merged = effective(file_raw, new_overlay)
    new_config = config_module.parse(new_merged)
    found = changes(merged, new_merged)
    guarded = [c for c in found if c["guarded"]]
    if running is not None:
        listed = [c["path"] for c in found]
        guarded += [c for c in changes(*running(new_merged, new_config)) if c["guarded"] and c["path"] not in listed]
    return {"file": file_raw, "overlay": overlay, "merged": merged, "new_merged": new_merged, "config": new_config,
            "state_dir": config_module.parse_server(file_raw.get("server", {})).state_dir,
            "changes": found, "guarded": guarded, "digest": digest(guarded)}
