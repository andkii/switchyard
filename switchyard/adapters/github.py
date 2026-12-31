"""Switchyard tracker adapter for GitHub Issues, through `gh api`. Design: docs/designs/github-tracker.md.

Reads one JSON request on stdin, writes one JSON response on stdout. Exit 1 on failure, 2 on a refused request; the
reason goes to stderr. `gh` holds the login: the adapter reads no credential.

Ops: `states`, `list` (by state category), `fetch`, `list_children`, `projects`, `comment`, `set_state`, `mark_ready`,
`create_child`, `update_child`, `create`, `update`.

Environment (optional, defaults in brackets): SWYD_GITHUB_READY_LABEL [agent-ready], SWYD_GITHUB_KIND_PREFIX [kind:].

The request's `project` is `owner/name` and its `ref` an issue number. On a repository that is not private the ready
label does not make a task ready (section 2 G5), and a `comment` with a `public_body` posts that instead of `body`. A task with two or more kind labels gets `kind` = the names joined by
",", which names no pipeline, so Switchyard refuses it.
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
from dataclasses import dataclass

if not __package__:     # run or imported as a file: the directory that holds the `switchyard` package may not be on the path
    sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from switchyard.adapters.common import MARKER, fields_problem, is_criteria_heading, scrub, scrubbed_criteria, update_problem  # noqa: E402

DESCRIPTION = {"name": "github", "env": [], "secrets": []}   # for the setup page: `gh` holds the login, so nothing to enter
CATEGORIES = ("backlog", "unstarted", "started", "completed", "cancelled")
CLOSED = ("completed", "cancelled")
READS = ("states", "list", "fetch", "list_children", "projects")
WRITES = ("comment", "set_state", "mark_ready", "create_child", "update_child", "create", "update")
WRITE_GAP = 1.0                              # seconds between two writes of one adapter call (section 4)
LABEL_COLOR = "ededed"                       # of a label the adapter creates
BODY_LIMIT = 65536                           # characters of an issue's or a comment's body; GitHub refuses a longer one
SHORTENED = f"*Switchyard shortened this text: it was over GitHub's limit of {BODY_LIMIT} characters.*"
LEFT_OUT = "*[…] Switchyard left out the middle of this text.*"          # stands where a comment was cut
API = "https://api.github.com/"
PROJECT = re.compile(r"[A-Za-z0-9_-]+/(?!\.{1,2}$)[A-Za-z0-9._-]+")
REF = re.compile(r"[0-9]+")
NEXT_PAGE = re.compile(r'<([^<>]*)>\s*;\s*rel="next"')
TIMEOUT = 30                                 # seconds for one `gh` call; Switchyard gives the whole op 60


@dataclass(frozen=True)
class State:
    name: str
    category: str               # one of the five
    closed_as: str | None       # None: an open state
    label: str | None           # the status label; None for Todo and the closed states


STATES: tuple[State, ...] = (   # in board order (section 3)
    State("Backlog", "backlog", None, "status:backlog"),
    State("Todo", "unstarted", None, None),
    State("In Progress", "started", None, "status:in-progress"),
    State("In Review", "started", None, "status:in-review"),
    State("Done", "completed", "completed", None),
    State("Cancelled", "cancelled", "not_planned", None),
)
BY_NAME = {state.name: state for state in STATES}
STATUS_LABELS = {state.label.casefold() for state in STATES if state.label is not None}
# `state_reason` of a closed issue -> its state
CLOSED_AS = {None: BY_NAME["Done"], "completed": BY_NAME["Done"], "not_planned": BY_NAME["Cancelled"], "duplicate": BY_NAME["Cancelled"]}


class Refused(Exception):
    pass


def note(message):
    """A diagnostic line on stderr; Switchyard's tracker call logs it."""
    print(f"github: {message}", file=sys.stderr, flush=True)


def setting(name, default):
    return os.environ.get(name) or default


# gh

def response(raw):
    """(status, headers with lower-case names, body) of what `gh api -i` printed; status None when it printed no response."""
    parts = re.split(rb"\r?\n\r?\n", raw, maxsplit=1)
    if not raw.startswith(b"HTTP/") or len(parts) != 2:
        return None, {}, b""
    lines = parts[0].decode("utf-8", "replace").splitlines()
    headers = {name.strip().lower(): value.strip() for name, _, value in (line.partition(":") for line in lines[1:])}
    return int(lines[0].split()[1]), headers, parts[1]


last_write: float | None = None              # `time.monotonic()` when this process's last write ended


def call(path, method="GET", payload=None, missing_ok=False):
    """One request through `gh api`: (the JSON body, the headers). `path` is relative to the API root, or a whole URL under
    it. A `payload` goes as JSON on stdin: never `-F`, which reads a file for a value that starts with `@`. An answer
    without a body gives None, as does a 404 with `missing_ok`. Writes are `WRITE_GAP` apart. Nothing is retried."""
    global last_write
    env = {**os.environ, "NO_COLOR": "1", "CLICOLOR_FORCE": "0"}      # the headers are parsed, so no colour codes
    env.pop("GH_FORCE_TTY", None)
    what = f"gh api {path}" if method == "GET" else f"gh api --method {method} {path}"
    argv = ["gh", "api", "-i", "--hostname", "github.com"]
    if method != "GET":
        argv += ["--method", method]
        if last_write is not None:
            time.sleep(max(0.0, last_write + WRITE_GAP - time.monotonic()))
    feed = None if payload is None else json.dumps(payload).encode()
    if feed is not None:
        argv += ["--input", "-"]
    try:
        proc = subprocess.run([*argv, path], capture_output=True, input=feed,
                              stdin=subprocess.DEVNULL if feed is None else None, timeout=TIMEOUT, env=env)
    except (OSError, subprocess.TimeoutExpired) as err:
        raise RuntimeError(f"{what}: {err}") from None
    finally:
        if method != "GET":
            last_write = time.monotonic()
    status, headers, body = response(proc.stdout)
    if proc.returncode != 0:
        if missing_ok and status == 404:
            return None, headers
        wait = headers.get("retry-after")
        retry = f" (HTTP {status}, retry-after {wait})" if status in (403, 429) and wait else ""
        raise RuntimeError(f"{what}: exit {proc.returncode}: {proc.stderr.decode('utf-8', 'replace').strip()[-200:]}{retry}")
    if status is None:
        raise RuntimeError(f"{what}: the output has no response headers")
    return (json.loads(body) if body.strip() else None), headers


