"""`auto_approve` (docs/designs/automation.md section 3): a project's setting under which the scheduler approves a task, `by = "policy"`.

The scheduler calls `run` at its tick. It looks at the tasks as the collector last listed them, and reads each one it would act on again
from the tracker before it records anything. A refusal is said on the task once: what was said is read back from the `policy_action`
events, so a restart does not say it again, and a ticket comment is claimed in the store before it is posted. A task that is not
trusted gets no ticket comment: anyone may have written it. Where the tracker does not say whether a task is trusted, the project's
`trust_tracker` setting does; an answer the tracker gives is not overridden.
"""
from ..core import logs
from ..integrations import tracker
from .taskwrites import MARKER_PREFIX

PER_TICK = 5                    # tasks attempted per tick
RULE = "auto_approve"
APPROVE, REFUSE = "approve", "refuse approve"
WHY_APPROVED = "it is not started, has acceptance criteria and its tracker trusts it"
WHY_VOUCHED = "it is not started, has acceptance criteria and the project's trust_tracker setting trusts its tracker's authors"

LOG = logs.logger("scheduler")


def trusted_answer(answer, vouched):
    """Whether a task is trusted. `answer`: the tracker's `trusted`. Only where it gives none does `vouched` (the project's
    `trust_tracker`) speak, so the setting cannot widen the trust of an adapter that judges it (GitHub Issues always answers)."""
    return vouched if answer is None else answer is True


def open_to_policy(approval, lapsed):
    """Whether the setting may record over `approval` (the task's row, or None): only where there is none, or over a lapsed one of its own.
    A withdrawn task stays withdrawn, and an owner's approval that lapsed stays lapsed."""
    return approval is None or (approval["state"] == "approved" and approval["by"] == "policy" and lapsed)


def policy_refusal(store, config, project_id, ref, marker, trusted, has_criteria):
    """Why no one but the owner approves a task, or None: for `auto_approve` and for the assistant (assistant.md 8.3). `marker`:
    what Switchyard writes on every task it creates; the store's refs catch one whose marker is gone. A task the assistant wrote
    for one project is one for every project that reads the same tasks."""
    project = next((p for p in config.projects if p.id == project_id), None)
    shared = tracker.sharing(config, project) if project is not None else [project_id]
    if (marker or "").startswith(MARKER_PREFIX) or any(store.assistant_wrote(p, ref) for p in shared):
        return "the assistant, a model, wrote it, so its approval is the owner's"
    if marker or store.created_by_switchyard(project_id, ref):
        return "Switchyard created it from a proposal or a design, so its approval is the owner's"
    if not trusted:
        return "its tracker does not say that only the owner's people can write it"
    if not has_criteria:
        return "it has no acceptance criteria"
    return None


