"""Setup from the page (docs/designs/workflow.md section 5C.3, P2m-3).

The steps of a first setup are kept in a draft, `state_dir/setup.json`, in the shape of the settings overlay and written the
way the credentials are (0600, atomic). It is checked piece by piece, because the 5C.2 save validates a whole config and a
first step alone (a tracker) is not one. The draft is read only while the server is in setup mode.
"""
import ast
import copy
import importlib.util
import json
import os
import pkgutil
import shutil
import subprocess
import sys
import threading
from typing import Any

from .. import adapters as adapters_package
from . import config as config_module
from ..core import credentials
from . import defaults, init, settings
from ..integrations import tracker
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
    try:
        with open(spec.origin, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "DESCRIPTION" for t in node.targets):
                description = ast.literal_eval(node.value)
                return description if well_formed(description, name) else None
    except (OSError, SyntaxError, ValueError):       # one adapter that cannot be read must not hide the others
        return None
    return None


def well_formed(description, module):
    """A description whose name is the adapter's module name (the command is built from it) and whose lists are lists of strings."""
    names = lambda v: isinstance(v, list) and all(isinstance(n, str) for n in v)       # noqa: E731
    arguments = description.get("arguments", []) if isinstance(description, dict) else None
    return (isinstance(description, dict) and description.get("name") == module and names(description.get("env"))
            and names(description.get("secrets")) and isinstance(arguments, list)
            and all(isinstance(a, dict) and isinstance(a.get("name"), str) for a in arguments))


def shipped():
    """The tracker adapters of this package that describe themselves: [{name, env, secrets, arguments}]. The description is
    data in the adapter's module (`DESCRIPTION`), not an op: a command may need its arguments before it can run at all."""
    found: list[dict[str, Any]] = []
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


def stage(state_dir, running, change):
    """Apply `change(draft)` to the draft, check what the file, the overlay and the draft make together as a partial config (a
    ConfigError names what is wrong and leaves the draft as it was), then write it. Returns that partial Config."""
    with LOCK:
        draft = read_draft(state_dir)
        change(draft)
        config = config_module.parse_partial(settings.merge(running or {}, draft))
        write_draft(state_dir, draft)
    return config


def add_tracker(state_dir, running, adapter, values):
    """Put the tracker in the draft, after the config's own checks of the table. Returns the table."""
    if adapter in (running or {}).get("trackers", {}):
        raise ConfigError(f"[trackers.{adapter}] is already in the config: change it under Settings")
    table = tracker_table(adapter, values)
    config_module.parse_trackers({adapter: table}, state_dir)
    stage(state_dir, running, lambda draft: draft.setdefault("trackers", {}).__setitem__(adapter, table))
    return table