def get_object(path, method="GET", payload=None):
    body, _ = call(path, method, payload)
    if not isinstance(body, dict):
        raise RuntimeError(f"gh api {path}: the answer is not an object")
    return body


def pages(path):
    """The entries of a paged list, one page (one `gh` call) at a time, following the `Link` header's rel="next"."""
    while path:
        body, headers = call(path)
        if not isinstance(body, list):
            raise RuntimeError(f"gh api {path}: the answer is not a list")
        yield body
        following = NEXT_PAGE.search(headers.get("link", ""))
        path = following.group(1) if following else None
        if path and not path.startswith(API):
            raise RuntimeError(f"the next page is not under {API}: {path}")


# The body of an issue: without its HTML comments, then brief and criteria (section 4.1)

MARKER_LINE = re.compile(rf"(?:\A|\n)[ \t]{{0,3}}<!--[ \t]*({MARKER.pattern})[ \t]*-->\s*\Z")
# An HTML comment, to its first `-->` or to the end of the body. Wherever it stands: no Markdown decides it.
COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
REMOVED = "[comment removed]"
# A link reference definition to `#`, the `[//]: # (text)` comment idiom, which GitHub does not render; also behind quote
# and list marks. Its label and title may run over lines, not into a line that ends the paragraph. With other text after
# it on its last line it is no definition, and GitHub shows it. Each repetition matches in one way only.
# A line ending inside a label or a title: the next line is not blank, a heading, a list item, a fence or a rule
GOES_ON = (r"\n(?![ \t>]*(?:$|#{1,6}(?:[ \t]|$)|(?:[-+*]|0{0,8}1[.)])[ \t]+\S|```[^`\n]*$|~~~"
           r"|=+[ \t]*$|-+[ \t]*$|(?:\*[ \t]*){3,}$|(?:_[ \t]*){3,}$))")
TITLE = (rf'(?:"(?:\\(?:[^\n]|(?=\n))|[^"\\\n]|{GOES_ON})*"'
         rf"|'(?:\\(?:[^\n]|(?=\n))|[^'\\\n]|{GOES_ON})*'"
         rf"|\((?:\\(?:[^\n]|(?=\n))|[^()\\\n]|{GOES_ON})*\))")
DEFINITION = re.compile(
    r"^(?P<prefix>(?:[ \t]*(?:>|(?:[-+*]|[0-9]{1,9}[.)])[ \t]))*[ \t]*)"
    rf"\[(?:\\(?:[^\n]|(?=\n))|[^\[\]\\\n]|{GOES_ON})+(?P<close>)\]:[ \t]*"        # `close`: where the label ends
    r"""(?:\n[ \t>]*(?=(?:#|<#>)[ \t]*(?:["'(]|$)))?"""       # the `#` on the next line: not a heading that stands there
    r"(?:#|<#>)(?=\s|\Z)"
    rf"(?:[ \t]*\n[ \t>]*{TITLE}[ \t]*$|[ \t]*(?:{TITLE}[ \t]*)?$)", re.MULTILINE)
# A code fence, also one that opens inside a quote or a list item. Each repetition starts with a character that is not a
# space, so a prefix matches in one way only: an issue body cannot make the match backtrack for long.
FENCE = re.compile(r"(?P<prefix> {0,3}(?:>[ ]{0,4}|(?:[-+*]|[0-9]{1,9}[.)])[ ]{1,4})*)(?P<run>`{3,}(?=[^`]*$)|~{3,})")
LIST_MARK = re.compile(r"[ \t>]*(?:[-+*]|[0-9]{1,9}[.)])(?:[ \t]|$)")          # a line that may open a list item
QUOTE = re.compile(r" {0,3}> ?")


def pull_marker(body):
    """(the body without its marker, the marker or None): Switchyard writes the marker as the body's last line."""
    found = MARKER_LINE.search(body)
    return (body[:found.start()], found.group(1)) if found else (body, None)


def without_comments(body):
    """The body with each HTML comment, also one in code, replaced by a text that shows the loss; so is each link reference
    definition to `#`."""
    return DEFINITION.sub(rf"\g<prefix>{REMOVED}", COMMENT.sub(REMOVED, body))


def unquoted(line, depth):
    """(the line without up to `depth` quote markers, how many it had)."""
    found = 0
    while found < depth:
        quote = QUOTE.match(line)
        if not quote:
            break
        line, found = line[quote.end():], found + 1
    return line, found


def fence_place(prefix, listed):
    """(quote depth, list item's column) of a fence that opens after `prefix`; `listed`: a list may be open above it."""
    depth = prefix.count(">")
    after = prefix.rsplit(">", 1)[-1]
    if depth:
        after = after.removeprefix(" ")
    # The list marker is on this line, or this is the text of a list item above, or a fence of its own
    if after.strip() or (listed and len(after) >= 2):
        return depth, len(after)
    return depth, 0


