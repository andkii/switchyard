"""Setup from the page (docs/designs/workflow.md section 5C.3, P2m-3).

The steps of a first setup are kept in a draft, `state_dir/setup.json`, in the shape of the settings overlay and written the
way the credentials are (0600, atomic). It is checked piece by piece, because the 5C.2 save validates a whole config and a
first step alone (a tracker) is not one. The draft is read only while the server is in setup mode.
"""
import ast
import importlib.util
import json
import os
import pkgutil
import sys
import threading

from . import adapters as adapters_package
from . import config as config_module
from . import credentials, settings, tracker
from .config import ConfigError

FILE = "setup.json"
LOCK = threading.Lock()


def path(state_dir):
    return os.path.join(state_dir, FILE)


def read_draft(state_dir):
    """The draft on disk: {} when there is none; a ConfigError when it cannot be used."""
    try:
        with open(path(state_dir)) as f:
            draft = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as err:
        raise ConfigError(f"{path(state_dir)}: {err}") from None
    settings.check(draft)
    return draft


def write_draft(state_dir, draft):
    credentials.write_private(state_dir, FILE, draft)


def description_of(name):
    """`DESCRIPTION` of one adapter module, read from its source and never imported (the core never imports an adapter, D6);
    None when the module has none."""
    spec = importlib.util.find_spec(f"{adapters_package.__name__}.{name}")
    if spec is None or not spec.origin or not spec.origin.endswith(".py"):
        return None
    with open(spec.origin, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "DESCRIPTION" for t in node.targets):
            return ast.literal_eval(node.value)
    return None


def shipped():
    """The tracker adapters of this package that describe themselves: [{name, env, secrets, arguments}]. The description is
    data in the adapter's module (`DESCRIPTION`), not an op: a command may need its arguments before it can run at all."""
    found = []
    for info in pkgutil.iter_modules(adapters_package.__path__):
        description = description_of(info.name)
        if description:
            found.append({"arguments": [], **description})
    return sorted(found, key=lambda d: d["name"])


def argument_error(spec, value):
    """The reason a value for an adapter's argument is refused, else None."""
    if not isinstance(value, str) or not value:
        return f"{spec['name']}: a value is needed"
    if spec.get("kind") == "file" and (not os.path.isabs(value) or not os.path.isfile(value)):
        return f"{spec['name']}: an absolute path to an existing file"
    return None


def tracker_table(adapter, values):
    """The `[trackers.<name>]` table for a shipped adapter and the values of its arguments. Its id is the adapter's name,
    which is also the prefix its credential names must carry (5C.1)."""
    known = {d["name"]: d for d in shipped()}
    if adapter not in known:
        raise ConfigError(f"{adapter!r} is not a tracker adapter shipped with Switchyard: {', '.join(known)}")
    description = known[adapter]
    values = values if isinstance(values, dict) else {}
    specs = description["arguments"]
    extra = set(values) - {s["name"] for s in specs}
    if extra:
        raise ConfigError(f"{adapter}: no argument named {', '.join(sorted(extra))}")
    for spec in specs:
        problem = argument_error(spec, values.get(spec["name"]))
        if problem:
            raise ConfigError(f"{adapter}: {problem}")
    table = {"command": [sys.executable, "-m", f"{adapters_package.__name__}.{adapter}", *(values[s["name"]] for s in specs)]}
    if description["env"]:
        table["env"] = list(description["env"])
    if description["secrets"]:
        table["secrets"] = list(description["secrets"])
    return table


def add_tracker(state_dir, adapter, values):
    """Put the tracker in the draft, after the config's own checks of the table. Returns the table."""
    table = tracker_table(adapter, values)
    config_module.parse_trackers({adapter: table}, state_dir)
    with LOCK:
        draft = read_draft(state_dir)
        draft.setdefault("trackers", {})[adapter] = table
        write_draft(state_dir, draft)
    return table


def projects_of(command):
    """The tracker projects the credentials can see: [{id, name}]."""
    return tracker.list_projects(command)


def missing(config):
    """What a first run still lacks, as sentences for the page."""
    out = []
    if not config.trackers:
        out.append("a tracker")
    if "claude" not in config.agents:
        out.append("the Claude agent")
    if not config.projects:
        out.append("a project")
    return out
