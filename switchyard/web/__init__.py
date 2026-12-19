"""HTTP server: static page, JSON state, server-sent events. Design: docs/designs/switchyard.md section 9.

Binds 127.0.0.1 only. Every /api/ request needs the token header, except the terminal WebSocket, which takes
the token as its first message (workflow.md section 4.2); every request needs a Host of 127.0.0.1:<port> or
localhost:<port>; a POST or WebSocket upgrade whose Origin is present must be this server's own (section 9.2).
Every response is logged by http.server (send_response calls log_request).
"""
import hmac
import json
import os
import re
import secrets
import signal
import sys
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .. import config as config_module
from .. import credentials, endpoint, layout, settings, taskview, term
from .. import preflight
from .. import setup as setup_module
from ..approvals import ApprovalError
from ..ask import Asker
from ..pending import Pending, TooMany
from ..proposals import ProposalError
from ..runner import Runner
from ..scheduler import Scheduler
from .routes.runs import RunRoutes
from .routes.sessions import SessionRoutes
from .routes.settings import SettingsRoutes
from .routes.tasks import TaskRoutes
from ..workflow import WorkflowError
from ..store import Store

STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static")
# Fixed map from URL path to file: no filesystem path is built from a request (section 9.2).
STATIC_ROUTES = {"/": ("index.html", "text/html; charset=utf-8"),
                 "/app.css": ("app.css", "text/css; charset=utf-8"),
                 "/logo.png": ("logo.png", "image/png"),
                 "/md.js": ("md.js", "text/javascript; charset=utf-8"),
                 "/term.js": ("term.js", "text/javascript; charset=utf-8"),
                 "/term.css": ("term.css", "text/css; charset=utf-8"),
                 "/vendor/xterm.js": ("vendor/xterm.js", "text/javascript; charset=utf-8"),
                 "/vendor/xterm.css": ("vendor/xterm.css", "text/css; charset=utf-8"),
                 "/vendor/addon-fit.js": ("vendor/addon-fit.js", "text/javascript; charset=utf-8")}
# The page's modules (static/js/<name>.js, ES modules the browser loads from main.js): their names come from the directory when the server starts,
# never from a request, so the rule above holds for them too.
JS_MODULE = re.compile(r"[a-z][a-z0-9]*\.js")
for _name in sorted(os.listdir(os.path.join(STATIC_DIR, "js"))):
    if JS_MODULE.fullmatch(_name):
        STATIC_ROUTES["/js/" + _name] = ("js/" + _name, "text/javascript; charset=utf-8")
TERM_PAGE = re.compile(r"/term/[A-Za-z0-9-]{1,64}")
CSP = "default-src 'self'"
# xterm.js injects <style> elements and has no nonce option, so its page alone allows inline styles
# (workflow.md section 4.3, spike 2026-12-15). Scripts stay 'self' only.
TERM_CSP = "default-src 'self'; style-src 'self' 'unsafe-inline'"
TOKEN_HEADER = "X-Switchyard-Token"
KEEPALIVE_S = 15
MAX_BODY = 16384


def load_static():
    out = {}
    for path, (name, content_type) in STATIC_ROUTES.items():
        with open(os.path.join(STATIC_DIR, name), "rb") as f:
            out[path] = (f.read(), content_type)
    with open(os.path.join(STATIC_DIR, "term.html"), "rb") as f:
        out["term"] = (f.read(), "text/html; charset=utf-8")
    return out