# A line that may open an HTML block, also behind quote and list marks and at any indent: taking one for a block where there
# is none only guards more `@` (`quiet`).
HTML_START = re.compile(r"(?:[ \t]*(?:>|(?:[-+*]|[0-9]{1,9}[.)])[ \t]))*[ \t]*<(?!https?:|mailto:)(?=[A-Za-z!/?])")
# (how an HTML block opens after its `<`, what its last line holds), as CommonMark has them; any other ends at a blank line
HTML_BLOCKS = tuple((re.compile(opens, re.IGNORECASE), re.compile(closes, re.IGNORECASE)) for opens, closes in (
    (r"(?:pre|script|style|textarea)(?=[ \t>]|$)", r"</(?:pre|script|style|textarea)>"),
    (r"!--", r"-->"), (r"\?", r"\?>"), (r"!\[CDATA\[", r"\]\]>"), (r"![A-Za-z]", r">")))
BLANK_LINE = re.compile(r"\A[ \t>]*\Z")


ORDERED = re.compile(r"([0-9]{1,9})[.)]")


def fenced(text, html=False, interrupting=False):
    """The lines of a Markdown text as [(what, line)]: `what` is "open" for the line that opens a code fence, "code" for a
    line inside one, else "text". With `html`, a line of an HTML block is "html", and no fence opens there. With
    `interrupting`, none opens after an ordered list mark other than 1 under a line that is not blank: there the mark may be
    paragraph text, since only a list that starts at 1 interrupts a paragraph."""
    out: list[tuple[str, str]] = []
    block = None         # what ends the HTML block that is open
    fence: tuple[str, int, int] | None = None      # the run that opened it, its quote depth, its list item's column
    listed = False       # a list may be open
    blank = True         # the line above is blank
    for line in text.split("\n"):
        empty = not line.strip(" \t")
        what = "text"
        if fence:
            run, depth, column = fence
            inner, quotes = unquoted(line, depth)
            wide = inner.expandtabs(4)
            left_item = column and wide.strip() and len(wide) - len(wide.lstrip(" ")) < column
            if quotes == depth and not left_item:
                what = "code"
                closing = re.fullmatch(r"( *)(`{3,}|~{3,})[ \t]*", inner)
                if closing and len(closing.group(1)) <= column + 3 and closing.group(2).startswith(run):
                    fence = None
            else:
                fence = None          # the quote or list item that holds it ended
        if html and what == "text":
            if block is None and (found := HTML_START.match(line)):
                block = next((closes for opens, closes in HTML_BLOCKS if opens.match(line, found.end())), BLANK_LINE)
            if block is not None:
                ends = block.search(line)
                if not (ends and block is BLANK_LINE):      # the blank line is not the block's
                    what = "html"
                if ends:
                    block = None
        if what == "text":
            opening = FENCE.match(line)
            if opening and interrupting and not blank and any(int(n) != 1 for n in ORDERED.findall(opening.group("prefix"))):
                opening = None
            if opening:
                depth, column = fence_place(opening.group("prefix"), listed)
                fence = (opening.group("run"), depth, column)
                what = "open"
        if what != "code":
            if LIST_MARK.match(line):
                listed = True
            elif blank and not empty and not line[0].isspace():
                listed = False
        blank = empty
        out.append((what, line))
    return out


HEADING = re.compile(r" {0,3}(#{1,6})(?=[ \t]|$)(.*)")
ITEM = re.compile(r"( *)(?:[-+*]|[0-9]{1,9}[.)])(?:[ \t]+|$)(.*)")
BOX = re.compile(r"\[[ xX]\](?:\s+|$)")
UNDERLINE = re.compile(r" {0,3}(=+|-+)[ \t]*")      # makes the paragraph above it a heading
RULE = re.compile(r" {0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})")


def unboxed(text):
    box = BOX.match(text)
    return text[box.end():] if box else text


def heading_title(heading):
    """The text of a `HEADING` match, without a closing run of `#`."""
    return re.sub(r"(?:^|[ \t])#+[ \t]*$", "", heading.group(2).strip()).strip()


def split_body(lines):
    """(brief, criteria) from `fenced` lines. Every block after a heading that starts with 'Acceptance criteria', up to
    the next heading of the same or a higher level, is criteria; a list item is one criterion with what is nested under
    it. The rest is the brief, as written. A block that holds only removed comments is no criterion and goes to the brief."""
    brief: list[str] = []
    criteria: list[str] = []
    block: list[str] = []          # the criterion being read
    kind = ""                      # what `block` is: "item", "paragraph", "code" or "" for none
    level = indent = 0             # of the criteria heading (0: outside criteria); of the list item's marker
    blank = False

    def add(text):
        # Only removed comments, such as a template's hint: nothing to judge, but the loss stays visible in the brief
        (criteria if text.replace(REMOVED, "").strip() else brief).append(text)

    def close():
        nonlocal kind
        text = " ".join(" ".join(block).split())
        if text:
            add(text)
        block.clear()
        kind = ""

    for what, line in lines:
        heading = HEADING.fullmatch(line) if what == "text" else None
        if heading:
            depth = len(heading.group(1))
            title = heading_title(heading)
            close()
            if is_criteria_heading(title.replace(REMOVED, "").lstrip("*_ ")):
                level = min(level, depth) if level else depth
            elif level and depth > level:
                if title:
                    add(title)
            else:
                level = 0
                brief.append(line)
            continue
        if not level:
            brief.append(line)
            continue
        if not line.strip():
            blank = True
            continue
        wide = line.expandtabs(4)       # a tab indents to the next multiple of four
        item = ITEM.fullmatch(wide) if what != "code" else None
        underline = UNDERLINE.fullmatch(wide) if what == "text" and kind == "paragraph" and not blank else None
        nested = kind == "item" and len(wide) - len(wide.lstrip(" ")) > indent
        if underline:
            if (1 if underline.group(1).startswith("=") else 2) <= level:
                brief.extend([*block, line])
                block.clear()
                level = 0
            close()
        elif what == "text" and RULE.fullmatch(wide):
            close()
        elif item and kind == "item" and len(item.group(1)) > indent:
            block.append(unboxed(item.group(2)))
        elif item:
            close()
            kind, indent = "item", len(item.group(1))
            block.append(unboxed(item.group(2)))
        elif (nested or (kind == "code" and what == "code")       # a blank line inside a fence does not end it
              or (not blank and kind in ("item", "paragraph") and what == "text")):
            block.append(line)
        else:
            close()
            kind = "paragraph" if what == "text" else "code"
            block.append(line)
        blank = False
    close()
    # Blank lines at either end go; a regular expression for this takes quadratic time on a body of many blank lines
    filled = [n for n, line in enumerate(brief) if line.strip()]
    return ("\n".join(brief[filled[0]:filled[-1] + 1]) if filled else ""), criteria


