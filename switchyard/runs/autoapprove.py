"""`auto_approve` (docs/designs/automation.md section 3): a project's setting under which the scheduler approves a task, `by = "policy"`.

The scheduler calls `run` at its tick. It looks at the tasks as the collector last listed them, and reads each one it would act on again
from the tracker before it records anything. A refusal is said on the task once: what was said is read back from the `policy_action`
events, so a restart does not say it again. A tracker that does not trust the task gets no ticket comment: anyone may have written it.
"""
from ..core import logs
from ..integrations import tracker

PER_TICK = 5                    # tasks attempted per tick
RULE = "auto_approve"
APPROVE, REFUSE = "approve", "refuse approve"
WHY_APPROVED = "it is not started, has acceptance criteria and its tracker trusts it"

LOG = logs.logger("scheduler")


def open_to_policy(approval, lapsed):
    """Whether the setting may record over `approval` (the task's row, or None): only where there is none, or over a lapsed one of its own.
    A withdrawn task stays withdrawn, and an owner's approval that lapsed stays lapsed."""
    return approval is None or (approval["state"] == "approved" and approval["by"] == "policy" and lapsed)


class AutoApprove:
    def __init__(self, scheduler):
        self.sched, self.runner, self.store = scheduler, scheduler.runner, scheduler.store
        self.enabled = [p.id for p in scheduler.config.projects if p.auto_approve]
        self.attempted = {}             # (project, ref) -> time of the last attempt
        self.why = {}                   # "<project>/<ref>" -> {gate, message}: the current refusals, for /api/state

    def stopped(self):
        return (self.sched.read_state()["paused"] or self.sched.stopped.is_set() or self.sched.is_restarting()
                or self.runner.restarting)

    def refusal(self, project_id, ref, marker, trusted, has_criteria):
        """Why a task that is not started is not approved, or None. `marker`: what Switchyard writes on every task it creates; the store's
        refs catch one whose marker is gone."""
        if marker or self.store.created_by_switchyard(project_id, ref):
            return "Switchyard created it from a proposal or a design, so its approval is the owner's"
        if not trusted:
            return "its tracker does not say that only the owner's people can write it"
        if not has_criteria:
            return "it has no acceptance criteria"
        return None

    def said(self):
        """{(project, ref, reason)} of the refusals already on their tasks."""
        return {(e["data"].get("project"), e["data"]["ref"], e["data"]["reason"])
                for e in self.store.events(kind="policy_action") if e["data"]["action"] == REFUSE}

    def candidates(self):
        """([(project id, ref)] to act on, {"<project>/<ref>": {gate, message}} of the refusals)."""
        due, why, said = [], {}, None
        tasks = self.sched.tasks()
        for project_id in self.enabled:
            listed = tasks.get(project_id, [])
            for task in listed if isinstance(listed, list) else []:          # a project whose tracker read failed holds {"error": ...}
                approval = task.get("approval")
                if task.get("category") != "unstarted" or not open_to_policy(approval, approval and approval["lapsed"]):
                    continue
                # a `list` may leave out brief and criteria (no digest then): the read in `act` judges those
                known = bool(task.get("criteria")) or task.get("digest") is None
                reason = self.refusal(project_id, task["ref"], task.get("marker"), task.get("trusted") is True, known)
                if reason:
                    if approval is None and task.get("plan_approved"):      # the tracker's mark approves it: nothing is kept from it
                        continue
                    why[f"{project_id}/{task['ref']}"] = self.waiting(reason)
                    said = self.said() if said is None else said
                    if (project_id, task["ref"], reason) in said:
                        continue
                due.append((project_id, task["ref"]))
        return due, why

    @staticmethod
    def waiting(reason):
        return {"gate": RULE, "message": f"not approved by auto_approve: {reason}"}

    def run(self, now):
        if not self.enabled or self.stopped():
            self.why = {}
            return
        due, self.why = self.candidates()
        due.sort(key=lambda key: self.attempted.get(key, 0))            # least recently attempted first: a failing one starves no other
        for key in due[:PER_TICK]:
            with self.sched.lock:                   # as for a dispatch: once Pause has answered, nothing more is approved
                if self.stopped():
                    return
                self.attempted[key] = now
                try:
                    self.act(*key)
                except tracker.TrackerError as err:
                    self.store.failure("tracker_error", {"what": "auto approve", "project": key[0], "error": str(err)}, task=key[1],
                                       throttle=True)
                except Exception as err:            # one task's bug must not cost the others their turn
                    LOG.error(f"auto_approve of {key[0]}/{key[1]}: {type(err).__name__}: {err}")
                    self.sched.failed("auto_approve", err, task=key[1])

    def act(self, project_id, ref):
        def judge(task, row):
            """None: not the setting's to decide. "": approve. Else why it is refused."""
            if task.category != "unstarted" or not open_to_policy(row, tracker.lapsed(row, task.digest)):
                return None
            reason = self.refusal(project_id, ref, task.marker, task.trusted, bool(task.criteria))
            if reason and row is None and task.plan_approved:
                return None
            return reason or ""

        task, verdict = self.runner.approvals.approve_by_policy(project_id, ref, RULE, judge)
        key = f"{project_id}/{ref}"
        if not verdict:
            self.why.pop(key, None)
            if verdict == "":
                self.policy_event(APPROVE, project_id, task, WHY_APPROVED)
            return
        self.why[key] = self.waiting(verdict)
        if (project_id, ref, verdict) in self.said():
            return
        if task.trusted:                    # an untrusted task may be a stranger's on a public tracker: nothing is posted there
            project = self.runner.projects[project_id]
            tracker.comment(self.runner.tracker_command(project), project.tracker_project, ref,
                            f"Not approved by the project's auto_approve setting: {verdict}.")     # a failure raises: said at a later tick
        self.policy_event(REFUSE, project_id, task, verdict)

    def policy_event(self, action, project_id, task, reason):
        self.store.event("policy_action", {"action": action, "ref": task.ref, "run_id": None, "reason": reason, "project": project_id,
                                           "key": task.key}, task=task.key)
        LOG.info(f"auto_approve of {project_id}/{task.ref}: {action}: {reason}", task=task.key)
