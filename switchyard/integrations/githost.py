"""The git host: GitHub through the `gh` CLI, as plain functions (design D8)."""
import json
import os
import re
import subprocess
from bisect import bisect_left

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


def _check_state(entry):
    """passing, failing or pending: one entry of a statusCheckRollup."""
    if entry.get("__typename") == "StatusContext":
        state = entry.get("state")
        return "pending" if state in STATUS_PENDING else "passing" if state == "SUCCESS" else "failing"
    if entry.get("status") != "COMPLETED":
        return "pending"
    return "passing" if entry.get("conclusion") in CHECK_OK else "failing"


def checks_summary(rollup):
    """passing, failing, pending or none, from a PR's statusCheckRollup."""
    if not rollup:
        return "none"
    states = {_check_state(entry) for entry in rollup}
    return "failing" if "failing" in states else "pending" if "pending" in states else "passing"


def failing_checks(rollup):
    """The names of the failing checks of a PR's statusCheckRollup, each once, in its order: a CheckRun has a `name`, a StatusContext a `context`."""
    names = [entry.get("context") or entry.get("name") or "(a check with no name)" for entry in rollup or [] if _check_state(entry) == "failing"]
    return tuple(dict.fromkeys(names))


def check_entries(rollup):
    """{name, state, url} of each entry of a statusCheckRollup, in its order: a CheckRun's address is `detailsUrl`, a StatusContext's `targetUrl`."""
    return [{"name": entry.get("context") or entry.get("name") or "(a check with no name)", "state": _check_state(entry),
             "url": entry.get("targetUrl") or entry.get("detailsUrl") or ""} for entry in rollup or []]