# An issue as a task

def unguard(text):
    """Without the zero-width space the adapter writes after an `@` so that nobody is notified (section 4)."""
    return text.replace("@\u200b", "@")


def unhide(text):
    """Without the zero-width space the adapter writes into `<!--` and into a definition's `]:`, so that what it wrote is
    shown and is neither a comment nor a definition."""
    return text.replace("<\u200b!--", "<!--").replace("]\u200b:", "]:")


def unboxable(criterion):
    """A criterion as it is written: one that begins like a task-list box gets a zero-width space before it, so that reading
    the body does not take it off as one."""
    return f"\u200b{criterion}" if BOX.match(criterion) else criterion


def reboxed(criterion):
    """Without the zero-width space `unboxable` wrote."""
    return criterion[1:] if criterion.startswith("\u200b") and BOX.match(criterion, 1) else criterion


def label_names(issue):
    return [label["name"] for label in issue.get("labels") or []]


def folded_labels(issue):
    """The label names to compare with: GitHub's label names differ by more than case."""
    return {name.casefold() for name in label_names(issue)}


def state_of(issue):
    """(the issue's state, its status labels when it has more than one of them, else [])."""
    if issue["state"] == "closed":
        reason = issue.get("state_reason")
        if reason not in CLOSED_AS:
            raise RuntimeError(f"issue #{issue['number']} is closed with the reason {reason!r}, which is not known")
        return CLOSED_AS[reason], []
    names = folded_labels(issue)
    marked = [state for state in STATES if state.label is not None and state.label.casefold() in names]
    if not marked:
        return BY_NAME["Todo"], []
    return marked[-1], [str(state.label) for state in marked] if len(marked) > 1 else []


TRUSTED_AUTHORS = ("OWNER", "MEMBER", "COLLABORATOR")          # not CONTRIBUTOR: an earlier commit gives no access


def to_task(issue, repo_url, private):
    number = issue["number"]
    state, several = state_of(issue)
    if several:
        note(f"issue #{number} has the status labels {', '.join(several)}: read as {state.name!r}")
    prefix = setting("SWYD_GITHUB_KIND_PREFIX", "kind:")
    kinds = sorted(name[len(prefix):] for name in label_names(issue) if name[:len(prefix)].casefold() == prefix.casefold())
    body, marker = pull_marker(unguard(issue.get("body") or "").replace("\r\n", "\n").replace("\r", "\n"))
    brief, criteria = split_body(fenced(without_comments(body)))
    parent, under = issue.get("parent_issue_url"), f"{repo_url}/issues/".lower()
    return {
        "ref": str(number),
        "key": f"GH-{number}",
        "title": unguard(issue["title"]),
        "url": issue["html_url"],
        "state": state.name,
        "category": state.category,
        "parent_ref": parent.rsplit("/", 1)[-1] if parent and parent.lower().startswith(under) else None,
        "kind": ",".join(kinds) or None,      # two or more kinds: a name no pipeline has
        "brief": unhide(brief),
        "criteria": [reboxed(unhide(criterion)) for criterion in criteria],
        # Section 2 G5: on a public repository the label does not count, since a template can label a stranger's issue
        "plan_approved": private and ready_label().casefold() in folded_labels(issue),
        "marker": marker,
        # automation.md section 3: a repository may have been public when a stranger opened the issue, so the author counts too
        "trusted": private and issue.get("author_association") in TRUSTED_AUTHORS,
    }


def ready_label():
    return setting("SWYD_GITHUB_READY_LABEL", "agent-ready")


# The repository and its issues

def repository(project):
    """(the API URL of the project's repository, whether it is private), after checking that it is that repository. Only an
    answer that says private counts as private."""
    repo = get_object(f"repos/{project}")
    if str(repo.get("full_name", "")).lower() != project.lower():
        raise Refused(f"{project}: GitHub answers for {repo.get('full_name')!r}; the repository was renamed or moved, so name the project that")
    private = repo.get("private") is True and repo.get("visibility", "private") == "private"
    return f"{API}repos/{project}", private


def check_home(issue, repo_url):
    """Refuse an issue of another repository, such as a transferred one."""
    if str(issue.get("repository_url", "")).lower() != repo_url.lower():
        raise Refused(f"issue #{issue.get('number')} is not in this repository: its repository is {issue.get('repository_url')!r}")


def is_pull_request(issue):
    return "pull_request" in issue


def one_issue(project, ref, repo_url):
    issue = get_object(f"repos/{project}/issues/{ref}")
    check_home(issue, repo_url)
    if is_pull_request(issue):
        raise Refused(f"#{ref} is a pull request, not an issue")
    return issue


def issues_of(page, repo_url):
    """The issues of one page of a list: pull requests dropped, each of this repository."""
    found = [entry for entry in page if not is_pull_request(entry)]
    for issue in found:
        check_home(issue, repo_url)
    return found


