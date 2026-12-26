"""The sandbox of a stage with `shell = true` (design switchyard.md section 10; docs/designs/author-loop.md L1, L2): the `sandbox` block of the
stage's settings file, and whether the repository's remote is out of the shell's reach.

Keys, path syntax and merge rules are those of Claude Code's settings reference (code.claude.com/docs/en/settings-reference): `/x` is an
absolute path, a write list takes no wildcard on Linux but a trailing `/**`, and the lists of every settings file a session loads are
merged. With `allowUnsandboxedCommands = false` in `--settings`, a repository's `excludedCommands`, `allowWrite` and `allowedDomains` are
ignored.
"""
import os
import tempfile
import urllib.parse

from . import enforce


# What of the main checkout's git directory a commit made in a linked worktree does not write (it writes objects, refs, logs and its own
# worktrees/<name>). With the index a shell could name a repository it made in its worktree as a submodule, whose config would run when git or
# gh reads the status of the main checkout; with `remotes` or `branches` it could name a remote, which `gh` would follow.
MAIN_GIT_DENIED = ("index", "HEAD", "info", "remotes", "branches", os.path.join("objects", "info", "alternates"),
                   "shallow")          # which cuts the history git reads, so that a log or a diff of commits shows less than a push sends


def credential_paths(environ=os.environ):
    """Where `gh`, git, SSH and the agent CLIs (Claude Code, Codex) keep a login. A path that does not exist is listed too: the list must not
    depend on what is there today."""
    home = os.path.expanduser("~")
    xdg = environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    paths = [os.path.join(home, ".ssh"), os.path.join(home, ".netrc"), os.path.join(home, ".git-credentials"),
             os.path.join(home, ".config", "gh"), os.path.join(home, ".config", "git", "credentials"),
             os.path.join(xdg, "gh"), os.path.join(xdg, "git", "credentials"),
             os.path.join(home, ".claude", ".credentials.json"), os.path.join(home, ".claude.json"), os.path.join(home, ".codex", "auth.json")]
    if environ.get("GH_CONFIG_DIR"):
        paths.append(os.path.abspath(environ["GH_CONFIG_DIR"]))
    if environ.get("CLAUDE_CONFIG_DIR"):
        paths += [os.path.join(os.path.abspath(environ["CLAUDE_CONFIG_DIR"]), name) for name in (".credentials.json", ".claude.json")]
    if environ.get("CODEX_HOME"):
        paths.append(os.path.join(os.path.abspath(environ["CODEX_HOME"]), "auth.json"))
    return _with_real(paths)


def config_paths(config_file, default_file, trees):
    """Switchyard's configuration directory, and that of the config file in use when it is another. A directory that holds one of `trees` (each
    project's repository and worktree directory), or the home directory, cannot be denied whole (the worktree would go with it): then the file
    alone is."""
    paths = [os.path.dirname(default_file)]
    if config_file:
        real = os.path.realpath(config_file)
        directory = os.path.dirname(real)
        home = os.path.realpath(os.path.expanduser("~"))
        holds = directory in (home, os.sep) or any(_inside(os.path.realpath(tree), directory) for tree in trees)
        paths.append(real if holds else directory)
    return _with_real(paths)


