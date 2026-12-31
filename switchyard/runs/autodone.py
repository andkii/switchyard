"""`auto_done` (docs/designs/automation.md section 5): a project's setting under which a task is moved to `state_done` after its merge.

The scheduler calls `ensure` and `run` at its tick. `state_dir/auto_done.json` holds, per project that has the setting on,
{"since": the newest `pr_closed` event when the setting was first seen on, "done": {task ref: {"record", "prs", "owed"?}}}: the newest merge
record of the task that was answered (moved, refused, or found closed), the pull requests that were answered, and, while the ticket comment
of a move has not been taken by the tracker, "owed": {"run", "text"}. A project with the setting off has no entry, so turning it on again
starts from then.
"""
import json
import os

from ..core import credentials, logs
from ..integrations import tracker

FILE = "auto_done.json"
PER_TICK = 5                    # tasks attempted per tick

LOG = logs.logger("scheduler")


def _valid(entry):
    def number(value):
        return isinstance(value, int) and not isinstance(value, bool)

    def answer(d):
        owed = d.get("owed") if isinstance(d, dict) else None
        return (isinstance(d, dict) and number(d.get("record")) and isinstance(d.get("prs"), list)
                and (owed is None or isinstance(owed, dict) and isinstance(owed.get("run"), str) and isinstance(owed.get("text"), str)))
    return (isinstance(entry, dict) and number(entry.get("since")) and isinstance(entry.get("done"), dict)
            and all(answer(d) for d in entry["done"].values()))


