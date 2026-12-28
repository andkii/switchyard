"""Switchyard tracker adapter for GitHub Issues, through `gh api`. Design: docs/designs/github-tracker.md.

Reads one JSON request on stdin, writes one JSON response on stdout. Exit 1 on failure, 2 on a refused request; the
reason goes to stderr. `gh` holds the login: the adapter reads no credential.

Ops: `states`, `list` (by state category), `fetch`, `list_children`, `projects`. The write ops (`comment`, `set_state`,
`mark_ready`, `create_child`, `update_child`) are not built yet and are refused.

Environment (optional, defaults in brackets): SWYD_GITHUB_READY_LABEL [agent-ready], SWYD_GITHUB_KIND_PREFIX [kind:].

The request's `project` is `owner/name` and its `ref` an issue number. A public repository is refused (section 6). A task
with two or more kind labels gets `kind` = the names joined by ",", which names no pipeline, so Switchyard refuses it.
"""
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass

from .common import MARKER, is_criteria_heading

CATEGORIES = ("backlog", "unstarted", "started", "completed", "cancelled")
CLOSED = ("completed", "cancelled")
READS = ("states", "list", "fetch", "list_children", "projects")
WRITES = ("comment", "set_state", "mark_ready", "create_child", "update_child")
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


def get(path):
    """One GET through `gh api`: (the JSON body, the headers). `path` is relative to the API root, or a whole URL under it.
    Nothing is retried."""
    env = {**os.environ, "NO_COLOR": "1", "CLICOLOR_FORCE": "0"}      # the headers are parsed, so no colour codes
    env.pop("GH_FORCE_TTY", None)
    try:
        proc = subprocess.run(["gh", "api", "-i", "--hostname", "github.com", path], capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=TIMEOUT, env=env)
    except (OSError, subprocess.TimeoutExpired) as err:
        raise RuntimeError(f"gh api {path}: {err}") from None
    status, headers, body = response(proc.stdout)
    if proc.returncode != 0:
        wait = headers.get("retry-after")
        retry = f" (HTTP {status}, retry-after {wait})" if status in (403, 429) and wait else ""
        raise RuntimeError(f"gh api {path}: exit {proc.returncode}: {proc.stderr.decode('utf-8', 'replace').strip()[-200:]}{retry}")
    if status is None:
        raise RuntimeError(f"gh api {path}: the output has no response headers")
    return json.loads(body), headers


def get_object(path):
    body, _ = get(path)
    if not isinstance(body, dict):
        raise RuntimeError(f"gh api {path}: the answer is not an object")
    return body


def pages(path):
    """The entries of a paged list, one page (one `gh` call) at a time, following the `Link` header's rel="next"."""
    while path:
        body, headers = get(path)
        if not isinstance(body, list):
            raise RuntimeError(f"gh api {path}: the answer is not a list")
        yield body
        following = NEXT_PAGE.search(headers.get("link", ""))
        path = following.group(1) if following else None
        if path and not path.startswith(API):
            raise RuntimeError(f"the next page is not under {API}: {path}")


# The body of an issue: what a reader of the rendered issue sees, then brief and criteria (section 4.1)

MARKER_LINE = re.compile(rf"(?:\A|\n)[ \t]{{0,3}}<!--[ \t]*({MARKER.pattern})[ \t]*-->\s*\Z")
# A code fence, also one that opens inside a quote or a list item. Each repetition starts with a character that is not a
# space, so a prefix matches in one way only: an issue body cannot make the match backtrack for long.
FENCE = re.compile(r"(?P<prefix> {0,3}(?:>[ ]{0,4}|(?:[-+*]|[0-9]{1,9}[.)])[ ]{1,4})*)(?P<run>`{3,}(?=[^`]*$)|~{3,})")
INLINE = re.compile(r"\\[\\`<]|`+|<!--")     # an escaped character, the start of a code span, the start of a comment
CONTAINERS = re.compile(r"(?:\s*(?:>|(?:[-+*]|[0-9]{1,9}[.)])(?=\s)))*\s*")    # quote and list markers only
LIST_MARK = re.compile(r"[ \t>]*(?:[-+*]|[0-9]{1,9}[.)])(?:[ \t]|$)")          # a line that may open a list item
LATE_NUMBER = re.compile(r" {0,3}(?!1[.)])[0-9]")     # an ordered item that does not interrupt a paragraph
RAW_HTML = re.compile(r"<(?:[A-Za-z/?]|!(?!--))")    # anything that may be HTML other than a comment
BLANK_LINE = re.compile(r"\n[ \t]*\n")
QUOTE = re.compile(r" {0,3}> ?")


def pull_marker(body):
    """(the body without its marker, the marker or None): Switchyard writes the marker as the body's last line."""
    found = MARKER_LINE.search(body)
    return (body[:found.start()], found.group(1)) if found else (body, None)


def line_end(text, pos):
    end = text.find("\n", pos)
    return len(text) if end < 0 else end


