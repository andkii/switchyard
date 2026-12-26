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


def credential_paths(environ=os.environ):
    """Where `gh`, git and SSH keep a login. A path that does not exist is listed too: the list must not depend on what is there today."""
    home = os.path.expanduser("~")
    xdg = environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    paths = [os.path.join(home, ".ssh"), os.path.join(home, ".netrc"), os.path.join(home, ".git-credentials"),
             os.path.join(home, ".config", "gh"), os.path.join(home, ".config", "git", "credentials"),
             os.path.join(xdg, "gh"), os.path.join(xdg, "git", "credentials")]
    if environ.get("GH_CONFIG_DIR"):
        paths.append(os.path.abspath(environ["GH_CONFIG_DIR"]))
    return _with_real(paths)


def config_paths(config_file, default_file, repos):
    """Switchyard's configuration directory, and that of the config file in use when it is another. A directory that holds a project's
    repository, or the home directory, cannot be denied whole (the worktree would go with it): then the file alone is."""
    paths = [os.path.dirname(default_file)]
    if config_file:
        real = os.path.realpath(config_file)
        directory = os.path.dirname(real)
        home = os.path.realpath(os.path.expanduser("~"))
        holds = directory in (home, os.sep) or any(_inside(os.path.realpath(repo), directory) for repo in repos)
        paths.append(real if holds else directory)
    return _with_real(paths)


def settings(repo, worktree, hooks_path, state_dir, config_dirs, environ=os.environ):
    """The `sandbox` block of one stage. `repo` is the main checkout and `worktree` the run's; `hooks_path` is `core.hooksPath` as configured;
    `environ` is where the login directories that the environment names are read from.

    Besides what L2 names, the files by which git could be pointed at another config or hooks directory are denied: Switchyard runs git in
    both trees outside the sandbox. Only the linked worktrees that are there now can be named; for one made later, Switchyard does not let git
    follow its `commondir` (integrations/githost.py)."""
    repo, worktree = os.path.normpath(repo), os.path.normpath(worktree)
    private = _unique([os.path.normpath(state_dir), *config_dirs, *credential_paths(environ)])
    git_dir = os.path.join(repo, ".git")
    writes = [os.path.join(git_dir, name) for name in ("config", "config.worktree", "commondir", "hooks", "modules")]
    writes += enforce.hook_dirs(repo, worktree, hooks_path)
    writes += [os.path.join(tree, ".claude", name) for tree in (repo, worktree) for name in ("settings.json", "settings.local.json")]
    writes.append(os.path.join(worktree, ".git"))                          # a linked worktree's .git is a file that says where its git directory is
    for admin in _worktree_admin_dirs(git_dir):
        writes += [os.path.join(admin, name) for name in ("commondir", "gitdir", "config.worktree", "modules")]
    return {"enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False, "autoAllowBashIfSandboxed": True,
            "excludedCommands": [],
            "filesystem": {"denyRead": private, "denyWrite": _unique([*private, *writes])},
            "network": {"allowedDomains": [], "strictAllowlist": True}}


def _worktree_admin_dirs(git_dir):
    """The git directory of each linked worktree, under the main one."""
    root = os.path.join(git_dir, "worktrees")
    try:
        names = sorted(os.listdir(root))
    except FileNotFoundError:             # no linked worktree; any other error stops the stage, which would otherwise run without these denials
        return []
    return [os.path.join(root, name) for name in names]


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