class Handler(RunRoutes, SessionRoutes, SettingsRoutes, TaskRoutes, BaseHTTPRequestHandler):
    server_version = "switchyard"
    sys_version = ""

    def send_fixed_headers(self, content_type, csp=CSP):
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", csp)

    def send_body(self, code, body, content_type, csp=CSP):
        self.send_response(code)
        self.send_fixed_headers(content_type, csp)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, code, value):
        self.send_body(code, json.dumps(value).encode(), "application/json")

    def host_ok(self):
        port = self.server.server_address[1]
        return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def token_ok(self):
        given = self.headers.get(TOKEN_HEADER, "")
        return hmac.compare_digest(given.encode(), self.server.token.encode())

    def origin_ok(self):
        port = self.server.server_address[1]
        origin = self.headers.get("Origin")
        return origin is None or origin in (f"http://127.0.0.1:{port}", f"http://localhost:{port}")

    def from_mcp(self):
        """The request came through `switchyard mcp` (and so possibly from a model). Settings are the owner's page only."""
        return self.headers.get("X-Switchyard-Origin") == "mcp"

    def do_POST(self):
        if not self.host_ok():
            return self.send_error(403, "Host not allowed")
        if not self.token_ok():
            return self.send_error(401, "Missing or wrong token")
        path = self.path.split("?", 1)[0]
        parts = [urllib.parse.unquote(p) for p in path.split("/")[3:]]
        if path in ("/api/settings", "/api/restart"):
            if self.from_mcp() or not self.origin_ok():
                return self.send_json(403, {"error": "settings are for the page only"})
            return self.save_settings() if path == "/api/settings" else self.restart()
        if path.startswith("/api/setup/"):
            if self.from_mcp() or not self.origin_ok():
                return self.send_json(403, {"error": "setup is for the page only"})
            return self.setup_post(path)
        if path in ("/api/layout", "/api/layout/reset"):
            if self.from_mcp() or not self.origin_ok():
                return self.send_json(403, {"error": "the layout is for the page only"})
            return self.layout_post(path)
        if path == "/api/scheduler":
            if self.from_mcp() or not self.origin_ok():
                return self.send_json(403, {"error": "pausing and resuming unattended runs is for the page only"})
            return self.scheduler_post()
        if path.startswith("/api/credentials"):
            if self.from_mcp() or not self.origin_ok():
                return self.send_json(403, {"error": "settings are for the page only"})
            if path == "/api/credentials":
                return self.set_credential()
            if path == "/api/credentials/check":
                return self.check_credentials()
            if len(parts) == 2 and parts[1] == "clear":
                return self.clear_credential(parts[0])
            return self.send_error(404)
        if (path.startswith("/api/tasks/") and len(parts) == 3 and parts[2] in ("approve", "withdraw", "done")) or \
                (path.startswith("/api/runs/") and len(parts) == 2 and parts[1] == "reviewed") or \
                (path.startswith("/api/proposals/") and len(parts) == 2 and parts[1] in ("approve", "dismiss")):
            if self.from_mcp() or not self.origin_ok():
                return self.send_json(403, {"error": "approving and reviewing are for the page only"})
            return self.owner_gate(path, parts)
        if path == "/api/ask":
            if not self.origin_ok():
                return self.send_json(403, {"error": "Origin not allowed"})
            return self.ask()
        if path == "/api/workflows" or (path.startswith("/api/workflows/") and len(parts) == 2
                                        and parts[1] in ("request_changes", "approve", "stop", "retry", "run_child", "send_back", "dismiss")):
            if self.from_mcp() or not self.origin_ok():
                return self.send_json(403, {"error": "starting, approving and stopping a design are for the page only"})
            return self.workflow_action(path, parts)
        if path.startswith("/api/pending/") and len(parts) == 2 and parts[1] in ("confirm", "cancel"):
            if self.from_mcp() or not self.origin_ok():
                return self.send_json(403, {"error": "a pending action is confirmed on the page only"})
            return self.settle_pending(parts[0], parts[1])
        action = self.action_for(path, parts)
        if action is None:
            return self.send_error(404)
        if not self.origin_ok():
            return self.send_json(403, {"error": "Origin not allowed"})
        body = {}
        if action["body"]:
            body, error = self.read_json_body()
            if error:
                return self.send_json(error[0], {"error": error[1]})
        if self.from_mcp():                      # a model's proposal: checked as the page's would be, then it waits for the owner
            if action["tool"] is None:
                return self.send_json(403, {"error": "this action is for the page only"})
            code, message = action["check"](body)
            if code:
                return self.send_json(code, {"error": message})
            try:
                proposed = self.server.pending.propose(action["tool"], "POST", path, body, action["summary"](body))
            except TooMany as err:
                return self.send_json(429, {"error": str(err)})
            self.log_message("action proposed: %s %s", proposed.tool, proposed.id)
            return self.send_json(200, {"pending": proposed.id, "summary": proposed.summary})
        code, value = action["perform"](body)
        return self.send_json(code, value)

    def layout_post(self, path):
        """POST /api/layout {layout} saves the page's layout (400 naming what is wrong, nothing stored); POST /api/layout/reset returns it to the default."""
        state_dir = self.server.collector.config.server.state_dir
        if path == "/api/layout/reset":
            return self.send_json(200, {"layout": layout.reset(state_dir)})
        body, error = self.read_json_body()
        if error:
            return self.send_json(error[0], {"error": error[1]})
        try:
            return self.send_json(200, {"layout": layout.save(state_dir, body.get("layout") if isinstance(body, dict) else None)})
        except ValueError as err:
            return self.send_json(400, {"error": str(err)})
        except OSError as err:
            return self.send_json(500, {"error": f"the layout could not be stored: {err}"})

    def action_for(self, path, parts):
        """The action a POST path names: {tool (the MCP tool that may propose it, or None), body (read one), check, perform, summary}."""
        none = lambda body: (None, None)     # noqa: E731
        if path == "/api/runs":
            return {"tool": "start_run", "body": True, "check": self.check_start, "perform": self.start_run,
                    "summary": self.start_summary}
        if path.startswith("/api/runs/") and len(parts) == 2 and parts[1] in ("stop", "answer"):
            run_id, what = parts
            return {"tool": "stop_run" if what == "stop" else "answer_run", "body": what == "answer",
                    "check": lambda b: self.check_run_action(run_id, what, b),
                    "perform": lambda b: self.run_action(run_id, what, b),
                    "summary": lambda b: self.run_summary(run_id, what, b)}
        if path.startswith("/api/worktrees/") and len(parts) == 2 and parts[1] == "remove":
            return {"tool": None, "body": False, "check": none, "perform": lambda b: self.run_action(parts[0], "remove", b), "summary": None}
        if path.startswith("/api/sessions/") and len(parts) == 2 and parts[1] == "stop":
            return {"tool": "stop_session", "body": False, "check": lambda b: self.check_session(parts[0]),
                    "perform": lambda b: self.stop_session(parts[0]),
                    "summary": lambda b: f"Stop the session {(self.session(lambda s: s.get('id') == parts[0]) or {}).get('name') or parts[0]}"}
        return None

    def read_json_body(self):
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return None, (411, "Content-Length required")
        if not 0 < length <= MAX_BODY:
            return None, (413, f"body must be 1 to {MAX_BODY} bytes")
        try:
            return json.loads(self.rfile.read(length)), None
        except ValueError:
            return None, (400, "body is not JSON")

    def owner_gate(self, path, parts):
        """POST /api/tasks/<project>/<ref>/approve {run?}, /withdraw and POST /api/runs/<id>/reviewed: the owner's own
        decisions (workflow.md 5F.1). Page only: no MCP tool maps to them, and a model never gets to approve work."""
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
        if path.startswith("/api/proposals/"):
            return self.proposal_action(parts[0], parts[1], body)
        if parts[-1] == "reviewed":
            out = runner.mark_reviewed(parts[0])
            return self.send_json(out.pop("code", 200), out)
        project, ref, what = parts
        if len(ref) > self.MAX_FIELD or not ref.isprintable():
            return self.send_json(400, {"error": "task_ref is a short printable string"})
        if what == "done":
            out = runner.mark_done(project, ref)
            self.log_message("task %s/%s mark done: %s", project, ref, out.get("error") or "done")
            return self.send_json(out.pop("code", 200), out)
        run = body.get("run", False)
        if not isinstance(run, bool):
            return self.send_json(400, {"error": "run must be true or false"})
        try:
            out = runner.approvals.approve(project, ref) if what == "approve" else runner.approvals.withdraw(project, ref)
        except ApprovalError as err:
            return self.send_json(err.status, {"error": str(err)})
        self.log_message("task %s/%s %s: %s", project, ref, what, "mirrored" if out["mirrored"] else f"not yet mirrored: {out['mirror_error']}")
        if run and what == "approve":
            out["run"] = runner.dispatch(project, ref)      # every gate is checked, as for a Run click; the approval stands either way
        return self.send_json(200, out)

    def proposal_action(self, proposal_id, what, body):
        """POST /api/proposals/<id>/approve {run?, edits?} and /dismiss (workflow.md 5F.2): the owner's decision on a run's proposal."""
        runner = self.server.runner
        try:
            if what == "dismiss":
                out = runner.proposals.dismiss(proposal_id)
            else:
                run = body.get("run", False)
                if not isinstance(run, bool):
                    return self.send_json(400, {"error": "run must be true or false"})
                out = runner.proposals.approve(proposal_id, body.get("edits"), run)
        except ProposalError as err:
            return self.send_json(err.status, {"error": str(err)})
        self.log_message("proposal %s %s", proposal_id, what)
        return self.send_json(200, out)

    def usage_refusal(self):
        """Why the usage gate refuses a Claude session now, or None. Readings older than max_age_s count as unknown (D11)."""
        usage = self.server.collector.config.usage
        _, state = self.server.collector.snapshot()
        for r in state["usage"]:
            if (r["agent"] == "claude" and time.time() - r["observed_at"] <= usage.max_age_s
                    and r["used_pct"] >= usage.ceiling_pct[r["window"]]):
                return f"claude {r['window']} usage {r['used_pct']:g}% is at or over the ceiling {usage.ceiling_pct[r['window']]:g}%"
        return None


    def do_GET(self):
        if not self.host_ok():
            return self.send_error(403, "Host not allowed")
        path, _, query = self.path.partition("?")
        if path in STATIC_ROUTES:
            body, content_type = self.server.static[path]
            return self.send_body(200, body, content_type)
        if TERM_PAGE.fullmatch(path):
            body, content_type = self.server.static["term"]
            return self.send_body(200, body, content_type, TERM_CSP)
        if not path.startswith("/api/"):
            return self.send_error(404)
        parts = [urllib.parse.unquote(p) for p in path.split("/")[3:]]
        if path.startswith("/api/sessions/") and len(parts) == 2 and parts[1] == "term":
            return self.terminal(parts[0])        # the token comes as the first message
        if not self.token_ok():
            return self.send_error(401, "Missing or wrong token")
        if path == "/api/credentials":
            if self.from_mcp() or not self.origin_ok():
                return self.send_json(403, {"error": "settings are for the page only"})
            return self.send_json(200, credentials.listing(self.server.collector.config))
        if path == "/api/settings":
            if self.from_mcp() or not self.origin_ok():
                return self.send_json(403, {"error": "settings are for the page only"})
            return self.show_settings()
        if path in ("/api/setup", "/api/setup/checks", "/api/setup/selftest"):
            if self.from_mcp() or not self.origin_ok():
                return self.send_json(403, {"error": "setup is for the page only"})
            return {"/api/setup": self.show_setup, "/api/setup/checks": self.show_checks,
                    "/api/setup/selftest": lambda: self.send_json(200, self.server.selftest_job.status())}[path]()
        if path == "/api/layout":
            return self.send_json(200, {"layout": layout.load(self.server.collector.config.server.state_dir)})
        if path == "/api/state":
            _, state = self.server.collector.state()
            return self.send_json(200, state)
        if path == "/api/events":
            return self.stream_events()
        if path.startswith("/api/workflows/") and len(parts) == 1:
            if self.server.runner is None:
                return self.send_json(*self.no_runner())
            try:
                return self.send_json(200, self.server.runner.workflows.detail(parts[0]))
            except WorkflowError as err:
                return self.send_json(err.code, {"error": err.message})
        if path.startswith("/api/runs/") and len(parts) == 1:
            detail = self.server.runner.run_detail(parts[0]) if self.server.runner is not None else None
            return self.send_json(200, detail) if detail else self.send_json(404, {"error": f"no run {parts[0]!r}"})
        if path.startswith("/api/tasks/") and len(parts) == 2:
            return self.task_detail(*parts, fresh="fresh" in urllib.parse.parse_qs(query))
        if path.startswith("/api/tasks/") and len(parts) == 3 and parts[2] == "view":
            return self.task_view(*parts[:2])
        if path.startswith("/api/closed/") and len(parts) == 1:
            return self.closed_tasks(parts[0])
        if path.startswith("/api/sessions/") and len(parts) == 2 and parts[1] == "logs":
            return self.session_logs(parts[0])
        if path.startswith("/api/sessions/") and len(parts) == 2 and parts[1] == "transcript":
            return self.transcript(parts[0], urllib.parse.parse_qs(query).get("since", [None])[0])
        return self.send_error(404)


    MAX_FIELD = 200            # a project id or task ref in a proposal
    MAX_ANSWER = 4000          # the page's own limit for an answer

    @staticmethod
    def plain(text, limit=None, keep_newlines=False):
        """Text for a line the owner reads and confirms: no control characters, so nothing in it can be hidden or rewritten."""
        out = "".join(c if c.isprintable() or (keep_newlines and c == "\n") else " " for c in text)
        return out if limit is None or len(out) <= limit else out[:limit] + "..."


    def stream_events(self):
        """One `state` event now and after every change; a comment line every KEEPALIVE_S seconds otherwise."""
        self.send_response(200)
        self.send_fixed_headers("text/event-stream")
        self.end_headers()
        version, state = self.server.collector.state()
        try:
            self.wfile.write(b"event: state\ndata: " + json.dumps(state).encode() + b"\n\n")
            self.wfile.flush()
            while True:
                new_version, state = self.server.collector.wait(version, KEEPALIVE_S)
                if new_version == version:
                    self.wfile.write(b": keepalive\n\n")
                else:
                    version = new_version
                    self.wfile.write(b"event: state\ndata: " + json.dumps(state).encode() + b"\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            self.log_message("event stream closed by the client")


class Server(ThreadingHTTPServer):
    block_on_close = False         # event streams never end on their own; handler threads are daemon threads

    def record(self, kind, data):
        """An event for the audit trail when there is a store (runs are configured), else nothing."""
        if self.runner is not None:
            self.runner.store.event(kind, data)

    def handle_error(self, request, client_address):
        """The type of the failure only: a traceback can carry request text, and a settings request carries a secret."""
        kind, _, tb = sys.exc_info()
        where = traceback.extract_tb(tb)[-1] if tb else None      # file and line only, never the source text or the message
        print(time.strftime("%H:%M:%S"), f"request error: {kind.__name__}" + (f" at {os.path.basename(where.filename)}:{where.lineno}" if where else ""),
              file=sys.stderr, flush=True)

    def restart_blocker(self):
        """Why the server cannot restart itself now, or None."""
        if self.config_path is None:
            return "the server was not started from a config file"
        if self.collector.config.server.port == 0:
            return "the port is 0 (any free port): a new process would get another one"
        if self.restarting:
            return "already restarting"
        if self.runner is not None and self.runner.active:
            enabled = self.scheduler is not None and self.scheduler.enabled
            return "a run is active or being set up: wait for it or stop it" + (" (pause auto-dispatch first, or it starts more)" if enabled else "")
        return None

    def exec_self(self):
        """The end of a restart: every stage is killed (none is running), terminals closed, then the same program again, in this process."""
        if self.scheduler is not None:
            self.scheduler.stop()
        if self.runner is not None:
            self.runner.shutdown()
        if self.terminals is not None:
            self.terminals.close_all(term.CLOSE_GOING_AWAY, "the server restarts")
        self.server_close()
        sys.stdout.flush()
        sys.stderr.flush()
        self.execv(sys.executable, sys.orig_argv)

    def refresh_setup(self):
        """Setup mode: the running config is what the file and overlay hold with the draft over it (workflow.md 5C.3), so the
        credential routes know a tracker the moment it is in the draft. A ConfigError leaves the config as it was."""
        draft = setup_module.read_draft(self.collector.config.server.state_dir)
        self.collector.config = config_module.parse_partial(settings.merge(self.running or {}, draft))

    def __init__(self, port, collector, token=None, runner=None, config_path=None, running=None, execv=os.execv, setup=False, draft_error=None):
        super().__init__(("127.0.0.1", port), Handler)
        self.selftest_job = preflight.SelftestJob()
        self.scheduler = None
        if runner is not None:
            runner.hold = lambda: "a selftest is running from the page: it replaces the marker" if self.selftest_job.running else None
        self.setup, self.draft_error = setup, draft_error        # draft_error: the draft was not usable at start, and is ignored until discarded
        self.collector = collector
        self.runner = runner
        self.config_path, self.running, self.execv = config_path, running, execv      # `running`: the merged raw config the server started with
        self.restarting = self.restart_requested = False
        self.settings_lock = threading.Lock()
        self.started = secrets.token_hex(8)                          # told to the page, which waits for another after a restart
        self.pending = Pending(record=self.record, on_change=collector.poke)
        if runner is not None:
            runner.store.on_change = collector.poke        # a run, a stage or an event is a change of the page's state
        if runner is not None:
            collector.approvals = runner.approvals.rows
            collector.after_tasks = runner.approvals.retry_async
        collector.extras["proposals"] = runner.proposals.listing if runner is not None else (lambda: [])
        collector.extras["kinds"] = (lambda: sorted(runner.config.pipelines)) if runner is not None else (lambda: [])
        collector.extras["runs"] = runner.runs_state if runner is not None else (lambda: [])
        collector.extras["workflow_kinds"] = (lambda: sorted(k for k, w in runner.config.workflows.items() if any(p.name == "design" for p in w.phases))) if runner is not None else (lambda: [])
        collector.extras["workflows"] = runner.workflows.listing if runner is not None else (lambda: [])
        collector.extras["merged"] = runner.merged_tasks if runner is not None else (lambda: {})
        collector.extras["pilot"] = runner.pilot_totals if runner is not None else (lambda: None)
        collector.extras["pending"] = self.pending.listing
        collector.extras["runner"] = lambda: runner is not None       # whether the page offers Run buttons
        collector.extras["started"] = lambda: self.started
        collector.extras["setup"] = lambda: self.setup
        self.token = token or secrets.token_urlsafe(32)
        self.static = load_static()
        self.task_views = taskview.TaskViews(collector, runs=runner.runs_of_task if runner is not None else None)
        config = collector.config
        self.asker = (Asker(config.agents["claude"].command, config.ask, config.server.state_dir,
                                    f"http://127.0.0.1:{self.server_address[1]}", self.token)
                      if "claude" in config.agents else None)
        self.terminals = (term.Terminals(config.term_max_open, config.agents["claude"].command, self.token)
                          if "claude" in config.agents else None)


def make_runner(config, collector):
    """The runner, when runs are configured: pipelines and Claude. Its store is `state_dir/switchyard.sqlite3` (S§6.4)."""
    if not config.pipelines or "claude" not in config.agents:
        return None
    os.makedirs(config.server.state_dir, exist_ok=True)
    runner = Runner(config, Store(os.path.join(config.server.state_dir, "switchyard.sqlite3")), collector)
    runner.recover()
    return runner


def make_scheduler(config, runner, collector, server):
    """The scheduler, when runs are configured (workflow.md 5D.2); it observes always and dispatches only for `auto_dispatch` projects."""
    if runner is None:
        return None
    scheduler = Scheduler(config, runner, collector, gh=runner.gh, is_restarting=lambda: server.restarting)
    server.scheduler = scheduler
    collector.extras["scheduler"] = scheduler.view
    return scheduler


def serve(config, collector, config_path=None, running=None, execv=os.execv, setup=False, draft_error=None):
    kept = endpoint.read(config.server.state_dir)
    server = Server(config.server.port, collector, kept["token"] if kept else secrets.token_urlsafe(32),
                    runner=None if setup else make_runner(config, collector), config_path=config_path, running=running, execv=execv,
                    setup=setup, draft_error=draft_error)
    port = server.server_address[1]
    scheduler = make_scheduler(config, server.runner, collector, server)
    endpoint.write(config.server.state_dir, f"http://127.0.0.1:{port}", server.token)
    print(f"switchyard listening on 127.0.0.1:{port}", flush=True)
    # The token is stable, so it is printed only when new: the output of a service goes to the journal.
    if kept:
        print(f"open: http://127.0.0.1:{port}/  (a new browser needs the URL with the token: switchyard url)", flush=True)
    else:
        print(f"open: http://127.0.0.1:{port}/#{server.token}  (once per browser; then http://127.0.0.1:{port}/)",
              flush=True)
    print(f"remote: ssh -L {port}:127.0.0.1:{port} <this host>, then open the URL above", flush=True)
    collector.start()
    if scheduler is not None:
        scheduler.start()
    try:
        signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))   # systemd stops a service with SIGTERM
    except ValueError:
        pass                                                     # not the main thread (tests)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print(time.strftime("%H:%M:%S"), "stopped", flush=True)
    finally:
        if server.restart_requested:
            for sig in (signal.SIGTERM, signal.SIGINT):        # a stop now ends the process, not a half-made restart
                try:
                    signal.signal(sig, signal.SIG_DFL)
                except ValueError:
                    pass
            server.exec_self()
        if scheduler is not None:
            scheduler.stop()
        if server.runner:
            server.runner.shutdown()
        server.server_close()
