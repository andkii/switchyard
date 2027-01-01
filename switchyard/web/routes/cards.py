"""The cards a model's proposals make, and the owner's Confirm and Cancel (docs/designs/assistant.md section 3.5, workflow.md 6.3).

A `Proposal` of the route table (router.py) names the methods here: `check` refuses at once what the page would refuse, `summary` is what
the card shows, built from what the server reads and never from the model's words about it, and `pin` is what must still be true at
Confirm. Each is called with the path's segments (without the verb) and the body. A mixin of `Handler` (`web/__init__.py`).
"""
import json
import re
import urllib.parse

from .. import router
from ...configuration import config as config_module, settings
from ...core import credentials
from ...integrations import githost, tracker
from ...runs.approvals import ApprovalError
from ...runs.pending import TooMany
from ...runs.taskwrites import COMMENT_HEAD, PUBLIC_COMMENT, TaskWriteError, TaskWrites, Text
from ...runs.workflow import WorkflowError
from .runs import RunRoutes, unhidden
from .sessions import SessionRoutes
from .settings import BASE_CHANGED, SettingsRoutes, redacted
from .tasks import TaskRoutes

# Why a Confirm is refused when a pinned value is not what it was when the card was made, by the pin's name.
PIN_CHANGED = {"digest": "the task's title, brief or criteria changed since the card was made: propose it again",
               "head_sha": "the design pull request has moved since the card was made: propose it again",
               "revisions": "the design has been revised since the card was made: propose it again",
               "state": "the design is no longer in the state the card showed: propose it again",
               "design_changes": "the design changes are not those the card showed: propose it again",
               "base": BASE_CHANGED, "overlay": BASE_CHANGED, "confirm": BASE_CHANGED}
SIMPLE_PART = re.compile(r"[A-Za-z0-9_@/-]+")          # a part of a setting's path that a card shows as it is


def has_mask(value):
    """Whether any string or key of `value` holds the mask `redacted` writes."""
    if isinstance(value, str):
        return "***" in value
    if isinstance(value, dict):
        return any(has_mask(k) or has_mask(v) for k, v in value.items())
    return isinstance(value, list) and any(has_mask(v) for v in value)


def hidden_setting(changes, current, secrets, where=()):
    """The path of the first setting `changes` names whose value now holds a secret, else None. Tables go down, and lists of
    tables by their `id` or `name`."""
    if isinstance(changes, dict) and isinstance(current, dict):
        for k, v in changes.items():
            if k in current:
                found = hidden_setting(v, current[k], secrets, where + (k,))
                if found is not None:
                    return found
        return None
    if isinstance(changes, list) and isinstance(current, list) and all(isinstance(e, dict) for e in changes + current):
        for element in changes:
            for key in ("id", "name"):
                same = next((e for e in current if key in element and e.get(key) == element[key]), None)
                if same is not None:
                    found = hidden_setting({k: v for k, v in element.items() if k != key}, same, secrets, where + (str(element[key]),))
                    if found is not None:
                        return found
                    break
        return None
    return where if redacted(current, secrets) != current else None


class CardError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


