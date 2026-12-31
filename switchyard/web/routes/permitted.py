"""What a project's assistant does without a card (docs/designs/assistant.md section 8.3).

The server decides from the session's key, never from the model, which project's `assistant_may` applies (`self.caller`, set by
`Handler.dispatch`). A permitted action on that project's own task or run goes to the route's own handler, as a confirmed card
would, so every check of the page holds; anything else makes a card. A mixin of `Handler` (`web/__init__.py`).
"""
import os

from ...integrations import tracker
from ...runs.autoapprove import policy_refusal, trusted_answer
from ...runs.workflow import WorkflowError
from .cards import CardError, CardRoutes


def reads(command):
    """What a tracker command reads, however it is spelled: the adapter's name and its arguments, existing paths resolved."""
    for i, part in enumerate(command):
        if part == "-m" and i + 1 < len(command):
            name, args = command[i + 1].rsplit(".", 1)[-1], command[i + 2:]
            break
        if part.endswith(".py"):
            name, args = os.path.basename(part)[:-3], command[i + 1:]
            break
    else:
        name, args = os.path.realpath(command[0]), command[1:]
    return name, tuple(os.path.realpath(a) if os.path.exists(a) else a for a in args)


def shares_tasks(config, project):
    """Whether another project of the config reads the same tasks, so that a task of one is as much the other's: the same tracker
    command with the same tracker project, or the local tracker's one file, whose `tracker_project` nothing reads."""
    command = reads(config.trackers[project.tracker])
    local = command[0] == "local"
    return any(other.id != project.id and reads(config.trackers[other.tracker]) == command
               and (local or other.tracker_project.casefold() == project.tracker_project.casefold()) for other in config.projects)


class PermittedRoutes(CardRoutes):
    def act_or_propose(self, route, words, proposal, path, args):
        """A model's POST to a route with a proposal: done now where this caller is permitted it, else a card."""
        body, error = self.proposed_body()
        if error:
            return self.send_json(error[0], {"error": error[1]})
        assert body is not None          # `proposed_body` gives a body or an error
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
            return self.refused_act(project, proposal, err.code, err.message)
        if code:
            return self.refused_act(project, proposal, code, message)
        return self.act(route, words, proposal, project, target, body | pin)

    def refused_act(self, project, proposal, code, message):
        self.log_message("assistant of %s: %s refused: %s", project.id, proposal.tool, message)
        return self.send_json(code, {"error": message})

    def act(self, route, words, proposal, project, target, body):
        """Run the route's handler as the assistant, holding a start as the scheduler's are held. What it does records itself where
        the owner's click writes `owner_action`, as a `policy_action`."""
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
        if value.get("unchanged"):          # it was so already: nothing was done, so nothing says it was
            self.log_message("assistant of %s: %s changes nothing", project.id, proposal.tool)
            return self.send_json(200, value)
        self.log_message("assistant of %s: %s done without a card", project.id, proposal.tool)
        return self.send_json(200, dict(value, done_without_card=True))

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
        row = self.need_runner().store.approval(project_id, task.ref)
        if row and row["by"] == "owner" and (row["state"] == "withdrawn" or tracker.lapsed(row, task.digest)):
            return "the owner withdrew its approval, or its text changed since the owner approved it: that is the owner's to settle"
        return policy_refusal(self.need_runner().store, project_id, ref, task.marker,
                              trusted_answer(task.trusted, project.trust_tracker), bool(task.criteria))

    def unless_send_back(self, run_id, body):
        """Why a send back is a card all the same: it starts an agent with a model's text, and the gates of a send back take the
        owner's click for the approval (send-back.md B5), so without a click the task must be open and approved as it reads now."""
        run = self.need_runner().store.require_run(run_id)
        try:
            task = self.read_task(run["project"], run["task_ref"], "send back")
        except CardError as err:
            return f"its task cannot be read as an open one: {err}"
        row = self.need_runner().store.approval(run["project"], task.ref)
        approved = row["state"] == "approved" and not tracker.lapsed(row, task.digest) if row else task.plan_approved
        return None if approved else "its task has no current approval"
