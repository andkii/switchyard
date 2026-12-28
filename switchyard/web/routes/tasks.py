"""Tasks as the page reads them: the open task of the last read, the task drawer, the closed tasks and the task view (workflow.md 5A, 5B).

A mixin of `Handler` (`web/__init__.py`): its methods use the same `self` (request, server, send_json).
"""

from dataclasses import asdict

from .. import taskview
from ...integrations import tracker
from ...core.model import CLOSED_CATEGORIES

CLOSED_LIMIT = 50                  # workflow.md 5B.4
from .base import RouteBase


class TaskRoutes(RouteBase):
    def open_task(self, project, ref):
        """The open task of the collector's last read, or None."""
        tasks = self.server.collector.snapshot()[1]["tasks"].get(project)
        return next((t for t in tasks if t["ref"] == ref), None) if isinstance(tasks, list) else None

    def task_read_failure(self, project, ref, err):
        """The tracker did not give a task: an event under the task's key when the collector's last read has it, else under the ref."""
        key = (self.open_task(project, ref) or {}).get("key") or ref
        # a ref can be the same in two projects, so the project is in the data and, through it, in the throttle's key
        self.failure("tracker_error", {"what": "task view", "project": project, "error": str(err)}, task=key, throttle=True)

    def task_detail(self, project_id, ref):
        """GET /api/tasks/<project>/<ref>[?fresh]: the tracker's `fetch` for one task (brief and criteria included)."""
        config = self.server.collector.config
        project = next((p for p in config.projects if p.id == project_id), None)
        if project is None:
            return self.send_json(404, {"error": f"unknown project {project_id!r}"})
        if "fresh" in self.query:
            self.server.task_views.drop(project_id, ref)       # the drawer's Reload asks for a new read
        runner = self.server.runner

        def approval_row():
            return runner.approvals.row(project_id, ref) if runner is not None else None

        try:
            # The row is read before the text, as in /api/state: an approval tells `saw` its text before it writes its record,
            # so the text read afterwards is never older than the row.
            row = approval_row()
            task = self.server.task_views.task(project, ref)
            latest = approval_row()
            if (latest or {}).get("version") != (row or {}).get("version"):     # an approval landed during the read: pair it with its text
                task = self.server.task_views.task(project, ref)
            row = latest      # the same version can still have changed: a tracker copy sets `mirror` and `tries`
        except tracker.TrackerError as err:
            self.log_message("task %s/%s: %s", project_id, ref, err)
            self.task_read_failure(project_id, ref, err)
            return self.send_json(502, {"error": str(err)})
        if isinstance(task, dict):     # the approval is Switchyard's, so it is read now, not from the 30 s cache
            task = tracker.with_approval(task, row)
        return self.send_json(200, task)

    def closed_tasks(self, project_id):
        """GET /api/closed/<project>: the newest CLOSED_LIMIT completed or cancelled tasks (workflow.md 5B.4). Read on
        demand when the page's Closed fold opens, never by the collector."""
        project = next((p for p in self.server.collector.config.projects if p.id == project_id), None)
        if project is None:
            return self.send_json(404, {"error": f"unknown project {project_id!r}"})
        try:
            tasks, _ = tracker.list_tasks(self.server.collector.config.trackers[project.tracker], project.tracker_project,
                                          CLOSED_CATEGORIES, limit=CLOSED_LIMIT)
        except tracker.TrackerError as err:
            self.log_message("closed %s: %s", project_id, err)
            # the project is in `what`, so the throttle holds back a repeat of this project's read only
            self.failure("tracker_error", {"what": f"closed tasks:{project_id}", "error": str(err)}, throttle=True)
            return self.send_json(502, {"error": str(err)})
        return self.send_json(200, {"tasks": [asdict(t) for t in tasks]})

    def task_view(self, project_id, ref):
        """GET /api/tasks/<project>/<ref>/view: the task, its children, and its open PRs and sessions (workflow.md 5A)."""
        try:
            return self.send_json(200, self.server.task_views.view(project_id, ref))
        except taskview.UnknownProject:
            return self.send_json(404, {"error": f"unknown project {project_id!r}"})
        except tracker.TrackerError as err:
            self.log_message("task view %s/%s: %s", project_id, ref, err)
            self.task_read_failure(project_id, ref, err)
            return self.send_json(502, {"error": str(err)})