class CardRoutes(RunRoutes, SessionRoutes, SettingsRoutes, TaskRoutes):
    card_reads: dict           # what one request has read for its card, so that the pin, the check and the text are of one read

    # --- propose and confirm --------------------------------------------------------------------------------------

    def proposed_body(self):
        """The body of a model's POST as (dict, None), or (None, (status, message))."""
        body = {}
        if self.headers.get("Content-Length") not in (None, "0"):
            body, error = self.read_json_body()
            if error:
                return None, error
        if not isinstance(body, dict):
            return None, (400, "body must be a JSON object")
        return body, None

    def propose(self, proposal, path, args, body):
        """A model's POST: checked as the page's would be, then it waits for the owner. Nothing changes here."""
        self.card_reads = {}
        try:
            pin = getattr(self, proposal.pin)(*args, body) if proposal.pin else {}
            code, message = getattr(self, proposal.check)(*args, body | pin)
            if code:
                return self.send_json(code, {"error": message})
            summary = getattr(self, proposal.summary)(*args, body | pin)
        except (CardError, WorkflowError, TaskWriteError) as err:
            return self.send_json(err.code, {"error": err.message})
        try:
            proposed = self.server.pending.propose(proposal.tool, "POST", path, body, summary, pin)
        except TooMany as err:
            return self.send_json(429, {"error": str(err)})
        self.log_message("action proposed: %s %s", proposed.tool, proposed.id)
        return self.send_json(200, {"pending": proposed.id, "summary": proposed.summary})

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
        found, segments = router.find(action.method, action.path)
        parts = [urllib.parse.unquote(p) for p in segments]
        proposal, args = found.proposal(parts) if found else (None, parts)
        if found is None or proposal is None or proposal.tool != action.tool:
            self.log_message("action %s: no action for %s", action.id, action.path)
            return self.send_json(404, {"error": f"no action for {action.path}"})
        refused = self.pin_refusal(proposal, args, action)
        # the action is spent either way; the audit says what came of it
        self.after_answer = None
        try:
            code, value = refused or self.perform(found, parts, action.body | action.pin)
            self.server.record("action_confirmed", {"id": action.id, "tool": action.tool, "status": code})
            if action.tool == "send_back_run" and code != 200:       # the page puts the text into the run's field: the proposal that held it is spent
                value = dict(value, proposed={"run": parts[0], "text": unhidden(action.body["text"])})      # into a field: nothing in it may hide
            return self.send_json(code, dict(value, confirmed=action.id))
        finally:
            if self.after_answer:          # a restart: also when the browser went away, its flags already hold every run
                self.after_answer()

    def pin_refusal(self, proposal, args, action):
        """(status, answer) when what the card pinned is no longer so, else None."""
        if not proposal.pin:
            return None
        self.card_reads = {}
        try:
            now = getattr(self, proposal.pin)(*args, action.body)
        except (CardError, WorkflowError, TaskWriteError) as err:
            return err.code, {"error": err.message}
        changed = next((name for name, value in now.items() if value != action.pin.get(name)), None)
        if changed is None:
            return None
        self.log_message("action %s: %s changed since the card was made", action.id, changed)
        return 409, {"error": PIN_CHANGED[changed]}

    # --- what the cards share -------------------------------------------------------------------------------------

    def need_runner(self):
        """The runner, for a card of one of the owner's decisions: refused as the page's request is."""
        if self.server.runner is None:
            raise CardError(*self.no_runner_card())
        if self.server.restarting:
            raise CardError(409, "the server is restarting to apply settings")
        return self.server.runner

    def no_runner_card(self):
        code, value = self.no_runner()
        return code, value["error"]

    def short(self, value, what):
        if not isinstance(value, str) or not value or len(value) > self.MAX_FIELD or not value.isprintable():
            raise CardError(400, f"{what} is a short printable string")
        return value

    def task_name(self, key, title):
        return f"{self.plain(key, 60)} {self.plain(title, 200)}".strip()

    def read_task(self, project_id, ref, action):
        """The open task as the tracker has it now, read once for a request."""
        runner = self.need_runner()
        self.short(ref, "task_ref")
        if ("task", project_id, ref) not in self.card_reads:
            try:
                task = runner.approvals.open_task(runner.approvals.project(project_id), ref, action)
            except ApprovalError as err:
                raise CardError(err.status, str(err)) from None
            self.card_reads["task", project_id, ref] = task
        return self.card_reads["task", project_id, ref]

    def known_task_name(self, project_id, ref, key=None, title=None, unread=None):
        """The key and title for a card about something that runs on a task: those given, else of the last read, else of a read now.
        A task that cannot be read (closed, or the tracker is down) is named as its newest run was given it, else as `unread()` says,
        else by its ref: stopping its run must still be possible."""
        if key is None:
            task = self.open_task(project_id, ref)
            if task is None:
                try:
                    found = self.read_task(project_id, ref, "card")
                    task = {"key": found.key, "title": found.title}
                except CardError as err:
                    self.log_message("card: task %s/%s not read: %s", project_id, ref, err.message)
                    task = self.recorded_task(project_id, ref, unread)
            key, title = task["key"], task["title"]
        return self.task_name(key, title or "")

    def recorded_task(self, project_id, ref, unread):
        """The key and title of a task the tracker did not give, from what Switchyard has of it."""
        run = self.runner.store.newest_run(project_id, ref)
        if run is not None:
            snap = json.loads(run["task_snapshot"])
            return {"key": snap.get("key") or ref, "title": snap.get("title") or ""}
        return unread() if unread else {"key": ref, "title": ""}

    def planned_piece(self, flows, row, child):
        """The key and title of a design's piece that has no run: the title is its entry's in the approved plan."""
        try:
            entries = flows.plan_at(flows.project_of(row), row, row["approved_sha"])
        except WorkflowError as err:
            self.log_message("card: the plan of %s not read: %s", row["id"], err.message)
            entries = []
        return {"key": child["task_key"], "title": next((e.title for e in entries if e.id == child["plan_id"]), "")}

    def full_text(self, task):
        """The text an approval is for, or that a write gives a task, all of it: it is what an agent will read."""
        criteria = "".join(f"\n- {c}" for c in task.criteria)
        return unhidden(f"Title: {task.title}\n\n{task.brief}\n\nAcceptance criteria:{criteria or ' none'}")

    # --- tasks ----------------------------------------------------------------------------------------------------

    def pin_approve(self, project_id, ref, body):
        return {"digest": self.read_task(project_id, ref, "approve").digest}

    def check_approve(self, project_id, ref, body):
        self.read_task(project_id, ref, "approve")
        if not isinstance(body.get("run", False), bool):
            return 400, "run must be true or false"
        return None, None

    def summary_approve(self, project_id, ref, body):
        task = self.read_task(project_id, ref, "approve")
        then = ", and start a run on it" if body.get("run") else ""
        return f"Approve {self.task_name(task.key, task.title)} ({project_id}){then}. The text approved, in full:\n{self.full_text(task)}"

    def check_withdraw(self, project_id, ref, body):
        self.read_task(project_id, ref, "withdraw")
        return None, None

    def summary_withdraw(self, project_id, ref, body):
        task = self.read_task(project_id, ref, "withdraw")
        return f"Withdraw the approval of {self.task_name(task.key, task.title)} ({project_id})"

    def check_done(self, project_id, ref, body):
        runner = self.need_runner()
        self.short(ref, "task_ref")
        found = runner.mark_done_gate(project_id, ref)
        if "error" in found:
            return found["code"], found["error"]
        merged, error = runner.done_checks(found["project"], found["run"], ref, "mark done")
        if error is not None:
            return error["code"], error["error"]
        self.card_reads["merged"] = merged[0].get("number")
        self.card_reads["state_done"] = runner.projects[project_id].state_done
        return None, None

    def summary_done(self, project_id, ref, body):
        task = self.read_task(project_id, ref, "mark done")
        return (f"Mark done {self.task_name(task.key, task.title)} ({project_id}): PR #{self.card_reads['merged']} is merged; "
                f"the task is moved to {self.plain(self.card_reads['state_done'], 60)}")

    # --- writing a task (assistant.md 3.5) ------------------------------------------------------------------------

    def task_writes(self):
        return TaskWrites(self.need_runner().approvals)

    def adapter_of(self, project):
        return tracker.reads(self.server.collector.config.trackers[project.tracker])[0]

    def check_create(self, project_id, body):
        self.short(project_id, "project")
        self.card_reads["create"] = self.task_writes().plan_create(project_id, body)
        return None, None

    def summary_create(self, project_id, body):
        project, text, kind = self.card_reads["create"]
        return (f"Create a task in {project.id}, of the kind {kind or project.default_kind}. It is not approved: only you can approve "
                f"it. The text written, in full:\n{self.full_text(text)}")

    def planned_update(self, project_id, ref, body):
        """`TaskWrites.plan_update`, made once for a request."""
        if "update" not in self.card_reads:
            self.short(ref, "task_ref")
            self.card_reads["update"] = self.task_writes().plan_update(project_id, ref, body)
        return self.card_reads["update"]

    def pin_update(self, project_id, ref, body):
        return {"digest": self.planned_update(project_id, ref, body)[1].digest}

    def check_update(self, project_id, ref, body):
        self.planned_update(project_id, ref, body)
        return None, None

    def summary_update(self, project_id, ref, body):
        project, task, new = self.planned_update(project_id, ref, body)
        old = Text(task.title, task.brief, task.criteria)
        lost = ""
        if (new.brief, new.criteria) != (old.brief, old.criteria) and self.adapter_of(project) in ("plane", "github"):
            lost = ("\nThe tracker's description is written anew from this text: what else the old one held, such as formatting, "
                    "images or hidden comments, is lost.")
        return (f"Change {self.task_name(task.key, task.title)} ({project.id}). An approval of it lapses, and only you can approve it "
                f"again.{lost}\nOld text, in full:\n{self.full_text(old)}\n\nNew text, in full:\n{self.full_text(new)}")

    def check_comment(self, project_id, ref, body):
        self.short(ref, "task_ref")
        self.card_reads["comment"] = self.task_writes().plan_comment(project_id, ref, body)
        return None, None

    def summary_comment_task(self, project_id, ref, body):
        project, task, _ = self.card_reads["comment"]
        public = ""
        if self.adapter_of(project) == "github" and project.public_text(PUBLIC_COMMENT) is not None:
            public = (f"\n\nIf the repository is not private, only this is posted instead (public_comments is limited):\n"
                      f"{PUBLIC_COMMENT}")
        written = f"{COMMENT_HEAD}\n\n{body['text'].strip()}"      # as typed: without the guard's zero-width spaces
        return f"Comment on {self.task_name(task.key, task.title)} ({project.id}), in full:\n{unhidden(written)}{public}"

    # --- runs and sessions ----------------------------------------------------------------------------------------

    def run_label(self, run_id):
        run = self.runner.store.run(run_id)
        if run is None:                    # the check found it; it cannot go away, but a card must never be a 500
            raise CardError(404, f"no run {run_id!r}")
        snap = json.loads(run["task_snapshot"])          # the task as the run was given it
        return f"run {run_id[:8]} ({run['project']}: {self.task_name(snap.get('key') or run['task_ref'], snap.get('title') or '')})"

    def check_stop_run(self, run_id, body):
        return self.check_run_action(run_id, "stop", body)

    def summary_stop_run(self, run_id, body):
        return f"Stop {self.run_label(run_id)}"

    def check_answer_run(self, run_id, body):
        return self.check_run_action(run_id, "answer", body)

    def summary_answer_run(self, run_id, body):
        return f"Answer {self.run_label(run_id)}, in full:\n" + unhidden(body["text"].strip())     # all of it: it is what the agent will read

    def summary_send_back(self, run_id, body):
        return f"Send back {self.run_label(run_id)} with these findings, in full:\n" + unhidden(body["text"].strip())

    def check_reviewed(self, run_id, body):
        run = self.need_runner().store.run(run_id)
        if run is None:
            return 404, "no run with that id"
        if not run["ended_at"]:
            return 409, "that run has not ended"
        return None, None

    def summary_reviewed(self, run_id, body):
        outcome = self.runner.store.require_run(run_id)["outcome"]
        return (f"Mark {self.run_label(run_id)} as reviewed. It ended {outcome}; it leaves Needs you")

    def check_stop_session(self, session_id, body):
        return self.check_session(session_id)

    def summary_stop_session(self, session_id, body):
        return f"Stop the session {self.plain((self.session(lambda s: s.get('id') == session_id) or {}).get('name') or session_id, 200)}"

    # --- settings and restart -------------------------------------------------------------------------------------

    def need_set_up(self):
        """Setup steps are closed to a model, so what could stand in for them is refused in setup mode (assistant.md 3.5)."""
        if self.server.config_path is None:
            raise CardError(404, "the server was not started from a config file")
        if self.server.setup:
            raise CardError(409, "the server is in setup mode: it is set up on the page, by the owner")

    def planned_settings(self, changes):
        """(the digest of the file and overlay, the overlay to save, `settings.plan` of it), made once for a request; a change that
        makes no valid config is refused with all its problems."""
        if "settings" not in self.card_reads:
            path = self.server.config_path
            try:
                file_raw, overlay, _ = config_module.load_layers(path)
                new_overlay = settings.compose(overlay, changes)
                plan = self.server.plan_save(new_overlay)                # all of it is checked, also what is then left out
                new_overlay = settings.compose(overlay, settings.needed(file_raw, overlay, changes))
            except config_module.ConfigError as err:
                problems = "".join(f"\n- {'.'.join(map(str, p['path']))}: {p['message']}" for p in err.problems)
                raise CardError(400, f"{err}{problems}") from None
            except (AttributeError, KeyError, TypeError) as err:          # a table where a value belongs, or the other way round
                self.log_message("card: the settings changes could not be read: %s: %s", type(err).__name__, err)
                raise CardError(400, "the changes do not have the shape of the config: see get_settings with `schema`") from None
            self.card_reads["settings"] = settings.base_digest(file_raw, overlay), new_overlay, plan
        return self.card_reads["settings"]

    def pin_settings(self, body):
        self.need_set_up()
        if set(body) != {"changes"} or not isinstance(body["changes"], dict) or not body["changes"]:
            raise CardError(400, "body must be {changes}, a table of the settings that change")
        try:
            base, new_overlay, plan = self.planned_settings(body["changes"])
        except CardError:
            # The check says why there is no card. At Confirm it is the file or overlay that changed: that is compared first.
            file_raw, overlay, _ = self.settings_layers()
            return {"base": settings.base_digest(file_raw, overlay)}
        return {"base": base, "overlay": new_overlay, "confirm": plan["digest"]}

    def settings_layers(self):
        """(the file, the overlay, the two merged), read once for a request."""
        if "layers" not in self.card_reads:
            try:
                self.card_reads["layers"] = config_module.load_layers(self.server.config_path)
            except config_module.ConfigError as err:
                raise CardError(400, str(err)) from None
        return self.card_reads["layers"]

    def check_settings(self, body):
        _, _, plan = self.planned_settings(body["changes"])
        if self.server.restarting:
            return 409, "the server is restarting: propose it again after it is back"
        if plan["state_dir"] != self.server.collector.config.server.state_dir:
            return 409, "[server].state_dir in the file differs from the running server's: restart the server first"
        try:
            secrets = self.secret_values(plan["file"], plan["merged"], plan["new_merged"])
        except credentials.CredentialsError as err:
            self.failure("background_error", {"where": "settings card", "error_type": type(err).__name__, "error": str(err)})
            return 500, str(err)
        # Before anything says whether a value is the one in use: a right and a wrong guess at a hidden value get the same answer.
        hidden = hidden_setting(body["changes"], plan["merged"], secrets)
        if hidden is not None:
            return 409, f"{redacted('.'.join(hidden), secrets)} holds a secret value: change it on the page"
        if has_mask(body["changes"]):
            return 400, "`***` is what get_settings shows for a hidden value: leave that setting out, or change it on the page"
        if not plan["changes"]:
            return 409, "these changes change nothing"
        for change in [*plan["changes"], *plan["guarded"]]:
            shown = [change["path"], change["old"], change["new"]]
            if redacted(shown, secrets) != shown:          # the card could not show it in full, and it goes back to the model
                return 409, f"{redacted('.'.join(change['path']), secrets)} holds a secret value: change it on the page"
        return None, None

    def summary_settings(self, body):
        _, _, plan = self.planned_settings(body["changes"])

        def part(name):
            return name if SIMPLE_PART.fullmatch(name) else json.dumps(name)          # so that a name cannot pass for a value or a line

        def value(found):
            return "(not set)" if found is None else unhidden(json.dumps(found, ensure_ascii=False, default=str))
        listed = [c["path"] for c in plan["changes"]]
        also = [c for c in plan["guarded"] if c["path"] not in listed]          # saved before (the file, for one), put into use by this save
        lines = [f"- {'[guarded] ' if c['guarded'] else ''}{'.'.join(map(part, c['path']))}: {value(c['old'])} → {value(c['new'])}"
                 for c in [*plan["changes"], *also]]
        return (f"Change the settings: {len(lines)} value(s), {len(plan['guarded'])} of them guarded (marked [guarded]). They are saved "
                "to the settings overlay and apply at the save, except what the Settings panel then says waits for a restart.\n" + "\n".join(lines))

    def pin_restart(self, body):
        """What a restart would apply, and what the card says of it, are of this file and overlay."""
        self.need_set_up()
        file_raw, overlay, _ = self.settings_layers()
        return {"base": settings.base_digest(file_raw, overlay)}

    def check_restart(self, body):
        self.need_set_up()
        why = self.server.restart_blocker()
        if why is None and self.server.runner is not None:
            try:
                why = self.orphaned_runs()
            except Exception as err:          # as the restart itself does: whatever the check raises, no restart
                self.failure("background_error", {"where": "restart check", "error_type": type(err).__name__, "error": str(err)})
                return 500, f"the check of the waiting runs failed: {type(err).__name__}: {err}"
        return (409, why) if why else (None, None)

    def summary_restart(self, body):
        differ = self.settings_layers()[2] != self.server.running
        return ("Restart the Switchyard server now. " + ("It applies the saved settings that differ from the running server's."
                                                         if differ else "No saved setting is waiting for a restart.")
                + " Other pending confirmations and open terminals are dropped.")

    # --- designs --------------------------------------------------------------------------------------------------

    def design_card(self, workflow_id, body):
        """(workflows, the row, how the card names the design), or the page's own refusal."""
        flows = self.need_runner().workflows
        problem = self.design_fields(body)
        if problem:
            raise CardError(400, problem)
        row = flows.get(workflow_id)
        view = flows.view(row)
        name = self.known_task_name(row["project"], row["task_ref"], view["key"], view["title"])
        return flows, row, f"the design of {name} ({row['project']})"

    def check_design_start(self, body):
        flows = self.need_runner().workflows
        project, ref = body.get("project"), body.get("task_ref")
        self.short(project, "project")
        self.short(ref, "task_ref")
        _, task, _ = flows.gate_start(project, ref)
        if any(w["project"] == project and w["task_ref"] == ref and not w["ended_at"] for w in flows.store.workflows()):
            return 409, f"{task.key} already has an active workflow"
        self.card_reads["design_task"] = task
        return None, None

    def summary_design_start(self, body):
        task = self.card_reads["design_task"]
        return (f"Start a design for {self.task_name(task.key, task.title)} ({body['project']}): a design run, which opens a draft "
                "pull request")

    def pin_design_request_changes(self, workflow_id, body):
        _, row, _ = self.design_card(workflow_id, body)
        return {"revisions": row["revisions"]}

    def check_design_request_changes(self, workflow_id, body):
        flows, _, _ = self.design_card(workflow_id, body)
        flows.gate_request_changes(workflow_id, body.get("text", ""))
        return None, None

    def summary_design_request_changes(self, workflow_id, body):
        _, row, name = self.design_card(workflow_id, body)
        text = body.get("text", "").strip()
        return (f"Request changes to {name}, pull request #{row['design_pr']}: a revision run, which reads the comments on the pull "
                "request since the last revision" + (f" and this text, in full:\n{unhidden(text)}" if text else ""))

    def pin_design_approve(self, workflow_id, body):
        flows, row, _ = self.design_card(workflow_id, body)
        if not row["design_pr"]:
            raise CardError(409, f"the workflow is {row['state']}: only a design that awaits you can be approved")
        try:
            view = githost.pr_view(flows.project_of(row).repo, row["design_pr"], command=flows.runner.gh)
        except githost.GitHostError as err:
            flows.git_failed(workflow_id, "approve: pr view", err, throttle=True)
            raise CardError(502, f"the pull request could not be read: {err}") from None
        if not view.get("headRefOid"):
            raise CardError(502, "the pull request's head commit could not be read")
        return {"head_sha": view["headRefOid"]}

    def check_design_approve(self, workflow_id, body):
        flows, _, _ = self.design_card(workflow_id, body)
        _, _, self.card_reads["entries"] = flows.gate_approve(workflow_id, body["head_sha"])
        return None, None

    def summary_design_approve(self, workflow_id, body):
        flows, row, name = self.design_card(workflow_id, body)
        entries = self.card_reads["entries"]
        lines = []
        for e in entries:                  # the whole of each piece: it is what its child task will say and its agent will read
            lines.append(f"- {e.id}: {self.plain(e.title, 200)}" + (f" (after {', '.join(e.depends_on)})" if e.depends_on else ""))
            lines.append(unhidden(e.brief))
            lines += [f"  * {unhidden(c)}" for c in e.criteria]
        kept = {e.id for e in entries}
        lines += [f"- {c['plan_id']} ({c['task_key']}): removed, its ticket is told" for c in flows.store.children_of(workflow_id)
                  if c["plan_id"] not in kept and not c["dropped_at"]]
        return (f"Approve {name}, pull request #{row['design_pr']} at {body['head_sha'][:8]}. The child tasks are created or updated "
                "to match its plan:\n" + "\n".join(lines))

    def check_design_stop(self, workflow_id, body):
        flows, _, _ = self.design_card(workflow_id, body)
        flows.gate_stop(workflow_id)
        return None, None

    def summary_design_stop(self, workflow_id, body):
        _, row, name = self.design_card(workflow_id, body)
        reason = body.get("reason", "").strip()
        return (f"Stop {name} (now {row['state']}): its runs are stopped, child tasks already created stay"
                + (f". Reason, in full:\n{unhidden(reason)}" if reason else ""))

    def pin_design_retry(self, workflow_id, body):
        _, row, _ = self.design_card(workflow_id, body)
        return {"state": row["state"]}

    def check_design_retry(self, workflow_id, body):
        flows, _, _ = self.design_card(workflow_id, body)
        flows.gate_retry(workflow_id)
        return None, None

    def summary_design_retry(self, workflow_id, body):
        _, row, name = self.design_card(workflow_id, body)
        if row["state"] == "approved":
            return f"Retry {name}: make the child tasks that are missing from its approved plan"
        return f"Retry {name}: the design run starts again on the same branch and pull request"

    def check_design_run_child(self, workflow_id, body):
        flows, _, _ = self.design_card(workflow_id, body)
        row, children, child = flows.child_to_run(workflow_id, body.get("plan_id") or "")
        cause = flows.child_blocked(row, flows.project_of(row), children, child)
        if cause:
            return 409, f"{child['task_key']} cannot run: {cause}"
        if flows.store.active_run(row["project"], child["task_ref"]):
            return 409, f"{child['task_key']} already has an active run"
        self.card_reads["child"] = child
        return None, None

    def summary_design_run_child(self, workflow_id, body):
        flows, row, name = self.design_card(workflow_id, body)
        child = self.card_reads["child"]
        piece = self.known_task_name(row["project"], child["task_ref"], unread=lambda: self.planned_piece(flows, row, child))
        return f"Start a run on {piece}, piece {child['plan_id']} of {name}"

    def pin_design_changes(self, workflow_id, body):
        flows, row, _ = self.design_card(workflow_id, body)
        return {"design_changes": flows.design_changes(row)}

    def changes_text(self, changes):
        return unhidden("\n\n".join(changes) or "a design change was needed")

    def check_design_send_back(self, workflow_id, body):
        flows, _, _ = self.design_card(workflow_id, body)
        flows.gate_send_back(workflow_id)
        return None, None

    def summary_design_send_back(self, workflow_id, body):
        _, row, name = self.design_card(workflow_id, body)
        return (f"Send {name} back to design: a revision on a new branch, whose pull request replaces #{row['design_pr']}. The design "
                f"changes it is given, in full:\n{self.changes_text(body['design_changes'])}")

    def check_design_dismiss(self, workflow_id, body):
        flows, _, _ = self.design_card(workflow_id, body)
        flows.gate_dismiss(workflow_id, body.get("reason", ""))
        return None, None

    def summary_design_dismiss(self, workflow_id, body):
        _, _, name = self.design_card(workflow_id, body)
        return (f"Dismiss the design changes of {name} and go on implementing.\nThe changes, in full:\n"
                f"{self.changes_text(body['design_changes'])}\nReason, in full:\n{unhidden(body['reason'].strip())}")