def list_tasks(project, categories, limit):
    """The tasks in `categories`; with `limit`, the newest by update time, reading no further than the page that has them."""
    repo_url, private = repository(project)
    chosen = {}       # by number: a list that changes between two pages, or between the two lists, can give an issue twice
    for closed in (False, True):
        wanted = [c for c in categories if (c in CLOSED) == closed]
        if not wanted:
            continue
        query = f"per_page=100&state={'closed' if closed else 'open'}"
        if closed or limit is not None:
            query += "&sort=updated&direction=desc"
        matched = set()
        for page in pages(f"repos/{project}/issues?{query}"):
            for issue in issues_of(page, repo_url):
                if state_of(issue)[0].category in wanted:
                    chosen[issue["number"]] = issue      # the later reading is the newer one
                    matched.add(issue["number"])
                else:
                    chosen.pop(issue["number"], None)    # it has left the categories asked for
            if limit is not None and len(matched) >= limit:
                break
    found = list(chosen.values())
    if limit is not None:
        found = sorted(found, key=lambda issue: (issue["updated_at"], issue["number"]), reverse=True)[:limit]
    return [to_task(issue, repo_url, private) for issue in found]


def projects():
    """The repositories with issues that the login can see, for the setup page."""
    names = [repo["full_name"] for page in pages("user/repos?per_page=100") for repo in page if repo.get("has_issues")]
    return [{"id": name, "name": name} for name in dict.fromkeys(names)]


def listed_states():
    return [{"name": state.name, "category": state.category} for state in STATES]


# Writing (section 4)

SPAN_RUN = re.compile(r"(`+)")


def in_code(line):
    """[(is code, piece)] of one line by its code spans, or None when a run of backticks has no partner on the line."""
    parts = SPAN_RUN.split(line)          # text and backtick runs in turn
    out: list[tuple[bool, str]] = []
    at = 0
    while at < len(parts):
        if at % 2 == 0:
            out.append((False, parts[at]))
            at += 1
            continue
        end = next((n for n in range(at + 2, len(parts), 2) if parts[n] == parts[at]), None)
        if end is None:
            return None
        out.append((True, "".join(parts[at:end + 1])))
        at = end + 1
    return out


AT = re.compile("@")
# An address GitHub makes a link of by itself. A zero-width space after an `@` in it would break the link. It ends at a
# `)`, `]` or `>` that it did not open, so that the text attached to the end of a link is not taken for a part of it.
URL_CHAR = r"[^\s<>`()\[\]]"
URL = re.compile(r"(?<![^\s*_~(<])(?:(?:https?://(?:[\w.~%!$&'*+,;=:-]*@)?|www\.)(?:(?:[\w-]+\.)+[\w-]+|localhost(?![\w.-]))"
                 rf"(?:[/?#:](?:{URL_CHAR}|\({URL_CHAR}*\)|\[{URL_CHAR}*\])*)?|mailto:[\w.+-]+@[\w-]+(?:\.[\w-]+)+)",
                 re.IGNORECASE)
# The text of a link may hold images and brackets two deep, but no link: the inner one would be the link, and what follows
# the outer text would be shown.
LINK_CHAR = r"[^\[\]\\]|\\."
IMAGE = rf"!\[(?:{LINK_CHAR})*\]\((?:[^()\\]|\\.|\([^()]*\))*\)"
INNER = rf"\[(?:{IMAGE}|{LINK_CHAR})*\](?![(\[])"
LINK_TEXT = rf"(?:{IMAGE}|{LINK_CHAR}|\[(?:{IMAGE}|{LINK_CHAR}|{INNER})*\](?![(\[]))*"
BRACKETED = re.compile(r"\[[^\[\]]*\]")        # in a link's text: one that a definition of the same label makes a link
# `to`: the destination of an inline link, `[text](to "title")`, and of a link reference definition, `[label]: to`. The
# inline one is matched as a lookahead, so that an image inside a link's text is found too.
INLINE_LINK = re.compile(rf"(?<!\\)(?=\[{LINK_TEXT}\]\([ \t]*(?P<to><[^<>]*>|(?:[^\s()<>\\]|\\.|\([^\s()<>\\]*\))+)"
                         r"""(?:[ \t]+(?:"[^"]*"|'[^']*'|\([^()]*\)))?[ \t]*\))""")
REFERENCE = re.compile(r" {0,3}\[(?!\^)(?!\s*\])(?:[^\[\]\\]|\\.)+\]:[ \t]*(?P<to><[^<>]*>|[^\s<>]+)"  # `[^1]:`: a footnote
                       r"""(?:[ \t]+(?:"[^"]*"|'[^']*'|\([^()]*\)))?[ \t]*""")


def folded(text):
    """`text` as link labels are compared: without regard to case or the amount of space."""
    return " ".join(text.split()).casefold()


def guarded(line, pieces, links, definition, whole=""):
    """`line` with a zero-width space after each `@` that may notify. `pieces`: its code spans as `in_code` gives them, or
    None when they are not sure. `links`: a link's destination is read here; `definition`: the `REFERENCE` match of a line
    that is one, else None. `whole`: the `folded` text the line is from, where a definition may make a link of brackets in
    a link's text. On a line with a `|` every `@` gets the space: GitHub splits a table's row into cells there before it
    reads code spans or links."""
    if "|" in line:
        return line.replace("@", "@\u200b")
    keep = bytearray(len(line))           # 1: an `@` here stays as it is
    masked = line if pieces is None else "".join("`" * len(piece) if code else piece for code, piece in pieces)
    spans = [found.span() for found in URL.finditer(masked)]
    if pieces is not None:
        at = 0
        for code, piece in pieces:
            if code:
                spans.append((at, at + len(piece)))
            at += len(piece)
    if links:
        for found in INLINE_LINK.finditer(masked):
            text = masked[found.start() + 1:found.start("to")]
            if not any(f"{folded(inner)}:" in whole for inner in BRACKETED.findall(text)):
                spans.append(found.span("to"))
        if definition:
            spans.append(definition.span("to"))
    for start, end in spans:
        keep[start:end] = b"\x01" * (end - start)
    return AT.sub(lambda found: "@" if keep[found.start()] else "@\u200b", line)


