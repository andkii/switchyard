"""The git host: GitHub through the `gh` CLI, as plain functions (design D8)."""
import json
import os
import re
import subprocess

from ..core import credentials, logs
from ..core.model import PullRequest

PR_FIELDS = "number,title,url,headRefName,isDraft,reviewDecision,statusCheckRollup,updatedAt"
# GitHub GraphQL enums: CheckConclusionState and StatusState (docs.github.com/en/graphql/reference/checks, /commits).
CHECK_OK = {"SUCCESS", "NEUTRAL", "SKIPPED"}
STATUS_PENDING = {"PENDING", "EXPECTED"}


class GitHostError(RuntimeError):
    pass


def _said(text, limit):
    """The last `limit` characters of what git or gh printed, the known secrets replaced first (half a secret at the cut would not be
    recognised). A hook's output can hold one, and an error's text is stored with the run, not only as an event."""
    return credentials.scrub_values(text.strip(), logs.known_secrets())[-limit:]


def checks_summary(rollup):
    """passing, failing, pending or none, from a PR's statusCheckRollup."""
    if not rollup:
        return "none"
    failing = pending = False
    for entry in rollup:
        if entry.get("__typename") == "StatusContext":
            state = entry.get("state")
            pending |= state in STATUS_PENDING
            failing |= state not in STATUS_PENDING and state != "SUCCESS"
        elif entry.get("status") != "COMPLETED":
            pending = True
        else:
            failing |= entry.get("conclusion") not in CHECK_OK
    return "failing" if failing else "pending" if pending else "passing"


def parse_prs(data):
    return [PullRequest(number=pr["number"], title=pr["title"], url=pr["url"], branch=pr["headRefName"],
                        draft=bool(pr["isDraft"]), review=pr.get("reviewDecision") or "",
                        checks=checks_summary(pr.get("statusCheckRollup")), updated_at=pr["updatedAt"])
            for pr in data]


# How gh's refusal begins when no remote of the repository is on a host it knows (read from the strings of the gh binary; it has a second form that
# goes on "correspond to the GH_HOST environment variable").
NO_KNOWN_HOST = "none of the git remotes configured for this repository"


def read_problem(repo, command="gh", timeout=30):
    """None when `gh` can list the pull requests of the repository checked out at `repo`, as the end of a run will; else (what it said, cut for
    display, whether it is that no remote is on a host it knows: looked for in all it printed, since more can follow it)."""
    try:
        proc = subprocess.run([command, "pr", "list", "--limit", "1", "--json", "number"],
                              cwd=repo, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as err:
        return f"gh pr list: {err}", False
    if proc.returncode == 0:
        return None
    return f"gh pr list: exit {proc.returncode}: {_said(proc.stderr, 300)}", NO_KNOWN_HOST in proc.stderr


def open_prs(repo, command="gh", timeout=60):
    """Open pull requests of the repository checked out at `repo`."""
    try:
        proc = subprocess.run([command, "pr", "list", "--state", "open", "--limit", "100", "--json", PR_FIELDS],
                              cwd=repo, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as err:
        raise GitHostError(f"gh pr list: {err}") from None
    if proc.returncode != 0:
        raise GitHostError(f"gh pr list: exit {proc.returncode}: {_said(proc.stderr, 300)}")
    try:
        return parse_prs(json.loads(proc.stdout))
    except (ValueError, KeyError, TypeError, AttributeError) as err:
        raise GitHostError(f"gh pr list: unexpected output: {err!r}") from None


# --- git and gh for runs (design S§7.1, S§7.4) -----------------------------------------------------------------------

def _common_dir(directory):
    """For a linked worktree, the repository's git directory, from what its `.git` file says; else None. git itself takes it from the
    `commondir` file in the worktree's git directory, which the shell of another run's stage can write (the sandbox cannot name a worktree
    that did not exist when it started), and would then read a config of that shell's choosing here, outside the sandbox. GIT_COMMON_DIR
    stands in for that file (git(1)). The `.git` file is in the worktree, which only its own run's shell writes, and is denied to it."""
    try:
        with open(os.path.join(directory, ".git"), errors="replace") as f:
            line = f.read(4096).strip()
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):          # a main checkout, or no repository: git finds it, or says so
        return None
    if not line.startswith("gitdir: "):
        return None
    parent = os.path.dirname(os.path.normpath(os.path.join(directory, line[len("gitdir: "):])))
    return os.path.dirname(parent) if os.path.basename(parent) == "worktrees" else None


def git(repo, *args, timeout=120, check=True, errors=None, names=False):
    """`git -C repo ...`; the CompletedProcess, or GitHostError when it cannot run (and, with `check`, when it fails). `errors` is how output that
    is not text in this locale is decoded (`subprocess.run`; None raises UnicodeError). With `names`, stdout is file names as they are: decoded as
    the file system's (`os.fsdecode`), with no newline translation, which would change a name that holds a carriage return."""
    try:
        common = _common_dir(repo)
        env = {**os.environ, "GIT_COMMON_DIR": common} if common else None
        proc = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=not names, errors=errors, timeout=timeout,
                              stdin=subprocess.DEVNULL, env=env)
    except (OSError, subprocess.TimeoutExpired) as err:
        raise GitHostError(f"git {args[0]}: {err}") from None
    if names:
        proc.stdout, proc.stderr = os.fsdecode(proc.stdout), proc.stderr.decode(errors="replace")
    if check and proc.returncode != 0:
        raise GitHostError(f"git {' '.join(args[:2])}: exit {proc.returncode}: {_said(proc.stderr or proc.stdout, 300)}")
    return proc


