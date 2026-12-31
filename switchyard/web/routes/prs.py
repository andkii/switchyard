"""One pull request of a configured project, read from the git host: its diff, checks and review text (docs/designs/assistant.md
section 3.5). Nothing is written there. The text is written by others, and each answer is bounded and has `cut`: true when any of it
was left out.

A mixin of `Handler` (`web/__init__.py`): its methods use the same `self` (request, server, send_json).
"""
import re
import time

from ...integrations import githost
from .base import RouteBase

NUMBER = re.compile(r"[1-9][0-9]{0,9}")     # and nothing else reaches `gh`, which also takes a branch or any repository's URL
DIFF_LIMIT = 40000          # characters of a diff
CHECKS_LIMIT = 100          # checks in one answer
NAME_LIMIT = 200            # characters of a check's name
URL_LIMIT = 500             # and of its address, or of the path a comment on a line is on
READ_SECONDS = 50           # for all the `gh` calls of one answer: less than the MCP client waits (`mcp.TIMEOUT_S`), so it hears why
BODY_LIMIT = 8000           # characters of one review or comment
LIST_LIMIT = 15000          # and of each list of them, with what names them
ENTRY_COST = 100            # what an entry counts for besides its text, so that empty ones are bounded too
FIRST_SHOWN = {"failing": 0, "pending": 1, "passing": 2}


def latest_checks(rollup):
    """The rollup without the entries a later one replaced: a re-run job keeps its run, so it is told from the old attempt by when it
    started. Two runs of one name stay both (`gh pr checks` also keys on the event, which `--json` does not give), so that a failing
    one is never hidden behind another run's success."""
    latest = {}
    for entry in sorted(rollup, key=lambda e: e.get("startedAt") or ""):
        url = entry.get("detailsUrl") or ""
        key = ("status", entry["context"]) if entry.get("context") else (
            "check", entry.get("name"), entry.get("workflowName"), url.partition("/job/")[0])
        latest[key] = entry
    return list(latest.values())


def check_list(rollup):
    """(checks, cut): the entries of a statusCheckRollup, failing first, so that a cut keeps them."""
    entries = sorted(githost.check_entries(rollup), key=lambda e: FIRST_SHOWN[e["state"]])
    shown = [{"name": e["name"][:NAME_LIMIT], "state": e["state"], "url": e["url"][:URL_LIMIT]} for e in entries[:CHECKS_LIMIT]]
    return shown, len(entries) > CHECKS_LIMIT or shown != entries


def newest(entries):
    """(entries, cut): the newest of them (by `at`) that fit in LIST_LIMIT, oldest first, each `body` cut at BODY_LIMIT and each
    `path` at URL_LIMIT."""
    kept, used, cut = [], 0, False
    for entry in reversed(sorted(entries, key=lambda e: e["at"])):
        short = dict(entry, body=entry["body"][:BODY_LIMIT])
        if "path" in entry:
            short["path"] = entry["path"][:URL_LIMIT]
        used += len(short["body"]) + len(short.get("path", "")) + ENTRY_COST
        if used > LIST_LIMIT:
            return kept[::-1], True
        cut = cut or short != entry
        kept.append(short)
    return kept[::-1], cut


def entry_of(item, at, **more):
    author = item.get("author") or item.get("user") or {}
    return {"author": author.get("login") or "", "at": item.get(at) or "", **more, "body": item.get("body") or ""}


class PullRequestRoutes(RouteBase):
    def show_pr(self, project_id, number, what):
        """GET /api/prs/<project>/<number>/diff, /checks and /reviews."""
        project = next((p for p in self.server.collector.config.projects if p.id == project_id), None)
        if project is None:
            return self.send_json(404, {"error": f"unknown project {project_id!r}"})
        if not NUMBER.fullmatch(number):
            return self.send_json(400, {"error": "a pull request is named by its number"})
        command = self.server.runner.gh if self.server.runner is not None else "gh"
        read = {"diff": self.read_pr_diff, "checks": self.read_pr_checks, "reviews": self.read_pr_reviews}[what]
        try:
            answer = read(project.repo, int(number), command)
        except githost.GitHostError as err:
            self.log_message("pull request %s/%s %s: %s", project_id, number, what, err)
            return self.send_json(502, {"error": str(err)})
        return self.send_json(200, {"project": project_id, "number": int(number), **answer})

    def read_pr_diff(self, repo, number, command):
        text = githost.pr_diff(repo, number, command=command, timeout=READ_SECONDS)
        return {"diff": text[:DIFF_LIMIT], "chars": len(text), "cut": len(text) > DIFF_LIMIT}

    def read_pr_checks(self, repo, number, command):
        view = githost.pr_view(repo, number, command=command, fields="url,state,headRefOid,statusCheckRollup", timeout=READ_SECONDS)
        rollup = latest_checks(view.get("statusCheckRollup") or [])
        checks, cut = check_list(rollup)
        return {"url": view.get("url"), "state": view.get("state"), "head": view.get("headRefOid"),
                "summary": githost.checks_summary(rollup), "total": len(rollup), "checks": checks, "cut": cut}

    def read_pr_reviews(self, repo, number, command):
        deadline = time.monotonic() + READ_SECONDS
        view = githost.pr_view(repo, number, command=command, fields="url,state,reviewDecision,reviews,comments", timeout=READ_SECONDS)
        line_comments = githost.pr_line_comments(repo, view.get("url"), command=command, timeout=deadline - time.monotonic())
        lists = {"reviews": [entry_of(r, "submittedAt", state=r.get("state") or "") for r in view.get("reviews") or []],
                 "comments": [entry_of(c, "createdAt") for c in view.get("comments") or []],
                 "line_comments": [entry_of(c, "created_at", path=c.get("path") or "", line=c.get("line") or c.get("original_line"),
                                            outdated=not c.get("line"))       # then `line` is of an earlier diff
                                   for c in line_comments]}
        # What was hidden on the host (as spam, say) is not passed on. The REST list of line comments does not say what is hidden.
        hidden = 0
        for name, items in (("reviews", view.get("reviews")), ("comments", view.get("comments"))):
            kept = [entry for entry, item in zip(lists[name], items or []) if not item.get("isMinimized")]
            hidden += len(lists[name]) - len(kept)
            lists[name] = kept
        shown = {name: newest(entries) for name, entries in lists.items()}
        return {"url": view.get("url"), "state": view.get("state"), "review_decision": view.get("reviewDecision") or "",
                "total": {name: len(entries) for name, entries in lists.items()},
                **{name: kept for name, (kept, _) in shown.items()}, "cut": bool(hidden) or any(cut for _, cut in shown.values())}
