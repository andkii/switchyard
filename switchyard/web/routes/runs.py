"""Starting, answering and stopping runs and designs from the page, and the pending actions it settles (workflow.md 6.3).

A mixin of `Handler` (`web/__init__.py`): its methods use the same `self` (request, server, send_json).
"""

import urllib

from ...workflow import WorkflowError


class RunRoutes:
    def workflow_action(self, path, parts):
        """POST /api/workflows {project, task_ref} and /api/workflows/<id>/(request_changes {text}|approve {head_sha}|stop {reason}|retry|run_child {plan_id}|send_back|dismiss {reason})
        (workflow.md 6.3). The owner's own: no MCP tool maps to them, so a model never starts, approves or stops a design."""
        runner = self.server.runner
        if runner is None:
            return self.send_json(*self.no_runner())
        if self.server.restarting:
            return self.send_json(409, {"error": "the server is restarting to apply settings"})
        body, problem = self.read_json_body()
        if problem:
            return self.send_json(problem[0], {"error": problem[1]})
        if not isinstance(body, dict):
            return self.send_json(400, {"error": "body must be a JSON object"})
        flows = runner.workflows
        try:
            if path == "/api/workflows":
                project, ref = body.get("project"), body.get("task_ref")
                if not all(isinstance(v, str) and v and len(v) <= self.MAX_FIELD for v in (project, ref)):
                    return self.send_json(400, {"error": "project and task_ref are short strings"})
                out = flows.start(project, ref)
            else:
                workflow_id, action = parts
                for key in ("text", "head_sha", "reason", "plan_id"):
                    if key in body and not isinstance(body[key], str):
                        return self.send_json(400, {"error": f"{key} must be a string"})
                text = body.get("text", "")
                if len(text) > 20000:
                    return self.send_json(400, {"error": "text is at most 20000 characters"})
                out = {"request_changes": lambda: flows.request_changes(workflow_id, text),
                       "approve": lambda: flows.approve(workflow_id, body.get("head_sha")),
                       "stop": lambda: flows.stop(workflow_id, body.get("reason", "")),
                       "retry": lambda: flows.retry(workflow_id),
                       "run_child": lambda: flows.run_child(workflow_id, body.get("plan_id") or ""),
                       "send_back": lambda: flows.send_back(workflow_id),
                       "dismiss": lambda: flows.dismiss(workflow_id, body.get("reason", ""))}[action]()
        except WorkflowError as err:
            return self.send_json(err.code, {"error": err.message})
        self.log_message("workflow %s", path.rsplit("/", 1)[-1])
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
        out = self.server.runner.dispatch(body["project"], body["task_ref"])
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

    def run_summary(self, run_id, action, body):
        run = self.server.runner.store.run(run_id)
        label = f"run {run_id[:8]} ({run['project']}/{run['task_ref']})"
        if action == "answer":
            return f"Answer {label}, in full:\n" + self.plain(body["text"].strip(), keep_newlines=True)     # all of it: it is what the agent will read
        return f"Stop {label}"

    def start_summary(self, body):
        task = self.open_task(body["project"], body["task_ref"])
        return f"Start a run on {body['project']}: {self.plain(task['key'], 60)} {self.plain(task['title'], 200)}"

    def run_action(self, run_id, action, body):
        """POST /api/runs/<id>/stop, /api/runs/<id>/answer {text}, /api/worktrees/<id>/remove."""
        code, message = self.check_run_action(run_id, action, body)
        if code:
            return code, {"error": message}
        runner = self.server.runner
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
        code, value = found["perform"](action.body)          # the action is spent either way; the audit says what came of it
        self.server.record("action_confirmed", {"id": action.id, "tool": action.tool, "status": code})
        return self.send_json(code, dict(value, confirmed=action.id))
