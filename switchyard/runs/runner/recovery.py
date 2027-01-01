"""A run across a restart of the server: what was left active, the point a run resumes from, and the orderly shutdown.

A mixin of `Runner` (`runner/__init__.py`): its methods use the same `self` (store, config, projects, clock, active).
"""

import json
import os
import signal
import threading
import time

from ...agents import selftest
from ...agents.drivers import claude
from .types import Active, descendants, kill_descendants, process_start
from .base import RunnerBase

INTERRUPTED = "interrupted by a restart of the server; its session was continued"          # the output of a stage row the server's death cut off
CONTINUE_PROMPT = ("The server that runs this session restarted while you were working, and your last step may have been cut off. Before you repeat any step, "
                   "check whether it already took effect (the files, `git status`, `git log`), and go on from there. Do not repeat a step that did take effect.")
LIMITED = "refused by the usage limit; its session is continued after the reset"          # the output of a stage row the usage limit cut off (docs/designs/usage-limit.md U1)
CUT_OFF = (INTERRUPTED, LIMITED)        # the outputs of a row whose session a later row continues
LIMITED_PROMPT = ("The plan's usage limit stopped this session while you were working, and your last step may have been cut off. Before you repeat any step, "
                  "check whether it already took effect (the files, `git status`, `git log`), and go on from there. Do not repeat a step that did take effect.")
LIMIT_MARGIN_S = 60                     # waited past the reset, or past the refusal when the reset has passed
CUT_OFFS_MAX = 5                        # of one stage of a run: the one that would be this many is `capped`


