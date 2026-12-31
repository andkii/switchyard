"""What a model writes to the tracker: a new task, a task's title, brief and criteria, and a comment (docs/designs/assistant.md
sections 3.5 and 8.3). Reached by a confirmed card or, for the assistant where it is permitted, without one.

A task so written is never approved by anyone but the owner: the store keeps its ref, an edit lapses the approval the task had, and a
new task carries a marker, which holds until the ref is stored.

Each `plan_` method reads and checks what would be written and writes nothing, so that the card shows what the write then writes.
"""
import contextlib
import threading
import uuid
from dataclasses import dataclass
from typing import NoReturn

from ..adapters.common import scrub, scrubbed_criteria
from ..core import logs
from ..core.model import OPEN_CATEGORIES, assistant_act
from ..integrations import githost, tracker

TITLE_MAX = 250
TEXT_MAX = 20000            # characters of a brief with its criteria, and of a comment
MARKER_PREFIX = "switchyard-assistant "
COMMENT_HEAD = "Switchyard, from the assistant (a model):"
PUBLIC_COMMENT = "Switchyard: the assistant commented on this task."

LOG = logs.logger("tracker")


class TaskWriteError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


@dataclass(frozen=True)
class Text:
    """A task's title, brief and criteria."""
    title: str
    brief: str
    criteria: tuple[str, ...]


def cleaned_title(title):
    if not isinstance(title, str) or not title.strip():
        raise TaskWriteError(400, "title must be a string that is not empty")
    title = " ".join(title.split())
    if len(title) > TITLE_MAX:
        raise TaskWriteError(400, f"the title is over {TITLE_MAX} characters")
    return title


def cleaned_brief(brief):
    """The brief as the adapters write it: without a line shaped like a marker."""
    if not isinstance(brief, str):
        raise TaskWriteError(400, "brief must be a string")
    return scrub(brief).strip()


def cleaned_criteria(criteria):
    if not isinstance(criteria, list) or not all(isinstance(c, str) for c in criteria):
        raise TaskWriteError(400, "criteria must be a list of strings")
    return tuple(" ".join(c.split()) for c in scrubbed_criteria(criteria))


def check_length(brief, criteria):
    if len(brief) + sum(map(len, criteria)) > TEXT_MAX:
        raise TaskWriteError(400, f"the brief and criteria are over {TEXT_MAX} characters")


