"""Approval of a task from the page (design workflow.md 5F.1): Switchyard's own record, copied to the tracker as its ready mark.

The store row is the source of truth. The tracker's copy is made right after, and a copy that fails is retried by the collector
(`retry`), at most a few rows a pass and no row more than once a minute, backing off to ten minutes, so Plane's request limit
is not spent on retries (S§6.3).
"""
import time

from . import tracker
from .model import OPEN_CATEGORIES

RETRY_ROWS = 5            # rows tried in one pass
BACKOFF_FIRST_S = 60      # after a first failure; it doubles per failure
BACKOFF_MAX_S = 600


class ApprovalError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Approvals:
    def __init__(self, config, store, clock=time.time, log=None):
        self.config, self.store, self.clock = config, store, clock
        self.projects = {p.id: p for p in config.projects}
        self.log = log or (lambda message: None)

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

    def open_task(self, project, task_ref):
        try:
            task = tracker.fetch_task(self.command(project), project.tracker_project, task_ref)
        except (tracker.TrackerError, ValueError) as err:
            raise ApprovalError(502, f"the task could not be read from the tracker: {err}") from None
        if task.category not in OPEN_CATEGORIES:
            raise ApprovalError(409, f"{task.key} is in a {task.category} state: only an open task can be approved or withdrawn")
        return task

    def approve(self, project_id, task_ref, by="owner", run_id=None, rule=None):
        """Approve a task: the record first, then the tracker's copy. {key, mirrored, mirror_error?}."""
        project = self.project(project_id)
        task = self.open_task(project, task_ref)
        return self.change(project, task, "approved", by, run_id, rule)

    def withdraw(self, project_id, task_ref):
        project = self.project(project_id)
        task = self.open_task(project, task_ref)
        return self.change(project, task, "withdrawn", "owner", None, None)

    def change(self, project, task, state, by, run_id, rule):
        version = self.store.put_approval(project.id, task.ref, state, by, run_id, rule)
        self.store.event("owner_action", {"action": "approve" if state == "approved" else "withdraw", "project": project.id,
                                          "task_ref": task.ref, "key": task.key, "by": by}, None)
        error = self.copy(project, task.ref, state, version)
        return {"key": task.key, "state": state, "mirrored": error is None, **({"mirror_error": error} if error else {})}

    def copy(self, project, task_ref, state, version):
        """Make the tracker's mark match `state`; None when it does, else the error (the row stays pending, to be retried)."""
        try:
            tracker.mark_ready(self.command(project), project.tracker_project, task_ref, state == "approved")
        except (tracker.TrackerError, ValueError) as err:
            row = self.store.approval(project.id, task_ref)
            tries = (row["tries"] if row and row["version"] == version else 0) + 1
            delay = min(BACKOFF_FIRST_S * 2 ** (tries - 1), BACKOFF_MAX_S)
            self.store.mirror_failed(project.id, task_ref, version, int(self.clock()) + delay)
            self.store.event("tracker_error", {"what": "mark_ready", "project": project.id, "task_ref": task_ref, "error": str(err)})
            return str(err)
        self.store.mirror_ok(project.id, task_ref, version)
        return None

    def retry(self):
        """Copy the rows whose tracker call failed, a few at a time (called by the collector after it reads the tasks)."""
        done = 0
        for row in self.store.pending_mirrors(int(self.clock()), RETRY_ROWS):
            project = self.projects.get(row["project"])
            if project is None:
                continue
            if self.copy(project, row["task_ref"], row["state"], row["version"]) is None:
                done += 1
        return done