ANGLE = re.compile(r"(`+)|<(?=[A-Za-z!/?])|\]\(")          # a backtick run, or what may open a tag, an autolink or a destination


def backtick_in_angle(text):
    """Whether a backtick of a paragraph may stand inside an HTML tag, an autolink or a link's destination or title, where it
    opens no code span. Read from the left, as whichever starts first holds the other. When unsure, True."""
    at, last = 0, text.rfind("`")
    while found := ANGLE.search(text, at):
        at = found.end()
        if found[1]:          # skip the code span it opens, if it opens one
            closing = re.compile(rf"(?<!`){found[1]}(?!`)").search(text, at)
            at = closing.end() if closing else at
            continue
        end = text.find(")" if found[0] == "](" else ">", at)
        if end < 0:
            continue
        inside = text[found.start():end]
        # a quoted value left open, an HTML comment or the like may hold the `>` or `)` found, and so end further on
        cut_short = inside.count('"') % 2 or inside.count("'") % 2 or inside.startswith(("<!", "<?"))
        if "`" in inside or (last > end and cut_short):
            return True
        at = end + 1
    return False


def quiet(text):
    """Markdown with a zero-width space after each `@` outside code spans, fences, addresses and link destinations, so that
    GitHub notifies nobody. A span may run over lines, and which backticks pair is then not decided here: in a paragraph with
    a backtick that has no partner on its own line, with an escaped one, or with one that may stand in a tag or an address
    (`backtick_in_angle`), every `@` outside an address gets the space. A line with a `|` gets it after every `@`
    (`guarded`). In what may be an HTML block no code and no link is read. A line is left as code only when it is code in
    every reading of `fenced`: with and without the HTML blocks, and with and without the fences an ordered list mark may
    not open."""
    # `fenced` reads "\n" line ends only: a "\r" left on a closing fence would keep it open, and the `@` after it would notify
    text = unguard(text).replace("\r\n", "\n").replace("\r", "\n")
    whole = folded(text)
    out: list[str] = []
    paragraph: list[str] = []

    def flush():
        lines = [in_code(line) for line in paragraph]
        sure = None not in lines and not any("\\`" in line for line in paragraph) and not backtick_in_angle("\n".join(paragraph))
        defining = True          # a definition cannot interrupt a paragraph, so only lines that open this one are definitions
        for line, pieces in zip(paragraph, lines):
            definition = REFERENCE.fullmatch(line) if defining else None
            defining = definition is not None or HEADING.fullmatch(line) is not None      # a heading ends where its line does
            out.append(guarded(line, pieces if sure else None, sure, definition, whole))
        paragraph.clear()

    readings = [fenced(text, html, interrupting) for html in (False, True) for interrupting in (False, True)]
    for read in zip(*readings):
        line, seen = read[0][1], {what for what, _ in read}
        if seen == {"text"} and line.strip():
            paragraph.append(line)
        else:
            flush()
            out.append(line if seen <= {"open", "code"} else guarded(line, None, False, None))
    flush()
    return "\n".join(out)


def one_line(title):
    """An issue title as it is written: on one line, and notifying nobody."""
    return unguard(" ".join(title.split())).replace("@", "@\u200b")


def undefined(body):
    """`body` with a zero-width space between `]` and `:` of each link reference definition to `#`, so that it is shown. One
    definition may stand inside another's title and matches only once the outer one is broken, hence the loop."""
    def broken(found):
        at = found.start("close") + 1 - found.start()
        return f"{found[0][:at]}\u200b{found[0][at:]}"
    count = 1
    while count:
        body, count = DEFINITION.subn(broken, body)
    return body


def longest(size, build):
    """`build(n)` for the largest `n` up to `size` whose text is no longer than `BODY_LIMIT`."""
    low, high = 0, size
    while low < high:
        middle = (low + high + 1) // 2
        if len(build(middle)) <= BODY_LIMIT:
            low = middle
        else:
            high = middle - 1
    return build(low)


def closed(text):
    """`text` with the code fence it leaves open closed, so that what follows it is not read as code."""
    if fenced(f"{text}\n\n## end")[-1][0] != "code":
        return text
    opened = [line for what, line in fenced(text) if what == "open"][-1]
    opening = FENCE.match(opened)
    assert opening          # `fenced` calls a line "open" only when this matches it
    return text + "\n" + opening.group("run")


def comment_body(text):
    """A comment as it is written: notifying nobody, and with its middle cut out when GitHub would refuse its length, so that
    its end, where the errors and warnings are, stays. The note of the cut comes first."""
    whole = quiet(text)
    if len(whole) <= BODY_LIMIT:
        return whole
    note(f"a comment of {len(whole)} characters is shortened to {BODY_LIMIT}")

    def shortened(size):
        head = size // 2
        # no fence or HTML comment that the first part leaves open may take in the end
        start = closed(text[:head].replace("<!--", "<\u200b!--"))
        # the parts are joined before they are quieted: a cut can leave a code span or a fence open, and its `@` would notify
        return f"{SHORTENED}\n\n" + quiet(f"{start}\n\n{LEFT_OUT}\n\n{text[len(text) - (size - head):]}")

    return longest(min(len(text), BODY_LIMIT), shortened)


