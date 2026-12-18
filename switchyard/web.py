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
import select
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import uuid
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config as config_module
from . import credentials, doctor, endpoint, selftest, settings, taskview, term, tracker
from . import defaults as defaults_module
from . import preflight
from . import setup as setup_module
from .approvals import ApprovalError
from .ask import Asker
from .drivers import claude
from .model import CLOSED_CATEGORIES
from .pending import Pending, TooMany
from .proposals import ProposalError
from .runner import Runner
from .scheduler import Scheduler
from .workflow import WorkflowError
from .store import Store

CLOSED_LIMIT = 50                  # workflow.md 5B.4
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
# Fixed map from URL path to file: no filesystem path is built from a request (section 9.2).
STATIC_ROUTES = {"/": ("index.html", "text/html; charset=utf-8"),
                 "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                 "/app.css": ("app.css", "text/css; charset=utf-8"),
                 "/logo.png": ("logo.png", "image/png"),
                 "/md.js": ("md.js", "text/javascript; charset=utf-8"),
                 "/term.js": ("term.js", "text/javascript; charset=utf-8"),
                 "/term.css": ("term.css", "text/css; charset=utf-8"),
                 "/vendor/xterm.js": ("vendor/xterm.js", "text/javascript; charset=utf-8"),
                 "/vendor/xterm.css": ("vendor/xterm.css", "text/css; charset=utf-8"),
                 "/vendor/addon-fit.js": ("vendor/addon-fit.js", "text/javascript; charset=utf-8")}
TERM_PAGE = re.compile(r"/term/[A-Za-z0-9-]{1,64}")
CSP = "default-src 'self'"
# xterm.js injects <style> elements and has no nonce option, so its page alone allows inline styles
# (workflow.md section 4.3, spike 2026-12-15). Scripts stay 'self' only.
TERM_CSP = "default-src 'self'; style-src 'self' 'unsafe-inline'"
TOKEN_HEADER = "X-Switchyard-Token"
KEEPALIVE_S = 15
MAX_BODY = 16384
MAX_QUESTION = 4000


def load_static():
    out = {}
    for path, (name, content_type) in STATIC_ROUTES.items():
        with open(os.path.join(STATIC_DIR, name), "rb") as f:
            out[path] = (f.read(), content_type)
    with open(os.path.join(STATIC_DIR, "term.html"), "rb") as f:
        out["term"] = (f.read(), "text/html; charset=utf-8")
    return out


