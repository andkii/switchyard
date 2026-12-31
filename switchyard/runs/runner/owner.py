"""What the owner does to a run or a task from the page: Mark done, Reviewed, Stop, an answer to a waiting run, remove the worktree.

A mixin of `Runner` (`runner/__init__.py`): its methods use the same `self` (store, config, projects, clock, active).
"""

import os
import threading

from ...core import logs
from ...core.model import assistant_act
from ...integrations import githost, tracker
from .types import Active
from .base import RunnerBase

LOG = logs.logger("runner")


class OwnerActions(RunnerBase):
    def mark_done(self, project_id, task_ref, by="owner"):
        """The owner's Mark done (workflow.md 5D.7): after a merge, move the task to the project's `state_done`. The merge is read again
        now; a closed state is sent only by `set_done`, with `allow_closed`, for this click, for the assistant where the project permits it
        (`by="assistant"`, assistant.md 8.3) and for `auto_done`. {done, pr} or {error, code}."""
        found = self.mark_done_gate(project_id, task_ref)
        if "error" in found:
            return found
        with self.lock:
            if (project_id, task_ref) in self.marking:
                return {"error": "this task is being marked done", "code": 409}
            self.marking.add((project_id, task_ref))
        try:
            return self.mark_done_of(found["project"], found["run"], task_ref, by)
        finally:
            with self.lock:
                self.marking.discard((project_id, task_ref))

    def mark_done_gate(self, project_id, task_ref):
        """What the config and the store say against Mark done, for the click and for a model's proposal: {project, run} or {error, code}."""
        project = self.projects.get(project_id)
        if project is None:
            return {"error": f"{project_id!r} is not a project of the config", "code": 404}
        if not project.state_done:
            return {"error": "the project has no state_done: name the state Mark done sets", "code": 409}
        with self.lock:
            if self.restarting:
                return {"error": "the server is restarting to apply settings", "code": 409}
        runs = self.runs_by_task().get((project_id, task_ref), [])
        run = runs[0] if runs else None
        if run is not None:          # a piece of a design may be merged from an older run's branch: that branch is the one read again below
            events = self.store.events(kind="pr_closed")
            merges = self.merges(events)
            run = self.merged_run(runs, merges, self.left_out_ids(events, merges)) or run
        # `pr_closed` without `pr_created`: a pull request of the branch that the owner opened and the observer saw merged
        if run is None or not run["ended_at"] or not (self.store.events(run["id"], "pr_created") or self.store.events(run["id"], "pr_closed")):
            return {"error": "the newest run of this task has not ended with a pull request", "code": 409}
        return {"project": project, "run": run}

    def mark_done_of(self, project, run, task_ref, by="owner"):
        merged, error = self.done_checks(project, run, task_ref, "mark done")
        if error is not None:
            return {"error": error["error"], "code": error["code"]}         # without `closed`, which is for `auto_done`
        error = self.set_done(project, run, task_ref, "mark done")
        if error is not None:
            return error
        number = merged[0].get("number")
        if by == "assistant":       # right after the tracker took the move, which no transaction can hold
            try:
                self.event("policy_action", assistant_act("mark done", project.id, task_ref, run["id"],
                                                          prs=[p.get("number") for p in merged]), run["id"])
            except Exception as err:        # the task has moved: the comment and the answer must still follow
                self.store.failure("background_error", {"where": "mark done record", "error_type": type(err).__name__, "error": str(err)}, run["id"])
        who ="the owner" if by == "owner" else "the assistant, which the project's assistant_may setting permits, not by the owner"
        self.tracker_step(project, run["id"], "comment", tracker.comment, task_ref, f"Marked done by {who}: PR #{number} merged.")
        if by == "owner":
            self.event("owner_action", {"action": "mark done", "ref": task_ref, "prs": [p.get("number") for p in merged]}, run["id"])
        return {"done": task_ref, "pr": number}

    def done_checks(self, project, run, task_ref, what, throttle=False):
        """The checks before a task is moved to `state_done`, for the owner's click and for `auto_done`: the task is not closed already, the
        run's branch has a pull request merged into the default branch, read now, and for a design's piece none that is open.
        (the merged pull requests, None) or ([], {error, code}): 409 is a refusal, 502 a read that failed and can be tried again.
        A task that is closed already has `closed` in the error, beside the merged pull requests of the branch."""
        try:
            task = tracker.fetch_task(self.tracker_command(project), project.tracker_project, task_ref)
        except tracker.TrackerError as err:
            self.store.failure("tracker_error", {"what": what, "error": str(err)}, run["id"], throttle=throttle)
            return [], {"error": f"the task could not be read from the tracker: {err}", "code": 502}
        closed = task.category in ("completed", "cancelled") or task.state == project.state_done
        already = {"error": f"{task.key} is already closed", "code": 409, "closed": True}
        if closed and what == "mark done":        # the click is refused without asking `gh`; `auto_done` records the pull requests
            return [], already
        try:
            prs = githost.prs_of_branch(project.repo, run["branch"], self.gh)
        except githost.GitHostError as err:
            self.store.failure("git_error", {"what": what, "error": str(err)}, run["id"], throttle=throttle)
            return [], {"error": f"the pull request could not be read: {err}", "code": 502}
        merged = [p for p in prs if (p.get("state") == "MERGED" or p.get("mergedAt")) and p.get("baseRefName") == project.default_branch]
        if closed:
            return merged, already
        if not merged:
            return [], {"error": f"no pull request of the branch is merged into {project.default_branch}", "code": 409}
        if run["plan_id"] and githost.any_open(prs):          # a design's piece is not merged yet then (workflow.md 5D.4)
            return [], {"error": "a pull request of the branch is still open", "code": 409}
        return merged, None

    def set_done(self, project, run, task_ref, what, throttle=False):
        """Send the project's `state_done`, the one closed state Switchyard sends. None, or {error, code} when the tracker did not take it."""
        try:
            tracker.set_state(self.tracker_command(project), project.tracker_project, task_ref, project.state_done, allow_closed=True)
        except tracker.TrackerError as err:
            self.store.failure("tracker_error", {"what": what, "error": str(err)}, run["id"], throttle=throttle)
            return {"error": f"the state could not be set: {err}", "code": 502}
        return None

    def mark_reviewed(self, run_id):
        """The owner has read a finished run (the page's Reviewed button): its card leaves Needs you (workflow.md 5F.1)."""
        run = self.store.run(run_id)
        if run is None:
            return {"error": "no run with that id", "code": 404}
        if not run["ended_at"]:
            return {"error": "that run has not ended", "code": 409}
        if run_id not in self.store.reviewed_runs():
            self.event("owner_action", {"action": "reviewed"}, run_id)
        return {"reviewed": run_id}

    def try_now(self, run_id):
        """The owner's Try now (docs/designs/usage-limit.md U4): the refusals of the waiting run's agent stored so far are no longer in force, so
        its stage starts at the next check of the gate. {trying, agent} or {error, code}."""
        run = self.store.run(run_id)
        if run is None:
            return {"error": "no run with that id", "code": 404}
        with self.lock:
            if self.restarting:
                return {"error": "the server is restarting to apply settings", "code": 409}
        rows = self.store.stages(run_id)
        wait = self.limit_wait(run_id, rows[-1] if rows else None)
        if wait is None:
            return {"error": "that run does not wait for a usage limit", "code": 409}
        self.event("owner_action", {"action": "try_now", "agent": wait["agent"]}, run_id)
        return {"trying": run_id, "agent": wait["agent"]}

    def stop(self, run_id, by="owner"):
        with self.lock:                          # the flag is set under the lock: a restart sees a run that waits, or one that was stopped
            active = self.active.get(run_id)
            if self.restarting or (active is not None and active.closed):        # a run that ends now would be cut off by the exec; it waits, and is there after it
                return {"error": "the server is stopping or restarting: stop the run once it is back"}
            if active is not None:
                if by == "owner":
                    self.event("owner_action", {"action": "stop"}, run_id)
                else:               # before the flag: a record that cannot be written stops nothing
                    self.record_stop(run_id)
                active.stop.set()
        if active is not None:
            active.kill()
            return {"stopping": run_id}
        with self.lock:                          # one of stop and answer wins; the other finds the run changed
            if run_id in self.active:
                return self.stop(run_id, by)
            run = self.waiting_run(run_id)
            if run is None:
                return {"error": "no active run with that id"}
            if by == "owner":
                self.event("owner_action", {"action": "stop (waiting run)"}, run_id)
            else:
                self.record_stop(run_id)
            try:
                project, task, pipeline = self.context(run)
                self.finish(run, project, task, pipeline, "stopped", {})
            except Exception as err:
                self.store.failure("run_error", {"error": f"stop: {type(err).__name__}: {err}"}, run_id)
                if not self.store.require_run(run_id)["ended_at"]:
                    self.store.end_run(run_id, "stopped")
            return {"stopped": run_id}

    def record_stop(self, run_id):
        """The `policy_action` of an assistant's stop."""
        run = self.store.require_run(run_id)
        self.event("policy_action", assistant_act("stop", run["project"], run["task_ref"], run_id), run_id)

    def answer(self, run_id, text, wait=False, by="owner"):
        """Run one stage of the asking agent with `--resume` and the owner's text, then go on (S§7.5). Only a stage with
        `asks = true` is ever resumed: a waiting run only exists after one."""
        if not isinstance(text, str) or not text.strip():
            return {"error": "an answer needs text"}
        with self.lock:
            if self.restarting:
                return {"error": "the server is restarting to apply settings"}
            run = self.waiting_run(run_id)
            if run is None:
                return {"error": "that run is not waiting for an answer"}
            try:
                project, task, pipeline = self.context(run)
            except (KeyError, ValueError, TypeError) as err:
                LOG.warn(f"an answer was not taken, the run's project or pipeline is no longer in the config: {err}", run=run_id)
                return {"error": f"the run's project or pipeline is no longer in the config ({err})"}
            asking = self.store.stages(run_id)[-1]
            if not self.spec_of(pipeline, asking).asks:
                return {"error": "the stage that stopped does not ask; it is never resumed"}
            if self.session_running(run["worktree"], asking["session_id"]):          # started by a server that died before it could record it, or by hand
                return {"error": "a process of this session still runs in the run's worktree: answer again once it has ended"}
            events = [] if by == "owner" else [("policy_action", assistant_act("answer", run["project"], run["task_ref"], run_id), run_id)]
            if not self.store.begin_answer(run_id, pipeline.stages.index(self.spec_of(pipeline, asking)), text, events):
                return {"error": "that run is not waiting for an answer"}
            self.active[run_id] = Active(project.author, run_id)
        if by == "owner":
            self.event("owner_action", {"action": "answer"}, run_id)
        thread = threading.Thread(target=self.execute, args=(run, project, task, pipeline), daemon=True, name=f"answer-{run_id[:8]}")
        self.threads[run_id] = thread
        thread.start()
        if wait:
            thread.join()
        return {"run_id": run_id}

    def remove_worktree(self, run_id):
        run = self.store.run(run_id)
        if run is None:
            return {"error": "no such run"}
        if not run["ended_at"]:
            return {"error": "the run is still active; stop it first"}
        project = self.projects[run["project"]]
        if not os.path.isdir(run["worktree"]):
            return {"error": "the worktree is already gone"}
        with self.worktree_lock:         # a send-back claims the same path under it (docs/designs/send-back.md B12); not `lock`, which `stop` and the stages wait for
            if any(r["worktree"] == run["worktree"] for r in self.store.runs(active_only=True)):
                return {"error": "an active run uses this worktree; stop it first"}
            try:
                githost.remove_worktree(project.repo, run["worktree"])
            except githost.GitHostError as err:
                self.store.failure("git_error", {"what": "remove worktree", "error": str(err)}, run_id)
                return {"error": str(err)}
        self.event("owner_action", {"action": "remove worktree", "path": run["worktree"]}, run_id)
        return {"removed": run["worktree"]}
