"""Refresh the read-only sources, each in its own thread on its own interval, and hold the dashboard state (P1).
A slow source (a tracker paging through a large project) never delays another.

Nothing here is stored: every value comes from its source of truth on each refresh (design D5).
"""
import json
import os
import threading
import time
from typing import Any, Callable
from dataclasses import asdict

from ..integrations import githost, tracker
from ..core import logs
from ..agents.drivers import claude, codex
from ..core.model import OPEN_CATEGORIES

# Seconds from the start of one refresh of a source to the start of the next. Sessions and the snapshot file
# are cheap local reads; a Codex probe starts `codex app-server`. Tasks: one tracker `list` per project per
# refresh; the Plane adapter spends 3 requests plus one per 100 work items on it, against Plane's default limit
# of 60 requests a minute per API key (API_KEY_RATE_LIMIT), which the owner's other tools share.
INTERVALS = {"hand_sessions": 10, "claude_usage": 10, "tasks": 60, "prs": 60, "codex_usage": 300}
# Readings a failed refresh must not leave on the page: a failed probe is an unknown reading (design D11).
CLEARED_ON_ERROR = {"claude_usage", "codex_usage"}


LOG = logs.logger("collector")


def log(message):
    LOG.error(message)


def describe(err):
    """A source's failure as one line. Every exception is caught at the source boundary: an uncaught one
    would end the source's thread and leave its panel frozen with no error shown."""
    expected = isinstance(err, (RuntimeError, OSError, ValueError))
    return (str(err) or type(err).__name__) if expected else f"{type(err).__name__}: {err}"    # never "": that reads as success


def project_of(cwd, projects):
    """The project whose main checkout contains cwd (its worktrees included), longest match first.
    Both sides are resolved paths: config stores realpath(repo)."""
    cwd = os.path.realpath(cwd)
    best = None
    for project in projects:
        if cwd == project.repo or cwd.startswith(project.repo + "/"):
            if best is None or len(project.repo) > len(best.repo):
                best = project
    return best.id if best else None