class Handler(BaseHTTPRequestHandler):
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
        if path in ("/api/settings", "/api/restart", "/api/settings/design_workflow"):
            if self.from_mcp() or not self.origin_ok():
                return self.send_json(403, {"error": "settings are for the page only"})
            if path == "/api/settings/design_workflow":
                return self.add_design_workflow()
            return self.save_settings() if path == "/api/settings" else self.restart()
        if path.startswith("/api/setup/"):
            if self.from_mcp() or not self.origin_ok():
                return self.send_json(403, {"error": "setup is for the page only"})
            return self.setup_post(path)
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

    def ask(self):
        """POST /api/ask {text, conversation}: streams the Ask's page events as JSON lines (section 9.5)."""
        asker = self.server.asker
        if asker is None:
            return self.send_json(404, {"error": "no claude agent in the config"})
        if self.server.restarting:
            return self.send_json(409, {"error": "the server is restarting to apply settings"})
        body, problem = self.read_json_body()
        if problem:
            return self.send_json(problem[0], {"error": problem[1]})
        text, conversation = (body.get("text"), body.get("conversation")) if isinstance(body, dict) else (None, None)
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_QUESTION:
            return self.send_json(400, {"error": f"text must be 1 to {MAX_QUESTION} characters"})
        if conversation is not None:
            try:
                conversation = str(uuid.UUID(conversation))
            except (TypeError, ValueError, AttributeError):
                return self.send_json(400, {"error": "conversation must be null or a session id"})
        refusal = self.usage_refusal()
        if refusal:
            self.log_message("ask refused: %s", refusal)
            return self.send_json(429, {"error": refusal})
        if not asker.lock.acquire(blocking=False):
            return self.send_json(409, {"error": "another question is being answered"})
        try:
            self.send_response(200)
            self.send_fixed_headers("application/x-ndjson")
            self.end_headers()
            cancel = threading.Event()
            threading.Thread(target=self.watch_disconnect, args=(cancel,), daemon=True).start()
            stream = asker.run(text, conversation, cancel)
            try:
                for event in stream:
                    self.wfile.write(json.dumps(event).encode() + b"\n")
                    self.wfile.flush()
                    if event["type"] == "done" and event["error"]:
                        self.log_message("ask: %s", event["error"])
            except (BrokenPipeError, ConnectionResetError):
                self.log_message("ask closed by the client; claude stopped")
            finally:
                stream.close()
                cancel.set()
        finally:
            asker.lock.release()

    def watch_disconnect(self, cancel):
        """Set `cancel` when the client closes the connection: the page aborts its fetch when the drawer closes or
        a new question replaces the running one, and claude must stop then, not at its next write."""
        while not cancel.is_set():
            try:
                readable, _, _ = select.select([self.connection], [], [], 0.25)
                if readable and self.connection.recv(1, socket.MSG_PEEK) == b"":
                    self.log_message("ask closed by the client; stopping claude")
                    cancel.set()
            except OSError:
                cancel.set()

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

    def session(self, match):
        """The first session in the current list for which `match` holds, or None. Only ids found here reach a
        CLI's argv or a file path."""
        if "claude" not in self.server.collector.config.agents:
            return None
        _, state = self.server.collector.snapshot()
        return next((s for s in state["hand_sessions"] if match(s)), None)

    def transcript(self, session_id, since):
        """GET /api/sessions/<session id>/transcript[?since=<offset>]: messages of a session's transcript after a
        byte offset, and the offset to ask for next (workflow.md section 4.1)."""
        if self.session(lambda s: s.get("session_id") == session_id) is None:
            return self.send_json(404, {"error": f"no session {session_id!r}"})
        if since is not None and not re.fullmatch(r"[0-9]+", since):     # str.isdigit accepts "²", int() does not
            return self.send_json(400, {"error": "since must be a byte offset"})
        path = claude.transcript_path(session_id)
        if path is None:
            return self.send_json(404, {"error": f"no transcript for session {session_id!r}"})
        try:
            result = claude.read_transcript(path, None if since is None else int(since))
        except OSError as err:
            self.log_message("transcript %s: %s", session_id, err)
            return self.send_json(502, {"error": str(err)})
        return self.send_json(200, dict(result, id=session_id))

    def terminal(self, session_id):
        """GET /api/sessions/<id>/term: a WebSocket to `claude attach <id>` for a live background session
        (workflow.md section 4.2). Every refusal is an HTTP status, before any upgrade."""
        if not self.origin_ok():
            return self.send_json(403, {"error": "Origin not allowed"})
        if self.server.restarting:
            return self.send_json(409, {"error": "the server is restarting to apply settings"})
        key = self.headers.get("Sec-WebSocket-Key", "")
        if (self.headers.get("Upgrade", "").lower() != "websocket"
                or "upgrade" not in self.headers.get("Connection", "").lower().replace(" ", "").split(",")
                or self.headers.get("Sec-WebSocket-Version") != "13" or not term.key_ok(key)):
            return self.send_json(400, {"error": "not a WebSocket version 13 upgrade"})
        if self.session(lambda s: s.get("id") == session_id and s.get("status") is not None) is None:
            return self.send_json(404, {"error": f"no running background session {session_id!r}"})
        if not self.server.terminals.reserve(session_id):
            self.log_message("terminal %s refused: %d terminals open", session_id, self.server.terminals.max_open)
            return self.send_json(429, {"error": f"{self.server.terminals.max_open} terminals are open already"})
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", term.accept_key(key))
        self.end_headers()
        self.close_connection = True
        self.server.terminals.serve(session_id, self.connection, self.rfile, self.log_message)

    def settings_event(self, action, name):
        """The change is logged by name only (never a value); with a store it is also an event."""
        self.log_message("credential %s: %s", action, name)
        runner = self.server.runner
        if runner is not None:
            runner.store.event("settings_changed", {"what": "credential", "action": action, "name": name})

    def show_settings(self):
        """GET /api/settings: the file's values, the overlay and the merge, and whether the running config differs from the merge."""
        server = self.server
        if server.config_path is None:
            return self.send_json(404, {"error": "the server was not started from a config file"})
        try:
            file_raw, overlay, merged = config_module.load_layers(server.config_path)
        except config_module.ConfigError as err:
            return self.send_json(500, {"error": str(err)})
        return self.send_json(200, {"file": file_raw, "overlay": overlay, "merged": merged, "from_overlay": settings.sources(overlay),
                                    "restart_pending": merged != server.running, "restart_possible": server.restart_blocker() is None,
                                    "restart_blocker": server.restart_blocker(), "restarting": server.restarting})

    def save_settings(self):
        """POST /api/settings {overlay, confirm?}: validate the merge; a guarded change needs the digest of what it shows."""
        server = self.server
        if server.config_path is None:
            return self.send_json(404, {"error": "the server was not started from a config file"})
        body, error = self.read_json_body()
        if error:
            return self.send_json(error[0], {"error": error[1]})
        if not isinstance(body, dict) or not isinstance(body.get("overlay"), dict):
            return self.send_json(400, {"error": "body must be {overlay, confirm?}"})
        return self.write_overlay(body["overlay"], body.get("confirm"))

    def add_design_workflow(self):
        """POST /api/settings/design_workflow {kind?, confirm?}: the standard design pipeline, rubric and `[workflows.<kind>]` into the overlay of an
        install that is already set up (workflow.md 5C.3, 6.4). Guarded like any change to what agents may run."""
        server = self.server
        if server.config_path is None:
            return self.send_json(404, {"error": "the server was not started from a config file"})
        body, error = self.read_json_body() if self.headers.get("Content-Length") not in (None, "0") else ({}, None)
        if error:
            return self.send_json(error[0], {"error": error[1]})
        kind = body.get("kind", "feature") if isinstance(body, dict) else None
        if not isinstance(kind, str) or not config_module.PIPELINE_NAME.fullmatch(kind) or not isinstance(body.get("confirm", ""), str):
            return self.send_json(400, {"error": "body must be {kind?, confirm?}: a kind uses only letters, digits, _ and -"})

        def build():          # read under the settings lock: a save from another tab between the read and the write is not lost
            _, overlay, merged = config_module.load_layers(server.config_path)
            return settings.merge(overlay, defaults_module.design_additions(kind, merged))
        return self.write_overlay(build, body.get("confirm") or None)

    def write_overlay(self, overlay, confirm):
        """The plan of an overlay, its confirmation and its write, as one step. `overlay` is a dict, or a function that builds it under the lock
        (ValueError from it is a 409 with its message, a ConfigError a 500)."""
        server = self.server
        with server.settings_lock:                   # the plan, its confirmation and the write are one step
            if server.restarting:
                return self.send_json(409, {"error": "the server is restarting: save again after it is back"})
            if callable(overlay):
                try:
                    overlay = overlay()
                except ValueError as err:
                    return self.send_json(409, {"error": str(err)})
                except config_module.ConfigError as err:
                    return self.send_json(500, {"error": str(err)})
            body = {"overlay": overlay, "confirm": confirm}
            try:
                plan = settings.plan(server.config_path, body["overlay"])
            except config_module.ConfigError as err:
                return self.send_json(400, {"error": str(err)})
            if plan["state_dir"] != server.collector.config.server.state_dir:
                return self.send_json(409, {"error": "[server].state_dir in the file differs from the running server's: restart the server first"})
            if plan["guarded"] and body.get("confirm") != plan["digest"]:
                return self.send_json(409, {"error": "this changes guarded settings: check them and send the save again with the digest",
                                            "guarded": plan["guarded"], "digest": plan["digest"]})
            try:
                settings.write(plan["state_dir"], body["overlay"])
            except (credentials.CredentialsError, OSError) as err:
                return self.send_json(500, {"error": str(err)})
        paths = [".".join(c["path"]) for c in plan["changes"]]
        self.log_message("settings saved: %s", ", ".join(paths) or "no change")
        if server.runner is not None:
            server.runner.store.event("settings_changed", {"what": "settings", "paths": paths})
        return self.send_json(200, {"saved": True, "changed": paths, "restart_pending": plan["new_merged"] != server.running,
                                    "selftest_needed": not selftest.marker_current(plan["config"])})

    def restart(self):
        """POST /api/restart: re-exec the server with the saved overlay, when nothing is running (workflow.md 5C.2)."""
        server = self.server
        why = server.restart_blocker()
        if why:
            return self.send_json(409, {"error": why})
        if server.runner is not None and not server.runner.begin_restart():
            return self.send_json(409, {"error": "a run is active or being set up: wait for it or stop it"})
        with server.settings_lock:
            if server.runner is not None:
                orphan = self.orphaned_runs()
                if orphan:
                    server.runner.restarting = False
                    return self.send_json(409, {"error": orphan})
            server.restarting = True
        server.restart_requested = True
        self.send_json(200, {"restarting": True, "started": server.started})
        threading.Thread(target=server.shutdown, daemon=True).start()

    def orphaned_runs(self):
        """Why a restart would strand a waiting run: its project or pipeline is gone from the saved config. None when all are there."""
        try:
            saved = config_module.load(self.server.config_path)
        except config_module.ConfigError as err:
            return f"the saved config is not valid: {err}"
        projects = {p.id: p for p in saved.projects}
        for run in self.server.runner.store.runs(active_only=True):
            project = projects.get(run["project"])
            kind = (json.loads(run["task_snapshot"]).get("kind") or project.default_kind) if project else None
            if project is None or kind not in saved.pipelines:
                return f"run {run['id'][:8]} waits for an answer, but its project or pipeline is not in the saved config: answer or stop it first"
        return None

    def show_setup(self):
        """GET /api/setup: the shipped tracker adapters, what the server lacks and the draft (workflow.md 5C.3)."""
        server = self.server
        config = server.collector.config
        draft = {}
        if server.setup:
            try:
                draft = setup_module.read_draft(config.server.state_dir)
            except config_module.ConfigError as err:        # shown, and the page offers to discard it
                server.draft_error = str(err)
        return self.send_json(200, {"setup": server.setup, "missing": setup_module.missing(config), "adapters": setup_module.shipped(),
                                    "trackers": sorted(config.trackers), "draft": draft,
                                    "agents": setup_module.found_agents() if server.setup else [], "draft_error": server.draft_error})

    def scheduler_post(self):
        """POST /api/scheduler {paused}: Pause or Resume (workflow.md 5D.3). The page's only: no MCP tool maps to it."""
        server = self.server
        if server.scheduler is None:
            return self.send_json(404, {"error": "no scheduler: runs are not configured"})
        body, error = self.read_json_body()
        if error:
            return self.send_json(error[0], {"error": error[1]})
        if not isinstance(body, dict) or not isinstance(body.get("paused"), bool):
            return self.send_json(400, {"error": "body must be {paused: true or false}"})
        if server.restarting:
            return self.send_json(409, {"error": "the server is restarting"})
        server.scheduler.set_paused(body["paused"], "paused by you" if body["paused"] else "")
        self.log_message("scheduler %s", "paused" if body["paused"] else "resumed")
        return self.send_json(200, server.scheduler.view())

    def show_checks(self):
        """GET /api/setup/checks: the checks of `doctor` (one function, doctor.results), what each action would run, and the plugins
        that are installed. Runs the tools' own status commands, so it can take a while."""
        server = self.server
        config = server.collector.config
        error = "not set up yet: finish the setup and restart" if server.setup else None
        scratch = "hooks=1" in (self.path.partition("?")[2].split("&"))          # the hooks run in a scratch repository only when asked
        rows = list(doctor.results(config, error, scratch_hooks=scratch))
        plans = []
        for project in config.projects:
            try:
                plans.append(preflight.plan(config, project.id))
            except config_module.ConfigError as err:
                plans.append({"project": project.id, "refused": str(err)})
        guard = config.agents["claude"].guard_plugin if "claude" in config.agents else None
        return self.send_json(200, {"checks": rows, "hooks": plans, "plugins": preflight.installed_plugins(config), "guard_plugin": guard,
                                    "guard_install": f"{config.agents['claude'].command} plugin install {guard}" if guard else None})

    def preflight_post(self, what, body):
        """POST /api/setup/hooks {project, confirm?} and /selftest: the actions of the checks. Each is the owner's click."""
        server = self.server
        config = server.collector.config
        if what == "hooks":
            if not isinstance(body.get("project"), str):
                return self.send_json(400, {"error": "body must be {project, confirm?}"})
            try:
                what_it_does = preflight.plan(config, body["project"])
                if body.get("confirm") != what_it_does["directory"]:          # the first answer is what would run; the second confirms it
                    return self.send_json(200, {"plan": what_it_does, "confirmed": False})
                done = preflight.apply(config, body["project"])
            except config_module.ConfigError as err:
                return self.send_json(409 if "already set" in str(err) else 400, {"error": str(err)})
            except (OSError, subprocess.SubprocessError) as err:
                return self.send_json(500, {"error": str(err)})
            self.log_message("hooks set for %s", body["project"])
            return self.send_json(200, {"plan": done, "confirmed": True})
        if server.setup:
            return self.send_json(409, {"error": "finish the setup and restart first: the selftest needs the agent's roles and the pipelines"})
        if server.runner is not None and server.runner.active:
            return self.send_json(409, {"error": "a run is active or being set up: wait for it or stop it"})
        if not server.selftest_job.start(config):
            return self.send_json(409, {"error": "a selftest is already running"})
        self.log_message("selftest started from the page")
        return self.send_json(202, server.selftest_job.status())

    def setup_post(self, path):
        """POST /api/setup/<step>: tracker {adapter, arguments?}, projects {tracker}, states {tracker, project}, agent {name},
        project {id, repo, tracker, tracker_project, ...}, defaults, finish {confirm?}. Only in setup mode (workflow.md 5C.3)."""
        server = self.server
        what = path.rsplit("/", 1)[1]
        if what in ("hooks", "selftest"):            # the checks' actions work in both modes
            body, error = self.read_json_body() if self.headers.get("Content-Length") else ({}, None)
            if error:
                return self.send_json(error[0], {"error": error[1]})
            return self.preflight_post(what, body) if isinstance(body, dict) else self.send_json(400, {"error": "body must be an object"})
        if not server.setup:
            return self.send_json(409, {"error": "the server is set up: change settings under Settings"})
        if what not in ("tracker", "projects", "states", "agent", "project", "defaults", "finish", "discard"):
            return self.send_error(404)
        if what == "discard":            # the draft cannot be used: delete it and start the steps again
            with server.settings_lock:
                setup_module.discard_draft(server.collector.config.server.state_dir)
                server.draft_error = None
                server.refresh_setup()
            return self.send_json(200, {"discarded": True})
        body, error = self.read_json_body() if what not in ("defaults", "finish") or self.headers.get("Content-Length") else ({}, None)
        if error:
            return self.send_json(error[0], {"error": error[1]})
        if not isinstance(body, dict):
            return self.send_json(400, {"error": "body must be an object"})
        config = server.collector.config
        if what in ("projects", "states"):
            command = config.trackers.get(body.get("tracker")) if isinstance(body.get("tracker"), str) else None
            if command is None:
                return self.send_json(404, {"error": f"unknown tracker {body.get('tracker')!r}: add it first"})
            try:
                if what == "projects":
                    return self.send_json(200, {"ok": True, "projects": setup_module.projects_of(command)})
                if not isinstance(body.get("project"), str) or not body["project"]:
                    return self.send_json(400, {"error": "body must be {tracker, project}"})
                return self.send_json(200, {"ok": True, "states": [asdict(s) for s in tracker.list_states(command, body["project"])]})
            except (tracker.TrackerError, OSError) as err:
                return self.send_json(200, {"ok": False, "error": str(err)})
        state_dir = config.server.state_dir
        if what == "finish":
            return self.setup_finish(body)
        with server.settings_lock:
            try:
                if what == "tracker":
                    if not isinstance(body.get("adapter"), str):
                        return self.send_json(400, {"error": "body must be {adapter, arguments?}"})
                    setup_module.add_tracker(state_dir, server.running, body["adapter"], body.get("arguments"))
                elif what == "agent":
                    if not isinstance(body.get("name"), str):
                        return self.send_json(400, {"error": "body must be {name}"})
                    setup_module.add_agent(state_dir, server.running, body["name"])
                elif what == "project":
                    setup_module.add_project(state_dir, server.running, body)
                else:
                    setup_module.add_defaults(state_dir, server.running)
                server.refresh_setup()
            except config_module.ConfigError as err:
                return self.send_json(400, {"error": str(err)})
            except (credentials.CredentialsError, OSError) as err:
                return self.send_json(500, {"error": str(err)})
        self.log_message("setup: %s", what)
        config = server.collector.config
        return self.send_json(200, {"step": what, "missing": setup_module.missing(config),
                                    "declared": credentials.listing(config)["credentials"]})

    def setup_finish(self, body):
        """POST /api/setup/finish {confirm?}: the draft becomes the settings overlay through the 5C.2 plan. The standard pipelines and
        every command and path are guarded values, so the first answer is a 409 listing them with a digest to send back."""
        server = self.server
        state_dir = server.collector.config.server.state_dir
        if server.config_path is None:
            return self.send_json(409, {"error": "the server was not started from a config file"})
        with server.settings_lock:
            if server.restarting:
                return self.send_json(409, {"error": "the server is restarting"})
            try:
                new_overlay, plan = setup_module.finish_plan(server.config_path, state_dir)
            except config_module.ConfigError as err:
                return self.send_json(400, {"error": str(err), "missing": setup_module.missing(server.collector.config)})
            if plan["state_dir"] != state_dir:
                return self.send_json(409, {"error": "[server].state_dir in the file differs from the running server's: restart the server first"})
            if plan["guarded"] and body.get("confirm") != plan["digest"]:
                return self.send_json(409, {"error": "this sets guarded settings: check them and send Finish again with the digest",
                                            "guarded": plan["guarded"], "digest": plan["digest"]})
            try:
                setup_module.finish(state_dir, new_overlay)
            except (credentials.CredentialsError, OSError) as err:
                return self.send_json(500, {"error": str(err)})
        self.log_message("setup: finished, %d settings", len(plan["changes"]))
        return self.send_json(200, {"saved": True, "restart_possible": server.restart_blocker() is None,
                                    "selftest_needed": not selftest.marker_current(plan["config"])})

    def set_credential(self):
        """POST /api/credentials {name, value}: store one declared value. The body is never logged."""
        body, error = self.read_json_body()
        if error:
            return self.send_json(error[0], {"error": error[1]})
        if not isinstance(body, dict) or not isinstance(body.get("name"), str) or "value" not in body:
            return self.send_json(400, {"error": "body must be {name, value}"})
        try:
            problem = credentials.set_value(self.server.collector.config, body["name"], body["value"])
        except ValueError as err:
            return self.send_json(400, {"error": f"not a usable value: {type(err).__name__}"})
        except (credentials.CredentialsError, OSError) as err:
            return self.send_json(500, {"error": str(err)})
        if problem:
            return self.send_json(400, {"error": problem})
        self.settings_event("set", body["name"])
        return self.send_json(200, {"name": body["name"], "stored": True})

    def clear_credential(self, name):
        try:
            problem = credentials.clear_value(self.server.collector.config, name)
        except (credentials.CredentialsError, OSError) as err:
            return self.send_json(500, {"error": str(err)})
        if problem:
            return self.send_json(404, {"error": problem})
        self.settings_event("clear", name)
        return self.send_json(200, {"name": name, "stored": False})

    def check_credentials(self):
        """POST /api/credentials/check {tracker, project?}: the adapter's `states` for a project of that tracker."""
        body, error = self.read_json_body()
        if error:
            return self.send_json(error[0], {"error": error[1]})
        if not isinstance(body, dict) or not isinstance(body.get("tracker"), str) or not isinstance(body.get("project", ""), str):
            return self.send_json(400, {"error": "body must be {tracker, project?}, strings"})
        config = self.server.collector.config
        if body["tracker"] not in config.trackers:
            return self.send_json(404, {"error": f"unknown tracker {body['tracker']!r}"})
        project = next((p for p in config.projects if p.tracker == body["tracker"] and body.get("project", p.id) in (p.id, "")), None)
        if project is None:
            return self.send_json(400, {"error": "no project uses this tracker: add one to the config"})
        try:
            states = tracker.list_states(config.trackers[project.tracker], project.tracker_project)
        except (tracker.TrackerError, OSError) as err:
            return self.send_json(200, {"ok": False, "project": project.id, "error": str(err)})
        return self.send_json(200, {"ok": True, "project": project.id, "states": len(states)})

    MAX_FIELD = 200            # a project id or task ref in a proposal
    MAX_ANSWER = 4000          # the page's own limit for an answer

    @staticmethod
    def plain(text, limit=None, keep_newlines=False):
        """Text for a line the owner reads and confirms: no control characters, so nothing in it can be hidden or rewritten."""
        out = "".join(c if c.isprintable() or (keep_newlines and c == "\n") else " " for c in text)
        return out if limit is None or len(out) <= limit else out[:limit] + "..."

    def open_task(self, project, ref):
        """The open task of the collector's last read, or None."""
        tasks = self.server.collector.snapshot()[1]["tasks"].get(project)
        return next((t for t in tasks if t["ref"] == ref), None) if isinstance(tasks, list) else None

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

    def check_session(self, session_id):
        if self.session(lambda s: s.get("id") == session_id) is None:
            return 404, f"no background session {session_id!r}"
        return None, None

    def stop_session(self, session_id):
        """POST /api/sessions/<id>/stop: `claude stop <id>` for a background session in the current list."""
        code, message = self.check_session(session_id)
        if code:
            return code, {"error": message}
        try:
            claude.stop_session(session_id, self.server.collector.config.agents["claude"].command)
        except claude.ClaudeError as err:
            self.log_message("session %s stop: %s", session_id, err)
            return 502, {"error": str(err)}
        self.log_message("session %s stopped", session_id)
        return 200, {"id": session_id, "stopped": True}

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

    def task_detail(self, project_id, ref, fresh=False):
        """GET /api/tasks/<project>/<ref>: the tracker's `fetch` for one task (brief and criteria included)."""
        config = self.server.collector.config
        project = next((p for p in config.projects if p.id == project_id), None)
        if project is None:
            return self.send_json(404, {"error": f"unknown project {project_id!r}"})
        if fresh:
            self.server.task_views.drop(project_id, ref)       # the drawer's Reload asks for a new read
        try:
            task = self.server.task_views.task(project, ref)
        except tracker.TrackerError as err:
            self.log_message("task %s/%s: %s", project_id, ref, err)
            return self.send_json(502, {"error": str(err)})
        runner = self.server.runner
        if isinstance(task, dict):     # the approval is Switchyard's, so it is read now, not from the 30 s cache
            row = runner.approvals.row(project_id, ref) if runner is not None else None
            task = dict(task, ready=tracker.ready(task.get("plan_approved"), task.get("category"), row),
                        approval={k: row[k] for k in ("state", "by", "mirror", "run_id", "rule", "tries")} if row else None)
        return self.send_json(200, task)

    def closed_tasks(self, project_id):
        """GET /api/closed/<project>: the newest CLOSED_LIMIT completed or cancelled tasks (workflow.md 5B.4). Read on
        demand when the page's Closed fold opens, never by the collector."""
        project = next((p for p in self.server.collector.config.projects if p.id == project_id), None)
        if project is None:
            return self.send_json(404, {"error": f"unknown project {project_id!r}"})
        try:
            tasks, _ = tracker.list_tasks(self.server.collector.config.trackers[project.tracker], project.tracker_project,
                                          CLOSED_CATEGORIES, limit=CLOSED_LIMIT)
        except tracker.TrackerError as err:
            self.log_message("closed %s: %s", project_id, err)
            return self.send_json(502, {"error": str(err)})
        return self.send_json(200, {"tasks": [asdict(t) for t in tasks]})

    def task_view(self, project_id, ref):
        """GET /api/tasks/<project>/<ref>/view: the task, its children, and its open PRs and sessions (workflow.md 5A)."""
        try:
            return self.send_json(200, self.server.task_views.view(project_id, ref))
        except taskview.UnknownProject:
            return self.send_json(404, {"error": f"unknown project {project_id!r}"})
        except tracker.TrackerError as err:
            self.log_message("task view %s/%s: %s", project_id, ref, err)
            return self.send_json(502, {"error": str(err)})

    def session_logs(self, session_id):
        """GET /api/sessions/<id>/logs: `claude logs <id>` for a background session in the current list only,
        so no other value reaches the CLI's argv."""
        if self.session(lambda s: s.get("id") == session_id) is None:
            return self.send_json(404, {"error": f"no background session {session_id!r}"})
        try:
            text = claude.session_logs(session_id, self.server.collector.config.agents["claude"].command)
        except claude.ClaudeError as err:
            self.log_message("session %s logs: %s", session_id, err)
            return self.send_json(502, {"error": str(err)})
        return self.send_json(200, {"id": session_id, "text": text})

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