class TaskWrites:
    def __init__(self, approvals):
        self.approvals, self.config, self.store = approvals, approvals.config, approvals.store

    def project(self, project_id):
        project = self.approvals.projects.get(project_id)
        if project is None:
            raise TaskWriteError(404, f"unknown project {project_id!r}")
        return project

    def read(self, project, ref):
        try:
            task = tracker.fetch_task(self.approvals.command(project), project.tracker_project, ref)
        except (tracker.TrackerError, ValueError) as err:
            self.failed("fetch", project, err, ref)
        if task.ref != ref:       # as in `Approvals.open_task`: the lapse and the stored ref are found by this spelling only
            raise TaskWriteError(404, f"name the task by its ref, {task.ref!r}")
        return task

    def failed(self, what, project, err, task=None) -> NoReturn:
        self.store.failure("tracker_error", {"what": f"assistant: {what}", "project": project.id, "error": str(err)}, task=task)
        raise TaskWriteError(502, f"the tracker did not take it ({what}): {err}") from None

    # --- a new task -----------------------------------------------------------------------------------------------

    def plan_create(self, project_id, body):
        """(project, Text, kind or None for the default kind)."""
        project = self.project(project_id)
        if set(body) - {"title", "brief", "criteria", "kind"}:
            raise TaskWriteError(400, "a task is {title, brief, criteria, kind}")
        brief = cleaned_brief(body.get("brief"))
        criteria = cleaned_criteria(body.get("criteria", []))
        check_length(brief, criteria)
        kind = body.get("kind")
        if kind is not None:
            kinds = sorted(set(self.config.pipelines) | set(self.config.workflows))
            if kind not in kinds:
                raise TaskWriteError(400, f"kind must be one of {', '.join(kinds)}, or left out")
        return project, Text(cleaned_title(body.get("title")), brief, criteria), None if kind == project.default_kind else kind

    def create(self, project_id, body, by):
        project, text, kind = self.plan_create(project_id, body)
        marker = f"{MARKER_PREFIX}{uuid.uuid4().hex}"
        try:
            made = tracker.create_task(self.approvals.command(project), project.tracker_project, text.title, text.brief, text.criteria,
                                       kind, marker)
        except tracker.TrackerError as err:       # the answer can be lost after the tracker made the task
            self.failed("create task", project, f"{err}; the task may have been made: look in the tracker before proposing it again")
        self.store.add_assistant_task(project.id, made["ref"])
        self.record(by, "create task", project, made["ref"], made["key"])
        return made

    # --- a task's text --------------------------------------------------------------------------------------------

    def plan_update(self, project_id, ref, body):
        """(project, the task as the tracker has it, the Text it gets). `body` names what changes, and may hold the `digest` of the
        text a card showed."""
        project = self.project(project_id)
        if set(body) - {"title", "brief", "criteria", "digest"} or not set(body) & {"title", "brief", "criteria"}:
            raise TaskWriteError(400, "a change is at least one of title, brief and criteria")
        task = self.read(project, ref)
        if task.category not in OPEN_CATEGORIES:
            raise TaskWriteError(409, f"{task.key} is in a {task.category} state: only an open task can be changed")
        text = "brief" in body or "criteria" in body
        # The brief and criteria are written together, each criterion on one line: also the kept ones, so the card shows that.
        kept = list(task.criteria)
        new = Text(cleaned_title(body["title"]) if "title" in body else task.title,
                   cleaned_brief(body["brief"]) if "brief" in body else task.brief,
                   cleaned_criteria(body.get("criteria", kept)) if text else task.criteria)
        if text:
            check_length(new.brief, new.criteria)
        if new == Text(task.title, task.brief, task.criteria):
            raise TaskWriteError(409, "these changes change nothing")
        return project, task, new

    def update(self, project_id, ref, body, by):
        """Write the change. The ref is stored and the approval lapsed before the tracker is asked, so a write that half happens
        leaves no approval standing. {key, ref, lapsed}."""
        project = self.project(project_id)
        with self.approval_locks(tracker.sharing(self.config, project), ref):       # not between an approval's read and record
            project, task, new = self.plan_update(project_id, ref, body)
            if body.get("digest") not in (None, task.digest):
                raise TaskWriteError(409, f"the title, brief or criteria of {task.key} changed since the card was made: propose it again")
            lapsed = False
            others = tracker.sharing(self.config, project)
            with self.store.transaction():
                # An approval in one project may not have reached the tracker's mark yet: the others get a lapsed record all the
                # same, or the mark, once copied, would approve the new text for them.
                marked = task.plan_approved or any((self.store.approval(p, task.ref) or {}).get("state") == "approved" for p in others)
                for other in others:
                    self.store.add_assistant_task(other, task.ref)
                    lapsed = self.store.lapse_approval(other, task.ref, marked) or lapsed
            text = new.brief != task.brief or new.criteria != task.criteria
            try:
                tracker.update_task(self.approvals.command(project), project.tracker_project, task.ref,
                                    new.title if new.title != task.title else None,
                                    new.brief if text else None, new.criteria if text else None)
            except tracker.TrackerError as err:
                self.failed("update task", project, err, task.key)
        self.record(by, "update task", project, task.ref, task.key)
        return {"key": task.key, "ref": task.ref, "lapsed": lapsed}

    @contextlib.contextmanager
    def approval_locks(self, projects, ref):
        """The per-task approval lock of each of `projects`, taken in one order."""
        with contextlib.ExitStack() as held:
            for project_id in sorted(projects):
                held.enter_context(self.approvals.approving.setdefault((project_id, ref), threading.Lock()))
            yield

    # --- a comment ------------------------------------------------------------------------------------------------

    def plan_comment(self, project_id, ref, body):
        """(project, the task, the comment as it is sent: no closing keyword in it closes an issue)."""
        project = self.project(project_id)
        text = body.get("text")
        if set(body) != {"text"} or not isinstance(text, str) or not text.strip():
            raise TaskWriteError(400, "a comment is {text}, a string that is not empty")
        if len(text) > TEXT_MAX:
            raise TaskWriteError(400, f"the comment is over {TEXT_MAX} characters")
        return project, self.read(project, ref), githost.not_closing(f"{COMMENT_HEAD}\n\n{text.strip()}")

    def comment(self, project_id, ref, body, by):
        project, task, text = self.plan_comment(project_id, ref, body)
        try:
            tracker.comment(self.approvals.command(project), project.tracker_project, task.ref, text, project.public_text(PUBLIC_COMMENT))
        except tracker.TrackerError as err:
            self.failed("comment", project, err, task.key)
        self.record(by, "comment task", project, task.ref, task.key)
        return {"key": task.key, "ref": task.ref}

    # --- the record -----------------------------------------------------------------------------------------------

    def record(self, by, action, project, ref, key):
        """The owner's Confirm writes `owner_action`, the assistant's act a `policy_action`. No transaction holds the tracker's write,
        so it is recorded right after; a record that cannot be written is a `background_error`."""
        try:
            if by == "owner":
                self.store.event("owner_action", {"action": action, "project": project.id, "task_ref": ref, "key": key, "by": by}, None,
                                 task=key)
            else:
                self.store.event("policy_action", assistant_act(action, project.id, ref, None, key=key), task=key)
        except Exception as err:          # the tracker has it: the act is not reported as failed
            self.store.failure("background_error", {"where": "task write record", "error_type": type(err).__name__, "error": str(err)},
                               task=key)
        LOG.info(f"{action} {project.id}/{ref} by {by}", task=key)