def child_body(brief, criteria, marker):
    """The body of a child (`written_body`). One that GitHub would refuse for its length is shortened and says so: the end of
    the brief goes first, then the end of the criteria; the marker stays."""
    listed = [" ".join(criterion.split()) for criterion in scrubbed_criteria(criteria)]
    whole = written_body(brief, listed, marker)
    if len(whole) <= BODY_LIMIT:
        return whole
    note(f"an issue body of {len(whole)} characters is shortened to {BODY_LIMIT}")
    total = sum(map(len, listed))

    def shortened(size):
        left, kept = size, []
        for criterion in listed:
            if left <= 0:
                break
            kept.append(criterion[:left])
            left -= len(criterion)
        return written_body(brief[:max(0, size - total)], kept, marker, cut=True)

    return longest(min(total + len(brief), BODY_LIMIT), shortened)


def written_body(brief, listed, marker, cut=False):
    """The brief, the criteria as a list under their heading, and the marker as the last line. The brief and criteria are
    read back from it as they were given, so what the brief holds cannot take the criteria away: a criteria heading of its own
    is escaped, a fence it leaves open is closed, `<!--` opens no comment and a link reference definition to `#` is none.
    `cut`: they were shortened, which a line after the brief says."""
    lines = []
    for what, line in fenced(scrub(brief)):
        heading = HEADING.fullmatch(line) if what == "text" else None
        if heading and is_criteria_heading(heading_title(heading).lstrip("*_ ")):
            line = "\\" + line.lstrip(" ")
        lines.append(line)
    text = closed("\n".join(lines).strip("\n"))
    parts = [text] if text else []
    if cut:
        parts.append(SHORTENED)
    if listed:
        parts.append("## Acceptance criteria\n\n" + "\n".join(f"{n}. {unboxable(criterion)}" for n, criterion in enumerate(listed, 1)))
    body = undefined(quiet("\n\n".join(parts)).replace("<!--", "<\u200b!--"))
    return "\n\n".join([*([body] if body else []), *([f"<!-- {marker} -->"] if marker else [])])


def label_path(project, name):
    return f"repos/{project}/labels/{urllib.parse.quote(name, safe=':')}"


def find_label(project, name):
    """The repository's label of that name as GitHub writes it, or None."""
    label, _ = call(label_path(project, name), missing_ok=True)
    return label["name"] if label else None


def add_label(project, ref, name):
    """Add one label to an issue, creating it in the repository first when it is not there: a new one has neither the ready
    label nor the `status:` labels."""
    if find_label(project, name) is None:
        try:
            call(f"repos/{project}/labels", "POST", {"name": name, "color": LABEL_COLOR})
        except RuntimeError as err:
            if find_label(project, name) is None:
                raise
            # another process made it between the two calls
            note(f"the label {name!r} is there although creating it failed: {err}")
    call(f"repos/{project}/issues/{ref}/labels", "POST", {"labels": [name]})


def remove_label(project, ref, name):
    """Take off a label the issue has; a 404 says it is gone already."""
    call(f"repos/{project}/issues/{ref}/labels/{urllib.parse.quote(name, safe=':')}", "DELETE", missing_ok=True)


def set_state(project, ref, state, repo_url):
    """The issue in `state` (section 3). A closed `state` reaches this only with `allow_closed`; nothing here reopens."""
    issue = one_issue(project, ref, repo_url)
    if issue["state"] == "closed":
        if state.closed_as is None:
            raise Refused(f"set_state: #{ref} is closed, and {state.name!r} would reopen it")
        raise Refused(f"set_state: #{ref} is already closed")
    keep = state.label.casefold() if state.label is not None else None
    if state.closed_as is not None:
        check_home(get_object(f"repos/{project}/issues/{ref}", "PATCH", {"state": "closed", "state_reason": state.closed_as}), repo_url)
    elif state.label is not None and keep not in folded_labels(issue):
        add_label(project, ref, state.label)
    for name in label_names(issue):
        if name.casefold() in STATUS_LABELS and name.casefold() != keep:
            try:
                remove_label(project, ref, name)
            except RuntimeError as err:
                if state.closed_as is None:
                    raise
                # the issue is closed, which is the state asked for; a closed issue's status labels are not read
                note(f"issue #{ref} is closed, but its label {name!r} stays: {err}")


def mark_ready(project, ref, ready, repo_url):
    """Add or remove the ready label (workflow.md 5F.1), one label and not the list, so another's edit is kept."""
    name = ready_label()
    had = [label for label in label_names(one_issue(project, ref, repo_url)) if label.casefold() == name.casefold()]
    if ready and not had:
        add_label(project, ref, name)
    elif not ready:
        for label in had:
            remove_label(project, ref, label)


def create_child(req, repo_url):
    """A sub-issue of `parent_ref`, made in one call with its parent, with the kind's label and not the ready label (workflow.md
    5F.2). The `create` op makes an issue with no parent. {ref, key, url}."""
    project, op = req["project"], req["op"]
    parent = {"parent_issue_id": one_issue(project, req["parent_ref"], repo_url)["id"]} if op == "create_child" else {}
    labels = []
    if req["kind"] is not None:
        prefix = setting("SWYD_GITHUB_KIND_PREFIX", "kind:")
        name = prefix + req["kind"]
        found = find_label(project, name)
        again = "approve again" if op == "create_child" else "propose it again"
        if found is None:       # a task without its kind's label would run as the default kind: not created
            raise Refused(f"{op}: {project} has no label named {name!r}: create it on GitHub, then {again}")
        # GitHub finds a label whatever its case, but the kind is read as the label writes it, and a pipeline's name is exact
        if found[len(prefix):] != req["kind"]:
            raise Refused(f"{op}: the label {found!r} of {project} differs in case from the kind {req['kind']!r}: rename "
                          f"it to {name!r} on GitHub, then {again}")
        labels = [found]
    made = get_object(f"repos/{project}/issues", "POST", {
        "title": one_line(req["title"]), "body": child_body(req["brief"], req["criteria"], req["marker"]),
        **parent, "labels": labels})
    check_home(made, repo_url)
    number = made["number"]
    if labels and labels[0].casefold() not in folded_labels(made):
        raise RuntimeError(f"{op}: #{number} was made without the label {labels[0]!r}: GitHub drops labels for a login "
                           "without push access")
    return {"ref": str(number), "key": f"GH-{number}", "url": made["html_url"]}


