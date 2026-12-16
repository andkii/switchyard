"""The fixed forbidden set of design section 10: tool entries no config may allow, and the deny rules every stage gets.

Not configurable: a config that allows one of these is rejected at start (config.parse), whatever the owner wrote.
The checks are conservative: they look at the whole entry, so `Bash(git -C x push:*)` and `Bash(git push:*)` both fail.
"""
import re

# Interpreters run arbitrary code past the tool lists (section 10, known limit); allowing one by name is refused.
INTERPRETERS = ("python", "python3", "node", "bash", "sh", "zsh", "perl", "ruby", "php", "deno", "bun", "npx", "env")
BASH = re.compile(r"^Bash(?:\((.*)\))?$", re.S)


def forbidden(entry):
    """The reason a tool entry may not be allowed, or None."""
    if not isinstance(entry, str) or not entry.strip():
        return "must be a non-empty string"
    match = BASH.match(entry.strip())
    if not match:
        return None
    command = (match.group(1) or "").strip()
    if command in ("", "*", "*:*", ":*"):
        return "allows every shell command"
    words = re.split(r"[\s:*]+", command)
    first = words[0]
    if first == "gh":
        return "allows the GitHub CLI"
    if first in INTERPRETERS or re.fullmatch(r"python[0-9.]*", first):
        return f"allows the interpreter {first}"
    if first == "git" and any(w in ("push", "config") for w in words[1:]):
        return "allows git push or git config"
    return None


def deny_rules(repo, worktree, hooks_path):
    """`--disallowedTools` entries every stage gets: edits under the main checkout's `.git/`, the hooks directory
    and `.claude/settings*`, in the main checkout and in the run's worktree. `//` marks an absolute path
    (research doc section 7.1). `hooks_path` is `core.hooksPath` as configured: an absolute path, or one relative
    to the root of each working tree (githooks(5)), so both trees' copies are denied."""
    hooks = [hooks_path] if hooks_path.startswith("/") else [f"{repo}/{hooks_path}", f"{worktree}/{hooks_path}"]
    paths = [f"{repo}/.git/**", *(f"{h.rstrip('/')}/**" for h in hooks),
             f"{repo}/.claude/settings*", f"{worktree}/.claude/settings*"]
    return tuple(f"{tool}(/{path})" for path in paths for tool in ("Edit", "Write", "NotebookEdit"))