def fetch_origin(repo):
    git(repo, "fetch", "origin")


def remote_urls(repo):
    """Every URL of every remote that git would fetch from or push to, `insteadOf` rewrites applied."""
    return [url for remote in git(repo, "remote").stdout.splitlines() for which in ((), ("--push",))
            for url in git(repo, "remote", "get-url", "--all", *which, remote).stdout.splitlines() if url]


def worktree_config(repo):
    """Whether git reads a `config.worktree` in each worktree's git directory (git-config(1), `extensions.worktreeConfig`)."""
    proc = git(repo, "config", "--type=bool", "--get", "extensions.worktreeConfig", check=False)
    if proc.returncode not in (0, 1):                                            # 1: it is not set
        raise GitHostError(f"git config: exit {proc.returncode}: {_said(proc.stderr, 200)}")
    return proc.stdout.strip() == "true"


def rev(repo, ref):
    return git(repo, "rev-parse", "--verify", "-q", ref).stdout.strip()


def oldest_subject(repo, base, head, upstream):
    """The subject of the oldest commit of `head`'s own line after `base` (first parents: a merged branch's commits are not its own) that is not on
    `upstream` (a branch rebased onto a newer default branch has that branch's commits after `base` too), or "" when there is none. The subject is the
    message's first line: `%s` would join a message with no blank line after it into one long subject."""
    try:
        out = git(repo, "log", "--first-parent", "--reverse", "--format=%B", f"{base}..{head}", f"^{upstream}", "--").stdout
    except UnicodeError as err:                    # a subject that is not text in this locale
        raise GitHostError(f"git log: {err}") from None
    return out.split("\n", 1)[0].strip()


# A Conventional Commit subject by its shape: type, optional scope, optional "!", colon, space, text. The type is any word: no list of them is here.
CONVENTIONAL = re.compile(r"[A-Za-z]+(\([^()]+\))?!?: \S.*")


def is_conventional(subject):
    return CONVENTIONAL.fullmatch(subject) is not None


def add_worktree(repo, path, branch, start, existing=False, force=False):
    """A worktree on a new branch from `start`, or on `branch` as it is when `existing` (a design revision, workflow.md 6.3). `force` (`git worktree
    add -f`) takes a path that git still lists for a directory that was deleted by hand."""
    if existing:
        git(repo, "worktree", "add", "-q", *(["-f"] if force else []), path, branch)
    else:
        git(repo, "worktree", "add", "-q", path, "-b", branch, start)