def parse_prs(data):
    return [PullRequest(number=pr["number"], title=pr["title"], url=pr["url"], branch=pr["headRefName"],
                        draft=bool(pr["isDraft"]), review=pr.get("reviewDecision") or "",
                        checks=checks_summary(pr.get("statusCheckRollup")), updated_at=pr["updatedAt"],
                        failing=failing_checks(pr.get("statusCheckRollup")))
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


OPEN_PRS_LIMIT = 100        # the most `open_prs` lists; `taskmodel.js` holds the same number (a test compares them): a list that long may be cut


def open_prs(repo, command="gh", timeout=60):
    """Open pull requests of the repository checked out at `repo`."""
    try:
        proc = subprocess.run([command, "pr", "list", "--state", "open", "--limit", str(OPEN_PRS_LIMIT), "--json", PR_FIELDS],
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

def git(repo, *args, timeout=120, check=True, errors=None, names=False):
    """`git -C repo ...`; the CompletedProcess, or GitHostError when it cannot run (and, with `check`, when it fails). `errors` is how output that
    is not text in this locale is decoded (`subprocess.run`; with None it is a GitHostError). With `names`, stdout is file names as they are: decoded as
    the file system's (`os.fsdecode`), with no newline translation, which would change a name that holds a carriage return."""
    try:
        proc = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=not names, errors=errors, timeout=timeout,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired, UnicodeError) as err:
        raise GitHostError(f"git {args[0]}: {err}") from None
    if names:
        proc.stdout, proc.stderr = os.fsdecode(proc.stdout), proc.stderr.decode(errors="replace")
    if check and proc.returncode != 0:
        raise GitHostError(f"git {' '.join(args[:2])}: exit {proc.returncode}: {_said(proc.stderr or proc.stdout, 300)}")
    return proc


def fetch_origin(repo):
    git(repo, "fetch", "origin")


def rev(repo, ref):
    return git(repo, "rev-parse", "--verify", "-q", ref).stdout.strip()


def oldest_subject(repo, base, head, upstream):
    """The subject of the oldest commit of `head`'s own line after `base` (first parents: a merged branch's commits are not its own) that is not on
    `upstream` (a branch rebased onto a newer default branch has that branch's commits after `base` too), or "" when there is none. The subject is the
    message's first line: `%s` would join a message with no blank line after it into one long subject."""
    out = git(repo, "log", "--first-parent", "--reverse", "--format=%B", f"{base}..{head}", f"^{upstream}", "--").stdout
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


def uncommitted_paths(worktree):
    """The paths `git status` names in the worktree, new files one by one."""
    out = git(worktree, "status", "--porcelain", "-z", "--untracked-files=all", "--no-renames", errors="replace").stdout
    return [entry[3:] for entry in out.split("\0") if entry]


def remove_worktree(repo, path):
    git(repo, "worktree", "remove", "--force", path)


def mark_new_files(worktree):
    """Intent-to-add every untracked file (it runs no hook), so a diff against the base shows files the author created and
    did not `git add`."""
    git(worktree, "add", "-N", ".", check=False)


def _shown(worktree, *args):
    """What git printed, as text to show line by line: UTF-8, a byte that is not replaced. A carriage return that does not end a line is written
    `\\r`: as it is, or as text mode's newline, what follows it would read as a line of its own."""
    out = os.fsencode(git(worktree, *args, names=True).stdout)        # the bytes as git printed them
    return out.decode(errors="replace").replace("\r\n", "\n").replace("\r", "\\r")


def diff_text(worktree, base_commit):
    """What the run changed since `base_commit`, committed or not, new files included, as text (`_shown`: a changed file need not be text)."""
    mark_new_files(worktree)
    return _shown(worktree, "diff", base_commit)


def commits_text(worktree, base_commit):
    """The commits after `base_commit`, oldest first: a line with the short hash and the subject, then one line per file with its status letter
    (A added, M modified, D deleted), and last the files with changes that are in no commit. A merge commit lists what it brought to the branch (its
    first parent), so a file changed only while merging is listed too. UTF-8 whatever the repository's log encoding is; a byte that is not UTF-8
    is replaced, so one odd subject does not stop the stage. A lone carriage return in a subject is written `\\r` (`_shown`)."""
    mark_new_files(worktree)
    out = _shown(worktree, "log", "--reverse", "--diff-merges=first-parent", "--name-status", "--no-renames", "--encoding=UTF-8", "--format=%x00%h %s",
                 f"{base_commit}..HEAD", "--")
    lines = []
    for entry in out.split("\0")[1:]:
        subject, *files = [line for line in entry.split("\n") if line]
        lines += [f"- {subject}", *(f"  {f}" for f in files)]
    loose = _shown(worktree, "diff", "--name-status", "--no-renames", "HEAD", "--").splitlines()
    if loose:
        lines += ["- (not committed)", *(f"  {f}" for f in loose)]
    return "\n".join(lines) or "(no commits)"


# What would break the line a name is written in, or is not text: the C0 and C1 control characters and DEL, the line and paragraph separators,
# and the lone surrogates.
UNPRINTABLE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]")


def printable(name):
    """A file name as text that can be stored and sent, on one line: each `UNPRINTABLE` character is escaped (a byte that is not text is one:
    `os.fsdecode` reads it as a lone surrogate)."""
    return UNPRINTABLE.sub(lambda m: m[0].encode("unicode_escape").decode(), name)


def changed_paths(worktree, base_commit):
    """The files changed against `base_commit`, new files included, each path as it is (`git`, `names`): `printable` before it is stored or sent."""
    mark_new_files(worktree)
    return [p for p in git(worktree, "diff", "--name-only", "-z", base_commit, names=True).stdout.split("\0") if p]


def changed_status(worktree, base_commit):
    """[(status letter, path)] of what the worktree changed against `base_commit`, new files included: A added, M modified, D deleted. A path is
    as it is (`git`, `names`): `printable` before it is stored or sent."""
    mark_new_files(worktree)
    fields = git(worktree, "diff", "--name-status", "--no-renames", "-z", base_commit, names=True).stdout.split("\0")
    return [(status[:1], path) for status, path in zip(fields[::2], fields[1::2])]


def reset_hard(worktree, commit):
    git(worktree, "reset", "-q", "--hard", commit)


