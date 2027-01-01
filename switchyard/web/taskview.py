"""The task view: one task with its children, open PRs and sessions (design workflow.md section 5A)."""
import re
import threading
import time
from dataclasses import asdict

from ..integrations import tracker

TTL_S = 30      # how long the tracker part of a view is kept; chosen, not measured


def matches(key, text):
    """True when the task key appears in text (a branch or a session name), compared case-insensitively, with no
    letter, digit or `_` immediately before or after it (section 5A.1)."""
    return bool(key) and bool(text) and re.search(
        r"(?<![A-Za-z0-9_])" + re.escape(key) + r"(?![A-Za-z0-9_])", text, re.IGNORECASE) is not None


class UnknownProject(KeyError):
    pass


class TaskViews:
    """Builds views. The tracker part (task and children) is cached per (project, ref) for TTL_S seconds; a failed
    call is never cached. PRs and sessions come from the collector's last read, so no process is started."""

    def __init__(self, collector, clock=time.monotonic, runs=None, store=None):
        self.collector = collector
        self.store = store             # where a failed read is recorded; None when runs are not configured
        self.runs = runs               # runs(project id, task ref) -> the task's runs, newest first; None when runs are not configured
        self.clock = clock
        self.cache = {}        # (project, ref) -> (time, task and children): kept only when both calls worked
        self.tasks = {}        # (project, ref) -> (time, task): kept when fetch worked, so a failing list_children
                               # does not also repeat fetch on every request
        self.flights = {}      # (project, ref) -> lock held while the tracker is read for it
        self.sightings = {}    # (project, ref) -> how many times `saw` was told the task: a read that began before the last one is not kept
        self.lock = threading.Lock()

    def drop(self, project_id, ref):
        """Forget a task's cached tracker part, after an action that changed the task."""
        with self.lock:
            key = (project_id, ref)
            self.sightings[key] = self.sightings.get(key, 0) + 1          # a read in flight holds the old text: it is not kept
            self.cache.pop(key, None)
            self.tasks.pop(key, None)

    def clear(self):
        """Forget every cached task: a save may have pointed a project at another tracker."""
        with self.lock:
            for key in {*self.cache, *self.tasks, *self.flights}:
                self.sightings[key] = self.sightings.get(key, 0) + 1          # a read in flight is not kept
            self.cache.clear()
            self.tasks.clear()

    def saw(self, project_id, task):
        """A newer read of a task than what is cached or being read (an approval reads it): it is the cached one now."""
        key = (project_id, task.ref)
        with self.lock:
            self.sightings[key] = self.sightings.get(key, 0) + 1
            self.cache.pop(key, None)
            self.tasks[key] = (self.clock(), asdict(task))

    def tracker_part(self, project, ref):
        key = (project.id, ref)
        with self.lock:
            flight = self.flights.setdefault(key, threading.Lock())
        with flight:                    # one tracker read per task at a time; a waiting request then hits the cache
            return self.read_tracker_part(project, ref)

    def task(self, project, ref):
        """The task as a dict, from the cache when it is under TTL_S old, else from the tracker's `fetch`. The
        drawer and the view use it both, so opening a task fetches it once."""
        key, now = (project.id, ref), self.clock()
        with self.lock:
            kept, sighted = self.tasks.get(key), self.sightings.get(key)
        if kept and now - kept[0] < TTL_S:
            return kept[1]
        command = self.collector.config.trackers[project.tracker]
        task = asdict(tracker.fetch_task(command, project.tracker_project, ref))   # TrackerError: no view
        with self.lock:
            if self.sightings.get(key) != sighted:          # `saw` or `drop` came while the tracker was read: not kept
                kept = self.tasks.get(key)
                return kept[1] if kept else task
            self.tasks = {k: v for k, v in self.tasks.items() if now - v[0] < TTL_S}
            self.tasks[key] = (now, task)
        return task

    def read_tracker_part(self, project, ref):
        key, now = (project.id, ref), self.clock()
        with self.lock:
            hit = self.cache.get(key)
            if hit and now - hit[0] < TTL_S:
                return hit[1]
            sighted = self.sightings.get(key)
        command = self.collector.config.trackers[project.tracker]
        part = {"task": self.task(project, ref)}
        try:
            part.update(children=[asdict(t) for t in tracker.list_children(command, project.tracker_project, ref)],
                        children_error=None)
        except tracker.TrackerError as err:
            if self.store is not None:
                self.store.failure("tracker_error", {"what": "task view: children", "project": project.id, "error": str(err)},
                                   task=part["task"]["key"], throttle=True)
            part.update(children=None, children_error=str(err))
        if part["children_error"] is None:      # a failed list_children is asked again next time, not cached
            with self.lock:
                if self.sightings.get(key) == sighted:          # not when `saw` came during these reads
                    self.cache = {k: v for k, v in self.cache.items() if now - v[0] < TTL_S}
                    self.cache[key] = (now, part)
        return part

    def view(self, project_id, ref):
        project = next((p for p in self.collector.config.projects if p.id == project_id), None)
        if project is None:
            raise UnknownProject(project_id)
        part = self.tracker_part(project, ref)
        key = part["task"]["key"]
        _, state = self.collector.snapshot()
        prs = state["prs"].get(project.id)
        return dict(part,
                    prs=[pr for pr in prs if matches(key, pr["branch"]) or matches(key, pr["title"])] if isinstance(prs, list) else [],
                    prs_error=prs.get("error") if isinstance(prs, dict) else None,
                    runs=self.runs(project.id, ref) if self.runs else [],
                    sessions=[s for s in state["hand_sessions"]
                              if s.get("project") == project.id and matches(key, s.get("name"))])
