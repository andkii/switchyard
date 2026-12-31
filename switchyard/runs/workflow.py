"""The task workflow's design phase (docs/designs/workflow.md 6.1 to 6.4): Start, Request changes, Approve, Stop and Retry, and the
transitions that follow a design run's outcome. Every owner transition is the owner's click on the page; Switchyard's own follow
recorded run outcomes. Children (P2e-1) are made on approval and run from the page; rework and the ready state are P2e-2."""
import datetime
import json
import subprocess
import threading
import uuid
from typing import Any

from ..core import logs
from ..integrations import githost, tracker
from . import plan
from .store import ActiveRun, StoreError

LOG = logs.logger("workflow")


class WorkflowError(Exception):
    def __init__(self, message, code=409):
        super().__init__(message)
        self.message, self.code = message, code


GATE_STATES = {"designing": "not_run", "awaiting_owner": "waiting", "revising": "changes", "rework": "changes", "stopped": "stopped", "failed": "failed",
               "approved": "approved", "implementing": "approved", "ready": "approved"}


def graph(state, runs, reviews, children):
    """The flow view's nodes and edges (workflow.md 6.7), as data: `col` and `row` are grid places the page turns into pixels.
    One design node per design run with its review node, the owner gate, then one node per child in a column by its depth in `depends_on`."""
    nodes, edges = [], []
    designs = sorted((r for r in runs if r["plan_id"] is None), key=lambda r: r["started_at"])
    last = previous = None
    for row, run in enumerate(designs):
        n = len({r["seq"] for r in reviews if r["run_id"] == run["id"]})
        nodes.append({"id": "design:" + run["id"], "label": f"Design {row + 1}", "state": (run["outcome"] or "ended") if run["ended_at"] else "running", "col": 0, "row": row, "run_id": run["id"]})
        last = "design:" + run["id"]
        if n:
            nodes.append({"id": "review:" + run["id"], "label": f"Review x{n}", "state": "done", "col": 1, "row": row, "run_id": run["id"]})
            edges.append([last, "review:" + run["id"]])
            last = "review:" + run["id"]
        if previous:
            edges.append([previous, "design:" + run["id"]])        # a revision follows the review that asked for it; only the last one leads to the gate
        previous = last
    nodes.append({"id": "gate", "label": "Your approval", "state": GATE_STATES.get(state, "approved"), "col": 2, "row": 0, "run_id": None})
    if last:
        edges.append([last, "gate"])
    by_id = {c["plan_id"]: c for c in children}
    live = {c["plan_id"] for c in children if not c["dropped_at"]}         # a dropped child is not waited for and has no edge
    depth = {}

    def level(plan_id, seen=()):
        if plan_id not in depth:
            deps = [d for d in by_id[plan_id]["depends_on"] if d in by_id and d not in seen and d != plan_id]
            depth[plan_id] = 1 + max([level(d, seen + (plan_id,)) for d in deps], default=0)
        return depth[plan_id]
    rows = {}
    for child in children:
        col = 2 + level(child["plan_id"])
        runs_of = sorted((r for r in runs if r["plan_id"] == child["plan_id"]), key=lambda r: r["started_at"])
        if child["dropped_at"]:
            state_of = "dropped"
        elif runs_of:
            state_of = (runs_of[-1]["outcome"] or "ended") if runs_of[-1]["ended_at"] else "running"
        else:
            ready = lambda d: any(r["plan_id"] == d and r["outcome"] == "review_ready" for r in runs)
            # "not_run": nothing it waits for has no review_ready run; whether the design and dependency pull requests are merged is not known here
            state_of = "not_run" if all(ready(d) for d in child["depends_on"] if d in live) else "blocked"
        rows[col] = rows.get(col, -1) + 1
        nodes.append({"id": "child:" + child["plan_id"], "label": f"{child['plan_id']} {child['task_key'] or ''}".strip(), "state": state_of,
                      "col": col, "row": rows[col], "run_id": runs_of[-1]["id"] if runs_of else None})
        deps = [d for d in child["depends_on"] if d in live]
        edges.extend(["child:" + d, "child:" + child["plan_id"]] for d in deps)
        if not deps:
            edges.append(["gate", "child:" + child["plan_id"]])
    return {"nodes": nodes, "edges": edges}


