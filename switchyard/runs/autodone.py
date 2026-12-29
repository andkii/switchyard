"""`auto_done` (docs/designs/automation.md section 5): a project's setting under which a task is moved to `state_done` after its merge.

The scheduler calls `ensure` and `run` at its tick. `state_dir/auto_done.json` holds, per project that has the setting on,
{"since": the newest `pr_closed` event when the setting was first seen on, "done": {task ref: {"record", "prs"}}}: the newest merge
record of the task that was answered (moved or refused), and the pull requests that answer was about. A project with the setting off has
no entry, so turning it on again starts from then.
"""
import json
import os

from ..core import credentials, logs
from ..integrations import tracker

FILE = "auto_done.json"
PER_TICK = 5                    # tasks attempted per tick

LOG = logs.logger("autodone")


def _valid(entry):
    def number(value):
        return isinstance(value, int) and not isinstance(value, bool)
    return (isinstance(entry, dict) and number(entry.get("since")) and isinstance(entry.get("done"), dict)
            and all(isinstance(d, dict) and number(d.get("record")) and isinstance(d.get("prs"), list) for d in entry["done"].values()))


class AutoDone:
    def __init__(self, scheduler):
        self.sched, self.runner, self.store = scheduler, scheduler.runner, scheduler.store
        self.state_dir = scheduler.state_dir
        self.enabled = [p.id for p in scheduler.config.projects if p.auto_done]
        self.attempted = {}             # (project, ref) -> time of the last attempt
        self.said = set()               # what a task waits for, logged once

    # --- the state file ------------------------------------------------------------------------------------------

    def read(self):
        """The entries of the file that can be used. One that cannot is dropped, so `ensure` starts it again from now: no older merge is acted on."""
        try:
            with open(os.path.join(self.state_dir, FILE)) as f:
                data = json.load(f)
            if not isinstance(data, dict) or not all(_valid(e) for e in data.values()):
                raise ValueError("malformed")
            return data
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as err:
            self.sched.failed("auto_done.read", err)
            return {}

    def write(self, data):
        credentials.write_private(self.state_dir, FILE, data)

    def ensure(self):
        """Called before the observer looks at anything: a project that has the setting on and no entry gets one that starts now, and one
        that has it off loses its entry. `pr_closed` events are never pruned, so a later one always has a higher id."""
        data = self.read()
        kept = {p: e for p, e in data.items() if p in self.enabled}
        new = [p for p in self.enabled if p not in kept]
        if new:
            since = max((e["id"] for e in self.store.events(kind="pr_closed")), default=0)
            for project_id in new:
                kept[project_id] = {"since": since, "done": {}}
                LOG.info(f"auto_done of {project_id}: merges recorded from now on are acted on")
        if kept != data:
            self.write(kept)

    def answered(self, key, record, prs):
        data = self.read()
        entry = data.get(key[0])
        if entry is None:
            LOG.warn(f"auto_done of {key[0]}/{key[1]}: the project has no entry to write the answer to")
            return
        earlier = entry["done"].get(key[1], {"prs": []})
        entry["done"][key[1]] = {"record": record, "prs": sorted(set(earlier["prs"]) | set(prs))}
        self.write(data)

    # --- what there is to do -------------------------------------------------------------------------------------

    def wait(self, key, why):
        if (key, why) not in self.said:
            self.said.add((key, why))
            LOG.info(f"auto_done of {key[0]}/{key[1]} waits: {why}")

    def candidates(self, data):
        """[(key, newest merge record id, runs of the merges recorded since the setting was on, the workflow's row for a design's parent)]."""
        merged = {}                 # run id -> id of its newest record of a merge into the default branch
        for e in self.store.events(kind="pr_closed"):
            run = self.store.run(e["run_id"])
            project = run and self.runner.projects.get(run["project"])
            if project and e["data"].get("state") == "MERGED" and e["data"].get("base") == project.default_branch:
                merged[run["id"]] = e["id"]
        workflows = {}              # (project, ref) -> the task's newest workflow
        for row in self.store.workflows():
            workflows[(row["project"], row["task_ref"])] = row
        found: dict[tuple[str, str], tuple[int, list[dict], dict | None]] = {}
        for run_id, record in merged.items():
            run = self.store.require_run(run_id)
            key = (run["project"], run["task_ref"])
            entry = data.get(run["project"])
            if entry is None or record <= entry["since"]:
                continue
            if run["workflow_id"] and not run["plan_id"]:            # a design's own pull request never counts
                continue
            row = workflows.get(key)
            if row and row["state"] not in ("stopped", "failed"):   # a design's parent: `parents` decides
                continue
            newest, runs, _ = found.get(key, (0, [], None))
            found[key] = (max(newest, record), [*runs, run], None)
        found.update(self.parents(data, workflows, merged))
        return [(key, record, runs, row) for key, (record, runs, row) in found.items()]

    def parents(self, data, workflows, merged):
        """The parents of the `ready` workflows whose every piece has a recorded merge, one of them recorded since the setting was on."""
        out: dict[tuple[str, str], tuple[int, list[dict], dict | None]] = {}
        for key, row in workflows.items():
            entry = data.get(key[0])
            if entry is None or row["state"] != "ready":
                continue
            pieces = []
            children = [c for c in self.store.children_of(row["id"]) if not c["dropped_at"]]
            for child in children:
                runs = [r for r in self.store.runs_of(key[0], child["task_ref"] or "")
                        if r["workflow_id"] == row["id"] and r["plan_id"] == child["plan_id"] and r["id"] in merged]
                if runs:
                    pieces.append(runs[0])
            newest = max((merged[r["id"]] for r in pieces), default=0)
            if not children or newest <= entry["since"]:
                continue
            if len(pieces) < len(children):
                self.wait(key, "not every piece of its design has a recorded merge")
                continue
            out[key] = (newest, pieces, row)
        return out

    def marked_by_owner(self, key):
        """(the id of the owner's newest Mark done of the task, the pull requests their clicks named)."""
        newest, prs = 0, set()
        for e in self.store.events(kind="owner_action"):
            if e["data"].get("action") != "mark done" or e["data"].get("ref") != key[1]:
                continue
            run = self.store.run(e["run_id"])
            if run and run["project"] == key[0]:
                newest = e["id"]
                if e["data"].get("pr") is not None:
                    prs.add(e["data"]["pr"])
        return newest, prs

    # --- the tick ------------------------------------------------------------------------------------------------

    def stopped(self):
        return (self.sched.read_state()["paused"] or self.sched.stopped.is_set() or self.sched.is_restarting()
                or self.runner.restarting)

    def run(self, now):
        if not self.enabled or self.stopped():
            return
        data = {p: e for p, e in self.read().items() if p in self.enabled}
        due = []
        for key, record, runs, row in self.candidates(data):
            done = data[key[0]]["done"].get(key[1], {"record": 0, "prs": []})
            clicked, prs = self.marked_by_owner(key)
            if record > done["record"] and record > clicked:
                due.append((key, record, runs, row, set(done["prs"]) | prs))
        due.sort(key=lambda c: self.attempted.get(c[0], 0))             # least recently attempted first: a failing one starves no other
        for key, record, runs, row, acted in due[:PER_TICK]:
            with self.sched.lock:                   # as for a dispatch: once Pause has answered, nothing more is moved
                if self.stopped():
                    return
                with self.runner.lock:
                    if key in self.runner.marking:
                        self.wait(key, "it is being marked done")
                        continue
                    self.runner.marking.add(key)
                self.attempted[key] = now
                try:
                    self.act(key, record, runs, row, acted)
                except Exception as err:            # one task's bug must not cost the others their turn
                    LOG.error(f"auto_done of {key[0]}/{key[1]}: {type(err).__name__}: {err}")
                    self.sched.failed("auto_done", err, task=key[1])
                finally:
                    with self.runner.lock:
                        self.runner.marking.discard(key)

    def act(self, key, record, runs, row, acted):
        """Make Mark done's checks and move the task, or say on it why not. A tracker or `gh` failure answers nothing, so it is tried again."""
        project = self.runner.projects[key[0]]
        refusal: str | None
        if row is None:
            chosen = self.counting_run(key, runs)
            if chosen is None:
                return
            run, refusal = chosen
            checked = [run]
        else:
            run, refusal, checked = runs[0], None, runs
        merged = []
        if refusal is None:
            for piece in checked:
                found, err = self.runner.done_checks(project, piece, key[1], "auto done", throttle=True)
                if err and err["code"] != 409:
                    return                          # recorded by the check, throttled
                if err:
                    refusal = err["error"]
                    break
                new = [p for p in found if p.get("number") not in acted]
                merged.append((new or found)[0].get("number"))
            if refusal is None and set(merged) <= acted:
                LOG.info(f"auto_done of {key[0]}/{key[1]}: this merge was acted on already")
                self.answered(key, record, merged)
                return
        if refusal is not None:
            self.refuse(project, key, record, run, refusal, merged)
            return
        if self.runner.set_done(project, run, key[1], "auto done", throttle=True):
            return
        self.answered(key, record, merged)          # before the comment: the task has moved, whatever happens next
        numbers = ", ".join(f"#{n}" for n in merged)
        why = f"every piece of its design is merged (PR {numbers})" if row else f"PR {numbers} merged"
        self.policy_event("mark done", key, run, why)
        self.runner.tracker_step(project, run["id"], "comment", tracker.comment, key[1],
                                 f"Marked done by the project's auto_done setting, not by the owner: {why}.")

    def counting_run(self, key, recorded):
        """(run, refusal) for an ordinary task or a design's piece: the run Mark done would read, which must be of a branch whose merge was
        recorded since the setting was on. None: nothing is decided yet."""
        runs = self.runner.runs_by_task()[key]
        if not runs[0]["ended_at"]:
            self.wait(key, "a run of it is active")
            return None
        events = self.store.events(kind="pr_closed")
        merges = self.runner.merges(events)
        run = self.runner.merged_run(runs, merges, self.runner.left_out_ids(events, merges))
        if run is None or run["branch"] not in {r["branch"] for r in recorded}:
            return recorded[-1], "a newer run of the task was not part of that merge"
        return run, None

    def refuse(self, project, key, record, run, reason, prs):
        """Say on the task why it is not moved, once: the answer is stored only when the comment is there."""
        try:
            tracker.comment(self.runner.tracker_command(project), project.tracker_project, key[1],
                            f"Not marked done by the project's auto_done setting: {reason}.")
        except tracker.TrackerError as err:
            self.store.failure("tracker_error", {"what": "auto done", "error": str(err)}, run["id"], throttle=True)
            return
        self.store.event("tracker_call", {"what": "comment"}, run["id"])
        self.answered(key, record, prs)
        self.policy_event("refuse mark done", key, run, reason)

    def policy_event(self, action, key, run, reason):
        self.store.event("policy_action", {"action": action, "ref": key[1], "run_id": run["id"], "reason": reason}, run["id"],
                         task=None if run["task_ref"] == key[1] else key[1])       # a design's parent is not the task of its piece's run
        LOG.info(f"auto_done of {key[0]}/{key[1]}: {action}: {reason}", run=run["id"])
