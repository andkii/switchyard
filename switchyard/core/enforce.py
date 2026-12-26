"""The fixed forbidden set of design section 10: tool entries no config may allow, and the deny rules every stage gets.

Not configurable: a config that allows one of these is rejected at start (config.parse), whatever the owner wrote.
The checks are conservative: they look at the whole entry, so `Bash(git -C x push:*)` and `Bash(git push:*)` both fail.
"""
import os
import re

# Interpreters run arbitrary code past the tool lists (section 10, known limit); allowing one by name is refused.
INTERPRETERS = ("python", "node", "bash", "sh", "zsh", "dash", "fish", "perl", "ruby", "php", "deno", "bun", "lua", "tclsh")
# Programs that run another program (a wrapper in front of `gh` or `git push` would hide it) or that reach the network
# or a container with the owner's credentials: refused by name, whatever they are given.
WRAPPERS = ("command", "sudo", "doas", "env", "nohup", "time", "xargs", "exec", "nice", "timeout", "stdbuf", "setsid",
            "eval", "watch", "busybox", "find", "npx", "pnpx", "bunx", "uvx", "pipx", "curl", "wget", "ssh", "scp", "nc",
            "ncat", "socat", "docker", "podman", "kubectl")
RUN_SUBCOMMANDS = {"npm": ("exec", "x"), "pnpm": ("exec", "dlx", "x"), "yarn": ("exec", "dlx"), "uv": ("run", "tool"),
                   "poetry": ("run",), "bundle": ("exec",), "cargo": ("run",), "go": ("run",)}
GIT_OPTIONS_WITH_VALUE = ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env")
BASH = re.compile(r"^Bash(?:\((.*)\))?$", re.S)
MCP = re.compile(r"^mcp__", re.I)


def program_words(command):
    """The words of a Bash rule, quotes and a path prefix removed from the program, `:*` and `*` kept as markers."""
    words = [w.strip("\"'") for w in re.split(r"\s+", command.replace(":*", " :* ").strip()) if w.strip("\"'")]
    if words:
        words[0] = os.path.basename(words[0])
    return words


def git_subcommand(words):
    """The subcommand of `git ...` words, after git's global options; None when missing."""
    i = 1
    while i < len(words):
        word = words[i]
        if word in GIT_OPTIONS_WITH_VALUE:
            i += 2
        elif word.startswith("-"):
            i += 1
        else:
            return word
    return None


def forbidden(entry):
    """The reason a tool entry may not be allowed, or None. Conservative, not a parser of Claude's rule grammar:
    anything it cannot read as a plain program with plain arguments is refused."""
    if not isinstance(entry, str) or not entry.strip():
        return "must be a non-empty string"
    if "," in entry:
        return "contains a comma, which would split it in the comma-joined --allowedTools"
    entry = entry.strip()
    if entry == "*" or MCP.match(entry):
        return "allows every tool or an MCP tool, which is tracker access (section 10)"
    match = BASH.match(entry)
    if not match:
        return None
    words = program_words(match.group(1) or "")
    if not words or words[0] in ("*", ":*"):
        return "allows every shell command"
    program = words[0].lower()
    if "*" in program or "?" in program or "[" in program:
        return "has a pattern where the program is, so it could name any program"
    if program == "gh":
        return "allows the GitHub CLI"
    if program in INTERPRETERS or re.fullmatch(r"(python|pypy|node|php|perl|ruby)[0-9.]*", program):
        return f"allows the interpreter {program}"
    if program in WRAPPERS:
        return f"allows {program}, which runs other programs or reaches the network"
    if program in RUN_SUBCOMMANDS and len(words) > 1 and words[1] in RUN_SUBCOMMANDS[program]:
        return f"allows `{program} {words[1]}`, which runs other programs"
    if program == "git":
        sub = git_subcommand(words)
        if sub is None or sub == ":*" or "*" in sub:
            return "allows git with no fixed subcommand, which includes push and config"
        if sub in ("push", "config"):
            return "allows git push or git config"
    return None


