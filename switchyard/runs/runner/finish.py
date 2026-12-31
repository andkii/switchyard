"""How a run ends (S§7.4): push and pull request, the review comments, the summary comment, the task state, and the audit of what the owner did first.

A mixin of `Runner` (`runner/__init__.py`): its methods use the same `self` (store, config, projects, clock, active).
"""

import os
import re
import shlex

from ...integrations import githost, tracker
from .. import verdict
from ..store import PR_OUTCOMES
from .base import RunnerBase
from .testing import did_not_pass

NOT_ALWAYS = {"on_findings": " (runs only on findings)", "after_fix": " (runs only after a fix)"}        # how a stage with such a `when` is named among those that did not run

# The steps of the end of a run, in order (docs/designs/durable-runs.md R4). Each is recorded in `run_steps` when it is done and skipped when
# it is recorded: a restart in the middle of the end goes on from the first step with no record. A step does what its name says and, for a
# step that does not apply to the run's output, nothing; `step_<name>` is its method.
END_STEPS = ("publish", "reviews", "pr_comment", "proposals", "summary", "state_in_review", "audit", "end")
# docs/designs/send-back.md B11: what a sent-back run that pushed makes of its pull request, by its outcome (True: a draft); any other leaves it as it is
DRAFT_AFTER_PUSH = {"capped": True, "review_ready": False}


