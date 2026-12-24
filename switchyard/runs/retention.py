"""The retention sweep (docs/designs/observability.md 4.4): the files of runs that ended long ago, then old events.

Run, stage, score and `keep` event rows are never touched, and neither is the server's own log.
"""
import os
import shutil
from dataclasses import asdict, dataclass

from ..core import logs
from .store import EVENT_KINDS

LOG = logs.logger("retention")
DAY_S = 86400
REPORTED_IDS = 20               # run ids a sweep names


@dataclass(frozen=True)
class SweepResult:
    run_files: int              # runs whose files were removed, wholly or in part (a count)
    run_ids: tuple              # the first 20 of them, 8 characters each
    events: int                 # event rows deleted


def sweep(config, store, active_ids, now) -> SweepResult:
    """Remove what `[retention]` says is old. `active_ids`: the runner's `active`, asked again for each run. A step that
    raises does not stop the other one; what was removed is recorded, and then the first error is raised to the caller."""
    rules = config.retention
    removed, deleted, errors = [], 0, []
    if rules.run_files_days:
        try:
            _remove_run_files(config.server.state_dir, store, active_ids, now - rules.run_files_days * DAY_S, removed)
        except Exception as err:
            errors.append(err)
    if rules.events_days:
        try:
            kept = [kind for kind, entry in EVENT_KINDS.items() if entry.keep]
            deleted = store.prune_events(now - rules.events_days * DAY_S, kept)
        except Exception as err:
            errors.append(err)
    result = SweepResult(len(removed), tuple(run_id[:8] for run_id in removed[:REPORTED_IDS]), deleted)
    if removed or deleted:
        ids = f" ({' '.join(result.run_ids)})" if result.run_ids else ""
        LOG.info(f"removed the files of {result.run_files} run(s){ids}, deleted {result.events} event(s)")
        try:
            store.event("retention", asdict(result))
        except Exception as err:
            errors.append(err)
    for err in errors[1:]:                  # the caller reports the first one
        LOG.error(f"the sweep also failed: {type(err).__name__}: {err}")
    if errors:
        raise errors[0]
    return result


def _remove_run_files(state_dir, store, active_ids, before, removed):
    """Append to `removed` the id of each run whose `logs/<id>` directory was removed, or lost some of its files. A directory
    that cannot be removed does not stop the others; the first such error is raised at the end."""
    logs_dir = os.path.join(state_dir, "logs")
    failed = []
    for listed in store.runs():
        run_id = listed["id"]
        path = os.path.join(logs_dir, run_id)
        if listed["ended_at"] is None or listed["ended_at"] >= before or run_id in active_ids or not os.path.lexists(path):
            continue
        # a link, a file, or a directory that resolves to somewhere else is not one Switchyard made: it is left alone
        if os.path.islink(path) or not os.path.isdir(path) or os.path.dirname(os.path.realpath(path)) != os.path.realpath(logs_dir):
            LOG.warn("run files left alone: not a directory inside state_dir/logs", run=run_id)
            continue
        run = store.run(run_id)             # read again right before the removal
        if run is None or run["ended_at"] is None or run_id in active_ids:
            LOG.info("run files left alone: the run is no longer ended", run=run_id)
            continue
        held = _entries(path)
        try:
            shutil.rmtree(path)
        except OSError as err:
            LOG.error(f"run files not removed: {type(err).__name__}: {err}", run=run_id)
            failed.append(err)
            if _entries(path) >= held:      # nothing went; a run that lost some of its files is counted
                continue
        removed.append(run_id)
    if failed:
        raise failed[0]


def _entries(path):
    """How many files and directories are under `path`."""
    return sum(len(dirs) + len(files) for _, dirs, files in os.walk(path))
