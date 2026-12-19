"""How a run ends (S§7.4): push and pull request, the review comments, the summary comment, the task state, and the audit of what the owner did first.

A mixin of `Runner` (`runner/__init__.py`): its methods use the same `self` (store, config, projects, clock, active).
"""

import os
import re

from ...integrations import githost, tracker
from .. import verdict
from .base import RunnerBase


class Finishing(RunnerBase):
    def finish(self, run, project, task, pipeline, outcome, summary):
        """Push and PR, the summary comment, in_review, run_audit, end the run (S§7.4). Never raises: a failure here is an event."""
        run_id = run["id"]
        if outcome == "needs_input":
            self.event("tracker_call", {"what": "waiting for the owner's answer"}, run_id)
            self.post_questions(run, project, task, summary)
            return
        pr_url, notes = None, []
        stages = self.store.stages(run_id)
        try:
            commits = githost.rev(run["worktree"], "HEAD") != run["base_commit"] if os.path.isdir(run["worktree"]) else False
        except githost.GitHostError:
            commits = False
        try:
            dirty = os.path.isdir(run["worktree"]) and githost.is_dirty(run["worktree"])
        except githost.GitHostError:
            dirty = False
        design, change = {}, ""
        if run["plan_id"] and outcome in ("review_ready", "checks_failed"):        # a child's author found the design wrong (workflow.md 6.3)
            last = next((s for s in reversed(stages) if s["status"] == "succeeded" and self.spec_of(pipeline, s).role == "write"), None)
            change = verdict.design_change(last["output"] or "") if last else ""        # the last author stage only: a reviewer quoting it, or a note a later fix settled, is not it
            if change:
                outcome = "design_change"
                notes.append("A design change is needed:\n" + change)
        if pipeline.output == "design":
            outcome, pr_url, design, more = self.finish_design(run, project, task, pipeline, outcome, stages, dirty, commits)
            notes += more
        if dirty and pipeline.output == "pr":
            notes.append("the worktree has uncommitted changes: they are not in the pushed branch or the pull request")
            if outcome == "review_ready":
                outcome = "checks_failed"
        if pipeline.output == "pr" and outcome in ("review_ready", "checks_failed") and commits:
            try:
                githost.push_branch(project.repo, run["branch"], project.default_branch)
                pr_url = githost.create_pr(project.repo, run["branch"], project.default_branch, f"{task.title} [{task.key}]",
                                           self.pr_body(run, project, task, pipeline, stages, outcome), command=self.gh)
                self.event("pr_created", {"url": pr_url}, run_id)
            except githost.GitHostError as err:
                notes.append(f"push or pull request failed: {err}")
                outcome = "failed"
                self.event("tracker_error", {"what": "push or pr create", "error": str(err)}, run_id)
        elif pipeline.output == "pr" and outcome in ("review_ready", "checks_failed"):
            notes.append("the run made no commits: no branch pushed, no pull request")
        if outcome == "review_ready":
            try:
                self.proposals.record(run, pipeline, stages)
            except Exception as err:               # the report stands whatever happened to the proposals
                self.event("run_error", {"error": f"proposals: {type(err).__name__}: {err}"}, run_id)
        body = self.summary_comment(run, project, task, pipeline, stages, outcome, pr_url, notes, summary)
        self.event("run_summary", {"body": body}, run_id)
        self.tracker_step(project, run_id, "comment summary", tracker.comment, task.ref, body)
        if outcome != "design_change":               # nothing is up for review: the ticket stays in progress until the design is settled
            self.set_state(project, run_id, project.state_in_review, task.ref, "in_review")
        self.audit(run, project, task)
        self.store.end_run(run_id, outcome)
        if run["workflow_id"] and run["plan_id"]:
            try:
                self.workflows.on_child_end(run, outcome, change)
            except Exception as err:
                self.event("run_error", {"error": f"workflow: {type(err).__name__}: {err}"}, run_id)
        if run["workflow_id"] and not run["plan_id"]:
            try:
                self.workflows.on_design_end(run, outcome, design)
            except Exception as err:               # the run has ended; a workflow left behind is shown and can be stopped or retried
                self.event("run_error", {"error": f"workflow: {type(err).__name__}: {err}"}, run_id)

    def finish_design(self, run, project, task, pipeline, outcome, stages, dirty, commits):
        """The end of a design run (workflow.md 6.2, 6.3): the one file under `design_dir`, the push, the draft PR on the first run, the
        reviews as one comment. (outcome, pr url, {path, branch, pr}, notes)."""
        if outcome not in ("review_ready", "checks_failed"):
            return outcome, None, {}, []
        wf = self.store.workflow(run["workflow_id"])
        design_dir = self.config.workflows[wf["kind"]].design_dir
        notes = []
        if dirty:
            return "failed", None, {}, ["the worktree has uncommitted changes: the design is not in the branch"]
        try:
            changed = githost.changed_status(run["worktree"], run["base_commit"]) if commits else []
        except githost.GitHostError as err:
            return "failed", None, {}, [f"the changed files could not be read: {err}"]
        paths = [p for _, p in changed]
        regular = all(os.path.isfile(os.path.join(run["worktree"], p)) and not os.path.islink(os.path.join(run["worktree"], p)) for _, p in changed)
        if wf["design_path"]:         # a revision changes the design file, which exists, and nothing else
            ok = bool(changed) and set(paths) == {wf["design_path"]} and all(s == "M" for s, _ in changed) and regular
        else:                         # the first run adds one new Markdown file directly under design_dir
            ok = (len(changed) == 1 and changed[0][0] == "A" and paths[0].startswith(design_dir + "/") and paths[0].endswith(".md")
                  and paths[0].count("/") == design_dir.count("/") + 1 and regular)
        if not ok:
            return "failed", None, {}, [f"a design run writes exactly one Markdown file directly under {design_dir}/ (and a revision only that file); it changed: {', '.join(paths) or 'nothing'}"]
        path = wf["design_path"] or paths[0]
        known = {"path": path, "branch": run["branch"], "pr": wf["design_pr"]}      # what a failure below still records, so Retry finds the branch and the PR
        try:
            githost.push_branch(project.repo, run["branch"], project.default_branch)
            url = None
            if known["pr"] is None:
                url = githost.create_pr(project.repo, run["branch"], project.default_branch, f"design: {task.title} [{task.key}]",
                                        f"Design for {task.key}: {task.title}\n\nThe design is `{path}`; the plan is its `switchyard-plan` block.",
                                        command=self.gh, draft=True)
                match = re.search(r"/pull/(\d+)", url)
                if match:
                    known["pr"] = int(match.group(1))
                else:                          # the PR exists: find it by its branch rather than lose it
                    found = [p for p in githost.prs_of_branch(project.repo, run["branch"], self.gh) if p.get("state") == "OPEN"]
                    if not found:
                        raise githost.GitHostError(f"gh pr create printed no pull request URL ({url!r}) and none was found for the branch")
                    known["pr"] = found[0]["number"]
                self.event("pr_created", {"url": url}, run["id"])
            self.post_reviews(project, known["pr"], stages, run["id"], pipeline)
        except githost.GitHostError as err:
            self.event("tracker_error", {"what": "push or design pr", "error": str(err)}, run["id"])
            return "failed", None, known, [f"push or pull request failed: {err}"]
        return outcome, url, known, notes

    def post_reviews(self, project, number, stages, run_id=None, pipeline=None):
        """The verdict, findings and scores of each review stage as one comment of the PR (workflow.md 6.4). A failure to comment is a note."""
        for stage in stages:
            if stage["status"] != "succeeded" or not stage["output"]:
                continue
            # the author's answer to the findings (a stage run `on_findings`) is posted with the reviews: what was left open is said there
            fix = pipeline is not None and stage["name"] in {s.name for s in pipeline.stages if s.when == "on_findings"}
            if not fix and not self.was_scored(stage):
                continue
            try:
                githost.pr_comment(project.repo, number, f"{'author reply' if fix else 'review'} `{stage['name']}` ({stage['agent']})\n\n{stage['output']}", command=self.gh)
            except githost.GitHostError as err:
                self.event("tracker_error", {"what": "review comment", "error": str(err)}, run_id)

    def was_scored(self, stage):
        """A review stage whose scores are in the store."""
        return any(s["seq"] == stage["seq"] for s in self.store.scores_of(stage["run_id"]))

    def post_questions(self, run, project, task, summary):
        self.tracker_step(project, run["id"], "comment questions", tracker.comment, task.ref,
                          f"Switchyard: run {run['id'][:8]} is waiting for your answer.\n\n{summary.get('questions', '')}")

    def trigger_of(self, run_id):
        """`owner` or `auto`: how the run was started, from its `run_started` event (runs before P3 have none: the owner's)."""
        started = self.store.events(run_id, "run_started")
        return (started[0]["data"].get("trigger") if started else None) or "owner"

    def pr_body(self, run, project, task, pipeline, stages, outcome):
        agents = sorted({s["agent"] for s in stages})
        last = self.last_verdict(pipeline, stages)
        lines = [f"Delegation record for {task.key}: {task.title}", "",
                 f"- Delegated: the task's acceptance criteria, to {', '.join(agents)} in a worktree on `{run['branch']}` (run {run['id'][:8]})"
                 + (", started by the scheduler." if self.trigger_of(run["id"]) == "auto" else "."),
                 "- Stages: " + "; ".join(f"{s['name']} ({s['status']}, {s['turns'] or 0} turns)" for s in stages),
                 f"- Review outcome: {outcome}"]
        if last:
            lines.append("- Last verdict: " + "; ".join(f"{c} {s}" for c, s, _ in last.lines))
            deferred = [f"{c} {s}: {e}" for c, s, e in last.lines if s != "PASS"] + list(last.findings)
            lines.append("- Deferred or open: " + ("; ".join(deferred) if deferred else "none"))
        lines += ["", "Switchyard pushed this branch and opened this pull request; the agents did not. Review and merge are yours."]
        return "\n".join(lines)

    def summary_comment(self, run, project, task, pipeline, stages, outcome, pr_url, notes, summary):
        lines = [f"Switchyard: run {run['id'][:8]} ended {outcome}."]
        if pr_url:
            lines.append(f"Pull request: {pr_url}")
        for s in stages:
            seconds = (s["ended_at"] or 0) - (s["started_at"] or 0) if s["started_at"] else 0
            lines.append(f"- {s['name']}: {s['status']}, {s['turns'] or 0} turns, {seconds} s")
        before, after = self.usage_before_after(run)
        lines.append(f"Usage: before {before}; after {after}")
        last = self.last_verdict(pipeline, stages)
        open_items = [f"{c} {s}: {e}" for c, s, e in last.lines if s != "PASS"] + list(last.findings) if last else []
        if open_items:
            lines.append("Open items:\n" + "\n".join(f"- {i}" for i in open_items))
        if pipeline.output == "report":
            first = next((s for s in stages if s["status"] == "succeeded"), None)
            if first:
                lines.append("Report:\n" + (first["output"] or ""))
        lines += notes
        if summary.get("error"):
            lines.append(f"Error: {summary['error']}")
        try:
            touched = githost.changed_paths(run["worktree"], run["base_commit"]) if os.path.isdir(run["worktree"]) else []
            hooks = githost.hooks_path(project.repo) or ""
        except githost.GitHostError:
            touched, hooks = [], ""
        flagged = [p for p in touched if p.startswith(".claude/") or (hooks and not os.path.isabs(hooks) and p.startswith(hooks.rstrip("/") + "/"))]
        if flagged:
            lines.append("WARNING: the diff touches the hooks directory or .claude/: " + ", ".join(flagged[:10]))
        return "\n".join(lines)

    def usage_before_after(self, run):
        def fmt(readings):
            return ", ".join(f"{r['window']} {r['used_pct']:g}%" for r in sorted(readings, key=lambda r: r["window"])) or "no reading"
        events = [e for e in self.store.events(run_id=run["id"], kind="usage")]
        first, last = {}, {}
        for e in events:
            first.setdefault(e["data"]["window"], e["data"])
            last[e["data"]["window"]] = e["data"]
        return fmt(first.values()), fmt(last.values())

    def audit(self, run, project, task):
        """`run_audit` (S§6.4): a merged PR, a task now in a `completed` category, or a head that differs from `base_commit` and
        is reachable from origin/<default_branch> is a gate crossing."""
        run_id = run["id"]
        data = {"branch": run["branch"], "crossing": False, "reasons": []}
        try:
            githost.fetch_origin(project.repo)           # a merge during the run must be seen, not the ref of dispatch time
        except githost.GitHostError as err:
            data["fetch_error"] = str(err)
        try:
            head = githost.rev(project.repo, f"refs/heads/{run['branch']}")
        except githost.GitHostError:
            head = None
        data["head_differs"] = head is not None and head != run["base_commit"]
        try:
            if data["head_differs"]:
                reachable = githost.is_ancestor(project.repo, head, f"origin/{project.default_branch}")
                data["head_reachable_from_default"] = reachable
                if reachable:
                    data["reasons"].append("the branch head is reachable from the default branch")
        except githost.GitHostError as err:
            data["head_error"] = str(err)
        try:
            prs = githost.prs_of_branch(project.repo, run["branch"], self.gh)
            data["prs"] = prs
            if any(p.get("state") == "MERGED" or p.get("mergedAt") for p in prs):
                data["reasons"].append("a pull request of the branch is merged")
        except githost.GitHostError as err:
            data["pr_error"] = str(err)
        try:
            current = tracker.fetch_task(self.tracker_command(project), project.tracker_project, task.ref)
            data["task_category"] = current.category
            if current.category == "completed":
                data["reasons"].append("the task is in a completed state")
        except tracker.TrackerError as err:
            data["task_error"] = str(err)
        data["crossing"] = bool(data["reasons"])
        self.event("run_audit", data, run_id)
