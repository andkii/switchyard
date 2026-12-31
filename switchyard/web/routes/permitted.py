"""What a project's assistant does without a card (docs/designs/assistant.md section 8.3).

The server decides from the session's key, never from the model, which project's `assistant_may` applies (`self.caller`, set by
`Handler.dispatch`). A permitted action on that project's own task or run goes to the route's own handler, as a confirmed card
would, so every check of the page holds; anything else makes a card. A mixin of `Handler` (`web/__init__.py`).
"""
from typing import Any

from ...core.model import assistant_reason
from ...runs.autoapprove import trusted_answer
from ...runs.workflow import WorkflowError
from .cards import CardError, CardRoutes


def shares_tasks(config, project):
    """Whether another project of the config reads the same tasks, so that a task of one is as much the other's: the same tracker
    command with the same tracker project, or the local tracker's one file, whose `tracker_project` nothing reads."""
    command = tuple(config.trackers[project.tracker])
    local = any(part == "switchyard.adapters.local" or part.endswith("adapters/local.py") for part in command)
    return any(other.id != project.id and tuple(config.trackers[other.tracker]) == command
               and (local or other.tracker_project.casefold() == project.tracker_project.casefold()) for other in config.projects)


class PermittedRoutes(CardRoutes):
    def act_or_propose(self, route, words, proposal, path, args):
        """A model's POST to a route with a proposal: done now where this caller is permitted it, else a card."""
        body, error = self.proposed_body()
        if error:
            return self.send_json(error[0], {"error": error[1]})
        project = self.permitting_project(proposal)
        if project is None or proposal.target is None:
            return self.propose(proposal, path, args, body)
        self.card_reads = {}
        try:
            target = getattr(self, proposal.target)(*args, body)
            if target is None or not self.own_target(project, target):
                return self.propose(proposal, path, args, body)
            why_card = getattr(self, proposal.unless)(*args, body) if proposal.unless else None
            if why_card:
                self.log_message("assistant of %s: %s is a card: %s", project.id, proposal.tool, why_card)
                return self.propose(proposal, path, args, body)
            pin = getattr(self, proposal.pin)(*args, body) if proposal.pin else {}
            code, message = getattr(self, proposal.check)(*args, body | pin)
        except (CardError, WorkflowError) as err:
            code, message = err.code, err.message
        if code:
            self.log_message("assistant of %s: %s refused: %s", project.id, proposal.tool, message)
            return self.send_json(code, {"error": message})
        return self.act(route, words, proposal, project, target, body | pin)

    def act(self, route, words, proposal, project, target, body):
        """Run the route's handler as the assistant, holding a start as the scheduler's are held, and record what was done."""
        self.actor = "assistant"
        try:
            if not proposal.automatic:
                code, value = self.perform(route, words, body)
            else:
                scheduler = self.server.scheduler
                if scheduler is None:
                    code, value = 409, {"error": "no scheduler runs, so an automatic start cannot be held: start it on the page"}
                else:
                    with scheduler.lock:          # as for the scheduler's own: once Pause has answered, nothing more starts
                        held = scheduler.held(scheduler.clock())
                        if held:
                            out = self.runner.refuse(project.id, target[1], *held)
                            code, value = 409, out
                        else:
                            code, value = self.perform(route, words, body)
        finally:
            self.actor = "owner"
        if code != 200:
            if "refused" in value:          # the MCP tool shows `error` only
                value = dict(value, error=f"{value['refused']}: {value['message']}")
            self.log_message("assistant of %s: %s refused: %s", project.id, proposal.tool, value.get("error"))
            return self.send_json(code, value)
        self.record_act(proposal, project, target, value)
        self.log_message("assistant of %s: %s done without a card", project.id, proposal.tool)
        return self.send_json(200, dict(value, done_without_card=True))

    def record_act(self, proposal, project, target, value):
        """The `policy_action` of an act without a card. A send back's is written with its run (`gate_send_back_start`), since it
        carries the findings."""
        if proposal.tool == "send_back_run":
            return
        _, ref, run_id = target
        action = {"approve_task": "approve", "withdraw_task": "withdraw", "mark_task_done": "mark done", "start_run": "start",
                  "stop_run": "stop", "answer_run": "answer"}[proposal.tool]
        run_id = value.get("run_id") or run_id or self.card_reads.get("run_id")
        data: dict[str, Any] = {"action": action, "project": project.id, "ref": ref, "run_id": run_id, "by": "assistant",
                                "reason": assistant_reason(proposal.may or "")}
        if value.get("key"):
            data["key"] = value["key"]
        if action == "mark done":
            data["prs"] = [value["pr"]]          # `auto_done` answers these no more
        self.runner.store.event("policy_action", data, run_id, task=value.get("key") or (None if run_id else ref))

    # --- who may, and on what -------------------------------------------------------------------------------------

    def permitting_project(self, proposal):
        """The project whose assistant sent this request and permits this action, or None: the general assistant, a request with the
        page's token (the Ask box, another MCP client) and an action no setting covers always get a card."""
        caller = self.caller
        if caller is None or caller.project is None or proposal.may is None or self.server.runner is None or self.server.setup:
            return None
        project = next((p for p in self.server.collector.config.projects if p.id == caller.project), None)
        return project if project is not None and proposal.may in project.assistant_may else None

    def own_target(self, project, target):
        """A run belongs to the project its row names; a task to the project whose tracker it is read from, and to no one project
        where two read the same tasks."""
        project_id, _, run_id = target
        if project_id != project.id:
            return False
        return run_id is not None or not shares_tasks(self.server.collector.config, project)

    def target_task(self, project_id, ref, body):
        return project_id, ref, None

    def target_start(self, body):
        project_id, ref = body.get("project"), body.get("task_ref")
        return (project_id, ref, None) if isinstance(project_id, str) and isinstance(ref, str) else None

    def target_run(self, run_id, body):
        run = self.runner.store.run(run_id)
        return (run["project"], run["task_ref"], run_id) if run is not None else None

    def unless_approve(self, project_id, ref, body):
        """Why an approval is a card all the same: the extra checks of `auto_approve`, and a run to be started with it."""
        if body.get("run"):
            return "it would start a run too"
        task = self.read_task(project_id, ref, "approve")
        project = self.runner.projects[project_id]
        if not trusted_answer(task.trusted, project.trust_tracker):
            return "its tracker does not say that only the owner's people can write it"
        if not task.criteria:
            return "it has no acceptance criteria"
        return None