def is_dirty(worktree):
    """Uncommitted changes (tracked or new) in the worktree: work the pushed branch does not contain."""
    return bool(git(worktree, "status", "--porcelain", names=True).stdout.strip())      # a name need not be text


def untracked_paths(worktree):
    """The files in the worktree that git does not track and does not ignore, as paths relative to it (what `git status` and `git add -N .` see)."""
    out = git(worktree, "ls-files", "--others", "--exclude-standard", "-z", names=True).stdout                        # a name need not be text
    return {p for p in out.split("\0") if p}


def hooks_path(repo):
    proc = git(repo, "config", "--get", "core.hooksPath", check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def configured_hooks_dir(repo):
    """`core.hooksPath` with `~` expanded, or None when it is unset; a GitHostError when git cannot say (`hooks_path` answers None for that too)."""
    proc = git(repo, "config", "--type=path", "--get", "core.hooksPath", check=False, names=True)
    if proc.returncode == 1:
        return None
    if proc.returncode != 0:
        raise GitHostError(f"git config: exit {proc.returncode}: {_said(proc.stderr, 200)}")
    return proc.stdout.removesuffix("\n")


def paths_between(repo, base, head):
    """The files that differ between two commits, a renamed one under both names, each path as it is (`git`, `names`)."""
    return [p for p in git(repo, "diff", "--name-only", "--no-renames", "-z", base, head, "--", names=True).stdout.split("\0") if p]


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
    git(repo, "push", "origin", f"refs/heads/{branch}:refs/heads/{branch}", timeout=300, errors="replace")     # a hook may print bytes that are not text


# A keyword that closes an issue on merge, before a reference to one: `#12`, `GH-12`, `owner/name#12` or the issue's URL. The
# punctuation between may be a colon, Markdown's, HTML tags, HTML comments or character references, and the `#` may be written
# as a reference. Matching more than GitHub closes costs only a character nobody sees; the names are bounded as GitHub's are,
# a tag holds no `<` and a comment no `<!--` (`not_closing` hides one that does), so a long body cannot make the match slow.
_KEYWORD = (r"(?<![A-Za-z])(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)(?![A-Za-z])(?:</?[A-Za-z][^<>]*>"
            r"|<!---?>|<!--(?:[^<-]|<(?!!--)|-(?!->))*-->"
            r"|&(?:[A-Za-z][A-Za-z0-9]{1,31}|#[0-9]{1,7}|#[xX][0-9A-Fa-f]{1,6});"
            r"|[\s:*_~`\[(<])*")
# A link destination that may be an issue or a pull request: an address on GitHub, or a relative one.
_DESTINATION = (r"(?=(?:(?:https?:)?//(?:www\.)?github\.com/[\w.-]{1,39}/[\w.-]{1,100}/|(?![a-z][a-z0-9+.-]*:|//)[^\s()<>\"']*?)"
                r"(?:issues|pull)/\d)")
CLOSING = re.compile(
    rf"{_KEYWORD}(?=(?:(?:[\w.-]{{1,39}}/[\w.-]{{1,100}})?(?:#|&#0{{0,5}}35;|&#[xX]0{{0,4}}23;|&num;)|GH-)\d"
    r"|https?://(?:www\.)?github\.com/[\w.-]{1,39}/[\w.-]{1,100}/(?:issues|pull)/\d)",
    re.IGNORECASE)
# An HTML link after a keyword, up to its destination: found apart from `CLOSING`, since the link's text may be a reference too.
LINKED = re.compile(rf"{_KEYWORD}<a\s[^<>]*?href\s*=\s*[\"']?{_DESTINATION}", re.IGNORECASE)
# A Markdown link after a keyword. Its text holds brackets to any depth, so its end is found by pairing them (`bracket_pairs`),
# and what follows the end is read here: `(` and a destination (`INLINE`), or a reference's label (`LABEL`, at most 999
# characters as CommonMark has it). `DEFINED`: a definition with an issue's destination, also in a quote or a list item.
AFTER_KEYWORD = re.compile(_KEYWORD, re.IGNORECASE)
INLINE = re.compile(rf"\([ \t\r\n]*<?{_DESTINATION}", re.IGNORECASE)
LABEL = re.compile(r"\[(?P<label>(?:[^\[\]\\]|\\.){0,999})\]")
DEFINED = re.compile(rf"^[ \t>]*(?:(?:[-+*]|[0-9]{{1,9}}[.)])[ \t][ \t>]*)*\[(?P<label>(?:[^\[\]\\]|\\.)+)\]:[ \t]*\n?[ \t]*<?{_DESTINATION}",
                     re.IGNORECASE | re.MULTILINE)
BLANK = re.compile(r"\n[ \t\r]*(?=\n)")
BACKTICKS = re.compile(r"`+")
# What `bracket_pairs` reads: a blank line, an escaped character, a backtick run, what may open a tag or an autolink, a bracket.
BRACKET_TOKEN = re.compile(rf"(?P<blank>{BLANK.pattern})|\\.|(?P<ticks>`+)|(?P<angle><(?=[A-Za-z!/?]))|(?P<open>\[)|(?P<close>\])")
TAG = re.compile(r"""<[A-Za-z!/?](?:"[^"<]*"|'[^'<]*'|[^<>"'])*>""")      # holds no `<`, so a long body cannot make the match slow


def unnested(text):
    """`text` of the same length, with each `<!--` inside an HTML comment blanked, in one pass."""
    out, done = [], 0
    start = text.find("<!--")
    while start >= 0:
        end = text.find("-->", start + 2)
        if end < 0:
            break
        inside = start + 4
        out += [text[done:inside], text[inside:end].replace("<!--", "\0" * 4)]
        done = max(inside, end)
        start = text.find("<!--", end + 3)
    return "".join([*out, text[done:]])


def bracket_pairs(text, skipping):
    """{where a `[` stands: where its `]` does}, both in one paragraph, in one pass. With `skipping`, a bracket in a code span,
    an HTML tag or an autolink does not count."""
    runs: dict[int, list[int]] = {}
    for run in BACKTICKS.finditer(text):
        runs.setdefault(len(run[0]), []).append(run.start())
    blanks = [blank.start() for blank in BLANK.finditer(text)]
    pairs: dict[int, int] = {}
    opened: list[int] = []
    at = 0
    while found := BRACKET_TOKEN.search(text, at):
        at = found.end()
        if found["blank"] is not None:
            opened.clear()
        elif found["open"]:
            opened.append(found.start())
        elif found["close"] and opened:
            pairs[opened.pop()] = found.start()
        elif skipping and found["ticks"]:
            same = runs.get(len(found["ticks"]), [])
            partner, end = bisect_left(same, at), bisect_left(blanks, at)
            if partner < len(same) and (end == len(blanks) or same[partner] < blanks[end]):
                at = same[partner] + len(found["ticks"])
        elif skipping and found["angle"] and (tag := TAG.match(text, found.start())):
            at = tag.end()
    return pairs


def linked_after_keyword(text):
    """(where the destinations of the inline links after a closing keyword begin, the labels of the reference links there). The
    brackets are paired both ways of `bracket_pairs`, so that where it is not sure which `]` ends a link's text, both count."""
    cuts, labels = set(), set()
    readings = [bracket_pairs(text, skipping) for skipping in (False, True)]
    for keyword in AFTER_KEYWORD.finditer(text):
        for start in (keyword.start() + n for n, char in enumerate(keyword[0]) if char == "["):
            for end in {pairs[start] for pairs in readings if start in pairs}:
                if inline := INLINE.match(text, end + 1):
                    cuts.add(inline.end())
                named = LABEL.match(text, end + 1)
                if named and named["label"].strip():
                    labels.add(_label(named["label"]))
                elif end - start <= 1000:          # `[label][]` and `[label]`: the text is the label
                    labels.add(_label(text[start + 1:end]))
    return cuts, labels


def not_closing(text):
    """`text` with a zero-width space between a closing keyword and its issue reference, so that a merge closes no issue: a
    pull request's title and body carry model text, and Switchyard never closes a task (docs/designs/github-tracker.md
    section 3). In a link after a keyword the space goes into the destination, so that it names no issue."""
    seen = unnested(text)
    cuts = {found.end() for pattern in (CLOSING, LINKED) for found in pattern.finditer(seen)}
    inline, labels = linked_after_keyword(seen)
    cuts |= inline
    cuts.update(found.end() for found in DEFINED.finditer(seen) if _label(found["label"]) in labels)
    ends = [0, *sorted(cuts), len(text)]
    return "\u200b".join(text[start:end] for start, end in zip(ends, ends[1:]))


def _label(text):
    """A link label as it is matched: without regard to case or the amount of space."""
    return " ".join(text.split()).casefold()


def create_pr(repo, branch, base, title, body, command="gh", draft=False):
    """`gh pr create`; the PR's URL (the last line it prints). No closing keyword of `title` or `body` closes an issue
    (`not_closing`)."""
    try:
        proc = subprocess.run([command, "pr", "create", "--head", branch, "--base", base, "--title", not_closing(title), "--body", not_closing(body),
                               *(["--draft"] if draft else [])],
                              cwd=repo, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as err:
        raise GitHostError(f"gh pr create: {err}") from None
    if proc.returncode != 0:
        raise GitHostError(f"gh pr create: exit {proc.returncode}: {_said(proc.stderr, 300)}")
    lines = proc.stdout.strip().splitlines()
    return lines[-1].strip() if lines else ""


def start_merge(repo, number, head, subject, body, command="gh"):
    """Start `gh pr merge --squash` of the pull request, which merges only while its head is `head`; never `--admin`. No closing keyword of
    `subject` or `body` closes an issue (`not_closing`), and they are given, so that the commits' messages are not the squash commit's. The
    process, for `finish_merge`: apart from it, so that a caller's lock is held only while the command starts."""
    try:
        return subprocess.Popen([command, "pr", "merge", str(int(number)), "--squash", "--match-head-commit", head,
                                 "--subject", not_closing(subject), "--body", not_closing(body)],
                                cwd=repo, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace",
                                stdin=subprocess.DEVNULL)
    except OSError as err:
        raise GitHostError(f"gh pr merge: {err}") from None


def finish_merge(proc, timeout: float = 120):
    """Wait for `start_merge`'s command: a GitHostError when `gh` does not report that it took the merge. After one, GitHub may have merged
    all the same. With a merge queue `gh` only queues it."""
    with proc:
        try:
            _, said = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as err:
            proc.kill()
            raise GitHostError(f"gh pr merge: {err}") from None
    if proc.returncode != 0:
        raise GitHostError(f"gh pr merge: exit {proc.returncode}: {_said(said, 300)}")


def messages_holding(repo, ref, text):
    """The messages of the commits of `ref` that hold `text`, as one string."""
    return git(repo, "log", "--fixed-strings", f"--grep={text}", "--format=%B", ref, "--", errors="replace").stdout


BRANCH_PRS_LIMIT = 1000      # `--head` also matches forks' pull requests of the same branch name, so the list holds more than the run's own


def prs_of_branch(repo, branch, command="gh"):
    """[{number, state, mergedAt, closedAt, url}] of every PR, open or not, whose head is `branch` of this repository: `--head` matches the
    branch's name only, so a fork's pull request of the same name is left out. One from another repository that `gh`'s own account wrote stays:
    Switchyard's is such a one when `origin` is a fork and it was opened on the parent. A full list is a GitHostError, since one may be cut off."""
    try:
        proc = subprocess.run([command, "pr", "list", "--head", branch, "--state", "all", "--limit", str(BRANCH_PRS_LIMIT), "--json",
                               "number,state,mergedAt,closedAt,baseRefName,url,isCrossRepository,author"],
                              cwd=repo, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        if proc.returncode != 0:
            raise GitHostError(f"gh pr list: exit {proc.returncode}: {_said(proc.stderr, 200)}")
        data = json.loads(proc.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError) as err:
        raise GitHostError(f"gh pr list: {err}") from None
    if not isinstance(data, list):
        raise GitHostError("gh pr list: not a list")
    if len(data) >= BRANCH_PRS_LIMIT:
        raise GitHostError(f"gh pr list: {BRANCH_PRS_LIMIT} or more pull requests have the head branch {branch!r}")
    if not any(p.get("isCrossRepository") for p in data):
        return data
    login = gh_login(repo, command)
    return [p for p in data if not p.get("isCrossRepository") or (p.get("author") or {}).get("login") == login]


def any_open(prs):
    """Whether one of `prs_of_branch`'s is still open: it may hold commits that the merged ones do not."""
    return any(p.get("state") == "OPEN" for p in prs)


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


PR_VIEW_FIELDS = "headRefOid,state,comments,reviews,headRefName,isDraft,baseRefName"


def pr_view(repo, number, command="gh", fields=PR_VIEW_FIELDS, timeout: float = 60):
    """The `fields` of one PR (gh pr view --json); by default {headRefOid, state, comments, reviews, headRefName, isDraft, baseRefName}."""
    try:
        proc = subprocess.run([command, "pr", "view", str(int(number)), "--json", fields],
                              cwd=repo, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        if proc.returncode != 0:
            raise GitHostError(f"gh pr view: exit {proc.returncode}: {_said(proc.stderr, 200)}")
        data = json.loads(proc.stdout)
        if not isinstance(data, dict):
            raise ValueError("not an object")
        return data
    except (OSError, subprocess.TimeoutExpired, ValueError) as err:
        raise GitHostError(f"gh pr view: {err}") from None


def pr_diff(repo, number, command="gh", timeout: float = 60):
    """The diff of one PR (`gh pr diff`) as text; a byte that is not UTF-8 is replaced, since a changed file need not be text."""
    try:
        proc = subprocess.run([command, "pr", "diff", str(int(number))], cwd=repo, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as err:
        raise GitHostError(f"gh pr diff: {err}") from None
    if proc.returncode != 0:
        raise GitHostError(f"gh pr diff: exit {proc.returncode}: {_said(proc.stderr.decode(errors='replace'), 200)}")
    return proc.stdout.decode(errors="replace")


# A pull request's address, as `gh pr view --json url` gives it: the host, owner/name and the number.
PR_URL = re.compile(r"https://([^/]+)/([^/]+/[^/]+)/pull/([0-9]+)")


def pr_line_comments(repo, url, command="gh", timeout: float = 60):
    """The review comments on lines of the diff of the PR at `url`, which `gh pr view` does not give: every page of the REST list
    (`gh api`, a GET since no parameter is added)."""
    found = PR_URL.fullmatch(url or "")
    if not found:
        raise GitHostError(f"gh api: not the address of a pull request: {url!r}")
    host, name, number = found.groups()
    try:
        proc = subprocess.run([command, "api", "--hostname", host, "--paginate", f"repos/{name}/pulls/{number}/comments?per_page=100"],
                              cwd=repo, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        if proc.returncode != 0:
            raise GitHostError(f"gh api: exit {proc.returncode}: {_said(proc.stderr, 200)}")
        out, comments, at = proc.stdout.strip(), [], 0
        while at < len(out):                        # the pages as one array, or one after another
            page, at = json.JSONDecoder().raw_decode(out, at)
            if not isinstance(page, list) or not all(isinstance(c, dict) for c in page):
                raise ValueError("not a list of comments")
            comments += page
            while at < len(out) and out[at].isspace():
                at += 1
    except (OSError, subprocess.TimeoutExpired, ValueError) as err:
        raise GitHostError(f"gh api: {err}") from None
    return comments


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