def worktrees(repo):
    """[(real path, branch or None)] of every worktree git lists, the main checkout and those whose directory is gone included."""
    out: list[tuple[str, str | None]] = []
    for line in git(repo, "worktree", "list", "--porcelain").stdout.splitlines():
        key, _, value = line.partition(" ")
        if key == "worktree":
            out.append((os.path.realpath(value), None))
        elif key == "branch" and out:
            out[-1] = (out[-1][0], value.removeprefix("refs/heads/"))
    return out


def current_branch(worktree):
    """The branch the worktree is on, or None (a detached HEAD)."""
    proc = git(worktree, "symbolic-ref", "-q", "--short", "HEAD", check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def find_rev(repo, ref):
    """The commit `ref` names, or None when there is no such ref."""
    proc = git(repo, "rev-parse", "--verify", "-q", ref, check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def merge_base(repo, one, other):
    return git(repo, "merge-base", one, other).stdout.strip()


def create_branch(repo, branch, commit):
    git(repo, "branch", "-q", branch, commit)


def fast_forward(repo, worktree, branch, old, new):
    """Move `branch` from `old` on to `new`, a descendant of it: in its `worktree` when that is there (git refuses rather than overwrite a change in
    it), else the ref alone."""
    if os.path.isdir(worktree):
        git(worktree, "merge", "-q", "--ff-only", new)
    else:
        git(repo, "update-ref", f"refs/heads/{branch}", new, old)


# For `status` and `diff` of a worktree: do not look into the work tree of a submodule. To look, git runs itself inside it, with its config, and a
# stage's shell can make a repository in the worktree and add it as one, with a `core.fsmonitor` or a filter that would then run outside the sandbox.
# A changed submodule commit is still reported (git-status(1), `--ignore-submodules=dirty`), and the option wins over `.gitmodules`.
NO_NESTED_GIT = "--ignore-submodules=dirty"


def uncommitted_paths(worktree):
    """The paths `git status` names in the worktree, new files one by one."""
    out = git(worktree, "status", "--porcelain", "-z", "--untracked-files=all", "--no-renames", NO_NESTED_GIT, errors="replace").stdout
    return [entry[3:] for entry in out.split("\0") if entry]


def remove_worktree(repo, path):
    git(repo, "worktree", "remove", "--force", path)


def mark_new_files(worktree):
    """Intent-to-add every untracked file (it runs no hook), so a diff against the base shows files the author created and
    did not `git add`. The files are named one by one: `git add .` would also look into each submodule (NO_NESTED_GIT), and an untracked repository
    inside the worktree (named with a trailing slash) is left out, so it does not become one."""
    files = sorted(p for p in untracked_paths(worktree) if not p.endswith("/"))
    for start in range(0, len(files), 500):                                       # a command line has a length limit
        # a failure raises: one bad name makes `git add` add none of the batch, and the diff would be read without those files
        git(worktree, "--literal-pathspecs", "add", "-N", "--", *files[start:start + 500], errors="replace")


def diff_text(worktree, base_commit):
    """What the run changed since `base_commit`, committed or not, new files included, as text."""
    mark_new_files(worktree)
    return git(worktree, "diff", NO_NESTED_GIT, "--submodule=short", base_commit).stdout


def commits_text(worktree, base_commit):
    """The commits after `base_commit`, oldest first: a line with the short hash and the subject, then one line per file with its status letter
    (A added, M modified, D deleted), and last the files with changes that are in no commit. A merge commit lists what it brought to the branch (its
    first parent), so a file changed only while merging is listed too. UTF-8 whatever the repository's log encoding is; a byte that is not UTF-8
    is replaced, so one odd subject does not stop the stage."""
    mark_new_files(worktree)
    out = git(worktree, "log", "--reverse", "--diff-merges=first-parent", "--name-status", "--no-renames", "--encoding=UTF-8", "--format=%x00%h %s",
              f"{base_commit}..HEAD", "--", errors="replace").stdout
    lines = []
    for entry in out.split("\0")[1:]:
        subject, *files = [line for line in entry.split("\n") if line]
        lines += [f"- {subject}", *(f"  {f}" for f in files)]
    loose = git(worktree, "diff", "--name-status", "--no-renames", NO_NESTED_GIT, "HEAD", "--", errors="replace").stdout.splitlines()
    if loose:
        lines += ["- (not committed)", *(f"  {f}" for f in loose)]
    return "\n".join(lines) or "(no commits)"


def changed_paths(worktree, base_commit):
    mark_new_files(worktree)
    return [p for p in git(worktree, "diff", "--name-only", NO_NESTED_GIT, base_commit).stdout.splitlines() if p]


def changed_status(worktree, base_commit):
    """[(status letter, path)] of what the worktree changed against `base_commit`, new files included: A added, M modified, D deleted."""
    mark_new_files(worktree)
    out = []
    for line in git(worktree, "diff", "--name-status", "--no-renames", NO_NESTED_GIT, base_commit).stdout.splitlines():
        status, _, path = line.partition("\t")
        if path:
            out.append((status[:1], path))
    return out


def reset_hard(worktree, commit):
    git(worktree, "reset", "-q", "--hard", commit)


def is_dirty(worktree):
    """Uncommitted changes (tracked or new) in the worktree: work the pushed branch does not contain."""
    return bool(git(worktree, "status", "--porcelain", NO_NESTED_GIT).stdout.strip())


def untracked_paths(worktree):
    """The files in the worktree that git does not track and does not ignore, as paths relative to it (what `git status` and `git add -N .` see)."""
    out = git(worktree, "ls-files", "--others", "--exclude-standard", "-z", names=True).stdout                        # a name need not be text
    return {p for p in out.split("\0") if p}


def hooks_path(repo):
    proc = git(repo, "config", "--get", "core.hooksPath", check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def is_ancestor(repo, ancestor, descendant):
    proc = git(repo, "merge-base", "--is-ancestor", ancestor, descendant, check=False)
    if proc.returncode not in (0, 1):
        raise GitHostError(f"git merge-base: exit {proc.returncode}: {_said(proc.stderr, 200)}")
    return proc.returncode == 0


def holds(repo, head, commit, number):
    """Whether `commit` is `head`, the head of pull request `number`, or an ancestor of it. A `head` that is not in the repository is fetched from
    the pull request's own ref, since its branch may be deleted; a fetch that fails is a GitHostError. False when it is still not there, since
    nothing then shows that the commit is in it."""
    if not head or commit == head:
        return commit == head
    if find_rev(repo, f"{commit}^{{commit}}") is None:
        return False
    if find_rev(repo, f"{head}^{{commit}}") is None:
        git(repo, "fetch", "origin", f"refs/pull/{int(number)}/head")
        if find_rev(repo, f"{head}^{{commit}}") is None:
            return False
    return is_ancestor(repo, commit, head)


def push_branch(repo, branch, default_branch):
    """Push `branch` from the main checkout, so the project's unmodified hooks run: never a default-branch refspec, never
    force (S§7.4)."""
    if branch == default_branch or branch.startswith("-") or ":" in branch:
        raise GitHostError(f"refusing to push {branch!r}")
    git(repo, "push", "origin", f"refs/heads/{branch}:refs/heads/{branch}", timeout=300)


def create_pr(repo, branch, base, title, body, command="gh", draft=False):
    """`gh pr create`; the PR's URL (the last line it prints)."""
    try:
        proc = subprocess.run([command, "pr", "create", "--head", branch, "--base", base, "--title", title, "--body", body,
                               *(["--draft"] if draft else [])],
                              cwd=repo, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as err:
        raise GitHostError(f"gh pr create: {err}") from None
    if proc.returncode != 0:
        raise GitHostError(f"gh pr create: exit {proc.returncode}: {_said(proc.stderr, 300)}")
    lines = proc.stdout.strip().splitlines()
    return lines[-1].strip() if lines else ""


def prs_of_branch(repo, branch, command="gh"):
    """[{number, state, mergedAt, closedAt, url}] of every PR, open or not, whose head is `branch`."""
    try:
        proc = subprocess.run([command, "pr", "list", "--head", branch, "--state", "all", "--json", "number,state,mergedAt,closedAt,baseRefName,url"],
                              cwd=repo, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        if proc.returncode != 0:
            raise GitHostError(f"gh pr list: exit {proc.returncode}: {_said(proc.stderr, 200)}")
        data = json.loads(proc.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError) as err:
        raise GitHostError(f"gh pr list: {err}") from None
    if not isinstance(data, list):
        raise GitHostError("gh pr list: not a list")
    return data


def set_draft(repo, number, draft, command="gh"):
    """`gh pr ready <number>`, with `--undo` to make the PR a draft (docs/designs/send-back.md B11); a GitHostError when the host refuses."""
    try:
        proc = subprocess.run([command, "pr", "ready", str(int(number)), *(["--undo"] if draft else [])],
                              cwd=repo, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as err:
        raise GitHostError(f"gh pr ready: {err}") from None
    if proc.returncode != 0:
        raise GitHostError(f"gh pr ready: exit {proc.returncode}: {_said(proc.stderr, 200)}")


SWITCHYARD_MARK = "<!-- switchyard -->"


def pr_view(repo, number, command="gh"):
    """{headRefOid, state, comments, reviews, headRefName, isDraft, baseRefName} of one PR (gh pr view --json)."""
    try:
        proc = subprocess.run([command, "pr", "view", str(int(number)), "--json", "headRefOid,state,comments,reviews,headRefName,isDraft,baseRefName"],
                              cwd=repo, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        if proc.returncode != 0:
            raise GitHostError(f"gh pr view: exit {proc.returncode}: {_said(proc.stderr, 200)}")
        data = json.loads(proc.stdout)
        if not isinstance(data, dict):
            raise ValueError("not an object")
        return data
    except (OSError, subprocess.TimeoutExpired, ValueError) as err:
        raise GitHostError(f"gh pr view: {err}") from None


def pr_comment(repo, number, body, command="gh", mark=True):
    """`gh pr comment`. Switchyard's own comments begin with the line `<!-- switchyard -->` and the prefix `Switchyard:` so that
    they never count as the owner's (workflow.md 6.3)."""
    text = f"{SWITCHYARD_MARK}\nSwitchyard: {body}" if mark else body
    try:
        proc = subprocess.run([command, "pr", "comment", str(int(number)), "--body", text],
                              cwd=repo, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as err:
        raise GitHostError(f"gh pr comment: {err}") from None
    if proc.returncode != 0:
        raise GitHostError(f"gh pr comment: exit {proc.returncode}: {_said(proc.stderr, 200)}")


def owner_comments(view, login):
    """The bodies of a PR's comments and reviews written by `login` (the owner: the account `gh` is signed in as) that are not
    Switchyard's own, oldest first, each as (at, body). Anyone else's comment on a public PR is not the owner's instruction."""
    def mine(item):
        return bool(login) and (item.get("author") or {}).get("login") == login
    items = [(c.get("createdAt") or "", c.get("body") or "") for c in view.get("comments") or [] if mine(c)]
    items += [(r.get("submittedAt") or "", r.get("body") or "") for r in view.get("reviews") or [] if mine(r)]
    return [(at, body) for at, body in sorted(items) if body.strip() and not body.lstrip().startswith(SWITCHYARD_MARK)]


def gh_login(repo, command="gh"):
    """The login `gh` is signed in as (`gh api user`): the owner, whose comments on a design PR count."""
    try:
        proc = subprocess.run([command, "api", "user", "--jq", ".login"], cwd=repo, capture_output=True, text=True, timeout=60,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as err:
        raise GitHostError(f"gh api user: {err}") from None
    login = proc.stdout.strip()
    if proc.returncode != 0 or not login:
        raise GitHostError(f"gh api user: exit {proc.returncode}: {_said(proc.stderr, 200)}")
    return login