class Collector:
    def __init__(self, config, sources=None):
        self.config = config
        self.given = sources is not None          # sources handed in (a test's) are not made again for a saved config
        self.started = False
        self.loops: dict[str, threading.Event] = {}       # source name -> what wakes the sleep of its thread
        self.sources = sources if sources is not None else self.default_sources()
        self.values, self.errors, self.refreshed_at = {}, {}, {}
        self.good_prs: dict[str, list | None] | None = None      # per project, the pull requests of its last read that did not fail
        self.version = 0
        self.saves = 0                  # how many saved configs `reconfigure` has taken: a read that began before one is not kept
        self.cond = threading.Condition()
        self.note_lock = threading.Lock()         # over `failing`: held by `note` and by `reconfigure`'s forgetting; never taken while holding `cond`
        self.removed: set[str] = set()            # the sources a saved config took away: a read of one that is in flight is not noted
        self.approvals = lambda project_id: {}   # project id -> {task ref: approval row}; the runner's store when there is one
        self.sightings = 0                # how many tasks `saw_task` has been told of
        self.seen: dict[tuple[str, str], tuple[int, dict]] = {}   # (project id, task ref) -> (its sighting, the task), until a later read of the tasks
        self.after_tasks = None           # called after a read of the tasks (the approvals' tracker copies are retried there)
        self.extras = {}                  # name -> callable: parts of the state that live outside the sources (runs, pending actions)
        # A key is in here while it fails: a source name, or "<source>:<project id>" for tasks and prs. Its value is the last error
        # stored as an event, None until one is.
        self.failing: dict[str, str | None] = {}
        # (kind, data) -> whether the failure was stored as an event; set by `serve`, None without a store
        self.report: Callable[[str, dict], bool] | None = None
        # key -> whether its recovery was recorded; set by `record_in`, None without a store
        self.recovered: Callable[[str], bool] | None = None
        self.unrecorded: set[str] = set()     # keys whose last recovery could not be written: the store still holds their old error
        self.assumed: set[str] = set()        # keys in `failing` only because the store could not say: not known to have failed

    def record_in(self, store):
        """Keep the failures in `store`. The sources it has as failing are taken as failing here too, so that the first good
        read after a restart is a recovery, and the same error met again is not a new event. What the store holds for a source
        that is no longer configured is forgotten: added again later, its error is news.
        If the store cannot say which were failing, every source is assumed to be: its first good read forgets its error,
        and logs no recovery."""
        self.report = lambda kind, data: (store.source_failed(data["source"], data["error"]) if kind == "source_error"
                                          else store.failure(kind, data, throttle=True))
        self.recovered = store.source_recovered
        keys = set(self.sources) | {f"{name}:{p.id}" for name in ("tasks", "prs") if name in self.sources for p in self.config.projects}
        stored = store.failing_sources()
        if stored is None:          # not known (the store logged why): each may be failing, so its first good read forgets its error
            self.failing.update({key: None for key in keys})
            self.assumed.update(keys)
            return
        for key in stored:
            if key in keys:
                self.failing[key] = None
            else:
                LOG.info(f"source no longer configured, its error is forgotten: {key}")
                store.source_recovered(key)          # one that cannot be written is logged there and tried at the next start

    def note(self, key, error):
        """The result of one read of `key`: its error message, or None. Reported by transition, not by round (observability.md 4.6):
        a `source_error` when the message is new or has changed, an INFO line and no event when the key succeeds again.
        No line is logged for a key that was only assumed to be failing, because the store could not be read at start.
        A message that was not stored (the throttle held it back, or the write failed) is reported again at the next round.
        A recovery that was not stored is written before any later error of the key is reported.
        Not to be called while holding `cond`: the report writes the store, whose writes call `poke`.
        A read that was in flight when a save took its project or its source away is not noted."""
        with self.note_lock:
            project_id = key.partition(":")[2]
            if key in self.removed or project_id and project_id not in {p.id for p in self.config.projects}:
                LOG.info(f"a read of {key}, which is no longer configured, is not noted")
                return
            self.note_configured(key, error)

    def note_configured(self, key, error):
        """`note` of a key that is configured, under `note_lock`."""
        if error is not None:
            self.assumed.discard(key)             # it has failed now: its recovery is one
            if key in self.unrecorded and self.recovered is not None:       # the recovery before this error is written first
                if not self.recovered(key):
                    self.failing[key] = None          # the old error would pass for this one: tried again at the next round
                    return
                self.unrecorded.discard(key)
            stored = self.failing.get(key)
            if error != stored and (self.report is None or self.report("source_error", {"source": key, "error": error})):
                stored = error
            self.failing[key] = stored
        elif key in self.failing:
            if self.recovered is None or self.recovered(key):
                del self.failing[key]
                self.unrecorded.discard(key)
                if key not in self.assumed:
                    LOG.info(f"source recovered: {key}")
                self.assumed.discard(key)
            else:
                self.failing[key] = None          # not written: tried again at the next round, good or not
                self.unrecorded.add(key)

    def background_error(self, where, err):
        """An exception that no source's error holds, as an event."""
        if self.report is not None:
            self.report("background_error", {"where": f"collector.{where}", "error_type": type(err).__name__, "error": str(err)})

    def default_sources(self):
        agents, projects, usage = self.config.agents, self.config.projects, self.config.usage
        sources: dict[str, Callable[[], Any]] = {"tasks": self.read_tasks, "prs": self.read_prs}
        if "claude" in agents:
            sources["hand_sessions"] = lambda: [dict(asdict(s), project=project_of(s.cwd, projects),
                                                      activity=claude.session_activity(s))
                                                for s in claude.hand_sessions(agents["claude"].command)]
            if usage.claude_snapshot:
                sources["claude_usage"] = lambda: [asdict(r) for r in claude.read_statusline_snapshot(usage.claude_snapshot)]
        if "codex" in agents:
            sources["codex_usage"] = lambda: [asdict(r) for r in codex.probe_usage(agents["codex"].command)]
        return sources

    def read_tasks(self):
        out: dict[str, Any] = {}
        for project in self.config.projects:
            command = self.config.trackers[project.tracker]
            try:
                tasks, states = tracker.list_tasks(command, project.tracker_project, OPEN_CATEGORIES)
                out[project.id] = {"tasks": [dict(asdict(t), ready=tracker.is_ready(t)) for t in tasks],
                                   "states": [asdict(s) for s in states]}
                self.note(f"tasks:{project.id}", None)
            except Exception as err:
                log(f"tasks for {project.id}: {describe(err)}")
                out[project.id] = {"error": describe(err)}
                self.note(f"tasks:{project.id}", describe(err))
        if self.after_tasks is not None:
            try:
                self.after_tasks()
            except Exception as err:             # a failed retry must not fail the read
                log(f"after the tasks: {describe(err)}")
                self.background_error("after_tasks", err)
        return out

    def read_prs(self):
        out: dict[str, Any] = {}
        for project in self.config.projects:
            try:
                out[project.id] = [asdict(pr) for pr in githost.open_prs(project.repo)]
                self.note(f"prs:{project.id}", None)
            except Exception as err:
                log(f"pull requests for {project.id}: {describe(err)}")
                out[project.id] = {"error": describe(err)}
                self.note(f"prs:{project.id}", describe(err))
        return out

    def run_source(self, name):
        with self.cond:
            sighted = self.sightings          # what `saw_task` is told from here on may be newer than this read
            source = self.sources.get(name)
            saves = self.saves
        if source is None:                    # a saved config has no such source any more
            LOG.info(f"{name} is not read: the saved settings have no such source")
            return
        try:
            value, error = source(), None
        except Exception as err:
            error = describe(err)
            value = None if name in CLEARED_ON_ERROR else self.values.get(name)
            log(f"{name}: {error}")
        with self.cond:
            if name not in self.sources:      # removed while it was read: nothing of it is kept
                LOG.info(f"a read of {name}, removed by a save meanwhile, is not kept")
                return
            if saves != self.saves:           # it may be of the old tracker project or repository; `reconfigure` woke the thread to read again
                LOG.info(f"a read of {name} that began before a save is not kept")
                return
            if name == "tasks":
                self.seen = {key: kept for key, kept in self.seen.items() if kept[0] > sighted}
                for (project_id, _), (_, task) in self.seen.items():
                    value = self.with_task(value, project_id, task)
            changed = (json.dumps(value, sort_keys=True) != json.dumps(self.values.get(name), sort_keys=True)
                       or error != self.errors.get(name))
            self.values[name] = value
            if name == "prs" and value is not None:
                before = self.good_prs or {}
                self.good_prs = {key: prs if isinstance(prs, list) else before.get(key) for key, prs in value.items()}
            if error:
                self.errors[name] = error
            else:
                self.errors.pop(name, None)
                self.refreshed_at[name] = int(time.time())
            if changed:
                self.version += 1
                self.cond.notify_all()
        self.note(name, error)

    def loop(self, name):
        wake = self.loops.setdefault(name, threading.Event())
        while True:
            with self.cond:
                if name not in self.sources:          # a saved config has no such source any more
                    del self.loops[name]
                    LOG.info(f"{name} is no longer read: the saved settings have no such source")
                    return
            wake.clear()                    # a save from here on wakes the sleep below: this read may be of the old config
            started = time.monotonic()
            try:
                self.run_source(name)
            except Exception as err:    # raised after the source's own `try` (a value JSON cannot hold): the thread goes on
                log(f"{name}: {describe(err)}")
                self.background_error(name, err)
            wake.wait(max(0.0, INTERVALS[name] - (time.monotonic() - started)))

    def start(self):
        self.started = True
        for name in self.sources:
            self.start_loop(name)

    def start_loop(self, name):
        self.loops[name] = threading.Event()
        threading.Thread(target=self.loop, args=(name,), name=f"collector-{name}", daemon=True).start()

    def reconfigure(self, config):
        """Take a saved config (S§6.1): its sources, without what was read for a project that is gone or reads another tracker project now, and
        every source read again at once."""
        old = self.config
        self.config = config
        moved = {p.id for p in old.projects} - {p.id for p in config.projects if any(
            (p.id, p.tracker, p.tracker_project, p.repo) == (o.id, o.tracker, o.tracker_project, o.repo)
            and config.trackers[p.tracker] == old.trackers[o.tracker] for o in old.projects)}
        sources = self.sources if self.given else self.default_sources()
        with self.cond:
            removed = set(self.sources) - set(sources)
            self.sources = sources
            self.saves += 1
            for name in removed:
                self.values.pop(name, None)
                self.errors.pop(name, None)
                self.refreshed_at.pop(name, None)
            for name in ("tasks", "prs"):
                if self.values.get(name) is not None:
                    self.values[name] = {pid: v for pid, v in self.values[name].items() if pid not in moved}
            if self.good_prs is not None:
                self.good_prs = {pid: v for pid, v in self.good_prs.items() if pid not in moved}
            self.seen = {key: kept for key, kept in self.seen.items() if key[0] not in moved}
            self.version += 1
            self.cond.notify_all()
        gone = {p.id for p in old.projects} - {p.id for p in config.projects}
        with self.note_lock:
            self.removed = (self.removed | removed) - set(sources)
            for key in [*removed, *(f"{name}:{pid}" for name in ("tasks", "prs") for pid in gone)]:
                if key in self.failing and (self.recovered is None or self.recovered(key)):          # as `record_in` forgets what is not configured
                    del self.failing[key]
        if self.started:
            for name in self.sources:
                if name not in self.loops:
                    self.start_loop(name)
        for wake in list(self.loops.values()):
            wake.set()

    def poke(self):
        """Something outside the sources changed (a run, a pending action): the page reads the state again."""
        with self.cond:
            self.version += 1
            self.cond.notify_all()

    def pr_lists(self):
        """The open pull requests as last read, {project id: list, or None when no read of it has worked}, or None before the first read. A project
        whose read failed keeps the list of the one before. A new object at every read. It reads no store, so a store's caller may ask."""
        with self.cond:
            return self.good_prs

    def snapshot(self):
        """The state of the sources only, without the runs and pending actions: for the callers that need sessions, PRs or usage.
        The tasks in it carry the approvals, which are read from the store, so do not call it from inside a store transaction."""
        with self.cond:
            version = self.version                 # read before the state: a change after it is a later version, so the page asks again
        return version, self.base_state()

    def state(self):
        with self.cond:
            version = self.version
        state = self.base_state()
        for name, fn in self.extras.items():       # outside the lock: they read the store, whose writes call `poke`
            state[name] = fn()
        return version, state

    def base_state(self):
        """The sources' state. `cond` is held only to copy the values: the approvals are read from the store afterwards, because a store
        write holds the store's lock and calls `poke`, which takes `cond` (holding both here in the other order is a deadlock).
        The approvals are read before the values are copied: `saw_task` comes before an approval's record, so the copy is never older than a row."""
        approvals = {p.id: self.approvals(p.id) for p in self.config.projects}
        with self.cond:
            values, errors, refreshed = dict(self.values), dict(self.errors), dict(self.refreshed_at)
            good_prs = self.good_prs or {}
        usage = self.config.usage                  # read once: a save can swap the config between two reads
        return {
            "server_time": int(time.time()),
            "projects": [{"id": p.id, "repo": p.repo, "default_branch": p.default_branch, "tracker": p.tracker,
                          "state_in_progress": p.state_in_progress, "state_in_review": p.state_in_review, "state_done": p.state_done, "default_kind": p.default_kind}
                         for p in self.config.projects],
            "hand_sessions": values.get("hand_sessions") or [],
            "tasks": {pid: self.with_approvals(approvals.get(pid, {}), v.get("tasks", v)) for pid, v in (values.get("tasks") or {}).items()},
            "task_states": {pid: v["states"] for pid, v in (values.get("tasks") or {}).items() if "states" in v},
            "prs": values.get("prs") or {},
            # {project id: {PR number: names of its failing checks}}, from the last read that worked: `prs` holds {error} after a failed one
            "pr_failures": {pid: {p["number"]: list(p["failing"]) for p in prs or [] if p.get("failing")} for pid, prs in good_prs.items()},
            "usage": (values.get("claude_usage") or []) + (values.get("codex_usage") or []),
            "usage_limits": {"ceiling_pct": usage.ceiling_pct, "max_age_s": usage.max_age_s},
            "errors": errors,
            "refreshed_at": refreshed,
        }

    def with_approvals(self, rows, tasks):
        """Each task with `ready` decided by Switchyard's approvals (`rows`, by task ref) as well as the tracker's mark, and `approval`
        (the row, or null)."""
        if not isinstance(tasks, list):
            return tasks
        return [tracker.with_approval(t, rows.get(t.get("ref"))) for t in tasks]

    def saw_task(self, project_id, task):
        """A newer read of one listed task than the last `list` (an approval reads it): the list takes it, so that the page does
        not judge the new approval against the older text and call it lapsed. A read of the tasks that is in flight now takes it too
        (`run_source`): it may have read the older text."""
        with self.cond:
            fresh = dict(asdict(task), ready=tracker.is_ready(task))
            self.sightings += 1
            self.seen[(project_id, task.ref)] = (self.sightings, fresh)
            values = self.values.get("tasks")
            updated = self.with_task(values, project_id, fresh)
            if updated is values:       # no list of this project is held: the next read brings the task
                return
            self.values["tasks"] = updated
            self.version += 1
            self.cond.notify_all()

    @staticmethod
    def with_task(values, project_id, task):
        """The value of the `tasks` source with `task` in place of the listed one of its ref; `values` itself when no list of the project is held."""
        listed = ((values or {}).get(project_id) or {}).get("tasks")
        if listed is None:
            return values
        return {**values, project_id: {**values[project_id], "tasks": [task if t["ref"] == task["ref"] else t for t in listed]}}

    def wait(self, version, timeout):
        """Block until the state changes past `version` or `timeout` passes; return the current state."""
        with self.cond:
            self.cond.wait_for(lambda: self.version != version, timeout=timeout)
        return self.state()