def settings(repo, worktree, hooks_path, state_dir, config_dirs, environ=os.environ):
    """The `sandbox` block of one stage. `repo` is the main checkout and `worktree` the run's; `hooks_path` is `core.hooksPath` as configured;
    `environ` is where the login directories that the environment names are read from.

    Besides what L2 names, the files by which git could be pointed at another config or hooks directory are denied: Switchyard runs git in
    both trees outside the sandbox, and so is what a commit from the worktree does not write (MAIN_GIT_DENIED, a split index's shared files,
    and the whole git directory of every other linked worktree). Only the linked worktrees that are there now can be named; for one made later,
    Switchyard does not let git follow its `commondir` (integrations/githost.py)."""
    repo, worktree = os.path.normpath(repo), os.path.normpath(worktree)
    private = _unique([os.path.normpath(state_dir), *config_dirs, *credential_paths(environ)])
    git_dir = os.path.join(repo, ".git")
    writes = [os.path.join(git_dir, name) for name in ("config", "config.worktree", "commondir", "hooks", "modules")]
    writes += [os.path.join(git_dir, name) for name in (*MAIN_GIT_DENIED, *_shared_indexes(git_dir))]
    writes += enforce.hook_dirs(repo, worktree, hooks_path)
    writes += [os.path.join(tree, ".claude", name) for tree in (repo, worktree) for name in ("settings.json", "settings.local.json")]
    writes.append(os.path.join(worktree, ".git"))                          # a linked worktree's .git is a file that says where its git directory is
    own = _own_admin_dir(worktree)
    for admin in _worktree_admin_dirs(git_dir):
        if os.path.realpath(admin) == own:
            writes += [os.path.join(admin, name) for name in ("commondir", "gitdir", "config.worktree", "modules")]
        else:                     # not this run's (or it cannot be told): the whole directory, and nothing inside it, which a read-only mount covers
            writes.append(admin)
    # The hooks that `switchyard preflight` sets up are under the state directory, and a commit whose hooks cannot be read runs none, silently. So a
    # hooks directory there is re-opened for reading (`allowRead`); writing it stays denied.
    state = os.path.normpath(state_dir)
    hooks = [h for h in enforce.hook_dirs(repo, worktree, hooks_path) if h != state and _inside(h, state)]
    return {"enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False, "autoAllowBashIfSandboxed": True,
            "excludedCommands": [],
            "filesystem": {"denyRead": private, **({"allowRead": hooks} if hooks else {}), "denyWrite": _unique([*private, *writes])},
            "network": {"allowedDomains": [], "strictAllowlist": True}}


def _worktree_admin_dirs(git_dir):
    """The git directory of each linked worktree, under the main one."""
    root = os.path.join(git_dir, "worktrees")
    try:
        names = sorted(os.listdir(root))
    except FileNotFoundError:             # no linked worktree; any other error stops the stage, which would otherwise run without these denials
        return []
    return [os.path.join(root, name) for name in names]


def _own_admin_dir(worktree):
    """The git directory that the worktree's `.git` file names, or None."""
    try:
        with open(os.path.join(worktree, ".git"), errors="replace") as f:
            line = f.read(4096).strip()
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return None
    return os.path.realpath(os.path.join(worktree, line[len("gitdir: "):])) if line.startswith("gitdir: ") else None


def _shared_indexes(git_dir):
    """The shared files of a split index (git-update-index(1), "Split index mode"): the main index is in them too."""
    try:
        return sorted(name for name in os.listdir(git_dir) if name.startswith("sharedindex."))
    except FileNotFoundError:
        return []


# --- the remote ---------------------------------------------------------------------------------------------------

def temp_dirs():
    """The temporary directories a sandboxed command may write (all of /tmp is counted: more than the documentation promises)."""
    return [tempfile.gettempdir(), os.environ.get("TMPDIR") or "/tmp", "/tmp"]


def writable_roots(repo, worktree_dir):
    """What the shell of a run may write, without what the owner's own settings add: the run's worktree (under `worktree_dir`), the main
    `.git`, the temporary directories and `~/.npm/_logs`."""
    return [os.path.join(repo, ".git"), os.path.join(repo, worktree_dir), os.path.expanduser("~/.npm/_logs"), *temp_dirs()]


def local_path(url, repo):
    """The directory a remote URL names on this machine, or None. As git reads it (git-clone(1), "GIT URLS"): `file://`, or no `://` and no
    colon before the first slash; a relative path is relative to the repository."""
    if url.startswith("file://"):
        path = urllib.parse.unquote(urllib.parse.urlsplit(url).path)
    elif "://" in url or ":" in url.split("/", 1)[0]:
        return None
    else:
        path = url
    return os.path.realpath(os.path.join(repo, os.path.expanduser(path)))


def writable_remote(urls, repo, roots):
    """(the URL, the directory the shell may write) for the first remote URL that is a local path the shell could write, else None."""
    for url in urls:
        path = local_path(url, repo)
        if path is None:
            continue
        for root in map(os.path.realpath, roots):
            if _inside(path, root) or _inside(root, path):
                return url, root
    return None


def _inside(path, directory):
    return os.path.commonpath([path, directory]) == directory


def _with_real(paths):
    """Each path and, where a symbolic link is in it, what it points at."""
    return _unique([p for path in paths for p in (os.path.normpath(path), os.path.realpath(path))])


def _unique(paths):
    return list(dict.fromkeys(paths))