def update_child(req, repo_url):
    """New title, brief and criteria for an issue that carries a marker (one `create_child` made); the marker is kept."""
    issue = one_issue(req["project"], req["ref"], repo_url)
    marker = pull_marker((issue.get("body") or "").replace("\r\n", "\n").replace("\r", "\n"))[1]
    if not marker:
        raise Refused("update_child: that issue was not made by Switchyard")
    check_home(get_object(f"repos/{req['project']}/issues/{req['ref']}", "PATCH", {
        "title": one_line(req["title"]), "body": child_body(req["brief"], req["criteria"], marker)}), repo_url)
    return {}


def update(req, repo_url):
    """New title, or body, for any issue (assistant.md 3.5). The body is written as a child's is, so what reading leaves out of the
    old one, such as its HTML comments, is lost; the marker is kept."""
    issue = one_issue(req["project"], req["ref"], repo_url)
    changed = {}
    if "title" in req:
        changed["title"] = one_line(req["title"])
    if "brief" in req:
        marker = pull_marker((issue.get("body") or "").replace("\r\n", "\n").replace("\r", "\n"))[1]
        changed["body"] = child_body(req["brief"], req["criteria"], marker)
    check_home(get_object(f"repos/{req['project']}/issues/{req['ref']}", "PATCH", changed), repo_url)
    return {}


def check_write(op, req):
    """Refuse a write request whose fields are wrong, before any call."""
    if op == "comment" and not isinstance(req.get("body"), str):
        raise Refused("comment: body must be a string")
    if op == "comment" and not isinstance(req.get("public_body", ""), str):
        raise Refused("comment: public_body must be a string")
    if op == "mark_ready" and not isinstance(req.get("ready"), bool):
        raise Refused("mark_ready: ready must be true or false")
    if op in ("create_child", "update_child", "create", "update"):
        problem = update_problem(req) if op == "update" else fields_problem(req)
        if problem:
            raise Refused(problem)
    if op == "set_state":
        name = req.get("state")
        if not isinstance(name, str) or name not in BY_NAME:
            raise Refused(f"set_state: {name!r} is not a state of this project")
        if BY_NAME[name].closed_as is not None and req.get("allow_closed") is not True:
            raise Refused(f"set_state: {name!r} is a {BY_NAME[name].category} state; Switchyard never closes a task")


def write(op, req, repo_url, private):
    project, ref = req["project"], req.get("ref")
    if op in ("create_child", "create"):
        return create_child(req, repo_url)
    if op == "update_child":
        return update_child(req, repo_url)
    if op == "update":
        return update(req, repo_url)
    if op == "set_state":
        set_state(project, ref, BY_NAME[req["state"]], repo_url)
    elif op == "mark_ready":
        mark_ready(project, ref, req["ready"], repo_url)
    else:
        one_issue(project, ref, repo_url)          # not a pull request, and not moved
        # only a repository that is known to be private gets the whole text when the request has a shorter one
        body = req["body"] if private else req.get("public_body", req["body"])
        call(f"repos/{project}/issues/{ref}/comments", "POST", {"body": comment_body(body)})
    return {}


def handle(req):
    if not isinstance(req, dict):
        raise Refused("request must be a JSON object")
    op = req.get("op")
    if op not in READS and op not in WRITES:
        raise Refused(f"unknown op {op!r}")
    if op == "projects":
        return {"projects": projects()}
    categories, limit = req.get("categories"), req.get("limit")
    if op == "list":
        if not isinstance(categories, list) or not categories or any(c not in CATEGORIES for c in categories):
            raise Refused(f"list: categories must be a non-empty list of {CATEGORIES}, not {categories!r}")
        if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or limit < 1):
            raise Refused(f"list: limit must be a positive integer, not {limit!r}")
    project, ref = req.get("project"), req.get("ref")     # both checked before either reaches a URL path
    if not isinstance(project, str) or not PROJECT.fullmatch(project):
        raise Refused(f"project must be a repository as owner/name, not {project!r}")
    named = "parent_ref" if op == "create_child" else "ref"      # the issue the request is about
    if op not in ("states", "list", "create") and (not isinstance(req.get(named), str) or not REF.fullmatch(req[named])):
        raise Refused(f"{named} must be an issue number, not {req.get(named)!r}")
    if op in WRITES:
        check_write(op, req)
    if op == "list":
        return {"tasks": list_tasks(project, categories, limit), "states": listed_states()}
    repo_url, private = repository(project)
    if op == "states":
        return {"states": listed_states()}
    if op in WRITES:
        return write(op, req, repo_url, private)
    issue = one_issue(project, ref, repo_url)
    if op == "fetch":
        return to_task(issue, repo_url, private)
    children = pages(f"repos/{project}/issues/{ref}/sub_issues?per_page=100")
    return {"tasks": [to_task(child, repo_url, private) for page in children for child in issues_of(page, repo_url)]}


def main():
    try:
        print(json.dumps(handle(json.load(sys.stdin))))
    except Refused as err:
        print(f"github adapter: refused: {err}", file=sys.stderr)
        return 2
    except (RuntimeError, KeyError, ValueError, TypeError, AttributeError) as err:
        print(f"github adapter: failed: {err!r}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
