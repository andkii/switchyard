"""The API's routes as data: which method and path reach which `Handler` method, and what the request must be to get there.

`Handler.dispatch` reads it, and `settle_pending` again when the owner confirms a card. A route names its methods by name (a string, so this
module imports nothing from `Handler`); a test checks that every name is a method. The pattern's groups are the path's segments, URL-decoded,
passed to the handler in order. A path that no pattern matches is a 404.

A route's `proposals` say what a model (a request through `switchyard mcp`) may propose there (docs/designs/assistant.md section 3.5):
such a request makes a card instead of reaching the handler, and the owner's Confirm sends the request to the handler as the page's own.
A project's assistant that the owner permits reaches the handler without the card (section 8.3, `routes/permitted.py`).
"""
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

SEGMENT = "([^/]+)"


@dataclass(frozen=True)
class Proposal:
    """An action a model may propose. `check`, `summary` and `pin` are `Handler` methods, called with the path's segments (without the
    verb) and the request's body."""
    tool: str                   # McpTool.name
    check: str                  # refuse now what the page would refuse: (status, message), or (None, None)
    summary: str                # what the card shows, built by the server
    pin: str | None = None      # what must still be true at Confirm (a head sha, a digest): a dict, which the handler gets in the body
    # Without a card (assistant.md 8.3, `routes/permitted.py`): `may` is the `assistant_may` entry that covers this action (None: always
    # a card), `target` gives (project, task ref, run id or None) of what it acts on, `unless` says why it is a card all the same, and
    # `automatic` is a start, which the scheduler's pause and limits hold.
    may: str | None = None
    target: str | None = None
    unless: str | None = None
    automatic: bool = False


@dataclass(frozen=True)
class Route:
    method: str                 # "GET" or "POST"
    pattern: re.Pattern         # fullmatch against the path without its query
    handler: str                # the name of a Handler method
    only: str | None = None     # set: the page's own request only, but for a model's proposal. Over MCP or from another Origin the answer is 403 with this text.
    origin: bool = False        # a request with a foreign Origin is refused (`only` implies it)
    token: bool = True          # False: the handler takes the token another way (the terminal's first message), or gives it (login)
    proposals: Mapping[str, Proposal] = field(default_factory=dict)     # by the verb the path captures last; "" for a path without one

    def proposal(self, segments: Sequence[str]) -> tuple[Proposal | None, Sequence[str]]:
        """The proposal for this path's segments, or None, and the segments its methods are called with."""
        if "" in self.proposals:
            return self.proposals[""], segments
        if segments and segments[-1] in self.proposals:
            return self.proposals[segments[-1]], segments[:-1]
        return None, segments


def route(method, path, handler, only=None, origin=False, token=True, proposals=None):
    """`path` is a regular expression with `SEGMENT` for each segment that the handler gets. `proposals` is one `Proposal`, for a path
    without a verb, or a dict of them by verb."""
    if isinstance(proposals, Proposal):
        proposals = {"": proposals}
    return Route(method, re.compile(path.replace("{}", SEGMENT)), handler, only, origin, token, proposals or {})


SETTINGS = "settings are for the page only"
SETUP = "setup is for the page only"
LAYOUT = "the layout is for the page only"
SCHEDULER = "pausing and resuming unattended runs is for the page only"
OWNER = "approving and reviewing are for the page only"
DESIGN = "starting, approving and stopping a design are for the page only"
PENDING = "a pending action is confirmed on the page only"
SEEN = "marking events seen is for the page only"
TRY_NOW = "ending a wait for a usage limit is for the page only"
GRANTS = "folder grants are for the page only"
ASSISTANT = "starting and stopping an assistant is for the page only"
ACTION = "this action is for the page only"
ASK = "asking is for the page only"
LOGIN = "logging in is for the page only"
DESIGN_ACTIONS = "request_changes|approve|stop|retry|run_child|send_back|dismiss"


def design(tool, action, pin=None):
    return Proposal(tool, f"check_design_{action}", f"summary_design_{action}", pin)


TASK_PROPOSALS = {"approve": Proposal("approve_task", "check_approve", "summary_approve", "pin_approve",
                                      may="approve", target="target_task", unless="unless_approve"),
                  "withdraw": Proposal("withdraw_task", "check_withdraw", "summary_withdraw", may="approve", target="target_task"),
                  "done": Proposal("mark_task_done", "check_done", "summary_done", may="done", target="target_task")}
WRITE_PROPOSALS = {"update": Proposal("update_task", "check_update", "summary_update", "pin_update", may="tasks", target="target_task"),
                   "comment": Proposal("comment_task", "check_comment", "summary_comment_task", may="tasks", target="target_task")}
RUN_PROPOSALS = {"stop": Proposal("stop_run", "check_stop_run", "summary_stop_run", may="runs", target="target_run"),
                 "answer": Proposal("answer_run", "check_answer_run", "summary_answer_run", may="runs", target="target_run")}
DESIGN_PROPOSALS = {"request_changes": design("request_design_changes", "request_changes", "pin_design_request_changes"),
                    "approve": design("approve_design", "approve", "pin_design_approve"),
                    "stop": design("stop_design", "stop"),
                    "retry": design("retry_design", "retry", "pin_design_retry"),
                    "run_child": design("run_design_child", "run_child"),
                    "send_back": design("send_design_back", "send_back", "pin_design_changes"),
                    "dismiss": design("dismiss_design_changes", "dismiss", "pin_design_changes")}

