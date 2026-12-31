"""The folders the owner grants to the assistant: what may be granted, and `state_dir/grants.json` (assistant.md 3.4)."""
import contextlib
import fcntl
import json
import os
import time
from dataclasses import asdict, dataclass

from ..core import credentials

FILE = "grants.json"
LOCK_FILE = FILE + ".lock"
# Refused besides the state directory and the config's directory, which are known only at run time.
REFUSED_HOME_FOLDERS = ("~/.claude", "~/.ssh", "~/.aws", "~/.gnupg", "~/.config/gh", "~/.codex")
# Where these variables move a login folder of the same kind (the second part is the path under the variable's folder)
MOVED_FOLDERS = (("CLAUDE_CONFIG_DIR", ""), ("CODEX_HOME", ""), ("GH_CONFIG_DIR", ""), ("XDG_CONFIG_HOME", "gh"))
# A grant's path is put into gitignore-style permission rules, and the permission docs give no way to escape these there: a
# deny rule of such a path could match nothing.
# Parentheses end a rule's argument, and how Claude Code reads one inside it is not verified.
PATTERN_CHARS = "*?[]\\()"


@dataclass(frozen=True)
class Grant:
    path: str              # resolved, absolute
    granted_at: float
    project: str | None = None      # the project whose assistant gets it too; None: the general assistant's only


class GrantError(ValueError):
    """Why a folder may not be granted."""


class GrantFileError(RuntimeError):
    pass


def path(state_dir):
    return os.path.join(state_dir, FILE)


def refused_folders(state_dir, config_path):
    """REFUSED_FOLDERS of assistant.md 3.4, resolved. The config's directory is both the one `config_path` names and the one a
    symbolic link there points into; one that holds the home directory is not listed, or nothing under it could be granted.
    Switchyard's install is not refused: the assistant writes nothing (assistant.md 8.2)."""
    home = os.path.realpath(os.path.expanduser("~"))
    configs = [os.path.dirname(os.path.abspath(config_path)), os.path.dirname(os.path.realpath(config_path))]
    named = [state_dir, *(f for f in configs if not inside(home, os.path.realpath(f))),
             *(os.path.expanduser(f) for f in REFUSED_HOME_FOLDERS),
             *(os.path.join(os.environ[name], under) for name, under in MOVED_FOLDERS if os.environ.get(name))]
    return tuple(dict.fromkeys(os.path.realpath(f) for f in named))


def inside(child, parent):
    """`child` is `parent` or lies inside it; both are resolved."""
    return os.path.commonpath((child, parent)) == parent


def resolve(text, state_dir, config_path):
    """The resolved directory that `text` names, when it may be granted; else GrantError with the reason."""
    if not isinstance(text, str) or not text or not text.isprintable():
        raise GrantError("a folder is a path of printable characters")
    expanded = os.path.expanduser(text)
    if not os.path.isabs(expanded):
        raise GrantError(f"{text} is not an absolute path")
    folder = os.path.realpath(expanded)                 # symbolic links, then `..`, before any comparison
    if not os.path.isdir(folder):
        raise GrantError(f"{folder} is not an existing directory")
    if folder == os.path.realpath(os.path.expanduser("~")):
        raise GrantError(f"{folder} is your home directory: grant a folder inside it")
    for refused in refused_folders(state_dir, config_path):
        if inside(folder, refused) or inside(refused, folder):
            relation = "is" if folder == refused else "lies inside" if inside(folder, refused) else "contains"
            raise GrantError(f"{folder} {relation} {refused}, which the assistant may not reach")
    if not folder.isprintable() or any(c in folder for c in PATTERN_CHARS):
        raise GrantError(f"{folder} has a character ({' '.join(PATTERN_CHARS)} or an unprintable one) that the deny rules cannot name")
    return folder


def read(state_dir):
    """The grants, in the order given; [] when there is no file."""
    try:
        with open(path(state_dir)) as f:
            data = json.load(f)
        if not isinstance(data, list):
            raise ValueError("not a list")
        grants = [Grant(path=entry["path"], granted_at=float(entry["granted_at"]), project=entry.get("project")) for entry in data]
        if not all(isinstance(g.path, str) and os.path.isabs(g.path) for g in grants):
            raise ValueError("a path that is not absolute")
        if not all(isinstance(g.project, (str, type(None))) for g in grants):
            raise ValueError("a project that is not a string")
    except FileNotFoundError:
        return []
    except (OSError, ValueError, KeyError, TypeError) as err:
        raise GrantFileError(f"cannot read {path(state_dir)}: {type(err).__name__}; correct or delete it") from None
    return grants


def write(state_dir, grants):
    credentials.write_private(state_dir, FILE, [asdict(g) for g in grants])


@contextlib.contextmanager
def locked(state_dir):
    """Held for a read-modify-write of the grants and while the session's files are written: `write_private` removes another
    writer's temporary file. Each holder opens the file itself, so this excludes other threads as well as a second `serve`
    (flock(2))."""
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    with open(os.path.join(state_dir, LOCK_FILE), "a") as lock:
        os.chmod(lock.fileno(), 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def add(state_dir, config_path, text, project=None):
    """Grant the folder `text` names and return its Grant; one already granted to this project keeps its time. The caller
    checks that the config has the project."""
    folder = resolve(text, state_dir, config_path)
    with locked(state_dir):
        grants = read(state_dir)
        for grant in grants:
            if (grant.path, grant.project) == (folder, project):
                return grant
        grant = Grant(path=folder, granted_at=time.time(), project=project)
        write(state_dir, [*grants, grant])
    return grant


def remove(state_dir, folder, project=None):
    """Remove this project's grant of exactly this stored path (the folder may be gone from disk, and the project from the
    config). False when there is none."""
    with locked(state_dir):
        grants = read(state_dir)
        kept = [g for g in grants if (g.path, g.project) != (folder, project)]
        if len(kept) == len(grants):
            return False
        write(state_dir, kept)
    return True
