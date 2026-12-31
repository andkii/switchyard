"""The API's routes as data: which method and path reach which `Handler` method, and what the request must be to get there.

`Handler.dispatch` is the only reader. A route names its handler by method name (a string, so this module imports nothing from
`Handler`); a test checks that every name is a method. The pattern's groups are the path's segments, URL-decoded, passed to the
handler in order. A path that no pattern matches is a 404 (a POST first tries the actions that a model may propose, `Handler.post_action`).
"""
import re
from dataclasses import dataclass

SEGMENT = "([^/]+)"


@dataclass(frozen=True)
class Route:
    method: str                 # "GET" or "POST"
    pattern: re.Pattern         # fullmatch against the path without its query
    handler: str                # the name of a Handler method
    only: str | None = None     # set: the page's own request only. Over MCP or from another Origin the answer is 403 with this text.
    origin: bool = False        # a request with a foreign Origin is refused (`only` implies it)
    token: bool = True          # False: the handler takes the token another way (the terminal's first message), or gives it (login)


def route(method, path, handler, only=None, origin=False, token=True):
    """`path` is a regular expression with `SEGMENT` for each segment that the handler gets."""
    return Route(method, re.compile(path.replace("{}", SEGMENT)), handler, only, origin, token)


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
DESIGN_ACTIONS = "request_changes|approve|stop|retry|run_child|send_back|dismiss"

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
    route("GET", "/api/sessions/{}/logs", "session_logs"),
    route("GET", "/api/sessions/{}/transcript", "show_transcript"),
    route("GET", "/api/sessions/{}/term", "terminal", token=False),
    route("GET", "/api/settings", "show_settings", only=SETTINGS),
    route("GET", "/api/login_code", "show_login_code", only=SETTINGS),
    route("POST", "/api/login_code", "set_login_code", only=SETTINGS),
    route("POST", "/api/login", "login", origin=True, token=False),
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
    route("POST", "/api/settings", "save_settings", only=SETTINGS),
    route("POST", "/api/restart", "restart", only=SETTINGS),
    route("POST", "/api/credentials", "set_credential", only=SETTINGS),
    route("POST", "/api/credentials/check", "check_credentials", only=SETTINGS),
    route("POST", "/api/credentials/{}/clear", "clear_credential", only=SETTINGS),
    route("POST", "/api/setup/{}", "setup_post", only=SETUP),
    route("POST", "/api/layout", "save_layout", only=LAYOUT),
    route("POST", "/api/layout/reset", "reset_layout", only=LAYOUT),
    route("POST", "/api/scheduler", "scheduler_post", only=SCHEDULER),
    route("POST", "/api/tasks/{}/{}/(approve|withdraw|done)", "task_decision", only=OWNER),
    route("POST", "/api/runs/{}/reviewed", "run_reviewed", only=OWNER),
    route("POST", "/api/runs/{}/try_now", "run_try_now", only=TRY_NOW),
    route("POST", "/api/proposals/{}/(approve|dismiss)", "proposal_decision", only=OWNER),
    route("POST", "/api/eventlog/seen", "mark_seen", only=SEEN),
    route("POST", "/api/ask", "ask", origin=True),
    route("POST", "/api/workflows", "workflow_start", only=DESIGN),
    route("POST", f"/api/workflows/{{}}/({DESIGN_ACTIONS})", "workflow_action", only=DESIGN),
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
