"""Approval of a task from the page (design workflow.md 5F.1): Switchyard's own record, copied to the tracker as its ready mark.

The store row is the source of truth. The tracker's copy is made right after, and a copy that fails is retried by the collector
(`retry`), at most a few rows a pass and no row more than once a minute, backing off to ten minutes, so Plane's request limit
is not spent on retries (S§6.3).
"""
import threading
import time

from ..integrations import tracker
from ..core.model import OPEN_CATEGORIES, assistant_act

RETRY_ROWS = 3            # rows tried in one pass
MAX_TRIES = 8             # then the copy is given up on; Approve or Withdraw again is the owner's retry
BACKOFF_FIRST_S = 60      # after a first failure; it doubles per failure
BACKOFF_MAX_S = 600


class ApprovalError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Approvals:
    def __init__(self, config, store, clock=time.time):
        self.config, self.store, self.clock = config, store, clock
        self.projects = {p.id: p for p in config.projects}
        self.lock = threading.RLock()       # a change and its tracker copy, or a retry, one at a time: copies cannot land out of order
        self.retrying = threading.Lock()
        self.approving = {}       # (project, task ref) -> lock held from an approval's read of the task to its record
        self.on_read = lambda project_id, task: None     # told the task as an approval read it; the collector's `saw_task` and the drawer's `saw` when served

    def reconfigure(self, config):
        """Take a saved config (S§6.1)."""
        self.projects = {p.id: p for p in config.projects}
        self.config = config

    def rows(self, project_id):
        """{task_ref: row} for the page's state and the runner's gate."""
        return self.store.approvals(project_id)

    def row(self, project_id, task_ref):
        return self.store.approval(project_id, task_ref)

    def project(self, project_id):
        project = self.projects.get(project_id)
        if project is None:
            raise ApprovalError(404, f"unknown project {project_id!r}")
        return project

    def command(self, project):
        return self.config.trackers[project.tracker]

    def open_task(self, project, task_ref, action):
        """The task as the tracker has it now, when it is open. `action` (approve or withdraw) names the failure of the read."""
        try:
            task = tracker.fetch_task(self.command(project), project.tracker_project, task_ref)
        except (tracker.TrackerError, ValueError) as err:
            self.store.failure("tracker_error", {"what": f"{action}: fetch", "project": project.id, "task_ref": task_ref, "error": str(err)},
                               task=task_ref)
            raise ApprovalError(502, f"the task could not be read from the tracker: {err}") from None
        if task.ref != task_ref:       # another spelling (`007` for `7`) would miss what the store holds about the task
            raise ApprovalError(404, f"name the task by its ref, {task.ref!r}")
        if task.category not in OPEN_CATEGORIES:
            raise ApprovalError(409, f"{task.key} is in a {task.category} state: only an open task can be approved or withdrawn")
        return task

    def approve(self, project_id, task_ref, by="owner", run_id=None, rule=None, digest=None):
        """Approve a task: the record first, then the tracker's copy. {key, mirrored, mirror_error?}. With `digest`, only the text
        it names: the one a card showed."""
        project = self.project(project_id)
        # one approval of a task at a time: one that read the text before an edit cannot record it over a later one's
        with self.approving.setdefault((project.id, task_ref), threading.Lock()):
            task = self.open_task(project, task_ref, "approve")
            self.on_read(project.id, task)          # before the record, so the page never sees the new record beside the older text
            if digest is not None and task.digest != digest:
                raise ApprovalError(409, f"the title, brief or criteria of {task.key} changed since the card was made: propose it again")
            return self.change(project, task, "approved", by, run_id, rule)

    def approve_by_policy(self, project_id, task_ref, rule, judge, record):
        """A project's setting approves (automation.md section 3). `judge(task, row)` is asked about the task as the tracker has it now
        and the row as it is when the record would be written, under the lock a withdrawal writes under, so that a click made meanwhile
        is not written over. It answers "" to approve. `record(task)` writes the approval's event in the transaction of its row, so that
        neither is kept without the other. Returns (task, its answer); TrackerError when the task cannot be read."""
        project = self.project(project_id)
        with self.approving.setdefault((project.id, task_ref), threading.Lock()):
            task = tracker.fetch_task(self.command(project), project.tracker_project, task_ref)
            self.on_read(project.id, task)
            with self.lock:
                verdict = judge(task, self.store.approval(project.id, task.ref))
                if verdict == "":       # `judge` approves only over no row or a lapsed one, so this is never a second click
                    with self.store.transaction():
                        self.store.put_approval(project.id, task.ref, "approved", "policy", None, rule, task.digest)
                        record(task)
                    self.copy(project, task.ref)
            return task, verdict

    def withdraw(self, project_id, task_ref, by="owner"):
        project = self.project(project_id)
        task = self.open_task(project, task_ref, "withdraw")
        return self.change(project, task, "withdrawn", by, None, None)

    def change(self, project, task, state, by, run_id, rule):
        action = "approve" if state == "approved" else "withdraw"
        unchanged = False
        with self.lock:
            row = self.store.approval(project.id, task.ref)
            # a second click: no new version, no new event, no reset backoff. An approval that has lapsed is made anew.
            # The assistant changes no one's standing record to its own: an owner's approval stays the owner's.
            if row and row["state"] == state and (row["by"] == by or by == "assistant") and not tracker.lapsed(row, task.digest):
                unchanged = by == "assistant"           # its answer says so: no act of its own was made
                error = None if row["mirror"] == "ok" else self.copy(project, task.ref)      # a pending copy is tried again at once
            else:
                with self.store.transaction():          # the assistant's record with its row, so that neither is kept without the other
                    self.store.put_approval(project.id, task.ref, state, by, run_id, rule, task.digest if state == "approved" else None)
                    if by == "assistant":
                        self.store.event("policy_action", assistant_act(action, project.id, task.ref, None, key=task.key), task=task.key)
                if by == "owner":       # a policy's or the assistant's approval is not the owner's act: its record is a `policy_action`
                    self.store.event("owner_action", {"action": action, "project": project.id, "task_ref": task.ref, "key": task.key, "by": by}, None)
                error = self.copy(project, task.ref)
        return {"key": task.key, "state": state, "mirrored": error is None, **({"mirror_error": error} if error else {}),
                **({"unchanged": True} if unchanged else {})}

    def copy(self, project, task_ref):
        """Make the tracker's mark match the row as it is now; None when it does, else the error (the row stays pending, to be
        retried). The row is read inside the lock, so a copy always writes the newest state."""
        with self.lock:
            row = self.store.approval(project.id, task_ref)
            if row is None:
                return None
            try:
                tracker.mark_ready(self.command(project), project.tracker_project, task_ref, row["state"] == "approved")
            except Exception as err:            # any failure leaves the row pending: it must not become a 500 or end the retry pass
                delay = min(BACKOFF_FIRST_S * 2 ** row["tries"], BACKOFF_MAX_S)
                self.store.mirror_failed(project.id, task_ref, row["version"], int(self.clock()) + delay)
                self.store.event("tracker_error", {"what": "mark_ready", "project": project.id, "task_ref": task_ref, "error": str(err)})
                if row["tries"] + 1 == MAX_TRIES:      # `retry` leaves the row alone from now on: say so, once
                    self.store.failure("tracker_error", {"what": "mark_ready given up", "project": project.id, "task_ref": task_ref,
                                                         "error": str(err)}, task=self.key_of(project.id, task_ref))
                return str(err)
            self.store.mirror_ok(project.id, task_ref, row["version"])
            return None

    def key_of(self, project_id, task_ref):
        """The task's key, from the newest event of an approval or withdrawal of it; the ref when there is none."""
        events = sorted(self.store.events(kind="owner_action") + self.store.events(kind="policy_action"), key=lambda e: e["id"])
        return next((e["data"]["key"] for e in reversed(events)
                     if e["data"].get("project") == project_id and e["data"].get("task_ref", e["data"].get("ref")) == task_ref
                     and e["data"].get("key")), task_ref)            # `policy_action` names the task `ref`

    def retry(self):
        """Copy the rows whose tracker call failed, a few at a time, giving up on a row after MAX_TRIES failures (an error that
        does not pass, a label that does not exist, a task deleted)."""
        done = 0
        for row in self.store.pending_mirrors(int(self.clock()), RETRY_ROWS, MAX_TRIES):
            project = self.projects.get(row["project"])
            if project is not None and self.copy(project, row["task_ref"]) is None:
                done += 1
        return done

    def retry_async(self):
        """`retry` on its own thread, so slow tracker calls never hold up the collector's refresh; one pass at a time."""
        if not self.retrying.acquire(blocking=False):
            return

        def run():
            try:
                self.retry()
            except Exception as err:
                self.store.failure("background_error", {"where": "approvals.retry", "error_type": type(err).__name__, "error": str(err)},
                                   throttle=True)
            finally:
                self.retrying.release()
        threading.Thread(target=run, name="approvals-retry", daemon=True).start()