def tool_version(command):
    """The first line of `<command> --version`, or None."""
    try:
        proc = subprocess.run([command, "--version"], capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.strip().splitlines()[0] if proc.returncode == 0 and proc.stdout.strip() else None


def found_agents(which=None, version=None):
    """The agents (config.AGENT_NAMES) looked for on PATH: [{name, command, version}], command None when not found."""
    which, version = which or shutil.which, version or tool_version
    out = []
    for name in config_module.AGENT_NAMES:
        command = which(name)
        out.append({"name": name, "command": command, "version": version(command) if command else None})
    return out


def add_agent(state_dir, running, name, which=None):
    """The agent's command, as found on PATH, into the draft. Returns the command. Roles and the guard come with the standard pipelines."""
    if name not in config_module.AGENT_NAMES:
        raise ConfigError(f"unknown agent {name!r}: {', '.join(config_module.AGENT_NAMES)}")
    command = (which or shutil.which)(name)
    if not command:
        raise ConfigError(f"{name} is not on PATH: install it and open this page again")
    command = os.path.abspath(command)                    # a relative PATH entry would make the command depend on where the server runs
    stage(state_dir, running, lambda draft: draft.setdefault("agents", {}).setdefault(name, {}).__setitem__("command", command))
    return command


def add_project(state_dir, running, body):
    """A project into the draft: its id, the repository (a git checkout), the tracker and its project, and the two states. The
    default branch is read from `origin/HEAD` as `init` does; when the repository has none, the body must give it."""
    if not isinstance(body, dict):
        raise ConfigError("body must be an object")
    repo = body.get("repo")
    if not isinstance(repo, str) or not os.path.isabs(repo) or not os.path.isdir(repo):
        raise ConfigError("repo must be an absolute path to an existing directory")
    repo = os.path.realpath(repo)
    top = init.git(repo, "rev-parse", "--show-toplevel")
    if top is None or os.path.realpath(top) != repo:
        raise ConfigError(f"{repo} is not the top of a git checkout: give the main checkout, not a folder inside it" if top else f"{repo} is not a git repository")
    if os.path.isfile(os.path.join(repo, ".git")):
        raise ConfigError(f"{repo} is a linked worktree: give the main checkout")
    branch = body.get("default_branch") or init.detected_branch(repo)
    if not branch:
        raise ConfigError("this repository has no origin/HEAD, so its default branch cannot be read: give default_branch")
    table = {"id": body.get("id"), "repo": repo, "default_branch": branch, "tracker": body.get("tracker"),
             "tracker_project": body.get("tracker_project")}
    for key in ("state_in_progress", "state_in_review"):
        if body.get(key):
            table[key] = body[key]
    if not isinstance(table["id"], str) or not table["id"]:
        raise ConfigError("id must be a non-empty string")

    if any(isinstance(p, dict) and p.get("id") == table["id"] for p in (running or {}).get("projects", [])):
        raise ConfigError(f"[[projects]] {table['id']!r} is already in the config: change it under Settings")

    def change(draft):
        projects = [p for p in draft.get("projects", []) if p.get("id") != table["id"]]
        draft["projects"] = [*projects, table]
    stage(state_dir, running, change)
    return table


def add_defaults(state_dir, running):
    """The standard roles, guard plugin and pipelines into the draft (switchyard/defaults.py)."""
    standard = defaults.standard()
    if "claude" not in settings.merge(running or {}, read_draft(state_dir)).get("agents", {}):
        raise ConfigError("add the Claude agent first: the standard roles and the guard plugin belong to it")

    def change(draft):
        merged = settings.merge(draft, standard)
        draft.clear()
        draft.update(merged)
    stage(state_dir, running, change)
    return standard


def finish_plan(config_path, state_dir):
    """What Finish would save: the settings plan (5C.2) for the overlay with the draft over it and `[usage]` when nothing sets one.
    Raises ConfigError with the parser's message when the result is not a complete config."""
    draft = read_draft(state_dir)
    file_raw, overlay, _ = config_module.load_layers(config_path)        # both without a removed section ([ask])
    new_overlay = settings.merge(overlay, draft)
    for element in new_overlay.get("projects", []):            # an element the owner removed earlier and set up again again is there
        if isinstance(element, dict) and any(isinstance(p, dict) and p.get("id") == element.get("id") for p in draft.get("projects", [])):
            element.pop("_remove", None)
    if "usage" not in settings.merge(file_raw, new_overlay):
        new_overlay["usage"] = copy.deepcopy(config_module.USAGE_DEFAULTS)
    plan = settings.plan(config_path, new_overlay)
    left = missing(plan["config"])
    if left:                           # a config that parses is not yet one that can run: setup stays open until these are there
        raise ConfigError("not finished: still missing " + ", ".join(left))
    return new_overlay, plan


def finish(state_dir, new_overlay):
    """Write the overlay and delete the draft. The overlay is saved when the draft cannot be deleted: a second Finish is the same."""
    settings.write(state_dir, new_overlay)
    with LOCK:
        try:
            os.unlink(path(state_dir))
        except OSError:
            pass


def discard_draft(state_dir):
    """Delete the draft: the way back when it cannot be used."""
    with LOCK:
        try:
            os.unlink(path(state_dir))
        except FileNotFoundError:
            pass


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
    if not config.pipelines:
        out.append("the standard pipelines")
    return out