class Workflows:
    def __init__(self, runner):
        self.runner = runner
        self.lock = threading.Lock()          # owner actions on workflows, one at a time
        # held over a sent-back child's check and claim, and by the move to `rework` that a sibling's end makes (send-back.md B14). Not `lock`:
        # `stop` holds that one while it joins a child's thread, which ends here. Taken after `lock`, never before it
        self.rework_lock = threading.Lock()
        self.owner_login = None
        self.unwatched: set[str] = set()      # workflows already logged as not watched for merges (`unmerged_child_runs`)

    @property
    def store(self):
        return self.runner.store

    @property
    def config(self):
        return self.runner.config

    # --- helpers ------------------------------------------------------------------------------------------------

    def git_failed(self, workflow_id, what, error, run_id=None, *, throttle=False):
        """A failed `gh` or `git` call of a workflow, as a `git_error` event."""
        row = None if run_id else self.store.workflow(workflow_id)         # with a run, the store takes the task from it
        self.store.failure("git_error", {"what": what, "error": str(error), "workflow": workflow_id}, run_id,
                           task=self.task_of(row) if row else None, throttle=throttle)

    def task_of(self, row):
        """The task of a workflow's event that has no run: the key as its design run saw it, else the ref."""
        return self.view(row)["key"] or row["task_ref"]

    @staticmethod
    def not_moved(what, err, **context):
        """A transition or claim the store refused because the workflow had moved on: a line only (observability.md 5.2)."""
        LOG.info(f"{what}: refused by the store: {err}", **context)

    def get(self, workflow_id):
        row = self.store.workflow(workflow_id)
        if row is None:
            raise WorkflowError("no workflow with that id", 404)
        return row

    def definition(self, row):
        return self.config.workflows[row["kind"]]

    def phase(self, row):
        return next(p for p in self.definition(row).phases if p.name == "design")

    def design_dir(self, run):
        return self.definition(self.get(run["workflow_id"])).design_dir if run["workflow_id"] and not run["plan_id"] else ""

    def project_of(self, row):
        return self.runner.projects[row["project"]]

    def record(self, row, step, text, run_id=None):
        """Every owner transition is posted to the design PR and to the ticket (6.3, Records). A failure to post is an event.
        `step` names the transition with no free text: it is all a ticket anyone can read says (github-tracker.md section 6)."""
        project = self.project_of(row)
        if row["design_pr"]:
            try:
                githost.pr_comment(project.repo, row["design_pr"], text, command=self.runner.gh)
            except githost.GitHostError as err:
                self.git_failed(row["id"], "workflow record on the pr", err, run_id)
        self.runner.tracker_step(project, run_id, "workflow record", tracker.comment, row["task_ref"], f"Switchyard: {text}",
                                 project.public_text(f"Switchyard: {step}."))

    def comments_since_last_revision(self, row, current=False, view=None):
        """The owner's comments on the design PR since the last revision started (Switchyard's own never count), oldest first.
        `current`: the revision being started counts as the last one's start, so the comments are those since the one before it."""
        if not row["design_pr"]:
            return []
        repo = self.project_of(row).repo
        view = view or githost.pr_view(repo, row["design_pr"], command=self.runner.gh)
        login = self.login(repo)
        moves = self.store.transitions_of(row["id"])
        starts = sorted(t["at"] for t in moves if t["to_state"] == "revising")
        last_review = max((t["id"] for t in moves if t["to_state"] == "awaiting_owner"), default=0)
        current = current or any(t["to_state"] == "revising" and t["id"] > last_review for t in moves)    # a revision (or its Retry) not yet answered
        since = (starts[-2] if len(starts) > 1 else 0) if current else (starts[-1] if starts else 0)
        out = []
        for at, body in githost.owner_comments(view, login):
            out.append((at, body))
        return out if since == 0 else [(at, body) for at, body in out if self.after(at, since)]

    @staticmethod
    def after(iso, epoch):
        try:
            return int(datetime.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()) >= epoch
        except ValueError:
            LOG.info(f"a comment's date could not be read, so the comment is shown: {iso!r}")
            return True

    def login(self, repo):
        """The owner's GitHub login, read once from `gh`; a failure is a GitHostError and no comment counts."""
        if self.owner_login is None:
            self.owner_login = githost.gh_login(repo, command=self.runner.gh)
        return self.owner_login

    def owner_comment_text(self, run):
        """`{owner_comments}` of a revision prompt: the comments since the last revision, then the owner's request text."""
        if not run["workflow_id"] or run["plan_id"]:           # a child's run is not a revision of the design
            return ""
        row = self.get(run["workflow_id"])
        asked = [t["reason"] for t in self.store.transitions_of(row["id"]) if t["to_state"] == "revising"][-1:]
        try:
            comments = [body for _, body in self.comments_since_last_revision(row, current=row["state"] == "revising")]
        except githost.GitHostError as err:
            self.git_failed(row["id"], "owner comments", err, run["id"])
            comments = []
        parts = [*comments, *asked]
        return "\n\n".join(f"- {p.strip()}" for p in parts) or "(none)"

    # --- Start --------------------------------------------------------------------------------------------------

    def start(self, project_id, task_ref):
        """Start a design for a task whose kind has a workflow with a design phase. {workflow_id, run_id} or WorkflowError."""
        _, task, kind = self.gate_start(project_id, task_ref)
        workflow_id = str(uuid.uuid4())
        try:
            self.store.start_workflow(workflow_id, project_id, task_ref, kind)
        except ActiveRun as err:
            self.not_moved("start", err, task=task.key)
            raise WorkflowError(f"{task.key} already has an active workflow") from None
        return self.launch(workflow_id)

    # The `gate_*` methods hold what each of the owner's actions needs before it changes anything: asked by the action itself and by
    # the card of a model's proposal (docs/designs/assistant.md section 3.5).

    def gate_start(self, project_id, task_ref):
        """(project, task, kind) of a design that can be started."""
        project = self.runner.projects.get(project_id)
        if project is None:
            raise WorkflowError(f"{project_id!r} is not a project of the config", 404)
        try:
            task = tracker.fetch_task(self.runner.tracker_command(project), project.tracker_project, task_ref)
        except tracker.TrackerError as err:
            self.store.failure("tracker_error", {"what": "start: fetch", "project": project_id, "error": str(err)}, task=task_ref)
            raise WorkflowError(f"the task could not be read from the tracker: {err}", 502) from None
        kind = task.kind or project.default_kind
        definition = self.config.workflows.get(kind)
        if definition is None or not any(p.name == "design" for p in definition.phases):
            raise WorkflowError(f"the kind {kind!r} has no workflow with a design phase")
        if not task.criteria:
            raise WorkflowError(f"{task.key} has no acceptance criteria: nothing to design against")
        return project, task, kind

    def launch(self, workflow_id, **flags):
        """Dispatch the design run of a workflow in `designing` or `revising`. A refusal ends the workflow `failed` (Retry is the owner's)."""
        row = self.get(workflow_id)
        back = flags.pop("back_to", None)         # a send-back that is refused returns to `rework` with the links it replaced, not to `failed`
        out = self.runner.dispatch(row["project"], row["task_ref"], workflow={"row": row, "phase": self.phase(row), **flags})
        if "run_id" in out:
            return {"workflow_id": workflow_id, "run_id": out["run_id"]}
        try:         # a refusal costs the owner no revision
            refund = {"revisions": max(0, row["revisions"] - 1)} if row["state"] == "revising" else {}
            why = f"the design run was refused at {out['refused']}: {out['message']}"
            if back:
                self.store.transition(workflow_id, "rework", "switchyard", why, expect="revising", **refund, **back)
            else:
                self.store.transition(workflow_id, "failed", "switchyard", why, expect=("designing", "revising"), **refund)
        except StoreError as err:
            self.not_moved("after a refused design run", err, wf=workflow_id)
        raise WorkflowError(f"the design run was refused at {out['refused']}: {out['message']}")

    # --- the outcome of a design run ----------------------------------------------------------------------------

    def on_design_end(self, run, outcome, design):
        """Switchyard's transitions follow recorded outcomes (6.3). A workflow the owner has already stopped is left as it is."""
        row = self.store.workflow(run["workflow_id"])
        if row is None:
            return
        known = {k: design[k] for k in ("path", "branch", "pr") if design.get(k)}
        fields = {f"design_{k}": v for k, v in known.items()}
        try:
            if outcome in ("review_ready", "checks_failed") and design:
                self.store.transition(row["id"], "awaiting_owner", "switchyard", outcome, run["id"], expect=("designing", "revising"),
                                      design_path=design["path"], design_branch=design["branch"], design_pr=design["pr"])
            elif outcome == "stopped":
                self.store.transition(row["id"], "stopped", "switchyard", "the design run was stopped", run["id"], expect=("designing", "revising"))
            else:
                self.store.transition(row["id"], "failed", "switchyard", outcome if outcome != "review_ready" else "no design was produced",
                                      run["id"], expect=("designing", "revising"), **fields)
        except StoreError as err:               # the owner stopped it first, or another outcome landed
            found = self.store.workflow(row["id"])
            state = found["state"] if found else None
            if state == "stopped":
                LOG.info(f"the design run ended ({outcome}) after the workflow was stopped: left as it is", run=run["id"], wf=row["id"])
            else:                               # this run's outcome is lost
                self.store.failure("background_error", {"where": "workflow.on_design_end", "error_type": type(err).__name__, "error": str(err),
                                                        "outcome": outcome, "state": state, "workflow": row["id"]}, run["id"], throttle=True)

    # --- the owner's actions ------------------------------------------------------------------------------------

    def request_changes(self, workflow_id, text):
        with self.lock:
            row, text = self.gate_request_changes(workflow_id, text)
            try:
                self.store.transition(workflow_id, "revising", "owner", text or "see the pull request comments", expect="awaiting_owner",
                                      revisions=row["revisions"] + 1)
            except StoreError as err:
                self.not_moved("request changes", err, wf=workflow_id)
                raise WorkflowError(str(err)) from None
            self.record(self.get(workflow_id), "changes requested",
                        f"changes requested (revision {row['revisions'] + 1}): {text or 'see the pull request comments'}")
            return self.launch(workflow_id, skip_approval=True)

    def gate_request_changes(self, workflow_id, text):
        """(row, the text stripped) of a design whose changes can be requested."""
        row = self.get(workflow_id)
        if row["state"] != "awaiting_owner":
            raise WorkflowError(f"the workflow is {row['state']}: changes can be requested while it awaits you")
        if row["revisions"] >= self.definition(row).max_revisions:
            raise WorkflowError(f"{row['revisions']} revisions are the most this workflow allows (max_revisions)")
        text = (text or "").strip()
        try:
            comments = self.comments_since_last_revision(row)
        except githost.GitHostError as err:
            self.git_failed(workflow_id, "request changes: comments", err, throttle=True)
            raise WorkflowError(f"the pull request's comments could not be read: {err}", 502) from None
        if not text and not comments:
            raise WorkflowError("Request changes needs at least one comment: on the pull request since the last revision, or text here")
        return row, text

    def gate_approve(self, workflow_id, head_sha):
        """(row, project, the plan's entries) of a design that can be approved at `head_sha`."""
        row = self.get(workflow_id)
        if row["state"] != "awaiting_owner":
            raise WorkflowError(f"the workflow is {row['state']}: only a design that awaits you can be approved")
        if not isinstance(head_sha, str) or not head_sha:
            raise WorkflowError("approve names the head commit the page showed", 400)
        project = self.project_of(row)
        try:
            view = githost.pr_view(project.repo, row["design_pr"], command=self.runner.gh)
        except githost.GitHostError as err:
            self.git_failed(workflow_id, "approve: pr view", err, throttle=True)
            raise WorkflowError(f"the pull request could not be read: {err}", 502) from None
        if view.get("state") != "OPEN":
            raise WorkflowError(f"the design pull request is {view.get('state')}: only an open one can be approved")
        if view.get("headRefOid") != head_sha:
            raise WorkflowError("the pull request has moved since you looked: reload the design and approve what you read")
        entries = self.plan_at(project, row, head_sha)
        self.check_plan_against_children(row, entries)
        if self.phase_named(row, "implement") is None:
            raise WorkflowError(f"the workflow of {row['kind']!r} has no implement phase: its children would have no pipeline")
        return row, project, entries

    def approve(self, workflow_id, head_sha):
        """Approve the design at the head the page showed. The plan is parsed from the design file at that commit (6.3)."""
        with self.lock:
            _, _, entries = self.gate_approve(workflow_id, head_sha)
            try:
                self.store.transition(workflow_id, "approved", "owner", f"approved at {head_sha[:8]}", expect="awaiting_owner", approved_sha=head_sha)
            except StoreError as err:
                self.not_moved("approve", err, wf=workflow_id)
                raise WorkflowError(str(err)) from None
            self.record(self.get(workflow_id), "design approved",
                        f"design approved at {head_sha[:8]}: {len(entries)} plan entries ({', '.join(e.id for e in entries)})")
            error = self.create_children(self.get(workflow_id), entries)
        return {"workflow_id": workflow_id, "state": self.get(workflow_id)["state"], "entries": [e.id for e in entries], "children_error": error}

    def plan_at(self, project, row, sha):
        """The plan of the design file at commit `sha` (6.3): WorkflowError when the file cannot be read or the plan does not parse."""
        try:
            githost.fetch_origin(project.repo)
            shown = subprocess.run(["git", "-C", project.repo, "show", f"{sha}:{row['design_path']}"], capture_output=True, encoding="utf-8",
                                   errors="replace", timeout=60, stdin=subprocess.DEVNULL)      # the file need not be UTF-8
            if shown.returncode != 0:
                self.git_failed(row["id"], "design file read", shown.stderr.strip()[-200:], throttle=True)
                raise WorkflowError(f"the design file could not be read at {sha[:8]}: {shown.stderr.strip()[-200:]}", 502)
            return plan.parse(shown.stdout)
        except plan.PlanError as err:
            raise WorkflowError(f"the plan cannot be approved: {err}") from None
        except (githost.GitHostError, OSError, subprocess.TimeoutExpired) as err:
            self.git_failed(row["id"], "design file read", err, throttle=True)
            raise WorkflowError(f"the design file could not be read: {err}", 502) from None

    def phase_named(self, row, name):
        return next((p for p in self.definition(row).phases if p.name == name), None)

    # --- children (6.3, 6.5) ------------------------------------------------------------------------------------

    def child_brief(self, row, entry):
        return (f"{entry.brief}\n\nPart of the design `{row['design_path']}` (pull request #{row['design_pr']})."
                + (f" It depends on the plan entries {', '.join(entry.depends_on)}." if entry.depends_on else ""))

    def child_has_run(self, row, child):
        """The child has a run that is not the design change that sent the workflow back: its entry is what the revision may rewrite."""
        runs = [r for r in self.store.runs_of(row["project"], child["task_ref"] or "") if r["workflow_id"] == row["id"] and r["plan_id"] == child["plan_id"]]
        return bool(runs) and runs[0]["outcome"] != "design_change"

    def check_plan_against_children(self, row, entries):
        """A re-approval may not change an entry whose child has a run (6.3); WorkflowError naming it."""
        have = {c["plan_id"]: c for c in self.store.children_of(row["id"])}
        for entry in entries:
            child = have.get(entry.id)
            if child and child["task_ref"] and child["entry_hash"] != plan.entry_hash(entry) and self.child_has_run(row, child):
                raise WorkflowError(f"{entry.id} was changed, but its child {child['task_key']} already has a run: put the entry back as it was, "
                                    f"or remove it and add a new one")

    def create_children(self, row, entries):
        """The children match the plan (6.3, 6.5). An entry with no child gets a tracker item with the marker `switchyard-child <workflow>/<entry>`
        and no ready label (the row is written before the tracker is asked, and a row without a `task_ref` first looks the marker up, so a crash
        between the two creates no duplicate). An entry whose text changed and whose child has no run updates its item. A child whose entry is gone
        is marked dropped and its ticket says so; one whose entry came back is not dropped. When all match the workflow moves to `implementing`.
        None, or the text of the failure (the workflow stays `approved`)."""
        project = self.project_of(row)
        command, tracker_project = self.runner.tracker_command(project), project.tracker_project
        try:
            listed = None
            for entry in entries:
                have = {c["plan_id"]: c for c in self.store.children_of(row["id"])}
                child = have.get(entry.id)
                if child is None:
                    self.store.add_child(row["id"], entry.id, entry.depends_on, plan.entry_hash(entry))
                elif child["task_ref"]:
                    if child["entry_hash"] != plan.entry_hash(entry):          # no run (checked at Approve): its item takes the new text
                        tracker.update_child(command, tracker_project, child["task_ref"], entry.title, self.child_brief(row, entry), list(entry.criteria))
                        self.store.set_child(row["id"], entry.id, entry_hash=plan.entry_hash(entry))
                    if child["depends_on"] != list(entry.depends_on):
                        self.store.set_child(row["id"], entry.id, depends_on=list(entry.depends_on))
                    if child["dropped_at"]:
                        self.store.set_child(row["id"], entry.id, dropped_at=None)
                    continue
                marker = f"switchyard-child {row['id']}/{entry.id}"
                if listed is None:
                    listed = {t.marker: t for t in tracker.list_children(command, tracker_project, row["task_ref"]) if t.marker}
                found = listed.get(marker)
                if found:
                    ref, key = found.ref, found.key
                else:
                    made = tracker.create_child(command, tracker_project, row["task_ref"], entry.title, self.child_brief(row, entry),
                                                list(entry.criteria), None, marker)
                    ref, key = made["ref"], made["key"]
                self.store.set_child(row["id"], entry.id, task_ref=ref, task_key=key, entry_hash=plan.entry_hash(entry))
            wanted = {e.id for e in entries}
            for child in self.store.children_of(row["id"]):
                if child["plan_id"] not in wanted and not child["dropped_at"]:
                    if child["task_ref"] and not self.runner.tracker_step(project, None, "child dropped", tracker.comment, child["task_ref"],
                                                                          "Switchyard: this entry was removed from the design; close this item if it is not needed."):
                        raise tracker.TrackerError(f"the ticket of {child['task_key']} could not be told that its entry was removed")
                    self.store.set_child(row["id"], child["plan_id"], dropped_at=self.store.now())
        except Exception as err:         # whatever it is, the workflow stays `approved` and the owner is told, not left with a 500
            message = f"the children could not all be made to match the plan: {type(err).__name__}: {err}"
            kind = ("tracker_error" if isinstance(err, tracker.TrackerError) else
                    "git_error" if isinstance(err, githost.GitHostError) else "background_error")
            data = {"what": "children of a design", "workflow": row["id"], "error": message}
            if kind == "background_error":
                data |= {"where": "workflow.create_children", "error_type": type(err).__name__}
            self.store.failure(kind, data, task=self.task_of(row))
            return message
        try:
            self.store.transition(row["id"], "implementing", "switchyard", f"{len(entries)} plan entries have their children", expect="approved")
        except StoreError as err:
            self.not_moved("children made", err, wf=row["id"])
            return str(err)
        self.record(self.get(row["id"]), "child tasks created",
                    f"{len(entries)} child tasks match the plan; run them from the design page once the design is merged")
        self.check_ready(self.get(row["id"]))          # every child that is left may already be ready
        return None

    def design_merged(self, row, project):
        """Whether the design pull request is merged (6.3, Children): the child's worktree is branched from the default branch, which then holds the design."""
        try:
            view = githost.pr_view(project.repo, row["design_pr"], command=self.runner.gh)
            return view.get("state") == "MERGED" and view.get("baseRefName", project.default_branch) == project.default_branch
        except githost.GitHostError as err:
            self.git_failed(row["id"], "design merged", err, throttle=True)
            raise WorkflowError(f"the design pull request could not be read: {err}", 502) from None

    def child_merged(self, project, child):
        """Whether a run of this child has a pull request merged into the default branch. Every run counts, however it ended: the owner can open the
        pull request of one that pushed nothing. A merge the store already has is not asked about again. As for the observer, a branch with an open
        pull request does not count yet."""
        runs = [r for r in self.store.runs_of(project.id, child["task_ref"])
                if r["plan_id"] == child["plan_id"] and r["workflow_id"] == child["workflow_id"]]
        if any(self.seen_merged(r["id"], project) for r in runs):
            return True
        for branch in dict.fromkeys(r["branch"] for r in runs):       # runs share a branch: each is asked once
            try:
                prs = githost.prs_of_branch(project.repo, branch, self.runner.gh)
                if not githost.any_open(prs) and any(p.get("state") == "MERGED" and p.get("baseRefName") == project.default_branch for p in prs):
                    return True
            except githost.GitHostError as err:
                self.git_failed(child["workflow_id"], "child merged", err, throttle=True)
                raise WorkflowError(f"the pull request of {child['task_key']} could not be read: {err}", 502) from None
        return False

    def child_to_run(self, workflow_id, plan_id):
        """(row, the children by plan id, the child) of a child that can be asked to run."""
        row = self.get(workflow_id)
        if row["state"] != "implementing":
            raise WorkflowError(f"the workflow is {row['state']}: children run while it is implementing")
        children = {c["plan_id"]: c for c in self.store.children_of(workflow_id)}
        child = children.get(plan_id)
        if child is None or child["dropped_at"] or not child["task_ref"]:
            raise WorkflowError(f"{plan_id!r} is not a child that can run", 404 if child is None else 409)
        return row, children, child

    def child_blocked(self, row, project, children, child):
        """Why this child cannot run yet, else None: the design's pull request, its own, then its dependencies'."""
        if not self.design_merged(row, project):
            return f"the design pull request #{row['design_pr']} is not merged"
        if self.child_merged(project, child):
            return "its own pull request is already merged"
        for dep in child["depends_on"]:
            if dep in children and not children[dep]["dropped_at"] and not self.child_merged(project, children[dep]):
                return f"{dep} ({children[dep]['task_key']}) has no merged pull request yet"
        return None

    def run_child(self, workflow_id, plan_id):
        """Run one child with the workflow's implement pipeline (6.3): refused, naming the cause, while the design PR or a dependency's is not
        merged. {workflow_id, plan_id, run_id}."""
        row, children, child = self.child_to_run(workflow_id, plan_id)
        project = self.project_of(row)
        # the `gh` reads are made outside the lock, so a slow one does not hold Stop; the state is read again under it
        cause = self.child_blocked(row, project, children, child)
        if cause:
            self.runner.event("dispatch_refused", {"project": project.id, "task_ref": child["task_ref"], "gate": "workflow", "message": cause},
                              task=child["task_key"] or child["task_ref"])
            raise WorkflowError(f"{child['task_key']} cannot run: {cause}")
        with self.lock:
            row, children, child = self.child_to_run(workflow_id, plan_id)
            out = self.runner.dispatch(project.id, child["task_ref"], workflow={"row": row, "phase": self.phase_named(row, "implement"),
                                                                                "plan_id": plan_id, "skip_approval": True})
            if "run_id" not in out:
                raise WorkflowError(f"the child run was refused at {out['refused']}: {out['message']}")
            return {"workflow_id": workflow_id, "plan_id": plan_id, "run_id": out["run_id"]}

    # --- what a child run's end means (6.3) ---------------------------------------------------------------------

    def on_child_end(self, run, outcome, change):
        """`design_change` moves the workflow to `rework` (or adds to it) and says so on the ticket and the design PR; a `review_ready` may make
        every child ready. Anything else leaves the workflow in `implementing`: the child shows in Needs you and the owner re-runs it or stops."""
        row = self.store.workflow(run["workflow_id"])
        # a sent-back child of a `ready` workflow ends here: the workflow stays as it is (send-back.md B14), and a design change is still said below
        if row is None or row["ended_at"] and not (row["state"] == "ready" and outcome == "design_change"):
            LOG.info(f"a child run ended ({outcome}) and its workflow has ended or is gone: nothing moves", run=run["id"], wf=run["workflow_id"])
            return
        child = next((c for c in self.store.children_of(row["id"]) if c["plan_id"] == run["plan_id"]), None)
        if child is not None and child["dropped_at"]:        # its entry is gone: what it found no longer concerns the design
            return
        key = child["task_key"] if child else run["plan_id"]
        if outcome == "design_change":
            try:
                with self.rework_lock:
                    self.store.transition(row["id"], "rework", "switchyard", f"{key}: {change}", run["id"], expect=("implementing", "rework"))
            except StoreError:           # the workflow has moved on (sent back, stopped): the change is still said, where the owner reads it
                self.record(self.get(row["id"]), "a design change is needed",
                            f"{key} needs a design change (the workflow was already {self.get(row['id'])['state']}):\n{change}", run["id"])
                return
            self.record(self.get(row["id"]), "a design change is needed", f"{key} needs a design change:\n{change}", run["id"])
        elif outcome == "review_ready":
            self.check_ready(row, run["id"])

    def check_ready(self, row, run_id=None):
        """`implementing` to `ready` when every child that is not dropped is done (6.3): its newest run ended `review_ready`, or its newest run has
        ended and the pull request of one of its runs was seen merged into the default branch (a run the owner merged, whoever opened the pull
        request: `run_child` refuses to run that child again). Asked at the end of a child run and at every scheduler tick, from the store only."""
        if self.get(row["id"])["state"] != "implementing":
            return
        children = [c for c in self.store.children_of(row["id"]) if not c["dropped_at"]]
        project = self.runner.projects.get(row["project"])
        for child in children:
            runs = [r for r in self.store.runs_of(row["project"], child["task_ref"] or "")
                    if r["workflow_id"] == row["id"] and r["plan_id"] == child["plan_id"]]
            if not runs or not runs[0]["ended_at"]:
                return
            if runs[0]["outcome"] != "review_ready" and not (project and any(self.seen_merged(r["id"], project) for r in runs)):
                return
        if not children:
            return
        try:
            self.store.transition(row["id"], "ready", "switchyard", f"all {len(children)} children are ready for review or merged", run_id, expect="implementing")
        except StoreError as err:
            self.not_moved("ready", err, wf=row["id"])
            return
        self.record(self.get(row["id"]), "every child is ready for review or merged",
                    f"every child is ready for review or merged ({', '.join(c['task_key'] for c in children)})", run_id)

    def seen_merged(self, run_id, project):
        """Whether the observer saw the run's pull request merged into the default branch (`pr_closed`; one written before it had `base` does not
        say so)."""
        return any(e["data"].get("state") == "MERGED" and e["data"].get("base") == project.default_branch for e in self.store.events(run_id, "pr_closed"))

    def unmerged_child_runs(self, row):
        """The runs whose branches the observer watches for a merge: of each child that is not dropped, the newest ended run of every branch that
        has no run seen merged. With or without a pull request that Switchyard opened (6.3)."""
        project = self.runner.projects.get(row["project"])
        if project is None:
            if row["id"] not in self.unwatched:          # asked at every scheduler tick: said once
                self.unwatched.add(row["id"])
                LOG.warn(f"project {row['project']!r} is not in the config: no merge of a piece of this design is looked for", wf=row["id"])
            return []
        out = []
        for child in self.store.children_of(row["id"]):
            if child["dropped_at"] or not child["task_ref"]:
                continue
            runs = [r for r in self.store.runs_of(row["project"], child["task_ref"])
                    if r["workflow_id"] == row["id"] and r["plan_id"] == child["plan_id"] and r["ended_at"]]
            merged = {r["branch"] for r in runs if self.seen_merged(r["id"], project)}
            out.extend({r["branch"]: r for r in reversed(runs) if r["branch"] not in merged}.values())         # `runs_of` is newest first
        return out

    def design_changes(self, row):
        """The texts of the `design_change` outcomes since the workflow entered `rework`, oldest first."""
        moves = self.store.transitions_of(row["id"])
        first = max((i for i, t in enumerate(moves) if t["to_state"] != "rework"), default=-1) + 1
        return [t["reason"] for t in moves[first:] if t["to_state"] == "rework"]

    def shown_changes(self, row, shown):
        """The design changes to act on. `shown`: those a confirmed card showed, refused when a child's end has added one since. Asked under
        `rework_lock`, which that end takes, and held until the transition."""
        changes = self.design_changes(row)
        if shown is not None and changes != shown:
            LOG.info("the design changes are not those a card showed: refused", wf=row["id"])
            raise WorkflowError("the design changes are not those the card showed: propose it again")
        return changes

    def send_back(self, workflow_id, shown=None):
        """Send back to design (6.3): a revision with the design changes as its first comments. The design PR is merged by now, so it runs on a
        new branch from the default branch and opens a new draft PR."""
        with self.lock:
            with self.rework_lock:
                row = self.gate_send_back(workflow_id)
                reason = "\n\n".join(self.shown_changes(row, shown)) or "a design change was needed"
                old = row["design_pr"]
                try:
                    self.store.transition(workflow_id, "revising", "owner", f"sent back to design (replaces pull request #{old}): {reason}",
                                          expect="rework", revisions=row["revisions"] + 1, design_branch=None, design_pr=None)
                except StoreError as err:
                    self.not_moved("send back", err, wf=workflow_id)
                    raise WorkflowError(str(err)) from None
            self.record(row, "sent back to design", f"sent back to design (revision {row['revisions'] + 1}); a new pull request replaces #{old}:\n{reason}")
            return self.launch(workflow_id, skip_approval=True, back_to={"design_branch": row["design_branch"], "design_pr": old})

    def dismiss(self, workflow_id, reason, shown=None):
        """Dismiss the design changes (6.3): back to `implementing` with the owner's reason."""
        with self.lock:
            with self.rework_lock:
                row = self.gate_dismiss(workflow_id, reason)
                self.shown_changes(row, shown)
                try:
                    self.store.transition(workflow_id, "implementing", "owner", reason.strip()[:2000], expect="rework")
                except StoreError as err:
                    self.not_moved("dismiss", err, wf=workflow_id)
                    raise WorkflowError(str(err)) from None
            self.record(row, "design changes dismissed", f"design changes dismissed: {reason.strip()}")
            self.check_ready(self.get(workflow_id))
        return {"workflow_id": workflow_id, "state": self.get(workflow_id)["state"]}

    def stop(self, workflow_id, reason=""):
        """Stop: a design run in progress is stopped first; children already created stay in the tracker (6.3)."""
        with self.lock:
            self.gate_stop(workflow_id)
            for run in self.store.runs(active_only=True):
                if run["workflow_id"] == workflow_id:
                    refused = self.runner.stop(run["id"]).get("error")
                    if refused and not self.store.require_run(run["id"])["ended_at"]:        # a restart or a stop of the server came first: the run goes on after it, so its workflow is not stopped (one that has ended meanwhile is no obstacle)
                        raise WorkflowError(refused)
                    self.runner.join(run["id"], 30)          # its outcome may move the workflow first: the stop is then of what it became
            try:
                self.store.transition(workflow_id, "stopped", "owner", reason.strip() or "stopped by you",
                                      expect=("designing", "awaiting_owner", "revising", "approved", "implementing", "rework"))
            except StoreError as err:
                self.not_moved("stop", err, wf=workflow_id)
                if not self.get(workflow_id)["ended_at"]:      # the stopped run's own end ended it first: the stop took effect
                    raise WorkflowError(str(err)) from None
            self.record(self.get(workflow_id), "workflow stopped", f"workflow stopped: {reason.strip() or 'by the owner'}")
        return {"workflow_id": workflow_id, "state": self.get(workflow_id)["state"]}

    def retry(self, workflow_id):
        """Retry after `failed`: the design pipeline runs again on the same branch and PR; `revisions` is unchanged (6.3)."""
        with self.lock:
            row = self.gate_retry(workflow_id)
            if row["state"] == "approved":          # the children that are missing are made; the others stay (6.3)
                error = self.create_children(row, self.plan_at(self.project_of(row), row, row["approved_sha"]))
                return {"workflow_id": workflow_id, "state": self.get(workflow_id)["state"], "children_error": error}
            try:
                self.store.transition(workflow_id, "designing", "owner", "retry", expect="failed")
            except StoreError as err:
                self.not_moved("retry", err, wf=workflow_id)
                raise WorkflowError(str(err)) from None
            started = any(r["workflow_id"] == workflow_id for r in self.store.runs_of(row["project"], row["task_ref"]))
            return self.launch(workflow_id, skip_approval=started)        # a start that was refused is checked in full, as a Start is

    def gate_send_back(self, workflow_id):
        row = self.get(workflow_id)
        if row["state"] != "rework":
            raise WorkflowError(f"the workflow is {row['state']}: only one that needs rework can be sent back")
        if row["revisions"] >= self.definition(row).max_revisions:
            raise WorkflowError(f"{row['revisions']} revisions are the most this workflow allows (max_revisions)")
        if any(r["workflow_id"] == workflow_id and r["plan_id"] for r in self.store.runs(active_only=True)):
            raise WorkflowError("a child run is still going against the design that would be replaced: stop it first")
        return row

    def gate_dismiss(self, workflow_id, reason):
        row = self.get(workflow_id)
        if row["state"] != "rework":
            raise WorkflowError(f"the workflow is {row['state']}: only one that needs rework can be dismissed")
        if not (reason or "").strip():
            raise WorkflowError("Dismiss needs a reason")
        return row

    def gate_stop(self, workflow_id):
        row = self.get(workflow_id)
        if row["ended_at"]:
            raise WorkflowError(f"the workflow is {row['state']}: nothing to stop")
        if self.runner.restarting:                       # its run could not be stopped now (`Runner.stop`)
            raise WorkflowError("the server is restarting to apply settings")
        return row

    def gate_retry(self, workflow_id):
        row = self.get(workflow_id)
        if row["state"] not in ("approved", "failed"):
            raise WorkflowError(f"the workflow is {row['state']}: only a failed one can be retried")
        return row

    # --- what the page shows ------------------------------------------------------------------------------------

    def listing(self):
        """For `/api/state`: every workflow, those that have not ended first, then the ended ones from the last that ended. The page counts and opens
        the finished ones, and a failed design waits for Retry however long ago it ended (Needs you lists it)."""
        rows = self.store.workflows()
        live = [r for r in rows if not r["ended_at"]]
        ended = sorted((r for r in rows if r["ended_at"]), key=lambda r: r["ended_at"], reverse=True)
        return [self.view(r) for r in [*live, *ended]]

    def view(self, row):
        runs = self.store.runs_of_workflow(row["id"])
        design = [r for r in runs if not r["plan_id"]]
        try:
            snap = json.loads(design[-1]["task_snapshot"]) if design else {}      # the task as the latest design run saw it: Needs you names the design by it
        except ValueError:
            snap = {}
        return {k: row[k] for k in ("id", "project", "task_ref", "kind", "state", "design_path", "design_pr", "approved_sha", "revisions",
                                    "created_at", "ended_at")} | {"runs": len(runs), "active_runs": sum(1 for r in runs if not r["ended_at"]),      # the drawer reloads when a child run starts or ends
                                                                  "key": snap.get("key"), "title": snap.get("title"),
                                                                  "children": [{"plan_id": c["plan_id"], "task_ref": c["task_ref"], "task_key": c["task_key"], "depends_on": c["depends_on"],
                                                                                "dropped": bool(c["dropped_at"])} for c in self.store.children_of(row["id"])]}

    def document(self, row):
        """The design as the page shows it: {head_sha, text, plan, plan_error, comments}. Each part that cannot be read is null, with its reason
        in `problems`, so a failing `gh` still lets the owner Stop."""
        out: dict[str, Any] = {"head_sha": None, "text": None, "plan": None, "plan_error": None, "comments": [], "problems": []}
        if not row["design_pr"] or not row["design_path"]:
            return out
        project = self.project_of(row)
        try:
            view = githost.pr_view(project.repo, row["design_pr"], command=self.runner.gh)
            out["head_sha"] = view.get("headRefOid") or None
            out["comments"] = [{"at": at, "body": body} for at, body in self.comments_since_last_revision(row, view=view)]
        except githost.GitHostError as err:
            self.git_failed(row["id"], "document: pr view", err, throttle=True)
            out["problems"].append(str(err))
        ref = out["head_sha"] or (f"refs/heads/{row['design_branch']}" if row["design_branch"] else None)
        if ref is None:
            out["problems"].append("the design has no branch and the pull request could not be read")
            return out

        def show():
            return subprocess.run(["git", "-C", project.repo, "show", f"{ref}:{row['design_path']}"], capture_output=True, encoding="utf-8",
                                  errors="replace", timeout=60, stdin=subprocess.DEVNULL)      # the file need not be UTF-8
        try:
            shown = show()
            if shown.returncode != 0 and out["head_sha"]:      # a commit the owner pushed on GitHub is not here until fetched
                githost.fetch_origin(project.repo)
                shown = show()
        except (OSError, subprocess.TimeoutExpired, githost.GitHostError) as err:
            self.git_failed(row["id"], "design file read", err, throttle=True)
            out["problems"].append(f"the design file could not be read: {err}")
            return out
        if shown.returncode != 0:
            self.git_failed(row["id"], "design file read", shown.stderr.strip()[-200:], throttle=True)
            out["problems"].append(f"the design file could not be read: {shown.stderr.strip()[-200:]}")
            return out
        out["text"] = shown.stdout[:400_000]
        try:
            out["plan"] = [{"id": e.id, "title": e.title, "brief": e.brief, "criteria": list(e.criteria), "depends_on": list(e.depends_on)}
                           for e in plan.parse(shown.stdout)]
        except plan.PlanError as err:
            LOG.info(f"the plan of the design does not parse: {err}", wf=row["id"])
            out["plan_error"] = str(err)
        return out

    def detail(self, workflow_id):
        row = self.get(workflow_id)
        runs = self.store.runs_of_workflow(workflow_id)
        scores = {r["id"]: self.store.scores_of(r["id"]) for r in runs}
        run_rows = [{"id": r["id"], "outcome": r["outcome"], "started_at": r["started_at"], "ended_at": r["ended_at"], "plan_id": r["plan_id"]}
                    for r in runs]
        children = self.store.children_of(workflow_id)
        reviews = [{"run_id": r["id"], "stage": s["name"], "seq": s["seq"], "output": s["output"]}
                   for r in runs for s in self.store.stages(r["id"]) if any(x["seq"] == s["seq"] for x in scores[r["id"]])]
        return dict(self.view(row), figures=self.runner.figures_for(self.store.runs_of_workflow(workflow_id)), design_branch=row["design_branch"], transitions=self.store.transitions_of(workflow_id),
                    runs=run_rows, scores=scores, max_revisions=self.definition(row).max_revisions,
                    children=children, design_changes=self.design_changes(row) if row["state"] == "rework" else [],
                    reviews=reviews, graph=graph(row["state"], run_rows, reviews, children), document=self.document(row))