# Subcommands of git that change the working tree, the index or the history: not for a read-only role.
GIT_WRITES = ("add", "commit", "checkout", "switch", "reset", "restore", "rm", "mv", "apply", "am", "merge", "rebase",
              "stash", "clean", "tag", "branch", "cherry-pick", "revert", "pull", "fetch", "worktree", "init", "clone")
WRITE_TOOLS = ("Edit", "Write", "NotebookEdit", "MultiEdit")


def writes(entry):
    """The reason an entry could change files, or None: for the read role, which is read-only (sections 6.1, 10)."""
    entry = entry.strip()
    if entry in WRITE_TOOLS or entry.split("(")[0] in WRITE_TOOLS:
        return "can edit files"
    match = BASH.match(entry)
    if match:
        words = program_words(match.group(1) or "")
        if words and words[0] == "git" and git_subcommand(words) in GIT_WRITES:
            return f"runs git {git_subcommand(words)}, which changes the repository"
        if words and words[0] in ("rm", "mv", "cp", "tee", "sed", "chmod", "chown", "touch", "mkdir", "ln", "dd", "truncate", "patch"):
            return f"runs {words[0]}, which changes files"
    return None


def hook_dirs(repo, worktree, hooks_path):
    """The hooks directory: the one absolute `core.hooksPath`, or the copy in each working tree of a relative one (githooks(5))."""
    if hooks_path.startswith("/"):
        return [os.path.normpath(hooks_path)]
    return [os.path.normpath(f"{repo}/{hooks_path}"), os.path.normpath(f"{worktree}/{hooks_path}")]


# What a shell stage is denied under `.git`. Claude Code applies `Edit` deny rules to sandboxed commands too (code.claude.com/docs/en/sandbox-reference),
# so a rule on all of `.git/` would stop `git commit`: only the files by which git could be made to run something are denied.
SHELL_GIT_DENIED = ("config", "config.worktree", "commondir", "hooks/**", "modules/**", "worktrees/*/commondir", "worktrees/*/gitdir",
                    "worktrees/*/config.worktree", "worktrees/*/modules/**", "index", "sharedindex.*", "HEAD", "info/**", "remotes/**",
                    "branches/**", "objects/info/alternates", "shallow")


def deny_rules(repo, worktree, hooks_path, state_dir=None, shell=False):
    """`--disallowedTools` entries every stage gets: edits under the main checkout's `.git/`, the hooks directory
    and `.claude/settings*`, in the main checkout and in the run's worktree. `//` marks an absolute path
    (research doc section 7.1). `hooks_path` is `core.hooksPath` as configured: an absolute path, or one relative
    to the root of each working tree (githooks(5)), so both trees' copies are denied. Paths are normalised (no
    trailing slash, no `..`); symlinks are the caller's to resolve, as config.parse does for `repo`. With `state_dir`, reading
    and editing anything under it is denied too: the API token, the credentials and the store live there (workflow.md 5C).
    With `shell` (a stage with a sandboxed shell) the rule on all of `.git/` gives way to SHELL_GIT_DENIED and the worktree's `.git` file."""
    repo, worktree = os.path.normpath(repo), os.path.normpath(worktree)
    hooks = hook_dirs(repo, worktree, hooks_path)
    git = [f"{repo}/.git/{name}" for name in SHELL_GIT_DENIED] + [f"{worktree}/.git"] if shell else [f"{repo}/.git/**"]
    paths = [*git, *(f"{h}/**" for h in hooks), f"{repo}/.claude/settings*", f"{worktree}/.claude/settings*"]
    for path in paths:
        if "," in path:
            raise ValueError(f"a comma in {path!r} would split the rule in the comma-joined --disallowedTools")
    rules = [f"{tool}(/{path})" for path in paths for tool in ("Edit", "Write", "NotebookEdit")]
    if state_dir:
        state = os.path.normpath(state_dir)
        if "," in state:
            raise ValueError(f"a comma in {state!r} would split the rule in the comma-joined --disallowedTools")
        rules += [f"{tool}(/{state}/**)" for tool in ("Read", "Edit", "Write", "NotebookEdit")]
    return tuple(rules)