def comment_end(text, start, block):
    """Where the HTML comment that starts at `start` ends; None when it is not a comment. One that starts a line (`block`)
    and is never closed hides the rest of the text; inside a line it needs its end in the same paragraph."""
    after = start + len("<!--")
    for short in (">", "->"):
        if text.startswith(short, after):
            return after + len(short)
    close = text.find("-->", after)
    if close >= 0 and (block or not BLANK_LINE.search(text, start, close)):
        return close + len("-->")
    return len(text) if block else None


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
    """(quote depth, list item's column, whether both are certain) of a fence that opens after `prefix`; `listed`: a list
    may be open above it."""
    depth = prefix.count(">")
    after = prefix.rsplit(">", 1)[-1]
    if depth:
        after = after.removeprefix(" ")
    certain = not (depth and listed)
    if after.strip():                      # the list marker is on this line
        return depth, len(after), certain
    if listed and len(after) >= 2:         # the text of a list item above, or a fence of its own
        return depth, len(after), False
    return depth, 0, certain


def readable(text):
    """The lines of a Markdown text without its HTML comments, as [(what, line)]: `what` is "open" for the line that opens
    a code fence, "code" for a line inside one, else "text". A comment inside a fence or a code span is shown to a reader
    and is kept, but only where it is certainly code: where unsure, text is removed rather than kept."""
    out: list[tuple[str, str]] = []
    fence: tuple[str, int, int] | None = None      # the run that opened it, its quote depth, its list item's column
    pos = 0
    sure = True          # False once the text can be read in more than one way: from there on no comment is kept
    listed = False       # a list may be open
    blank = True         # the line above is blank
    dangling = False     # a backtick run of this paragraph has no end yet: a code span may run over the lines below
    while pos <= len(text):
        end = line_end(text, pos)
        line = text[pos:end]
        empty = not line.strip(" \t")
        if empty:
            dangling = False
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
        if what == "text":
            opening = FENCE.match(line)
            if opening:
                prefix = opening.group("prefix")
                depth, column, certain = fence_place(prefix, listed)
                sure = sure and certain and (blank or listed or not LATE_NUMBER.match(prefix))
                fence = (opening.group("run"), depth, column)
                what, dangling = "open", False
        if what != "code":
            if LIST_MARK.match(line):
                listed = True
            elif blank and not empty and not line[0].isspace():
                listed = False
        blank = empty
        if what != "text" and sure:
            out.append((what, line))
            pos = end + 1
            continue
        sure = sure and not RAW_HTML.search(line)     # GitHub reads backticks and fences in raw HTML as text
        kept, i = "", pos
        raw = False          # what follows a comment that starts a line is HTML, not Markdown
        while True:
            token = INLINE.search(text, i, end)
            if not token:
                kept += text[i:end]
                break
            kept += text[i:token.start()]
            i = token.end()
            found = token.group()
            if found == "<!--":
                # Indented four spaces outside a list, it is code or the next line of a paragraph: it starts no block
                indented = sure and not listed and kept.expandtabs(4).startswith("    ")
                starts = not indented and bool(CONTAINERS.fullmatch(kept))
                close = comment_end(text, token.start(), starts)
                if close is None:
                    kept += found
                    continue
                i = close
                raw = raw or starts
                if close > end:       # what follows the comment joins this line
                    passed = text[end:close]
                    if not starts and ("```" in passed or "~~~" in passed):
                        sure = False          # the fence ends the paragraph, so this was no comment
                    if fence and re.search(rf"\n[ >]*{re.escape(fence[0])}", passed):
                        fence = None
                    end = line_end(text, close)
                    sure = sure and not RAW_HTML.search(text, close, end)
            elif found.startswith("`"):
                closing = None
                if sure and not raw and not dangling and "|" not in line:     # `|` may split the line into table cells
                    closing = re.compile(rf"(?<!`){found}(?!`)").search(text, i, end)
                if closing:
                    i = closing.end()
                else:
                    dangling = True
                kept += text[token.start():i]
            elif raw or not sure:     # HTML has no backslash escapes
                kept += found[0]
                i = token.start() + 1
            else:
                kept += found
        out.append((what, kept))
        pos = end + 1
    return out


HEADING = re.compile(r" {0,3}(#{1,6})(?=[ \t]|$)(.*)")
ITEM = re.compile(r"( *)(?:[-+*]|[0-9]{1,9}[.)])(?:[ \t]+|$)(.*)")
BOX = re.compile(r"\[[ xX]\](?:\s+|$)")
UNDERLINE = re.compile(r" {0,3}(=+|-+)[ \t]*")      # makes the paragraph above it a heading
RULE = re.compile(r" {0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})")


def unboxed(text):
    box = BOX.match(text)
    return text[box.end():] if box else text


