"""Starting, answering and stopping runs and designs from the page, and the pending actions it settles (workflow.md 6.3).

A mixin of `Handler` (`web/__init__.py`): its methods use the same `self` (request, server, send_json).
"""

import re
import urllib.parse

from ...runs.runner.types import Refused
from ...runs.workflow import WorkflowError
from .base import RouteBase

# Characters that count as printable and show nothing: variation selectors, joiners and fillers. Each can carry text that an agent reads.
BLANK = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u3164\ufe00-\ufe0f\uffa0\U000e0100-\U000e01ef]")


def unhidden(text):
    """`text` with each character that would not show written as <U+XXXX>: for a text the owner confirms and an agent then reads as it is."""
    return "".join(c if c in "\n\t" or c.isprintable() and not BLANK.match(c) else f"<U+{ord(c):04X}>" for c in text.replace("\r\n", "\n"))


class RunRoutes(RouteBase):
    def show_workflow(self, workflow_id):
        """GET /api/workflows/<id>: a design with its phases and pieces."""
        if self.server.runner is None:
            return self.send_json(*self.no_runner())
        try:
            return self.send_json(200, self.server.runner.workflows.detail(workflow_id))
        except WorkflowError as err:
            return self.send_json(err.code, {"error": err.message})

    def show_run(self, run_id):
        """GET /api/runs/<id>: a run in full."""
        detail = self.server.runner.run_detail(run_id) if self.server.runner is not None else None
        if detail and detail.get("sent_back_text"):
            detail["sent_back_text"] = unhidden(detail["sent_back_text"])
        return self.send_json(200, detail) if detail else self.send_json(404, {"error": f"no run {run_id!r}"})

    def design_body(self):
        """The workflows and the JSON object body of one of the owner's own design requests (workflow.md 6.3): no MCP tool maps to
        them, so a model never starts, approves or stops a design. Or None, with the refusal already sent."""
        runner = self.server.runner
        if runner is None:
            self.send_json(*self.no_runner())
            return None
        if self.server.restarting:
            self.send_json(409, {"error": "the server is restarting to apply settings"})
            return None
        body, problem = self.read_json_body()
        if problem:
            self.send_json(problem[0], {"error": problem[1]})
            return None
        if not isinstance(body, dict):
            self.send_json(400, {"error": "body must be a JSON object"})
            return None
        return runner.workflows, body

    def workflow_start(self):
        """POST /api/workflows {project, task_ref}: start a design."""
        asked = self.design_body()
        if asked is None:
            return
        flows, body = asked
        project, ref = body.get("project"), body.get("task_ref")
        if not all(isinstance(v, str) and v and len(v) <= self.MAX_FIELD for v in (project, ref)):
            return self.send_json(400, {"error": "project and task_ref are short strings"})
        return self.workflow_result(lambda: flows.start(project, ref), "start")

    # What each design action calls, from (workflows, workflow id, body): the routes name these keys (router.DESIGN_ACTIONS).
    DESIGN_CALLS = {"request_changes": lambda f, i, b: f.request_changes(i, b.get("text", "")),
                    "approve": lambda f, i, b: f.approve(i, b.get("head_sha")),
                    "stop": lambda f, i, b: f.stop(i, b.get("reason", "")),
                    "retry": lambda f, i, b: f.retry(i),
                    "run_child": lambda f, i, b: f.run_child(i, b.get("plan_id") or ""),
                    "send_back": lambda f, i, b: f.send_back(i),
                    "dismiss": lambda f, i, b: f.dismiss(i, b.get("reason", ""))}

    def workflow_action(self, workflow_id, action):
        """POST /api/workflows/<id>/(request_changes {text}|approve {head_sha}|stop {reason}|retry|run_child {plan_id}|send_back|dismiss {reason})."""
        asked = self.design_body()
        if asked is None:
            return
        flows, body = asked
        for key in ("text", "head_sha", "reason", "plan_id"):
            if key in body and not isinstance(body[key], str):
                return self.send_json(400, {"error": f"{key} must be a string"})
        if len(body.get("text", "")) > 20000:
            return self.send_json(400, {"error": "text is at most 20000 characters"})
        return self.workflow_result(lambda: self.DESIGN_CALLS[action](flows, workflow_id, body), action)

    def workflow_result(self, call, what):
        try:
            out = call()
        except WorkflowError as err:
            return self.send_json(err.code, {"error": err.message})
        self.log_message("workflow %s", what)
        return self.send_json(200, out)

    def no_runner(self):
        return 404, {"error": "runs are not configured (no [pipelines] or no [agents.claude])"}

    def check_start(self, body, proposing=True):
        runner = self.server.runner
        if runner is None:
            return self.no_runner()[0], self.no_runner()[1]["error"]
        if not isinstance(body, dict) or not all(isinstance(body.get(k), str) and body[k] for k in ("project", "task_ref")):
            return 400, "body must be {project, task_ref}, both strings"
        if body["project"] not in runner.projects:
            return 404, f"unknown project {body['project']!r}"
        if proposing:                                                # a proposal is refused early; a start meets the gates itself
            if len(body["task_ref"]) > self.MAX_FIELD or not body["task_ref"].isprintable():
                return 400, "task_ref is a short printable string"
            if self.open_task(body["project"], body["task_ref"]) is None:
                return 404, f"no open task {self.plain(body['task_ref'], 40)!r} in {body['project']}"
            if runner.store.active_run(body["project"], body["task_ref"]):
                return 409, "that task already has an active run"
        return None, None

    def start_run(self, body):
        """POST /api/runs {project, task_ref}: the gates of S§7.1, then a run; 409 with the refusing gate when one refuses."""
        code, message = self.check_start(body, proposing=False)
        if code:
            return code, {"error": message}
        out = self.runner.dispatch(body["project"], body["task_ref"])
        self.log_message("run %s/%s: %s", body["project"], body["task_ref"], out.get("run_id") or f"refused at {out['refused']}")
        return (409 if "refused" in out else 200), out

    def check_run_action(self, run_id, action, body):
        runner = self.server.runner
        if runner is None:
            return self.no_runner()[0], self.no_runner()[1]["error"]
        run = runner.store.run(run_id)
        if run is None:
            return 404, f"no run {run_id!r}"
        if action == "answer":
            if not isinstance(body, dict) or not isinstance(body.get("text"), str) or not body["text"].strip():
                return 400, "body must be {text}, a non-empty string"
            if len(body["text"]) > self.MAX_ANSWER:
                return 400, f"an answer is at most {self.MAX_ANSWER} characters"
            if runner.run_status(run) != "waiting":
                return 409, "that run is not waiting for an answer"
        elif action == "stop" and run["ended_at"]:
            return 409, "that run has ended"
        return None, None

    def check_send_back(self, run_id, body, proposing=True):
        runner = self.server.runner
        if runner is None:
            return self.no_runner()[0], self.no_runner()[1]["error"]
        if self.server.restarting:
            return 409, "the server is restarting to apply settings"
        if not isinstance(body, dict):
            return 400, "body must be a JSON object"
        text, keep = body.get("text"), body.get("keep_changes", False)
        if not isinstance(text, str) or not text.strip() or len(text) > self.MAX_FINDINGS:
            return 400, f"text is the findings, 1 to {self.MAX_FINDINGS} characters"
        if not isinstance(keep, bool):
            return 400, "keep_changes must be true or false"
        run = runner.store.run(run_id)
        if run is None:
            return 404, f"no run {run_id!r}"
        if proposing:                                    # refused early for what the store knows; `send_back` checks every gate at the confirmation
            if keep:
                return 400, "handing uncommitted changes to the agent is the owner's choice on the page"
            try:
                why_not = runner.gate_send_back_known(run)
            except Refused as refused:
                return 409, refused.message
            if why_not:
                return 409, f"that run cannot be sent back: {why_not}"
        return None, None

    def send_back_run(self, run_id, body):
        """POST /api/runs/<id>/send_back {text, keep_changes}: a new run on the same branch with the owner's findings (docs/designs/send-back.md)."""
        code, message = self.check_send_back(run_id, body, proposing=False)
        if code:
            return code, {"error": message}
        out = self.runner.send_back(run_id, body["text"], body.get("keep_changes", False))
        self.log_message("run %s send back: %s", run_id[:8], out.get("run_id") or f"refused at {out['refused']}")
        return (409 if "refused" in out else 200), out

    def run_summary(self, run_id, action, body):
        run = self.runner.store.run(run_id) or {}                    # the run is there: `check_run_action` or `check_send_back` found it
        label = f"run {run_id[:8]} ({run.get('project')}/{run.get('task_ref')})"
        if action == "send_back":
            return f"Send back {label} with these findings, in full:\n" + unhidden(body["text"].strip())
        if action == "answer":
            return f"Answer {label}, in full:\n" + unhidden(body["text"].strip())     # all of it: it is what the agent will read
        return f"Stop {label}"

    def start_summary(self, body):
        task = self.open_task(body["project"], body["task_ref"])
        return f"Start a run on {body['project']}: {self.plain(task['key'], 60)} {self.plain(task['title'], 200)}"

    def run_action(self, run_id, action, body):
        """POST /api/runs/<id>/stop, /api/runs/<id>/answer {text}, /api/worktrees/<id>/remove."""
        code, message = self.check_run_action(run_id, action, body)
        if code:
            return code, {"error": message}
        runner = self.runner
        if action == "answer":
            out = runner.answer(run_id, body["text"])
        else:
            out = runner.stop(run_id) if action == "stop" else runner.remove_worktree(run_id)
        self.log_message("run %s %s: %s", run_id[:8], action, "error" if "error" in out else "ok")
        return (409 if "error" in out else 200), out

    def settle_pending(self, action_id, how):
        """POST /api/pending/<id>/confirm or /cancel (the page only). Confirm runs the action as the page's own request would:
        the same gates, checked now."""
        pending = self.server.pending
        action = pending.take(action_id)
        if action is None:
            return self.send_json(404, {"error": "no such pending action (it may have expired)"})
        pending.on_change()
        if how == "cancel":
            self.server.record("action_cancelled", {"id": action.id, "tool": action.tool})
            return self.send_json(200, {"cancelled": action.id})
        parts = [urllib.parse.unquote(p) for p in action.path.split("/")[3:]]
        found = self.action_for(action.path, parts)
        if found is None:
            self.log_message("action %s: no action for %s", action.id, action.path)
            return self.send_json(404, {"error": f"no action for {action.path}"})
        code, value = found["perform"](action.body)          # the action is spent either way; the audit says what came of it
        self.server.record("action_confirmed", {"id": action.id, "tool": action.tool, "status": code})
        if action.tool == "send_back_run" and code != 200:       # the page puts the text into the run's field: the proposal that held it is spent
            value = dict(value, proposed={"run": parts[0], "text": unhidden(action.body["text"])})      # into a field: nothing in it may hide
        return self.send_json(code, dict(value, confirmed=action.id))