class Recovery(RunnerBase):
    def recover(self):
        """At start: a run still active in the store with no waiting stage lost its process with the last server; end it `failed`
        so its claim is released, and tell the ticket. A run waiting for an answer is left alone."""
        for run in self.store.runs(active_only=True):
            self.kill_orphans(run)
            run = self.finalise_from_log(run)
            run = self.continue_interrupted(run)
            if self.waiting_run(run["id"]) is not None:
                continue
            if self.resume(run):
                continue
            if run["pending_answer"] is not None:
                rows = self.store.stages(run["id"])
                if rows and self.store.drop_unstarted_stage(run["id"], rows[-1]["seq"]):          # the continuation waited at the usage gate: it never started
                    rows.pop()
                if rows and rows[-1]["status"] == "needs_input" and self.answer_unusable(run):
                    continue
                self.store.clear_answer(run["id"])           # a continuation that cannot be used: the run fails below, as a lost stage did before
            self.store.failure("run_error", {"error": "the server stopped while this run was active"}, run["id"])
            for stage in self.store.stages(run["id"]):         # a stage row left `running` lost its process too
                if stage["status"] in ("queued", "running"):
                    self.store.update_stage(run["id"], stage["seq"], status="failed", ended_at=self.store.now())
            try:
                project, task, pipeline = self.context(run)
                self.finish(run, project, task, pipeline, "failed", {"error": "the server stopped while this run was active"})
            except Exception as err:                           # a config that changed must not stop the server from starting
                self.store.failure("run_error", {"error": f"recover: {type(err).__name__}: {err}"}, run["id"])
                if not self.store.require_run(run["id"])["ended_at"]:
                    self.store.end_run(run["id"], "failed")

    def kill_orphans(self, run, wait_s=3.0):
        """Kill the stage process of a run whose server died, when it is still there (docs/designs/durable-runs.md R8): a stage row `running` that stored
        a pid and its start time, and a process with that pid that started at that time (a pid given out again started later, so it is left alone). The
        whole group goes, as at a stop. Without /proc nothing can be told and nothing is killed; `worktree_busy` is the guard then."""
        for stage in self.store.stages(run["id"]):
            pid, started = stage["pid"], stage["pid_started"]
            if stage["status"] != "running" or not pid or started is None or process_start(pid) != started:
                continue
            below = descendants(pid)
            try:
                os.killpg(pid, signal.SIGKILL)         # the stage was started in its own session: its pid is its group
                kill_descendants(below)                # what its tools started, in sessions of their own
            except OSError as err:
                self.store.failure("run_error", {"error": f"orphan stage process {pid} of stage {stage['seq']} could not be killed: {err}"}, run["id"])
                continue
            deadline = time.monotonic() + wait_s
            while process_start(pid) == started and time.monotonic() < deadline:
                time.sleep(0.02)
            self.event("orphan_killed", {"seq": stage["seq"], "pid": pid, "gone": process_start(pid) != started}, run["id"])

    def finalise_from_log(self, run):
        """A stage row left `running` whose process is gone and whose log holds the `result` line ended while the server was down: it is finalised
        as if the process had just ended (docs/designs/durable-runs.md R6), read back through `claude.read_stage` like a live stage. Its exit code is
        unknown, stored as null, and judged as 0 because the CLI wrote its result. A log with no `result` line leaves the row as it is. Returns the
        run row, read again."""
        run_id = run["id"]
        stages = self.store.stages(run_id)
        last = stages[-1] if stages else None
        if last is None or last["status"] != "running" or (last["pid"] and process_start(last["pid"]) == last["pid_started"]):
            return run
        try:
            with open(os.path.join(self.config.server.state_dir, "logs", run_id, f"{last['seq']}.jsonl")) as log:
                read = claude.read_stage(log.readlines(), observed_at=self.clock())
            if not read.saw_result:
                return run
            project, task, pipeline = self.context(run)
            spec = self.spec_of(pipeline, last)
            status, _ = self.end_stage(run, pipeline, spec, last["seq"], last["name"], read, 0, Active(project.author, run_id), None)
            self.event("stage_finalised_from_log", {"seq": last["seq"], "name": last["name"], "status": status}, run_id)
        except (OSError, KeyError, ValueError, TypeError, StopIteration) as err:          # a log or a config that cannot be read: the run is decided as before
            self.store.failure("run_error", {"error": f"finalise from log: {type(err).__name__}: {err}"}, run_id)
        return self.store.run(run_id) or run                  # the row is there: it was just read

    def continue_interrupted(self, run):
        """A stage row still `running` whose process is gone and whose log has no `result` line was cut off by the death of the server. Its agent session is
        continued (docs/designs/durable-runs.md R7, measured by spike S1 in docs/unverified.md): the row ends `failed` with INTERRUPTED, and the run goes back to
        the stage as an owner's answer would, with CONTINUE_PROMPT as the text, so the same recovery as for an answer resumes it. A run that cannot be
        resumed is failed as before. Returns the run row, read again."""
        run_id = run["id"]
        stages = self.store.stages(run_id)
        last = stages[-1] if stages else None
        if last is None or last["status"] != "running" or run["phase"] != "stages" or not last["session_id"] or (last["pid"] and process_start(last["pid"]) == last["pid_started"]):
            return run
        try:
            _, _, pipeline = self.context(run)
            index = pipeline.stages.index(self.spec_of(pipeline, last))
        except (KeyError, ValueError, TypeError, StopIteration):
            return run
        if self.store.interrupt_stage(run_id, last["seq"], index, INTERRUPTED, CONTINUE_PROMPT):
            self.event("stage_interrupted", {"seq": last["seq"], "name": last["name"]}, run_id)
        return self.store.run(run_id) or run                  # the row is there: it was just read

    def resume_point(self, run, pipeline):
        """The index of the stage a run goes on with after the server that ran it died: the position the run stored (docs/designs/durable-runs.md R1),
        checked against what the rows say, or None when it cannot be told safely. Refused: a run with no stored position (made before it), a position
        past the pipeline, a stage that was `running` (a partial session: R7 until the spike), a stage row that does not agree with the position, an
        answer that was on its way, and a pipeline the owner changed meanwhile. A run that had begun to end is not here: `ending_of` finishes it."""
        index = run["next_stage"]
        stages = self.store.stages(run["id"])
        if run["phase"] != "stages" or index is None or not 0 <= index <= len(pipeline.stages) or not stages:
            return None
        *done, last = stages
        if any(s["status"] not in ("succeeded", "needs_input") and not (s["status"] == "failed" and s["output"] in CUT_OFF) for s in done):      # a `needs_input` or cut-off row is the one an answer stage followed
            return None
        if last["name"].startswith("answer:") and last["status"] != "succeeded":
            return None           # the owner's answer was on its way to the asking stage's session: a fresh stage would lose it
        try:
            last_index = pipeline.stages.index(self.spec_of(pipeline, last))
        except (StopIteration, ValueError):
            return None
        if last["status"] == "queued" and last["started_at"] is None:
            if last_index != index:
                return None
        elif last["status"] != "succeeded" or last_index >= index:                   # the stored position must be after the stage that last succeeded
            return None
        names = iter(s.name for s in pipeline.stages[:index])                       # the stages that ran are, in order, stages the pipeline has before it:
        ran = [s["name"].split(":", 1)[-1] for s in done if s["output"] not in CUT_OFF and s["status"] != "needs_input"]      # a pipeline the owner changed meanwhile is not resumed into
                                                                                    # (a cut-off stage is the one its continuation, which follows, ran;
                                                                                    # so is a stage that asked: the answer's row is the one that ran it)
        if last["status"] == "succeeded":
            ran.append(last["name"].split(":", 1)[-1])
        if not all(any(n == want for n in names) for want in ran):
            return None
        if any(s.when == "always" and s.name not in ran for s in pipeline.stages[:index]):          # a stage added before the point never ran
            return None
        return index

    @staticmethod
    def pids_in(path):
        """The pid of each process, ours or anyone's but this one, that has its working directory in `path` (Linux). Without /proc: none."""
        root = os.path.realpath(path)
        try:
            pids = [p for p in os.listdir("/proc") if p.isdigit() and int(p) != os.getpid()]
        except OSError:
            return
        for pid in pids:
            try:
                cwd = os.readlink(f"/proc/{pid}/cwd")
            except OSError:
                continue
            if cwd == root or cwd.startswith(root + os.sep):
                yield pid

    @staticmethod
    def worktree_busy(path):
        """True when a process of ours or anyone's has its working directory in `path` (Linux): a stage the dead server had just started
        may be running on still, and a second stage in the same worktree would write over it. Without /proc nothing can be told: False."""
        return next(Recovery.pids_in(path), None) is not None

    @staticmethod
    def session_running(path, session_id):
        """True when a process in `path` has `session_id` among its arguments: an agent of that session. One that a dead server started and did not
        live to record is such a process (docs/designs/usage-limit.md section 5); a shell of the owner's is not. Without /proc: False."""
        for pid in Recovery.pids_in(path):
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    if session_id.encode() in f.read().split(b"\0"):
                        return True
            except OSError:                        # it ended meanwhile
                continue
        return False

    def resume(self, run):
        """Go on with a run the last server lost between two stages (S§7.2): no earlier stage runs again. False, and nothing changes,
        when the run cannot be resumed; `recover` then ends it as failed."""
        run_id = run["id"]
        try:
            return self.try_resume(run)
        except Exception as err:                  # recovery must never stop the server from starting: the run is ended as failed instead
            self.store.failure("run_error", {"error": f"resume: {type(err).__name__}: {err}"}, run_id)
            with self.lock:
                self.active.pop(run_id, None)
                self.threads.pop(run_id, None)
            return False

    def ending_of(self, run):
        """(outcome, summary) a run that had begun to end was going to end with, from what it stored; None when it stored none."""
        try:
            stored = json.loads(run["pending_outcome"]) if run["phase"] == "finishing" and run["pending_outcome"] else None
            return (stored["outcome"], stored["summary"]) if stored else None
        except (ValueError, KeyError, TypeError):
            return None

    def answer_unusable(self, run):
        """The owner's answer was stored and its stage never started, and the run cannot be resumed now (the server's config or marker changed):
        the run waits again and the owner can answer again, instead of the answer, and the run, being lost. True when it was put back."""
        self.store.failure("run_error", {"error": "the owner's answer could not be used after the restart: the run waits for it again"}, run["id"])
        self.store.cancel_answer(run["id"])
        return True

    def try_resume(self, run):
        run_id = run["id"]
        answering = run["pending_answer"]
        try:
            project, task, pipeline = self.context(run)
            ending = self.ending_of(run)
            setting_up = run["phase"] == "setup" and not ending
            index = None if ending or setting_up or answering is not None else self.resume_point(run, pipeline)
        except (KeyError, ValueError, TypeError, StopIteration):
            return False
        if answering is not None:        # the answer goes to the asking stage's session, as it would have: the stage resumes, nothing runs again
            if not os.path.isdir(run["worktree"]) or not self.marker_current() or self.worktree_busy(run["worktree"]):
                return False
        elif ending:             # the end of the run goes on from its first step with no record: no stage runs, so no marker and no worktree are needed
            if self.worktree_busy(run["worktree"]):
                return False
        elif setting_up:       # the setup goes on from its first step with no record, then the stages run: the marker is needed, the worktree may not exist yet
            if not self.marker_current() or (os.path.isdir(run["worktree"]) and self.worktree_busy(run["worktree"])):
                return False
        elif index is None or not os.path.isdir(run["worktree"]) or not self.marker_current() or self.worktree_busy(run["worktree"]):
            return False
        thread = threading.Thread(target=self.execute, args=(run, project, task, pipeline, ending), daemon=True, name=f"resume-{run_id[:8]}")
        stages = self.store.stages(run_id)
        if stages and stages[-1]["status"] == "queued":
            self.store.drop_unstarted_stage(run_id, stages[-1]["seq"])
        with self.lock:
            self.active[run_id] = Active(project.author, run_id, self.config)
            self.threads[run_id] = thread
        try:
            thread.start()
        except RuntimeError:                      # no thread to be had: the run is ended as failed like any lost one
            with self.lock:
                self.active.pop(run_id, None)
                self.threads.pop(run_id, None)
            return False
        self.event("run_resumed", {"stage": pipeline.stages[index].name if index is not None and index < len(pipeline.stages) else None,
                                   "stages_kept": len(self.store.stages(run_id)), **({"ending": True} if ending else {"setup": True} if setting_up else {"answer": True} if answering is not None else {})}, run_id)
        return True

    def busy(self):
        """True while a run is active and does anything but wait at the usage gate (docs/designs/usage-limit.md U8); one the owner has stopped is on
        its way out of the gate, and one whose ticket is being told of the wait is not only waiting. A run waiting for an answer holds no thread and
        does not count."""
        with self.lock:
            return any(not active.at_gate or active.stop.is_set() or active.telling.locked() for active in self.active.values())

    def begin_restart(self):
        """True and no run may start, leave the usage gate or be stopped from now on, when none is `busy`; else False and nothing changes.
        Under `start_lock`, where a stage passes the gate and starts, so none does between the check and the flag."""
        with self.start_lock, self.lock:
            if self.busy():
                return False
            self.restarting = True
            return True

    def stranded(self, run, saved):
        """Why a run that waits (for an answer, or at the usage gate) could not go on after a restart with the config `saved`, or None. One at the
        gate goes on by itself at the start, so what `try_resume` would refuse then is asked now: its stages, its worktree (there, and with no
        process in it), and the selftest marker."""
        at_gate = run["id"] in self.active
        head = f"run {run['id'][:8]} waits {'at the usage gate' if at_gate else 'for an answer'}, but "
        try:
            _, _, pipeline = self.context(run, saved)
        except (LookupError, ValueError, TypeError, StopIteration):
            return head + f"its project or pipeline is not in the saved config: {'wait for it' if at_gate else 'answer'} or stop it first"
        if not at_gate:
            return None
        try:
            if run["pending_answer"] is not None:
                self.spec_of(pipeline, self.store.stages(run["id"])[-1])       # its stage is there: the session is continued whatever else changed
            elif self.resume_point(run, pipeline) is None:
                raise LookupError("no resume point")
        except (LookupError, StopIteration):
            return head + "the stages of its pipeline changed in the saved config: wait for it or stop it first"
        if not os.path.isdir(run["worktree"]):
            return head + "its worktree is gone, without which it could not go on: stop it first"
        if self.worktree_busy(run["worktree"]):
            return head + "a process (a shell, for one) is open in its worktree, and it could not go on beside it: close that or stop the run first"
        if not selftest.marker_current(saved):
            return head + "the saved config needs a new selftest, without which it could not go on: wait for it or stop it first"
        return None

    def shutdown(self):
        """At server stop: kill every stage process group, so no agent goes on spending plan usage with nobody to record it. A stage that waits at
        the usage gate has no process: its thread leaves it as it is and the next start goes on with it (docs/designs/usage-limit.md U8), unless the
        owner had stopped the run before. Under `start_lock`: a process is either started and killed here, or never started. A ticket comment that
        is being posted for a wait is let finish and be marked, outside the locks."""
        with self.start_lock, self.lock:
            stopping = list(self.active.values())
            for active in stopping:
                if not active.stop.is_set():
                    active.closed = True
                active.stop.set()
                active.kill()
        for active in stopping:
            with active.telling:
                pass

    def join(self, run_id, timeout=None):
        thread = self.threads.get(run_id)
        if thread:
            thread.join(timeout)