def split_body(lines):
    """(brief, criteria) from `readable` lines. Every block after a heading that starts with 'Acceptance criteria', up to
    the next heading of the same or a higher level, is criteria; a list item is one criterion with what is nested under
    it. The rest is the brief, as written."""
    brief: list[str] = []
    criteria: list[str] = []
    block: list[str] = []          # the criterion being read
    kind = ""                      # what `block` is: "item", "paragraph", "code" or "" for none
    level = indent = 0             # of the criteria heading (0: outside criteria); of the list item's marker
    blank = False

    def close():
        nonlocal kind
        text = " ".join(" ".join(block).split())
        if text:
            criteria.append(text)
        block.clear()
        kind = ""

    for what, line in lines:
        heading = HEADING.fullmatch(line) if what == "text" else None
        if heading:
            depth = len(heading.group(1))
            title = re.sub(r"(?:^|[ \t])#+[ \t]*$", "", heading.group(2).strip()).strip()
            close()
            if is_criteria_heading(title.lstrip("*_ ")):
                level = min(level, depth) if level else depth
            elif level and depth > level:
                if title:
                    criteria.append(title)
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
        item = ITEM.fullmatch(line) if what != "code" else None
        underline = UNDERLINE.fullmatch(line) if what == "text" and kind == "paragraph" and not blank else None
        nested = kind == "item" and len(line) - len(line.lstrip(" ")) > indent
        if underline:
            if (1 if underline.group(1).startswith("=") else 2) <= level:
                brief.extend([*block, line])
                block.clear()
                level = 0
            close()
        elif what == "text" and RULE.fullmatch(line):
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


def label_names(issue):
    return [label["name"] for label in issue.get("labels") or []]


def state_of(issue):
    """(the issue's state, its status labels when it has more than one of them, else [])."""
    if issue["state"] == "closed":
        reason = issue.get("state_reason")
        if reason not in CLOSED_AS:
            raise RuntimeError(f"issue #{issue['number']} is closed with the reason {reason!r}, which is not known")
        return CLOSED_AS[reason], []
    names = label_names(issue)
    marked = [state for state in STATES if state.label in names and state.label is not None]
    if not marked:
        return BY_NAME["Todo"], []
    return marked[-1], [str(state.label) for state in marked] if len(marked) > 1 else []


def to_task(issue, repo_url):
    number = issue["number"]
    state, several = state_of(issue)
    if several:
        note(f"issue #{number} has the status labels {', '.join(several)}: read as {state.name!r}")
    names = label_names(issue)
    prefix = setting("SWYD_GITHUB_KIND_PREFIX", "kind:")
    kinds = sorted(name[len(prefix):] for name in names if name.startswith(prefix))
    body, marker = pull_marker(unguard(issue.get("body") or "").replace("\r\n", "\n").replace("\r", "\n"))
    brief, criteria = split_body(readable(body))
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
        "brief": brief,
        "criteria": criteria,
        # Section 2 G5: on a public repository the label must not count. One is refused (`repository`), so it counts here;
        # whoever lifts that refusal (SWYD-98) makes this depend on the repository being private.
        "plan_approved": setting("SWYD_GITHUB_READY_LABEL", "agent-ready") in names,
        "marker": marker,
    }


# The repository and its issues

def repository(project):
    """The API URL of the project's repository, after checking that it is that repository and is not public."""
    repo = get_object(f"repos/{project}")
    if str(repo.get("full_name", "")).lower() != project.lower():
        raise Refused(f"{project}: GitHub answers for {repo.get('full_name')!r}; the repository was renamed or moved, so name the project that")
    if repo.get("private") is not True:
        raise Refused(f"{project} is a public repository: anyone can open an issue there, and its author can change the text after "
                      "it is approved. Switchyard uses a private repository only, until an approval lapses when the text changes (SWYD-98)")
    return f"{API}repos/{project}"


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
    repo_url = repository(project)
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
    return [to_task(issue, repo_url) for issue in found]


def projects():
    """The repositories with issues that the login can see, for the setup page."""
    names = [repo["full_name"] for page in pages("user/repos?per_page=100") for repo in page if repo.get("has_issues")]
    return [{"id": name, "name": name} for name in dict.fromkeys(names)]


def listed_states():
    return [{"name": state.name, "category": state.category} for state in STATES]


def handle(req):
    if not isinstance(req, dict):
        raise Refused("request must be a JSON object")
    op = req.get("op")
    if op in WRITES:
        raise Refused(f"{op}: the GitHub adapter does not write yet")
    if op not in READS:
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
    if op in ("fetch", "list_children") and (not isinstance(ref, str) or not REF.fullmatch(ref)):
        raise Refused(f"ref must be an issue number, not {ref!r}")
    if op == "list":
        return {"tasks": list_tasks(project, categories, limit), "states": listed_states()}
    repo_url = repository(project)
    if op == "states":
        return {"states": listed_states()}
    issue = one_issue(project, ref, repo_url)
    if op == "fetch":
        return to_task(issue, repo_url)
    children = pages(f"repos/{project}/issues/{ref}/sub_issues?per_page=100")
    return {"tasks": [to_task(child, repo_url) for page in children for child in issues_of(page, repo_url)]}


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