ROUTES = [
    route("GET", "/api/state", "show_state"),
    route("GET", "/api/events", "stream_events"),
    route("GET", "/api/eventlog", "show_eventlog"),
    route("GET", "/api/layout", "show_layout"),
    route("GET", "/api/workflows/{}", "show_workflow"),
    route("GET", "/api/runs/{}", "show_run"),
    route("GET", "/api/tasks/{}/{}", "task_detail"),
    route("GET", "/api/tasks/{}/{}/view", "task_view"),
    route("GET", "/api/closed/{}", "closed_tasks"),
    route("GET", "/api/prs/{}/{}/(diff|checks|reviews)", "show_pr"),
    route("GET", "/api/sessions/{}/logs", "session_logs"),
    route("GET", "/api/sessions/{}/transcript", "show_transcript"),
    route("GET", "/api/sessions/{}/term", "terminal", token=False),
    route("GET", "/api/settings", "show_settings", only=SETTINGS),
    route("GET", "/api/settings/read", "read_settings"),          # a model's read: no secret value in it (assistant.md 3.5)
    route("GET", "/api/login_code", "show_login_code", only=SETTINGS),
    route("POST", "/api/login_code", "set_login_code", only=SETTINGS),
    route("POST", "/api/login", "login", only=LOGIN, token=False),
    route("GET", "/api/credentials", "show_credentials", only=SETTINGS),
    route("GET", "/api/setup", "show_setup", only=SETUP),
    route("GET", "/api/setup/checks", "show_checks", only=SETUP),
    route("GET", "/api/setup/selftest", "show_selftest", only=SETUP),
    route("GET", "/api/grants", "show_grants", only=GRANTS),
    route("GET", "/api/assistants", "show_assistants", only=ASSISTANT),

    route("POST", "/api/assistants", "start_assistant", only=ASSISTANT),
    route("POST", "/api/assistants/{}/stop", "stop_assistant", only=ASSISTANT),

    route("POST", "/api/grants", "add_grant", only=GRANTS),
    route("POST", "/api/grants/remove", "remove_grant", only=GRANTS),
    route("POST", "/api/settings", "save_settings", only=SETTINGS,
          proposals=Proposal("change_settings", "check_settings", "summary_settings", "pin_settings")),
    route("POST", "/api/restart", "restart", only=SETTINGS, proposals=Proposal("restart_server", "check_restart", "summary_restart", "pin_restart")),
    route("POST", "/api/credentials", "set_credential", only=SETTINGS),
    route("POST", "/api/credentials/check", "check_credentials", only=SETTINGS),
    route("POST", "/api/credentials/{}/clear", "clear_credential", only=SETTINGS),
    route("POST", "/api/setup/{}", "setup_post", only=SETUP),
    route("POST", "/api/layout", "save_layout", only=LAYOUT),
    route("POST", "/api/layout/reset", "reset_layout", only=LAYOUT),
    route("POST", "/api/scheduler", "scheduler_post", only=SCHEDULER),
    route("POST", "/api/tasks/{}/{}/(approve|withdraw|done)", "task_decision", only=OWNER, proposals=TASK_PROPOSALS),
    route("POST", "/api/tasks/{}", "task_create", only=ACTION,
          proposals=Proposal("create_task", "check_create", "summary_create", may="tasks", target="target_new_task")),
    route("POST", "/api/tasks/{}/{}/(update|comment)", "task_write", only=ACTION, proposals=WRITE_PROPOSALS),
    route("POST", "/api/runs", "run_start", only=ACTION,
          proposals=Proposal("start_run", "check_start", "start_summary", may="runs", target="target_start", automatic=True)),
    route("POST", "/api/runs/{}/(stop|answer)", "run_post", only=ACTION, proposals=RUN_PROPOSALS),
    route("POST", "/api/runs/{}/send_back", "run_send_back", only=ACTION,
          proposals=Proposal("send_back_run", "check_send_back", "summary_send_back", may="runs", target="target_run", unless="unless_send_back",
                             automatic=True)),
    route("POST", "/api/runs/{}/reviewed", "run_reviewed", only=OWNER,
          proposals=Proposal("mark_run_reviewed", "check_reviewed", "summary_reviewed")),
    route("POST", "/api/runs/{}/try_now", "run_try_now", only=TRY_NOW),
    route("POST", "/api/worktrees/{}/remove", "worktree_remove", only=ACTION),
    route("POST", "/api/sessions/{}/stop", "session_stop", only=ACTION,
          proposals=Proposal("stop_session", "check_stop_session", "summary_stop_session")),
    route("POST", "/api/proposals/{}/(approve|dismiss)", "proposal_decision", only=OWNER),
    route("POST", "/api/eventlog/seen", "mark_seen", only=SEEN),
    route("POST", "/api/ask", "ask", only=ASK),
    route("POST", "/api/workflows", "workflow_start", only=DESIGN,
          proposals=Proposal("start_design", "check_design_start", "summary_design_start")),
    route("POST", f"/api/workflows/{{}}/({DESIGN_ACTIONS})", "workflow_action", only=DESIGN, proposals=DESIGN_PROPOSALS),
    route("POST", "/api/pending/{}/(confirm|cancel)", "settle_pending", only=PENDING),
]


def find(method, path):
    """The route for this method and path, with the path's segments (still encoded), or (None, ())."""
    for candidate in ROUTES:
        if candidate.method == method:
            matched = candidate.pattern.fullmatch(path)
            if matched:
                return candidate, matched.groups()
    return None, ()