class AutoDone:
    def __init__(self, scheduler):
        self.sched, self.runner, self.store = scheduler, scheduler.runner, scheduler.store
        self.state_dir = scheduler.state_dir
        self.enabled = [p.id for p in scheduler.config.projects if p.auto_done]
        self.attempted = {}             # (project, ref) -> time of the last attempt
        self.said = set()               # what a task waits for, logged once
        self.unwritten: dict[tuple[str, str], dict] = {}        # answers the file has not taken yet: they count, and are written again

    # --- the state file ------------------------------------------------------------------------------------------

    def read(self):
        """The entries of the file. None of one that is missing or malformed, so `ensure` starts again from now: no older merge is acted on.
        A file that cannot be read raises OSError and is left as it is."""
        try:
            with open(os.path.join(self.state_dir, FILE)) as f:
                data = json.load(f)
            if not isinstance(data, dict) or not all(_valid(e) for e in data.values()):
                raise ValueError("malformed")
            return data
        except FileNotFoundError:
            return {}
        except ValueError as err:
            self.sched.failed("auto_done.read", err)
            return {}

    def write(self, data):
        credentials.write_private(self.state_dir, FILE, data)

    def overlay(self, data):
        """`data` with the answers that are not written yet."""
        for (project, ref), answer in self.unwritten.items():
            if project in data:
                data[project]["done"][ref] = answer
        return data

    def flush(self):
        """Write the answers the file has not taken. A failure is recorded and keeps them in memory: it must not cost the caller the
        event or the comment of a move that was made."""
        if not self.unwritten:
            return
        try:
            data = self.overlay(self.read())
            for project, ref in self.unwritten:
                if project not in data:
                    LOG.warn(f"auto_done of {project}/{ref}: the project has no entry to write the answer to")
            self.write(data)
        except (OSError, credentials.CredentialsError) as err:
            self.sched.failed("auto_done.write", err)
            return
        self.unwritten.clear()

    def ensure(self):
        """Called before the observer looks at anything: a project that has the setting on and no entry gets one that starts now, and one
        that has it off loses its entry. `pr_closed` events are never pruned, so a later one always has a higher id."""
        self.flush()
        try:
            data = self.read()
        except OSError as err:
            self.sched.failed("auto_done.read", err)
            return
        kept = {p: e for p, e in data.items() if p in self.enabled}
        new = [p for p in self.enabled if p not in kept]
        if new:
            since = max((e["id"] for e in self.store.events(kind="pr_closed")), default=0)
            for project_id in new:
                kept[project_id] = {"since": since, "done": {}}
                LOG.info(f"auto_done of {project_id}: merges recorded from now on are acted on")
        if kept != data:
            try:
                self.write(kept)
            except (OSError, credentials.CredentialsError) as err:       # the scheduler starts and ticks without it
                self.sched.failed("auto_done.write", err)

    def answered(self, key, done, record, prs, owed=None):
        """Store that the merge record `record` of the task is answered, with its pull requests beside those of `done`, the answer before.
        `owed`: the comment still to be posted. Returns the answer as stored."""
        answer: dict = {"record": record, "prs": sorted(set(done["prs"]) | set(prs))}
        owed = owed or done.get("owed")
        if owed:
            answer["owed"] = owed
        self.unwritten[key] = answer
        self.flush()
        return answer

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
        """(the id of the newest Mark done of the task by the owner, or by the assistant where permitted, and the pull requests those
        were about)."""
        newest, prs = 0, set()
        by_assistant = [e for e in self.store.events(kind="policy_action") if e["data"].get("by") == "assistant"]
        for e in sorted(self.store.events(kind="owner_action") + by_assistant, key=lambda e: e["id"]):
            if e["data"].get("action") != "mark done" or e["data"].get("ref") != key[1]:
                continue
            run = self.store.run(e["run_id"])
            if run and run["project"] == key[0]:
                newest = e["id"]
                prs.update(e["data"].get("prs", []))
        return newest, prs

    # --- the tick ------------------------------------------------------------------------------------------------

    def stopped(self):
        return (self.sched.read_state()["paused"] or self.sched.stopped.is_set() or self.sched.is_restarting()
                or self.runner.restarting)

    def run(self, now):
        if not self.enabled or self.stopped():
            return
        try:
            data = {p: e for p, e in self.overlay(self.read()).items() if p in self.enabled}
        except OSError as err:
            self.sched.failed("auto_done.read", err)
            return
        self.tell_owed(data, now)
        due = []
        for key, record, runs, row in self.candidates(data):
            done = data[key[0]]["done"].get(key[1], {"record": 0, "prs": []})
            if record <= done["record"]:
                continue
            clicked, prs = self.marked_by_owner(key)
            if record > clicked:
                due.append((key, record, runs, row, done, set(done["prs"]) | prs))
        due.sort(key=lambda c: self.attempted.get(c[0], 0))             # least recently attempted first: a failing one starves no other
        for key, record, runs, row, done, acted in due[:PER_TICK]:
            with self.sched.lock:                   # as for a dispatch: once Pause has answered, nothing more is moved
                if self.stopped():
                    return
                if key[0] not in self.enabled:          # a save turned it off since the candidates were listed
                    continue
                with self.runner.lock:
                    if key in self.runner.marking:
                        self.wait(key, "it is being marked done")
                        continue
                    self.runner.marking.add(key)
                self.attempted[key] = now
                try:
                    self.act(key, record, runs, row, done, acted)
                except Exception as err:            # one task's bug must not cost the others their turn
                    LOG.error(f"auto_done of {key[0]}/{key[1]}: {type(err).__name__}: {err}")
                    self.sched.failed("auto_done", err, task=self.task_key(key))
                finally:
                    with self.runner.lock:
                        self.runner.marking.discard(key)

    def tell_owed(self, data, now):
        """Post the comments of earlier moves that the tracker has not taken."""
        owed = [((project, ref), answer) for project, entry in data.items() for ref, answer in entry["done"].items() if "owed" in answer]
        owed.sort(key=lambda c: self.attempted.get(c[0], 0))
        for key, answer in owed[:PER_TICK]:
            self.attempted[key] = now
            self.tell(key, answer)

    def act(self, key, record, runs, row, done, acted):
        """Make Mark done's checks and move the task, or say on it why not. A tracker or `gh` failure answers nothing, so it is tried again.
        A task that is closed already needs neither: its merges are answered without a word."""
        project = self.runner.projects.get(key[0])
        if project is None:                      # a save removed it since the tick began
            self.wait(key, "its project is no longer in the config")
            return
        if self.store.active_run(*key):
            self.wait(key, "a run of it is active")
            return
        refusal: str | None = None
        if row is None:
            run, refusal = self.counting_run(key, runs)
            checked = [run]
        else:
            run, checked = runs[0], runs
        merged, closed = [], False
        for piece in checked:
            found, err = self.runner.done_checks(project, piece, key[1], "auto done", throttle=True)
            if err and err["code"] != 409:
                return                          # recorded by the check, throttled
            merged += [p.get("number") for p in found]
            if err and err.get("closed"):
                closed = True
            elif err:
                refusal = refusal or err["error"]
        fresh = [n for n in dict.fromkeys(merged) if n not in acted]
        if closed or (not fresh and (merged or refusal is None)):      # pull requests answered before are not refused now
            LOG.info(f"auto_done of {key[0]}/{key[1]}: {'the task is closed already' if closed else 'this merge was acted on already'}")
            self.answered(key, done, record, merged)
            return
        if refusal is not None:
            self.refuse(project, key, done, record, run, refusal, merged)
            return
        if self.runner.set_done(project, run, key[1], "auto done", throttle=True):
            return
        numbers = ", ".join(f"#{n}" for n in (dict.fromkeys(merged) if row else fresh))
        why = f"every piece of its design is merged (PR {numbers})" if row else f"PR {numbers} merged"
        owed = {"run": run["id"], "text": f"Marked done by the project's auto_done setting, not by the owner: {why}."}
        answer = self.answered(key, done, record, merged, owed)         # first: the task has moved, whatever happens next
        self.policy_event("mark done", key, run, why)
        self.tell(key, answer)

    def counting_run(self, key, recorded):
        """(run, refusal) for an ordinary task or a design's piece: the run Mark done would read, which must be of a branch whose merge was
        recorded since the setting was on."""
        runs = self.runner.runs_by_task()[key]
        events = self.store.events(kind="pr_closed")
        merges = self.runner.merges(events)
        run = self.runner.merged_run(runs, merges, self.runner.left_out_ids(events, merges))
        if run is None or run["branch"] not in {r["branch"] for r in recorded}:
            return recorded[-1], "a newer run of the task was not part of that merge"
        return run, None

    def comment(self, project, key, run_id, text):
        """Post a ticket comment; True when the tracker took it. A failure is a throttled event: the caller keeps the comment to try again."""
        try:
            tracker.comment(self.runner.tracker_command(project), project.tracker_project, key[1], text)
        except tracker.TrackerError as err:
            self.store.failure("tracker_error", {"what": "auto done", "error": str(err)}, run_id, throttle=True)
            return False
        self.store.event("tracker_call", {"what": "comment"}, run_id)
        return True

    def tell(self, key, answer):
        """Post the comment a move still owes the ticket, and forget it once the tracker has it."""
        owed = answer["owed"]
        project = self.runner.projects.get(key[0])          # None: a save removed it since the tick began
        if project is not None and self.comment(project, key, owed["run"], owed["text"]):
            del answer["owed"]
            self.unwritten[key] = answer
            self.flush()

    def refuse(self, project, key, done, record, run, reason, prs):
        """Say on the task why it is not moved, once: the answer is stored only when the comment is there."""
        if not self.comment(project, key, run["id"], f"Not marked done by the project's auto_done setting: {reason}."):
            return
        self.answered(key, done, record, prs)
        self.policy_event("refuse mark done", key, run, reason)

    def task_key(self, key):
        """The key the task's events are filed under, from its newest run: a design's parent is not the task of its piece's run."""
        run = self.store.newest_run(*key)
        return (run and json.loads(run["task_snapshot"]).get("key")) or key[1]

    def policy_event(self, action, key, run, reason):
        self.store.event("policy_action", {"action": action, "ref": key[1], "run_id": run["id"], "reason": reason}, run["id"],
                         task=self.task_key(key))
        LOG.info(f"auto_done of {key[0]}/{key[1]}: {action}: {reason}", run=run["id"])