class AutoApprove:
    def __init__(self, scheduler):
        self.sched, self.runner, self.store = scheduler, scheduler.runner, scheduler.store
        self.enabled = [p.id for p in scheduler.config.projects if p.auto_approve]
        self.vouched = {p.id for p in scheduler.config.projects if p.trust_tracker}
        self.attempted = {}             # (project, ref) -> time of the last attempt
        self.why = {}                   # "<project>/<ref>" -> {gate, message}: the current refusals, for /api/state
        self.keys = {}                  # (project, ref) -> the task's key, which its events are filed under
        self.left = set()               # (project, ref) logged as not the setting's to decide

    def stopped(self):
        return (self.sched.read_state()["paused"] or self.sched.stopped.is_set() or self.sched.is_restarting()
                or self.runner.restarting)

    def trusted(self, project_id, answer):
        return trusted_answer(answer, project_id in self.vouched)

    def refusal(self, project_id, ref, marker, trusted, has_criteria):
        """Why a task that is not started is not approved, or None."""
        return policy_refusal(self.store, self.sched.config, project_id, ref, marker, trusted, has_criteria)

    def design_piece(self, project_id, ref, marker):
        """A design's piece: the design's approval is its approval, so it is not the setting's to decide and nothing is said of it. The
        marker covers a child whose ref the store does not hold yet."""
        return (marker or "").startswith("switchyard-child ") or self.store.child_by_task(project_id, ref) is not None

    def being_approved(self, marker):
        """A proposal's task between its creation and its approval, both made under the proposals' lock: no refusal is due yet."""
        if not (marker or "").startswith("switchyard-proposal "):
            return False
        lock = self.runner.proposals.lock
        if not lock.acquire(blocking=False):            # not waited for: the tick holds the lock Pause needs
            return True
        lock.release()
        return False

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
                # a `list` may leave out brief and criteria (no digest then): whether an approval lapsed, and what the task lacks,
                # is judged by the read in `act`
                unread = task.get("digest") is None
                if task.get("category") != "unstarted" or not open_to_policy(approval, approval and (approval["lapsed"] or unread)):
                    continue
                if self.design_piece(project_id, task["ref"], task.get("marker")):
                    continue
                known = bool(task.get("criteria")) or unread
                reason = self.refusal(project_id, task["ref"], task.get("marker"), self.trusted(project_id, task.get("trusted")), known)
                if reason:
                    # a task with a row gets no refusal, and one the tracker's mark approves has nothing kept from it
                    if approval is not None or task.get("plan_approved"):
                        continue
                    why[f"{project_id}/{task['ref']}"] = self.waiting(reason)
                    said = self.said() if said is None else said
                    if (project_id, task["ref"], reason) in said:
                        continue
                self.keys[(project_id, task["ref"])] = task.get("key") or task["ref"]
                due.append((project_id, task["ref"]))
        return due, why

    @staticmethod
    def waiting(reason):
        return {"gate": RULE, "message": f"not approved by auto_approve: {reason}"}

    def run(self, now):
        if not self.enabled or self.stopped():
            self.why = {}
            return
        held = self.why
        due, self.why = self.candidates()
        for project_id, ref in due:         # a reason only a read can find stays while the task waits for its next one
            name = f"{project_id}/{ref}"
            if name in held:
                self.why.setdefault(name, held[name])
        due.sort(key=lambda key: self.attempted.get(key, 0))            # least recently attempted first: a failing one starves no other
        for key in due[:PER_TICK]:
            with self.sched.lock:                   # as for a dispatch: once Pause has answered, nothing more is approved
                if self.stopped():
                    return
                if key[0] not in self.enabled:          # a save turned it off since the candidates were listed
                    continue
                self.attempted[key] = now
                try:
                    self.act(*key)
                except tracker.TrackerError as err:
                    self.store.failure("tracker_error", {"what": "auto approve", "project": key[0], "error": str(err)}, task=self.keys[key],
                                       throttle=True)
                except Exception as err:            # one task's bug must not cost the others their turn
                    LOG.error(f"auto_approve of {key[0]}/{key[1]}: {type(err).__name__}: {err}")
                    self.sched.failed("auto_approve", err, task=self.keys[key])

    def act(self, project_id, ref):
        def judge(task, row):
            """None: not the setting's to decide. "": approve. Else why it is refused."""
            if task.category != "unstarted" or not open_to_policy(row, tracker.lapsed(row, task.digest)):
                return None
            if self.design_piece(project_id, ref, task.marker):
                return None
            reason = self.refusal(project_id, ref, task.marker, self.trusted(project_id, task.trusted), bool(task.criteria))
            if reason and (row is not None or task.plan_approved or self.being_approved(task.marker)):
                return None
            return reason or ""

        def record(task):
            self.policy_event(APPROVE, project_id, task, WHY_VOUCHED if task.trusted is None else WHY_APPROVED)

        task, verdict = self.runner.approvals.approve_by_policy(project_id, ref, RULE, judge, record)
        key = f"{project_id}/{ref}"
        if not verdict:
            self.why.pop(key, None)
            if verdict is None and (project_id, ref) not in self.left:
                self.left.add((project_id, ref))
                LOG.info(f"auto_approve of {project_id}/{ref}: left alone: its state, approval or origin makes it not the setting's to decide",
                         task=self.keys[(project_id, ref)])
            return
        self.why[key] = self.waiting(verdict)
        if (project_id, ref, verdict) in self.said():
            return
        # an untrusted task may be a stranger's on a public tracker: nothing is posted there
        project = self.runner.projects.get(project_id)
        if project is None:                      # a save removed it since the tick began
            LOG.info(f"auto_approve of {project_id}/{ref}: no comment is posted, the project is no longer in the config", task=task.key)
        elif self.trusted(project_id, task.trusted) and self.store.claim_refusal_comment(project_id, ref, verdict):
            try:
                tracker.comment(self.runner.tracker_command(project), project.tracker_project, ref,
                                f"Not approved by the project's auto_approve setting: {verdict}.")
            except Exception:               # not taken: said at a later tick
                self.store.release_refusal_comment(project_id, ref, verdict)
                raise
        self.policy_event(REFUSE, project_id, task, verdict)

    def policy_event(self, action, project_id, task, reason):
        self.store.event("policy_action", {"action": action, "ref": task.ref, "run_id": None, "reason": reason, "project": project_id,
                                           "key": task.key}, task=task.key)
        LOG.info(f"auto_approve of {project_id}/{task.ref}: {action}: {reason}", task=task.key)