class Finishing(RunnerBase):
    def finish(self, run, project, task, pipeline, outcome, summary):
        """The end of a run (S§7.4): push and PR, the review comments, proposals, the summary comment, in_review, run_audit, end the run, each as a
        recorded step (END_STEPS). Never raises: a failure here is an event."""
        run_id = run["id"]
        if outcome == "needs_input":
            self.event("tracker_call", {"what": "waiting for the owner's answer"}, run_id)
            self.post_questions(run, project, task, summary)
            return
        for step in END_STEPS:
            if not self.store.step_done(run_id, step):
                getattr(self, "step_" + step)(run, project, task, pipeline, outcome, summary)

    def published(self, run_id):
        """What the `publish` step found: {outcome, pr_url, notes, design, change, capped, head}; the outcome the run ends with is `published(...)["outcome"]`."""
        done = self.store.step_data(run_id, "publish")
        if done is None:                        # the steps after `publish` run only once it is done
            raise RuntimeError(f"run {run_id}: the publish step is not done")
        return done

    def step_publish(self, run, project, task, pipeline, outcome, summary):
        """Decide the end of the work and push it: the design change of a child, the one design file, the push and the pull request. Repeatable:
        the push is the same commit to the same branch, and a pull request that exists (an event of this run, or an open one of the branch) is
        reused, never made twice."""
        run_id = run["id"]
        pr_url, notes = None, []
        stages = self.store.stages(run_id)
        back = bool(run["sent_back_from"])         # docs/designs/send-back.md: it made commits when the head moved from where it started, not from the base
        since = run["start_commit"] if back else run["base_commit"]
        head, read = since, None          # `read`: the commit the run ended at, stored for the observer; None when it could not be read
        try:
            if os.path.isdir(run["worktree"]):
                head = read = githost.rev(run["worktree"], "HEAD")
        except githost.GitHostError as err:
            self.store.failure("git_error", {"what": "finish: head", "error": str(err)}, run_id)
        commits = head != since
        try:
            dirty = os.path.isdir(run["worktree"]) and githost.is_dirty(run["worktree"])
        except githost.GitHostError as err:
            self.store.failure("git_error", {"what": "finish: dirty", "error": str(err)}, run_id)
            dirty = False
        design, change = {}, ""
        if run["plan_id"] and outcome in PR_OUTCOMES:        # a child's author found the design wrong (workflow.md 6.3)
            last = next((s for s in reversed(stages) if s["status"] == "succeeded" and self.spec_of(pipeline, s).role == "write"), None)
            if outcome == "capped" and self.spec_of(pipeline, stages[-1]).role == "write" and verdict.design_change(stages[-1]["output"] or ""):
                last = stages[-1]              # the capped stage itself said it; one that did not say it was cut off, and settles no earlier note
            change = verdict.design_change(last["output"] or "") if last else ""        # the last author stage only: a reviewer quoting it, or a note a later fix settled, is not it
            if change:
                if outcome != "capped":        # a capped run stays capped: the text goes to the ticket and nothing is pushed (docs/designs/usage-limit.md U12)
                    outcome = "design_change"
                notes.append("A design change is needed:\n" + change)
                if outcome == "capped" and commits:
                    notes.append(f"Because of it the commits were not pushed: they are on the local branch {run['branch']}.")
        push = commits
        if back and outcome in PR_OUTCOMES:        # there is something to push when the remote branch lacks it: an earlier run's commits too
            try:
                remote = githost.find_rev(project.repo, f"refs/remotes/origin/{run['branch']}")
                push = remote is None or not githost.is_ancestor(project.repo, head, remote)
            except githost.GitHostError as err:
                self.store.failure("git_error", {"what": "finish: remote branch", "error": str(err)}, run_id)
                push = True
        capped = self.capped_notes(run, project, pipeline, stages, summary, head) if outcome == "capped" and pipeline.output == "pr" and (commits or push or change or back) else []
        pushed = False        # of a sent-back run: whether its push is on the pull request (B11)
        notes += capped
        if pipeline.output == "design":
            outcome, pr_url, design, more = self.finish_design(run, project, task, pipeline, outcome, stages, dirty, commits)
            notes += more
        if dirty and pipeline.output == "pr":
            notes.append("the worktree has uncommitted changes: they are not in the pushed branch or the pull request")
            if outcome == "review_ready":
                outcome = "checks_failed"
        if back and not commits and not change and outcome in ("review_ready", "checks_failed"):
            notes.append("no commit was made for the findings")        # they are still open, or they were wrong: the owner decides which
            outcome = "checks_failed"
        if pipeline.output == "pr" and outcome in PR_OUTCOMES and push and not change:
            try:
                if back and not self.pr_still_open(project, run):        # B10: the owner may have merged or closed it while the run worked
                    notes.append("the pull request is no longer open: nothing was pushed and no pull request was made; the commits are on the local "
                                 f"branch {run['branch']}")
                    outcome = "failed"
                    self.event("run_error", {"error": "the pull request is no longer open: nothing was pushed"}, run_id)
                else:
                    if back:
                        self.store.begin_step(run_id, "push")        # a repeat of this step may find nothing left to push
                    githost.push_branch(project.repo, run["branch"], project.default_branch)
                    pushed = back
                    pr_url = self.ensure_pr(project, run, lambda: self.pr_title(project, run, task),
                                            self.pr_body(run, project, task, pipeline, stages, outcome, capped), draft=outcome == "capped")
            except githost.GitHostError as err:
                notes.append(f"push or pull request failed: {err}")
                if outcome != "capped":        # the cap is what ended a capped run
                    outcome = "failed"
                self.store.failure("git_error", {"what": "push or pr create", "error": str(err)}, run_id)
        elif pipeline.output == "pr" and outcome in ("review_ready", "checks_failed") and not back:
            notes.append("the run made no commits: no branch pushed, no pull request")
        elif back and not push and outcome in PR_OUTCOMES and not change:      # nothing to push, also when this step repeats after its own push: the run still belongs to its pull request
            pr_url = self.store.events(run_id, "pr_created")[-1]["data"]["url"]
            pushed = self.store.step_begun(run_id, "push")        # a head that only moved (reset, pushed by the owner) is not this run's push
        if pushed and outcome in DRAFT_AFTER_PUSH:
            notes += self.set_pr_draft(project, run, DRAFT_AFTER_PUSH[outcome])
        self.store.done_step(run_id, "publish", {"outcome": outcome, "pr_url": pr_url, "notes": notes, "design": design, "change": change, "capped": capped, "head": read})

    def pr_number(self, url):
        match = re.search(r"/pull/(\d+)", url)
        if not match:
            raise githost.GitHostError(f"no pull request number in {url!r}")
        return int(match.group(1))

    def set_pr_draft(self, project, run, draft):
        """Make the pull request of a sent-back run a draft, or ready, when it is not that already; the notes (a refusal of the host is one)."""
        try:
            number = self.pr_number(self.store.events(run["id"], "pr_created")[-1]["data"]["url"])
            if bool(githost.pr_view(project.repo, number, command=self.gh).get("isDraft")) != draft:
                githost.set_draft(project.repo, number, draft, command=self.gh)
        except githost.GitHostError as err:
            self.store.failure("git_error", {"what": "pull request draft", "error": str(err)}, run["id"])
            return [f"the pull request could not be made {'a draft' if draft else 'ready for review'}: {err}"]
        return []

    def step_pr_comment(self, run, project, task, pipeline, outcome, summary):
        """A sent-back run's one comment on its pull request (docs/designs/send-back.md B11): the title and the body may hold the owner's edits and
        stay. At-least-once, as the ticket's summary is. A comment the host refuses is a note of that summary."""
        run_id, notes = run["id"], []
        if run["sent_back_from"]:
            repeated = self.store.begin_step(run_id, "pr_comment")
            body = self.send_back_comment(run, project, pipeline, self.published(run_id))
            if repeated:
                body += "\n\n(Repeated after a restart of Switchyard: the first copy of this comment may also be there.)"
            try:
                number = self.pr_number(self.store.events(run_id, "pr_created")[-1]["data"]["url"])
                githost.pr_comment(project.repo, number, body, command=self.gh)
            except githost.GitHostError as err:
                self.store.failure("git_error", {"what": "send-back comment", "error": str(err)}, run_id)
                notes.append("the comment about this run could not be posted on the pull request, whose description still holds the earlier record "
                             f"of the reviews: {err}")
        self.store.done_step(run_id, "pr_comment", {"notes": notes})

    def send_back_comment(self, run, project, pipeline, done):
        whose = "the assistant's" if self.trigger_of(run["id"]) == "assistant" else "the owner's"
        lines = [f"run {run['id'][:8]}, which {whose} findings started, ended {done['outcome']}. "
                 "This comment replaces the record of the reviews in the description of this pull request."]
        head = None
        try:
            remote = githost.find_rev(project.repo, f"refs/remotes/origin/{run['branch']}")
            head = githost.rev(project.repo, f"refs/heads/{run['branch']}")
            missing = remote is None or not githost.is_ancestor(project.repo, head, remote)
        except githost.GitHostError as err:
            self.store.failure("git_error", {"what": "send-back comment: remote branch", "error": str(err)}, run["id"])
            missing = True
        if missing:
            lines.append("Commits of the local branch may be missing from this pull request: what follows may be about commits it does not have.")
        lines += ["", "Findings sent back:", self.send_back_of(run)["text"], ""]
        capped = done.get("capped") or []
        found = self.verdict_row(pipeline, self.store.stages(run["id"]))
        if found:
            row, last = found
            lines.append("Last verdict: " + "; ".join(f"{c} {s}" for c, s, _ in last.lines))
            deferred = [f"{c} {s}: {e}" for c, s, e in last.lines if s != "PASS"] + list(last.findings)
            lines.append("Deferred or open: " + ("; ".join(deferred) if deferred else "none"))
            seen = next((e["data"].get("head") for e in self.store.events(run["id"], "stage_ended") if e["data"]["seq"] == row["seq"]), None)
            if not capped and seen and head and seen != head:        # the notes of a capped run say it themselves
                lines.append("That verdict is older than the last commits, and so not about them.")
        elif not capped:                    # the notes of a capped run say it themselves
            lines.append("No review gave a verdict.")
        # why the run ended as it did; a failed push is left out (git's own words, and the missing commits are said above)
        return "\n".join([*lines, *(n for n in done["notes"] if not n.startswith("push or pull request failed"))])

    def capped_notes(self, run, project, pipeline, stages, summary, head):
        """What a capped run did not do (docs/designs/usage-limit.md U10), for its pull request and its ticket comment: the cap, the stages that did
        not run, and whether the tests and the last verdict are of `head`, the last commit. A stage's commit is in its `stage_ended` event."""
        run_id, last = run["id"], stages[-1]
        ended = {e["data"]["seq"]: e["data"] for e in self.store.events(run_id, "stage_ended")}
        cap = summary.get("error") or ended.get(last["seq"], {}).get("cap") or f"a cap of stage {last['name']}"
        spec = self.spec_of(pipeline, last)
        missing = [] if last["status"] in ("succeeded", "capped") else [f"{spec.name} (its continuation)"]
        missing += [s.name + NOT_ALWAYS.get(s.when, "") for s in pipeline.stages[pipeline.stages.index(spec) + 1:]]
        notes = [f"Cap reached: {cap}", f"Stages that did not run: {', '.join(missing) or 'none'}"]

        def of_last_commits(what, seq):
            seen = ended.get(seq, {}).get("head")
            if seen is None:                   # an event the retention sweep deleted while the run waited, or a commit that could not be read
                notes.append(f"Not known to be of the last commits: {what}")
            elif seen != head:
                notes.append(f"Older than the last commits, and so not about them: {what}")
        tests = self.store.tests(run_id)
        if tests:
            of_last_commits("the test results", tests[-1]["after_seq"])
        elif project.tests:
            notes.append("The tests did not run.")
        reviewed = self.verdict_row(pipeline, stages)
        if reviewed:
            of_last_commits(f"the last verdict (stage {reviewed[0]['name']})", reviewed[0]["seq"])
        else:
            notes.append("No review gave a verdict.")
        return notes

    def pr_title(self, project, run, task):
        """The title of a run's pull request, which becomes the squash commit: the subject of the branch's oldest commit when that is a Conventional
        Commit, ending with the task's key; otherwise, and when the subject cannot be read (an event says why), "task title [key]"."""
        suffix = f"[{task.key}]"
        try:
            subject = githost.oldest_subject(project.repo, run["base_commit"], f"refs/heads/{run['branch']}",
                                             f"refs/remotes/origin/{project.default_branch}")
        except githost.GitHostError as err:
            self.event("run_error", {"error": f"pull request title: the oldest commit's subject could not be read, the task's title is used: {err}"}, run["id"])
            subject = ""
        if not githost.is_conventional(subject):
            return f"{task.title} {suffix}"
        return subject if subject.endswith(suffix) else f"{subject} {suffix}"

    def pr_still_open(self, project, run):
        """Whether the pull request a sent-back run took at its start (its `pr_created`) is open now; a GitHostError when it cannot be read."""
        url = self.store.events(run["id"], "pr_created")[-1]["data"]["url"]
        return any(p.get("url") == url and p.get("state") == "OPEN" for p in githost.prs_of_branch(project.repo, run["branch"], self.gh))

    def ensure_pr(self, project, run, title, body, draft=False):
        """The pull request of the run's branch: the one this run already made (its `pr_created` event), an open one of the branch, or a new one;
        `pr_created` is written once, when it is made or first found. `title` is a function, called only when a new one is made."""
        run_id = run["id"]
        made = self.store.events(run_id, "pr_created")
        if made:
            return made[-1]["data"]["url"]
        existing = next((p for p in githost.prs_of_branch(project.repo, run["branch"], self.gh) if p.get("state") == "OPEN" and p.get("url")), None)
        url = existing["url"] if existing else githost.create_pr(project.repo, run["branch"], project.default_branch, title(), body, command=self.gh, draft=draft)
        self.event("pr_created", {"url": url}, run_id)
        return url

    def step_reviews(self, run, project, task, pipeline, outcome, summary):
        """A design run's review stages as comments of its pull request (workflow.md 6.4): at-least-once, a repeat after a restart may post them again."""
        done = self.published(run["id"])
        design = done["design"]
        if pipeline.output == "design" and design.get("pr") and done["outcome"] in ("review_ready", "checks_failed"):
            self.post_reviews(project, design["pr"], self.store.stages(run["id"]), run["id"], pipeline)
        self.store.done_step(run["id"], "reviews")

    def step_proposals(self, run, project, task, pipeline, outcome, summary):
        if self.published(run["id"])["outcome"] == "review_ready":
            try:
                self.proposals.record(run, pipeline, self.store.stages(run["id"]))
            except Exception as err:               # the report stands whatever happened to the proposals
                self.event("run_error", {"error": f"proposals: {type(err).__name__}: {err}"}, run["id"])
        self.store.done_step(run["id"], "proposals")

    def step_summary(self, run, project, task, pipeline, outcome, summary):
        """The summary as an event and a tracker comment: at-least-once. A repeat after a restart says so in the comment, since the first may have been posted."""
        run_id, done = run["id"], self.published(run["id"])
        repeated = self.store.begin_step(run_id, "summary")
        notes = done["notes"] + (self.store.step_data(run_id, "pr_comment") or {}).get("notes", [])        # none for a run whose end began before the step had data
        warnings = self.diff_warnings(run, project)
        body = self.summary_comment(run, project, task, pipeline, self.store.stages(run_id), done["outcome"], done["pr_url"], notes, summary, warnings)
        limited = "\n".join([f"Switchyard: run {run_id[:8]} ended {done['outcome']}.",
                             *([f"Pull request: {done['pr_url']}"] if done["pr_url"] else []), *(short for _, short in warnings)])
        if repeated:
            again = "\n(Repeated after a restart of Switchyard: the first copy of this comment may also be there.)"
            body, limited = body + again, limited + again
        self.event("run_summary", {"body": body}, run_id)
        self.tracker_step(project, run_id, "comment summary", tracker.comment, task.ref, body, project.public_text(limited))
        self.store.done_step(run_id, "summary")

    def step_state_in_review(self, run, project, task, pipeline, outcome, summary):
        if self.published(run["id"])["outcome"] != "design_change":        # nothing is up for review: the ticket stays in progress until the design is settled
            self.set_state(project, run["id"], project.state_in_review, task.ref, "in_review")
        self.store.done_step(run["id"], "state_in_review")

    def step_audit(self, run, project, task, pipeline, outcome, summary):
        self.audit(run, project, task)
        self.store.done_step(run["id"], "audit")

    def step_end(self, run, project, task, pipeline, outcome, summary):
        run_id, done = run["id"], self.published(run["id"])
        self.store.end_run(run_id, done["outcome"])
        self.store.done_step(run_id, "end")
        if run["workflow_id"] and run["plan_id"]:
            try:
                self.workflows.on_child_end(run, done["outcome"], done["change"])
            except Exception as err:
                self.event("run_error", {"error": f"workflow: {type(err).__name__}: {err}"}, run_id)
        if run["workflow_id"] and not run["plan_id"]:
            try:
                self.workflows.on_design_end(run, done["outcome"], done["design"])
            except Exception as err:               # the run has ended; a workflow left behind is shown and can be stopped or retried
                self.event("run_error", {"error": f"workflow: {type(err).__name__}: {err}"}, run_id)

    def finish_design(self, run, project, task, pipeline, outcome, stages, dirty, commits):
        """The end of a design run (workflow.md 6.2, 6.3): the one file under `design_dir`, the push, the draft PR on the first run, the
        reviews as one comment. (outcome, pr url, {path, branch, pr}, notes)."""
        if outcome not in ("review_ready", "checks_failed"):
            return outcome, None, {}, []
        wf = self.store.require_workflow(run["workflow_id"])
        design_dir = self.config.workflows[wf["kind"]].design_dir
        notes = []
        if dirty:
            return "failed", None, {}, ["the worktree has uncommitted changes: the design is not in the branch"]
        try:
            changed = githost.changed_status(run["worktree"], run["base_commit"]) if commits else []
        except githost.GitHostError as err:
            self.store.failure("git_error", {"what": "design changed files", "error": str(err)}, run["id"])
            return "failed", None, {}, [f"the changed files could not be read: {err}"]
        paths = [p for _, p in changed]
        regular = all(os.path.isfile(os.path.join(run["worktree"], p)) and not os.path.islink(os.path.join(run["worktree"], p)) for _, p in changed)
        if wf["design_path"]:         # a revision changes the design file, which exists, and nothing else
            ok = bool(changed) and set(paths) == {wf["design_path"]} and all(s == "M" for s, _ in changed) and regular
        else:                         # the first run adds one new Markdown file directly under design_dir
            ok = (len(changed) == 1 and changed[0][0] == "A" and paths[0].startswith(design_dir + "/") and paths[0].endswith(".md")
                  and paths[0].count("/") == design_dir.count("/") + 1 and githost.printable(paths[0]) == paths[0] and regular)     # the path is stored
        if not ok:
            return "failed", None, {}, [f"a design run writes exactly one Markdown file directly under {design_dir}/ (and a revision only that file); it changed: {', '.join(map(githost.printable, paths)) or 'nothing'}"]
        path = wf["design_path"] or paths[0]
        known = {"path": path, "branch": run["branch"], "pr": wf["design_pr"]}      # what a failure below still records, so Retry finds the branch and the PR
        try:
            githost.push_branch(project.repo, run["branch"], project.default_branch)
            url = None
            if known["pr"] is None:
                url = self.ensure_pr(project, run, lambda: f"design: {task.title} [{task.key}]",
                                     f"Design for {task.key}: {task.title}\n\nThe design is `{path}`; the plan is its `switchyard-plan` block.", draft=True)
                match = re.search(r"/pull/(\d+)", url)
                if match:
                    known["pr"] = int(match.group(1))
                else:                          # the PR exists: find it by its branch rather than lose it
                    found = [p for p in githost.prs_of_branch(project.repo, run["branch"], self.gh) if p.get("state") == "OPEN"]
                    if not found:
                        raise githost.GitHostError(f"gh pr create printed no pull request URL ({url!r}) and none was found for the branch")
                    known["pr"] = found[0]["number"]
        except githost.GitHostError as err:
            self.store.failure("git_error", {"what": "push or design pr", "error": str(err)}, run["id"])
            return "failed", None, known, [f"push or pull request failed: {err}"]
        return outcome, url, known, notes

    def post_reviews(self, project, number, stages, run_id=None, pipeline=None):
        """The verdict, findings and scores of each review stage as one comment of the PR (workflow.md 6.4). A failure to comment is a note."""
        for stage in stages:
            if stage["status"] != "succeeded" or not stage["output"]:
                continue
            # the author's answer to the findings (a stage run `on_findings`, or the row that continued it) is posted with the reviews: what was left open is said there
            fix = pipeline is not None and stage["name"].removeprefix("answer:") in {s.name for s in pipeline.stages if s.when == "on_findings"}
            if not fix and not self.was_scored(stage):
                continue
            try:
                githost.pr_comment(project.repo, number, f"{'author reply' if fix else 'review'} `{stage['name']}` ({stage['agent']})\n\n{stage['output']}", command=self.gh)
            except githost.GitHostError as err:
                self.store.failure("git_error", {"what": "review comment", "error": str(err)}, run_id)

    def was_scored(self, stage):
        """A review stage whose scores are in the store."""
        return any(s["seq"] == stage["seq"] for s in self.store.scores_of(stage["run_id"]))

    def post_questions(self, run, project, task, summary):
        waiting = f"Switchyard: run {run['id'][:8]} is waiting for your answer."
        self.tracker_step(project, run["id"], "comment questions", tracker.comment, task.ref,
                          f"{waiting}\n\n{summary.get('questions', '')}", project.public_text(waiting))

    def trigger_of(self, run_id):
        """How the run was started, from its `run_started` event: `owner`, `auto` (the scheduler), `send_back` (the owner's) or `assistant`
        (without a card); runs before P3 have none: the owner's."""
        started = self.store.events(run_id, "run_started")
        return (started[0]["data"].get("trigger") if started else None) or "owner"

    def pr_body(self, run, project, task, pipeline, stages, outcome, capped):
        agents = sorted({s["agent"] for s in stages})
        last = self.last_verdict(pipeline, stages)
        lines = [f"Delegation record for {task.key}: {task.title}", "",
                 f"- Delegated: the task's acceptance criteria, to {', '.join(agents)} in a worktree on `{run['branch']}` (run {run['id'][:8]})"
                 + {"auto": ", started by the scheduler.", "assistant": ", started by the assistant."}.get(self.trigger_of(run["id"]), "."),
                 "- Stages: " + "; ".join(f"{s['name']} ({s['status']}, {s['turns'] or 0} turns)" for s in stages),
                 f"- Review outcome: {outcome}", *(f"- {note}" for note in capped)]
        tests = self.store.tests(run["id"])
        if project.tests and pipeline.output == "pr":
            named = did_not_pass(tests[-1]) if tests else None          # with checks: which commands, since the status may be a check's
            lines.append("- Tests: " + (named or (f"`{shlex.join(project.tests.command)}` {tests[-1]['status']}" + (f" (exit {tests[-1]['exit_code']})" if tests[-1]["exit_code"] is not None else "")
                                                  if tests else "declared but not run")))
        if last:
            lines.append("- Last verdict: " + "; ".join(f"{c} {s}" for c, s, _ in last.lines))
            deferred = [f"{c} {s}: {e}" for c, s, e in last.lines if s != "PASS"] + list(last.findings)
            lines.append("- Deferred or open: " + ("; ".join(deferred) if deferred else "none"))
        lines += ["", "Switchyard pushed this branch and opened this pull request; the agents did not. Review and merge are yours."]
        return "\n".join(lines)

    def diff_warnings(self, run, project):
        """[(the warning, the same without paths)] about changes to the hooks directory or .claude/ in the run's diff."""
        try:
            touched = githost.changed_paths(run["worktree"], run["base_commit"]) if os.path.isdir(run["worktree"]) else []
            hooks = githost.hooks_path(project.repo) or ""
        except githost.GitHostError as err:
            self.store.failure("git_error", {"what": "summary: touched paths", "error": str(err)}, run["id"])
            failed = "WARNING: the check for changes to the hooks directory or .claude/ failed: look at the diff for them yourself."
            return [(failed, failed)]
        flagged = [p for p in touched if p.startswith(".claude/") or (hooks and not os.path.isabs(hooks) and p.startswith(hooks.rstrip("/") + "/"))]
        if not flagged:
            return []
        warning = "WARNING: the diff touches the hooks directory or .claude/"
        return [(f"{warning}: " + ", ".join(map(githost.printable, flagged[:10])), f"{warning}.")]

    def summary_comment(self, run, project, task, pipeline, stages, outcome, pr_url, notes, summary, warnings=None):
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
        unverified = self.tests_unverified(run["id"], project, pipeline)
        if unverified:
            open_items.append(f"the project's checks did not pass: {did_not_pass(unverified)}" if did_not_pass(unverified) else
                              f"the project's tests did not pass: {unverified['status']}" + (f", exit {unverified['exit_code']}" if unverified["exit_code"] is not None else ""))
        if open_items:
            lines.append("Open items:\n" + "\n".join(f"- {i}" for i in open_items))
        if pipeline.output == "report":
            first = next((s for s in stages if s["status"] == "succeeded"), None)
            if first:
                lines.append("Report:\n" + (first["output"] or ""))
        lines += notes
        if summary.get("error"):
            lines.append(f"Error: {summary['error']}")
        lines += [full for full, _ in (self.diff_warnings(run, project) if warnings is None else warnings)]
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
        reachable = "the branch head is reachable from the default branch"
        try:
            githost.fetch_origin(project.repo)           # a merge during the run must be seen, not the ref of dispatch time
        except githost.GitHostError as err:
            data["fetch_error"] = str(err)
        try:
            head = githost.rev(project.repo, f"refs/heads/{run['branch']}")
        except githost.GitHostError as err:
            data["head_error"] = str(err)
            head = None
        data["head_differs"] = head is not None and head != run["base_commit"]
        try:
            if data["head_differs"]:
                data["head_reachable_from_default"] = githost.is_ancestor(project.repo, head, f"origin/{project.default_branch}")
                if data["head_reachable_from_default"]:
                    data["reasons"].append(reachable)
        except githost.GitHostError as err:
            data["head_error"] = str(err)
        try:
            prs = githost.prs_of_branch(project.repo, run["branch"], self.gh)
            data["prs"] = prs
            merged = [p for p in prs if p.get("state") == "MERGED" or p.get("mergedAt")]
            if run["sent_back_from"]:            # it started with an open pull request, which the owner may merge meanwhile (docs/designs/send-back.md B10)
                own = self.store.events(run_id, "pr_created")[0]["data"]["url"]
                data["merged_meanwhile"] = any(p.get("url") == own for p in merged)
                merged = [p for p in merged if p.get("url") != own]
            if merged:
                data["reasons"].append("a pull request of the branch is merged")
            if data.get("merged_meanwhile") and reachable in data["reasons"]:       # that merge took the head along
                data["reasons"].remove(reachable)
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
