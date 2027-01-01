"""HTTP server: static page, JSON state, server-sent events. Design: docs/designs/switchyard.md section 9.

Binds 127.0.0.1 only, or every interface while [server] local_network is on. Every /api/ request needs the token header,
except the login code exchange, which gives it, and the terminal WebSocket, which takes the token as its first message
(workflow.md section 4.2); every request needs a Host of 127.0.0.1:<port>, localhost:<port> or the host of [server]
public_origin, or with local_network a local address (web/lan.py), and then a client on the local network too; a POST or
WebSocket upgrade whose Origin is present must be this server's own (section 9.2).
Every response is logged: send_response calls log_request, which writes through `core.logs` (source web).
"""
import copy
import dataclasses
import hmac
import io
import ipaddress
import json
import os
import re
import secrets
import signal
import socket
import sys
import threading
import time
import traceback
import urllib.parse
from collections.abc import Callable
from http import HTTPStatus
from http.server import ThreadingHTTPServer
from typing import Any

from ..configuration import config as config_module
from ..core import credentials, endpoint, logs
from . import lan, layout, taskview
from .reader import RequestReader
from ..configuration import settings
from ..agents import assistant, term
from ..cli import preflight
from ..configuration import setup as setup_module
from ..runs import records
from ..runs.approvals import ApprovalError
from ..runs.pending import Pending
from ..runs.proposals import ProposalError
from ..runs.taskwrites import TaskWriteError, TaskWrites
from ..runs.runner import Runner
from ..runs.scheduler import Scheduler
from .routes.assistants import AssistantRoutes
from .routes.events import EventRoutes
from .routes.grants import GrantRoutes
from .routes.login import LoginRoutes
from .routes.permitted import PermittedRoutes
from .routes.prs import PullRequestRoutes
from .routes.runs import RunRoutes
from .routes.sessions import SessionRoutes
from .routes.settings import SettingsRoutes
from .routes.tasks import TaskRoutes
from ..runs.store import Store
from . import router
from ..core.paths import STATIC_DIR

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
MAX_BODY = 262144          # 20,000 characters of a send-back or a design change, 12 bytes each at most in JSON's escapes, and room for the rest
REQUEST_WAIT_S = 30        # for the request line with the headers, and again for a body
RESPONSE_WAIT_S = 30       # for a client to take a response
RELISTEN_WAIT_S = 10       # for the serve thread to open the listening socket again
RELISTEN_RETRY_S = 2       # between tries while neither the new address nor the old one can be opened
IDLE_POLL_S = 0.5          # how often a restart or a saved setting that waits for a run looks again
LOG = logs.logger("web")


def load_static():
    out = {}
    for path, (name, content_type) in STATIC_ROUTES.items():
        with open(os.path.join(STATIC_DIR, name), "rb") as f:
            out[path] = (f.read(), content_type)
    with open(os.path.join(STATIC_DIR, "term.html"), "rb") as f:
        out["term"] = (f.read(), "text/html; charset=utf-8")
    return out


class Handler(AssistantRoutes, PermittedRoutes, EventRoutes, GrantRoutes, LoginRoutes, PullRequestRoutes, RunRoutes, SessionRoutes,
              SettingsRoutes, TaskRoutes):
    server_version = "switchyard"
    replayed: dict | None = None       # while `perform` runs a confirmed card's handler: the body it reads instead of the request's
    answered: list | None = None       # and where its answer goes instead of to the client
    after_answer: Callable[[], None] | None = None     # what that handler leaves to do once the answer is sent (a restart)
    query = {}                 # the request's parsed query string, set by `dispatch` before a handler runs (a `RouteBase` attribute)
    sys_version = ""
    reader: RequestReader      # what `rfile` reads through, set by `setup`
    caller: assistant.Assistant | None = None    # the assistant whose session key the request carries, set by `dispatch`
    actor = "owner"            # "assistant" while `act` runs a route's handler without a card

    def setup(self):
        super().setup()
        self.rfile.close()                              # replaced by one whose reads have a deadline
        self.reader = RequestReader(self.connection)
        self.rfile = io.BufferedReader(self.reader)

    def handle_one_request(self):
        self.reader.expect(REQUEST_WAIT_S)              # a TimeoutError is caught, logged and ends the connection there
        super().handle_one_request()

    def parse_request(self):
        parsed = super().parse_request()
        self.reader.done()                              # the event stream and the terminal stay open from here on
        return parsed

    def log_message(self, format, *args):
        """The standard library's lines and the routes' own, in Switchyard's format; its default writes to stderr itself."""
        LOG.info(format % args)

    def log_request(self, code="-", size="-"):
        """One line per response: WARN for a status of 400 or more (a refused token or Host included; no event, observability.md A77)."""
        if isinstance(code, HTTPStatus):
            code = code.value
        write = LOG.warn if isinstance(code, int) and code >= 400 else LOG.info
        write(f'"{self.requestline}" {code} {size}')

    def log_error(self, format, *args):
        """`send_error` calls this and then logs the same reply through `log_request`, so its line is left out; the rest is a time-out."""
        if not format.startswith("code %d"):
            LOG.warn(format % args)

    def send_fixed_headers(self, content_type, csp=CSP):
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", csp)

    def send_body(self, code, body, content_type, csp=CSP):
        # sendall's timeout is for all of its data, not for each part (Python `socket.sendall`): a client that does not read is
        # let go, with a TimeoutError that `handle_one_request` catches and logs. The event stream does not come through here.
        self.connection.settimeout(RESPONSE_WAIT_S)
        self.send_response(code)
        self.send_fixed_headers(content_type, csp)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, code, value):
        if self.answered is not None:
            return self.answered.append((code, value))
        self.send_body(code, json.dumps(value).encode(), "application/json")

    def own_origins(self):
        """The origins this server answers as: the two loopback ones, and [server] public_origin when it is set (S§9.2)."""
        port = self.server.server_address[1]
        public = self.server.collector.config.server.public_origin
        return (f"http://127.0.0.1:{port}", f"http://localhost:{port}", *([public] if public else []))

    def own_host(self):
        """The request's Host is that of one of `own_origins`."""
        return self.headers.get("Host") in [origin.partition("://")[2] for origin in self.own_origins()]

    def lan_host(self):
        """The request's Host is a local network address of this computer, and [server] local_network is on."""
        return self.server.lan_names is not None and lan.accepts(self.headers.get("Host"), self.server.lan_names)

    def host_ok(self):
        return self.own_host() or self.lan_host()

    def token_ok(self):
        given = self.headers.get(TOKEN_HEADER, "")
        return hmac.compare_digest(given.encode(), self.server.token.encode())

    def origin_ok(self):
        origin = self.headers.get("Origin")
        if origin is None or (self.own_host() and origin in self.own_origins()):
            return True
        return self.lan_host() and origin == f"http://{self.headers.get('Host')}"       # a local address: that same one only

    def from_mcp(self):
        """The request came through `switchyard mcp` (and so possibly from a model). The route table says what that may do."""
        return self.headers.get("X-Switchyard-Origin") == "mcp"

    def key_holder(self, key):
        """The assistant that holds this session key, or None."""
        try:
            return assistant.by_key(self.server.collector.config.server.state_dir, key)
        except assistant.AssistantFileError as err:
            LOG.error(f"an assistant's key was not checked: {err}")
            return None

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def dispatch(self, method):
        """The Host check, then the route table (router.py): the token or an assistant's key, the route's own gate, its handler with the
        path's segments. A key reaches what a model reaches over MCP with the token, and nothing else (assistant.md 8.3)."""
        if not self.host_ok():
            return self.send_error(403, "Host not allowed")
        path, _, query = self.path.partition("?")
        if method == "GET":
            if path in STATIC_ROUTES:
                body, content_type = self.server.static[path]
                return self.send_body(200, body, content_type)
            if TERM_PAGE.fullmatch(path):
                body, content_type = self.server.static["term"]
                return self.send_body(200, body, content_type, TERM_CSP)
            if not path.startswith("/api/"):
                return self.send_error(404)
        found, segments = router.find(method, path)
        key = self.headers.get(endpoint.KEY_HEADER)
        self.caller = None
        if key is not None:
            self.caller = self.key_holder(key)
            if self.caller is None:
                return self.send_error(401, "This assistant's session key is not valid any more")
        elif (found is None or found.token) and not self.token_ok():
            return self.send_error(401, "Missing or wrong token")
        if found is None:
            return self.send_error(404)
        words = [urllib.parse.unquote(segment) for segment in segments]
        proposal, args = found.proposal(words)
        # `token` False: the terminal and the login, which authenticate by other means and are never a model's
        if key is not None and (not self.from_mcp() or not found.token or (found.only is not None and proposal is None)):
            return self.send_json(403, {"error": found.only or "an assistant's session key is for its switchyard tools only"})
        if found.only is not None and not self.origin_ok():
            return self.send_json(403, {"error": "Origin not allowed" if proposal else found.only})
        if found.only is not None and self.from_mcp() and proposal is None:
            return self.send_json(403, {"error": found.only})
        if found.origin and not self.origin_ok():
            return self.send_json(403, {"error": "Origin not allowed"})
        self.query = urllib.parse.parse_qs(query)
        if proposal is not None and self.from_mcp():      # a model's proposal: a card, unless its assistant is permitted the action
            return self.act_or_propose(found, words, proposal, path, args)
        return getattr(self, found.handler)(*words)

    def perform(self, route, words, body):
        """A confirmed card: the route's handler, as for the page's own request with this body. (status, answer)."""
        self.replayed, self.answered = body, []
        try:
            getattr(self, route.handler)(*words)
            return self.answered[-1]
        finally:
            self.replayed = self.answered = None

    def show_layout(self):
        return self.send_json(200, {"layout": layout.load(self.server.collector.config.server.state_dir)})

    def reset_layout(self):
        """POST /api/layout/reset returns the page's layout to the default."""
        return self.send_json(200, {"layout": layout.reset(self.server.collector.config.server.state_dir)})

    def save_layout(self):
        """POST /api/layout {layout} saves the page's layout (400 naming what is wrong, nothing stored)."""
        state_dir = self.server.collector.config.server.state_dir
        body, error = self.read_json_body()
        if error:
            return self.send_json(error[0], {"error": error[1]})
        try:
            return self.send_json(200, {"layout": layout.save(state_dir, body.get("layout") if isinstance(body, dict) else None)})
        except ValueError as err:
            return self.send_json(400, {"error": str(err)})
        except OSError as err:
            return self.send_json(500, {"error": f"the layout could not be stored: {err}"})

    def show_state(self):
        _, state = self.server.collector.state()
        return self.send_json(200, state)

    def read_json_body(self, limit=MAX_BODY):
        if self.replayed is not None:
            return self.replayed, None
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return None, (411, "Content-Length required")
        if not 0 < length <= limit:
            return None, (413, f"body must be 1 to {limit} bytes")
        self.reader.expect(REQUEST_WAIT_S)
        try:
            return json.loads(self.rfile.read(length)), None
        except TimeoutError:
            return None, (408, "the body did not arrive in time")
        except (ValueError, RecursionError):          # RecursionError: nested deeper than the parser goes
            return None, (400, "body is not JSON")
        finally:
            self.reader.done()

    def owner_body(self):
        """The runner and the JSON object body of one of the owner's own decisions (workflow.md 5F.1): the page's request, or a model's
        proposal that the owner confirmed, and no agent that Switchyard runs gets to approve work. Or None, with the refusal already sent."""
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
        return runner, body

    def run_reviewed(self, run_id):
        """POST /api/runs/<id>/reviewed."""
        asked = self.owner_body()
        if asked is None:
            return
        out = asked[0].mark_reviewed(run_id)
        return self.send_json(out.pop("code", 200), out)

    def run_try_now(self, run_id):
        """POST /api/runs/<id>/try_now: end the wait for a usage limit (usage-limit.md U4)."""
        asked = self.owner_body()
        if asked is None:
            return
        out = asked[0].try_now(run_id)
        self.log_message("run %s try now: %s", run_id[:8], out.get("error") or "ok")
        return self.send_json(out.pop("code", 200), out)

    def task_decision(self, project, ref, what):
        """POST /api/tasks/<project>/<ref>/approve {run?}, /withdraw and /done."""
        asked = self.owner_body()
        if asked is None:
            return
        runner, body = asked
        if len(ref) > self.MAX_FIELD or not ref.isprintable():
            return self.send_json(400, {"error": "task_ref is a short printable string"})
        if what == "done":
            out = runner.mark_done(project, ref, by=self.actor)
            self.log_message("task %s/%s mark done: %s", project, ref, out.get("error") or "done")
            return self.send_json(out.pop("code", 200), out)
        run = body.get("run", False)
        if not isinstance(run, bool):
            return self.send_json(400, {"error": "run must be true or false"})
        digest = body.get("digest")          # a confirmed card's: the text it showed (assistant.md 3.5); the page sends none
        if digest is not None and not isinstance(digest, str):
            return self.send_json(400, {"error": "digest must be a string"})
        try:
            out = (runner.approvals.approve(project, ref, by=self.actor, digest=digest) if what == "approve"
                   else runner.approvals.withdraw(project, ref, by=self.actor))
        except ApprovalError as err:
            return self.send_json(err.status, {"error": str(err)})
        self.log_message("task %s/%s %s: %s", project, ref, what, "mirrored" if out["mirrored"] else f"not yet mirrored: {out['mirror_error']}")
        if run and what == "approve":
            out["run"] = runner.dispatch(project, ref)      # every gate is checked, as for a Run click; the approval stands either way
        return self.send_json(200, out)

    def task_create(self, project):
        """POST /api/tasks/<project> {title, brief, criteria?, kind?}: a model's new task, confirmed or permitted (assistant.md 3.5)."""
        return self.write_task("create", project)

    def task_write(self, project, ref, what):
        """POST /api/tasks/<project>/<ref>/update {title?, brief?, criteria?} and /comment {text}."""
        return self.write_task(what, project, ref)

    def write_task(self, what, project, ref=None):
        asked = self.owner_body()
        if asked is None:
            return
        runner, body = asked
        if ref is not None and (len(ref) > self.MAX_FIELD or not ref.isprintable()):
            return self.send_json(400, {"error": "task_ref is a short printable string"})
        writes = TaskWrites(runner.approvals)
        try:
            if what == "create":
                out = writes.create(project, body, by=self.actor)
            elif what == "update":
                out = writes.update(project, ref, body, by=self.actor)
            else:
                out = writes.comment(project, ref, body, by=self.actor)
        except TaskWriteError as err:
            self.log_message("task %s/%s %s: %s", project, ref or "(new)", what, err.message)
            return self.send_json(err.code, {"error": err.message})
        self.server.task_views.drop(project, out["ref"])
        self.log_message("task %s/%s %s: done", project, out["ref"], what)
        return self.send_json(200, out)

    def proposal_decision(self, proposal_id, what):
        """POST /api/proposals/<id>/approve {run?, edits?} and /dismiss (workflow.md 5F.2): the owner's decision on a run's proposal."""
        asked = self.owner_body()
        if asked is None:
            return
        runner, body = asked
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
        """Why the usage gate refuses a Claude session now, or None. A usage-limit refusal the runner still waits out refuses (usage-limit.md U3);
        for the ceilings, readings older than max_age_s count as unknown (D11)."""
        runner = self.server.runner
        refusal = runner.limit_refusal("claude") if runner is not None else None
        if refusal:
            return refusal
        usage = self.server.collector.config.usage
        _, state = self.server.collector.snapshot()
        fresh = [r for r in state["usage"] if r["agent"] == "claude" and time.time() - r["observed_at"] <= usage.max_age_s]
        if runner is not None:
            fresh = runner.without_set_aside("claude", fresh)
        for r in fresh:
            if r["used_pct"] >= usage.ceiling_pct[r["window"]]:
                return f"claude {r['window']} usage {r['used_pct']:g}% is at or over the ceiling {usage.ceiling_pct[r['window']]:g}%"
        return None


    MAX_FIELD = 200            # a project id or task ref in a proposal
    MAX_ANSWER = 4000          # the page's own limit for an answer
    MAX_FINDINGS = 20000       # the text of a send-back (docs/designs/send-back.md section 5)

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
    stop_requested = False         # set by SIGTERM, acted on by the serve loop

    def server_bind(self):
        endpoint.dual_stack(self.socket)
        super().server_bind()

    def process_request(self, request, client_address):
        self.connections.add(request)
        super().process_request(request, client_address)

    def shutdown_request(self, request):
        self.connections.discard(request)
        super().shutdown_request(request)

    def serve_forever(self, poll_interval=0.5):
        """As the standard one, but a `shutdown` that `relisten` asked for opens the listening socket again and serves on."""
        while True:
            self.serving = True
            try:
                super().serve_forever(poll_interval)
            finally:
                self.serving = False
            local, self.relisten_to = self.relisten_to, None
            if local is None:
                return
            try:
                if not self.listen(local):
                    return
                self.serving = True        # before `relistened`: a caller that sees it done has to go through `shutdown`
            finally:
                self.relistened.set()

    def relisten(self, local, keep=None):
        """Listen on every interface (`local`) or on the loopback address only, on the same port; True when it does. Not for the thread
        that serves. Turned off, the connections from other devices are closed, but `keep`, which is being answered."""
        if not self.relistened.is_set():        # the serve thread still tries to open the port for an earlier call: the socket is its alone
            LOG.warn("the server still tries to open its port for an earlier change of Local network: this one is not made")
            return False
        if not self.serving:
            self.listen(local)
        else:
            self.relistened.clear()
            self.relisten_to = local
            self.shutdown()
            self.relistened.wait(RELISTEN_WAIT_S)
        ok = (self.lan_names is not None) == local
        if ok and not local:
            self.drop_remote(keep)
        return ok

    def listen(self, local):
        """Close the listening socket and open it for `local`; when that cannot be done, the one it was, again, tried until it opens: the
        server does not go away over a port that another program took. True when it listens; False when it is to restart or close first."""
        was = self.lan_names is not None
        port = self.server_address[1]
        self.socket.close()
        try:
            self.open_socket(local, port)
        except OSError as err:
            LOG.error(f"the server cannot listen on {endpoint.listens_on(local, port)}: {err}")
        else:
            LOG.info(f"switchyard listening on {endpoint.listens_on(local, port)}")
            return True
        while True:
            try:
                self.open_socket(was, port)
                return True
            except OSError as err:
                LOG.error(f"the server cannot listen on {endpoint.listens_on(was, port)} again: {err}: tried again in {RELISTEN_RETRY_S} s")
            if self.restart_requested or self.closing.wait(RELISTEN_RETRY_S):
                LOG.warn("the server stops listening: it restarts or closes")
                return False
            self.service_actions()                  # SIGTERM is acted on here too

    def open_socket(self, local, port):
        self.address_family, address = endpoint.listen_address(local)
        self.server_address = (address, port)
        before, self.lan_names = self.lan_names, lan.names(socket.gethostname()) if local else None       # before the first accept
        self.socket = socket.socket(self.address_family, self.socket_type)
        try:
            self.server_bind()
            self.server_activate()
        except OSError:
            self.socket.close()
            self.lan_names = before
            raise

    def drop_remote(self, keep):
        for connection in list(self.connections):
            if connection is keep:
                continue
            try:
                address = ipaddress.ip_address(connection.getpeername()[0].partition("%")[0])
                if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
                    address = address.ipv4_mapped
                if not address.is_loopback:
                    connection.shutdown(socket.SHUT_RDWR)
            except (OSError, ValueError) as err:          # it ended meanwhile
                LOG.info(f"a connection was not closed: {err}")

    def verify_request(self, request, client_address):
        """With [server] local_network the client is on the local network, whatever `Host` it would send; without it the bind sees
        to that. Asked before a thread starts: any other client is closed unread."""
        if self.lan_names is None or (isinstance(request, socket.socket)
                                      and lan.accepts_peer(client_address[0], request.getsockname()[0])):
            return True
        LOG.warn("connection refused: the client's address is not on the local network")
        return False

    def request_stop(self, *_signal):
        """The SIGTERM handler. It only sets a flag: a handler runs between any two bytecodes of the main thread, also inside
        a finalizer or a weakref callback, where Python ignores an exception and the stop would be lost."""
        self.stop_requested = True

    def service_actions(self):
        if self.stop_requested:
            raise KeyboardInterrupt

    def record(self, kind, data):
        """An event for the audit trail when there is a store (runs are configured), else nothing."""
        if self.runner is not None:
            self.runner.store.event(kind, data)

    def handle_error(self, request, client_address):
        """The type of the failure only: a traceback can carry request text, and a settings request carries a secret."""
        kind, _, tb = sys.exc_info()
        where = traceback.extract_tb(tb)[-1] if tb else None      # file and line only, never the source text or the message
        name = kind.__name__ if kind else "unknown"
        place = f"at {os.path.basename(where.filename)}:{where.lineno}" if where else "at an unknown place"
        # A client that went away is no failure of Switchyard: the line only (observability.md A85).
        if self.runner is not None and not (kind and issubclass(kind, ConnectionError)):
            self.runner.store.failure("background_error", {"where": "request", "error_type": name, "error": place}, throttle=True)      # writes the ERROR line itself
        else:
            LOG.error(f"request error: {name} {place}")

    def restart_blocker(self):
        """Why the server cannot restart itself now, or None."""
        if self.config_path is None:
            return "the server was not started from a config file"
        if self.collector.config.server.port == 0:
            return "the port is 0 (any free port): a new process would get another one"
        if self.restarting:
            return "already restarting"
        if self.runner is not None and self.runner.busy():
            return self.busy_reason()
        return None

    def restart_refusal(self):
        """Why a restart asked for now would be refused, as the page and the model are told: `restart_blocker`, else a waiting run it would
        strand. None when it would be made."""
        why = self.restart_blocker()
        if why or self.runner is None:
            return why
        try:
            return self.orphaned_runs()
        except Exception as err:          # as the restart itself does: whatever the check raises, no restart
            self.runner.store.failure("background_error", {"where": "restart check", "error_type": type(err).__name__, "error": str(err)}, throttle=True)
            return f"the check of the waiting runs failed: {type(err).__name__}: {err}"

    def busy_reason(self):
        """The blocker that passes by itself: the one a restart can wait out (`restart_when_idle`)."""
        enabled = self.scheduler is not None and self.scheduler.enabled
        return "a run is active or being set up: wait for it or stop it" + (" (pause auto-dispatch first, or it starts more)" if enabled else "")

    def orphaned_runs(self):
        """Why a restart would strand a waiting run (`Runner.stranded`): its project or pipeline is gone from the saved config, for one. None when
        every one can go on."""
        try:
            saved = config_module.load(self.config_path)
        except config_module.ConfigError as err:
            return f"the saved config is not valid: {err}"
        runner = self.runner
        if runner is None:
            return None
        return next((why for run in runner.store.runs(active_only=True) if (why := runner.stranded(run, saved))), None)

    def prepare_restart(self, orphaned, changed=None):
        """The checks of a restart, and the flags that hold every run from then on: (None, None) when the server is to shut down and start
        again, else (status, why). `orphaned` is `orphaned_runs`; `changed` says whether what a card was made from has changed."""
        why = self.restart_blocker()
        if why:
            return 409, why
        if self.runner is not None and not self.runner.begin_restart():
            return 409, "a run is active or being set up: wait for it or stop it"
        with self.settings_lock:
            # A confirmed card said what a restart would apply: compared under the lock, so that no save lands in between.
            problem = changed() if changed is not None else None
            if problem is None and self.runner is not None:
                try:
                    orphan = orphaned()
                    problem = (409, orphan) if orphan else None
                except Exception as err:                 # no restart comes: a flag left set would hold every stage at the gate and refuse Stop
                    self.runner.restarting = False
                    self.runner.store.failure("background_error", {"where": "restart check", "error_type": type(err).__name__, "error": str(err)})
                    return 500, f"the check of the waiting runs failed, the server was not restarted: {type(err).__name__}: {err}"
            if problem is not None:
                if self.runner is not None:
                    self.runner.restarting = False
                return problem
            self.restarting = True
        self.restart_requested = True
        return None, None

    def restart_when_idle(self, wanted):
        """The owner's "restart once no run is active", or its withdrawal. While it waits, nothing starts without a click. False when the
        restart is already under way, which a withdrawal cannot stop."""
        with self.idle_lock:                    # also held while the waiting restart is decided, so a withdrawal is before it or after it
            if self.restarting:
                return False
            self.restart_waiting, self.restart_note = wanted, None
            if wanted and self.idle_thread is None:
                self.idle_thread = threading.Thread(target=self.wait_for_idle, name="restart-when-idle", daemon=True)
                self.idle_thread.start()
        self.collector.poke()
        return True

    def wait_for_idle(self):
        while not self.closing.wait(IDLE_POLL_S):
            with self.idle_lock:
                if not self.restart_waiting:
                    self.idle_thread = None
                    return
            if self.runner is not None and self.runner.busy():
                continue
            with self.idle_lock:
                if not self.restart_waiting:        # withdrawn since the look above
                    self.idle_thread = None
                    return
                status, why = self.prepare_restart(self.orphaned_runs)
                if status is not None and self.runner is not None and self.runner.busy():
                    continue                    # a run started between the two: it is waited for as the others were
                self.restart_waiting, self.restart_note, self.idle_thread = False, why, None
            if status is None:
                LOG.info("no run is active: restarting, as the owner asked")
                self.shutdown()
            else:
                LOG.warn(f"the restart that waited for the active runs was not made: {why}")
                self.collector.poke()
            return

    def exec_self(self):
        """The end of a restart: every stage is killed (none is running; one that waits at the usage gate is left for the new process), terminals closed, then the same program again, in this process."""
        if self.scheduler is not None:
            self.scheduler.stop()
        if self.runner is not None:
            self.runner.shutdown()
        if self.terminals is not None:
            self.terminals.close_all(term.CLOSE_GOING_AWAY, "the server restarts")
        self.server_close()
        logs.drain()        # the exec replaces the process without running exit handlers: the writer threads' lines go now or never
        sys.stdout.flush()
        sys.stderr.flush()
        self.execv(sys.executable, sys.orig_argv)

    def live_target(self, merged, saved, stranded=None):
        """What a save of the config (`merged` raw, `saved` parsed) puts into the running server (S§6.1): (the raw config the server then runs,
        it parsed, why something waits for a restart or None). Parsed is None when only the usage gate's settings can be taken. `stranded` is a
        reason `Runner.reconfigure` has already found."""
        running = self.running or {}
        usage_only = {**running, "usage": {**running.get("usage", {}), **{name: merged["usage"][name] for name in settings.LIVE_USAGE}}}
        if self.setup:                  # the runner, the store and the scheduler are made at the start after Finish
            return usage_only, None, "the server is in setup mode: Finish, then restart"
        target = copy.deepcopy(merged)

        def keep(table, was, key):
            if key in was:
                table[key] = copy.deepcopy(was[key])
            else:
                table.pop(key, None)
        server = target.setdefault("server", {})
        for key in settings.RESTART_ONLY:
            keep(server, running.get("server", {}), key)
        if not server and "server" not in merged:          # an empty table of our own would read as a difference
            del target["server"]
        why = None
        if self.runner is None:
            if saved.pipelines and "claude" in saved.agents and not (running.get("pipelines") and "claude" in running.get("agents", {})):
                why = "the server started without a pipeline and a Claude agent, so it has no runner: restart to start runs"
                for section in ("pipelines", "agents"):
                    keep(target, running, section)
        else:
            why = stranded or self.runner.stranded_waiting(saved)
            if why:
                for section in settings.RUN_SECTIONS:
                    keep(target, running, section)
        try:
            return target, config_module.parse(target), why
        except config_module.ConfigError as err:          # what was kept does not agree with what is new: it all waits
            return usage_only, None, f"{why}; {err}" if why else str(err)

    def plan_save(self, overlay):
        """`settings.plan` against what this server runs: what the page's save and a settings card both confirm. `live` in it is what
        `live_target` said then, which `apply_live` takes, so that what is applied is what was confirmed whatever the runs do meanwhile."""
        taken = []

        def running(merged, saved):
            taken.append(self.live_target(merged, saved))
            if self.setup:
                return self.running, taken[-1][0]
            # also what waits for a run: it is applied later without another question, so it is confirmed now
            server = {**merged.get("server", {})}
            was = (self.running or {}).get("server", {})
            for key in settings.RESTART_ONLY:
                server.pop(key, None)
                if key in was:
                    server[key] = was[key]
            return self.running, {**merged, "server": server} if server or "server" in merged else merged
        plan = settings.plan(self.config_path, overlay, running=None if self.running is None else running)
        return {**plan, "live": taken[-1] if taken else None}

    def apply_live(self, merged, saved, keep=None, planned=None):
        """Put a saved config into the running server (S§6.1), under `settings_lock`; `running` takes what was applied, so that only the rest
        is reported as waiting for a restart. `keep` is the connection being answered; `planned` is what `plan_save` found. What waits for a
        run is kept and applied once that run no longer holds it (`wait_for_runs`). The paths of the values that changed.
        When a holder refuses the config, those that took it are given the previous one again, and the failure is raised."""
        previous = self.collector.config
        try:
            return self.put_live(merged, saved, keep, planned)
        except Exception:
            self.put_back(previous, keep)
            raise

    def put_back(self, previous, keep):
        """After an apply that failed partway: the config the server ran before, in every holder that will take it."""
        try:
            if previous.server.local_network != (self.lan_names is not None):
                self.relisten(previous.server.local_network, keep)
            self.reconfigure(previous)
        except Exception as err:                # the first failure is the one raised; `running` still says what a restart has to apply
            LOG.error(f"not all of the previous settings could be put back: {type(err).__name__}: {err}")
        logs.forget_secrets()

    def put_live(self, merged, saved, keep, planned):
        """`apply_live`, without the way back."""
        target, live, why = planned or self.live_target(merged, saved)
        if live is not None and self.runner is not None and not why and not self.setup:
            late = self.runner.reconfigure(live, saved)          # a run claimed since `planned`: looked for and swapped in one step
            if late:
                target, live, why = self.live_target(merged, saved, late)
        before = self.running or {}
        held = (merged, saved) if why and self.runner is not None and not self.setup else None
        if live is None:
            usage = dataclasses.replace(self.collector.config.usage, **{name: getattr(saved.usage, name) for name in settings.LIVE_USAGE})
            for holder in (self.collector, self.runner):         # the config is frozen: each holder gets a new one, in one assignment
                if holder is not None:
                    holder.config = dataclasses.replace(holder.config, usage=usage)
        else:
            local = live.server.local_network
            if local != (self.lan_names is not None) and not self.relisten(local, keep):
                why = "the port could not be opened for the new Local network setting: see the log, then restart"
                local = not local
                server = {**target.get("server", {})}
                server.pop("local_network", None)
                if "local_network" in before.get("server", {}):
                    server["local_network"] = before["server"]["local_network"]
                target = {**target, "server": server}
                live = dataclasses.replace(live, server=dataclasses.replace(live.server, local_network=local))
            self.reconfigure(live)
        logs.forget_secrets()               # after the swap: a line logged during it would cache the old config's secret names again
        applied = [".".join(c["path"]) for c in settings.changes(before, target)]
        self.running, self.kept_why, self.held = target, why, held
        if why:
            LOG.warn(f"a saved setting waits for a restart: {why}")
        if held is not None and self.held_thread is None:
            self.held_thread = threading.Thread(target=self.wait_for_runs, name="held-settings", daemon=True)
            self.held_thread.start()
        return applied

    def wait_for_runs(self):
        """Apply what a save held back for a run, once the run has been answered, stopped or has ended."""
        while not self.closing.wait(IDLE_POLL_S):
            with self.settings_lock:
                held = self.held
                if held is None or self.restarting:
                    self.held_thread = None
                    return
                try:
                    why = self.live_target(*held)[2]
                    if why is not None:
                        if why != self.kept_why:           # another run holds it now
                            self.kept_why = why
                            self.collector.poke()
                        continue
                    applied = self.apply_live(*held)
                    LOG.info(f"the settings that waited for a run are applied: {', '.join(applied) or 'no change'}")
                    if self.runner is not None:
                        self.runner.store.event("settings_changed", {"what": "settings", "paths": applied})
                except Exception as err:            # the next save applies them: the thread must not end silently
                    self.held, self.held_thread = None, None
                    self.kept_why = f"the settings that waited for a run could not be applied ({type(err).__name__}: {err}): save again or restart"
                    if self.runner is not None:
                        self.runner.store.failure("background_error", {"where": "held settings", "error_type": type(err).__name__, "error": str(err)})
                    self.collector.poke()
                    return
                self.collector.poke()

    def reconfigure(self, config):
        """Hand a saved config to everything that holds one. A run that is going keeps its own (`Runner.pinned`)."""
        self.collector.reconfigure(config)
        if self.runner is not None:
            self.runner.reconfigure(config)
        if self.scheduler is not None:
            self.scheduler.reconfigure(config)
        self.task_views.clear()
        if self.terminals is not None and "claude" not in config.agents:
            self.terminals.close_all(1001, "the Claude agent was removed from the settings")
            self.terminals = None
        elif self.terminals is not None:
            self.terminals.max_open = config.term_max_open
            self.terminals.command = config.agents["claude"].command
        elif "claude" in config.agents:
            self.terminals = term.Terminals(config.term_max_open, config.agents["claude"].command, self.token)

    def server_close(self):
        self.closing.set()
        super().server_close()

    def refresh_setup(self):
        """Setup mode: the running config is what the file and overlay hold with the draft over it (workflow.md 5C.3), so the
        credential routes know a tracker the moment it is in the draft. A ConfigError leaves the config as it was."""
        draft = setup_module.read_draft(self.collector.config.server.state_dir)
        self.collector.config = config_module.parse_partial(settings.merge(self.running or {}, draft))

    def __init__(self, port, collector, token=None, runner=None, config_path=None, running=None, execv=os.execv, setup=False, draft_error=None):
        # [server] local_network: every interface, IPv6 and IPv4 on one socket where the system can; else the loopback address only
        local = collector.config.server.local_network
        self.address_family, address = endpoint.listen_address(local)
        self.lan_names = lan.names(socket.gethostname()) if local else None       # None: no local address is accepted
        self.connections: set[Any] = set()             # the sockets being served
        self.serving, self.relistened = False, threading.Event()
        self.relistened.set()                          # clear while the serve thread is opening the port again
        self.relisten_to: bool | None = None
        self.closing = threading.Event()               # set by `server_close`
        self.restart_waiting = False
        self.restart_note: str | None = None           # why a restart that waited was not made
        self.kept_why: str | None = None               # why a saved setting waits for a restart
        self.held: tuple[dict, Any] | None = None      # (merged, parsed) of a save that waits for a run (`wait_for_runs`)
        self.held_thread: threading.Thread | None = None
        self.idle_lock = threading.Lock()
        self.idle_thread: threading.Thread | None = None
        super().__init__((address, port), Handler)
        self.selftest_job = preflight.SelftestJob()
        self.trust = assistant.TrustOffers()           # the terminals offered after starts refused for trust
        self.scheduler: Scheduler | None = None
        if runner is not None:
            runner.hold = lambda: "a selftest is running from the page: it replaces the marker" if self.selftest_job.running else None
        self.setup, self.draft_error = setup, draft_error        # draft_error: the draft was not usable at start, and is ignored until discarded
        self.collector = collector
        self.runner: Runner | None = runner
        self.config_path, self.running, self.execv = config_path, running, execv      # `running`: the merged raw config the server started with, and what a save has applied since (apply_live)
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
        collector.extras["events"] = ((lambda: records.unseen_errors(runner.store)) if runner is not None      # the count and the newest 5
                                      else (lambda: {"count": 0, "events": []}))
        collector.extras["pending"] = self.pending.listing
        collector.extras["runner"] = lambda: runner is not None       # whether the page offers Run buttons
        collector.extras["started"] = lambda: self.started
        collector.extras["setup"] = lambda: self.setup
        self.token = token or secrets.token_urlsafe(32)
        self.static = load_static()
        self.task_views = taskview.TaskViews(collector, runs=runner.runs_of_task if runner is not None else None,
                                             store=runner.store if runner is not None else None)
        if runner is not None:
            def on_read(project_id, task):          # the board and the drawer take the text an approval is about to record
                collector.saw_task(project_id, task)
                self.task_views.saw(project_id, task)
            runner.approvals.on_read = on_read
        config = collector.config
        self.terminals: term.Terminals | None = (term.Terminals(config.term_max_open, config.agents["claude"].command, self.token)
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
    scheduler = Scheduler(config, runner, collector, gh=runner.gh, is_restarting=lambda: server.restarting,
                          restart_waiting=lambda: server.restart_waiting)
    server.scheduler = scheduler
    collector.extras["scheduler"] = scheduler.view
    return scheduler


def secret_values(collector, token):
    """The provider of `logs.set_secrets`: the server token, and for each declared secret its value in the environment and the stored
    one (either may be what an adapter runs with). The config is read at every call: setup mode replaces the collector's."""
    stored, unreadable = {}, False

    def provider():
        nonlocal stored, unreadable
        config = collector.config
        try:
            fresh = credentials.read(config.server.state_dir)
        except credentials.CredentialsError as err:      # keep what was last read, so it stays scrubbed
            if not unreadable:                           # once, not every few seconds
                unreadable = True
                LOG.warn(f"the stored secrets cannot be read, the last read ones are still replaced: {err}")
        else:
            unreadable = False
            stored = dict(fresh)                         # rebound, never changed in place: threads may be in here at once
        names = [d["name"] for d in credentials.declared(config) if d["secret"]]
        return [token, *(value for name in names for value in (os.environ.get(name), stored.get(name)) if value)]

    return provider


def note_destination(state_dir, store):
    """Write where the log goes, with the pid of this server, for `doctor`, a second process (observability.md 4.5)."""
    try:
        credentials.write_private(state_dir, logs.DESTINATION_FILE, {"pid": os.getpid(), "started_at": int(time.time()), **logs.destination()})
    except (OSError, credentials.CredentialsError) as err:       # the server runs without it (a symlinked state_dir is refused)
        data = {"where": "log destination", "error_type": type(err).__name__, "error": str(err)}
        if store is not None:
            store.failure("background_error", data)
        else:
            LOG.warn(f"the log destination is not recorded: {err}")


def serve(config, collector, config_path=None, running=None, execv=os.execv, setup=False, draft_error=None):
    kept = endpoint.read(config.server.state_dir)
    token = kept["token"] if kept else secrets.token_urlsafe(32)
    logs.set_secrets(secret_values(collector, token))       # before the runner: its recovery writes events and lines
    logs.known_secrets()        # read now, on one thread: a line logged while the first read runs would have nothing to replace
    logs.install_hooks(None)    # until there is a store: making the server and its runner may raise too
    server = Server(config.server.port, collector, token,
                    runner=None if setup else make_runner(config, collector), config_path=config_path, running=running, execv=execv,
                    setup=setup, draft_error=draft_error)
    port = server.server_address[1]
    scheduler = make_scheduler(config, server.runner, collector, server)
    store = server.runner.store if server.runner is not None else None
    if store is not None:
        collector.record_in(store)
    logs.install_hooks(store)
    note_destination(config.server.state_dir, store)      # after the port is ours: a second serve leaves the first one's file
    endpoint.write(config.server.state_dir, f"http://127.0.0.1:{port}", server.token)
    logs.tell_owner(f"switchyard listening on {endpoint.listens_on(config.server.local_network, port)}")        # not `print`: a stdout nobody reads would stop the server here
    # The token is stable, so it is printed only when new: the output of a service goes to the journal.
    if kept:
        logs.tell_owner(f"open: http://127.0.0.1:{port}/  (a new browser needs the URL with the token: switchyard url)")
    else:
        logs.tell_owner(f"open: http://127.0.0.1:{port}/#{server.token}  (once per browser; then http://127.0.0.1:{port}/)")
    if config.server.public_origin:
        logs.tell_owner(f"remote: {config.server.public_origin}/  (the URL with the token: switchyard url)")
    else:
        logs.tell_owner(f"remote: ssh -L {port}:127.0.0.1:{port} <this host>, then open the URL above")
    if config.server.local_network:
        logs.tell_owner(f"local network, plain http: http://{socket.gethostname()}:{port}/  (log in with the login code set in Settings)")
    collector.start()
    if scheduler is not None:
        scheduler.start()
    try:
        signal.signal(signal.SIGTERM, server.request_stop)   # systemd stops a service with SIGTERM
    except ValueError:
        pass                                                     # not the main thread (tests)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOG.info("stopped")
    finally:
        if server.restart_requested:
            for sig in (signal.SIGTERM, signal.SIGINT):        # a stop now ends the process, not a half-made restart
                try:
                    signal.signal(sig, signal.SIG_DFL)
                except ValueError:
                    pass
            if not server.stop_requested:        # looked at after the reset: a SIGTERM from here on ends the process itself
                server.exec_self()
            else:
                LOG.info("stopped: a SIGTERM arrived during the restart")
        if scheduler is not None:
            scheduler.stop()
        if server.runner:
            server.runner.shutdown()
        server.server_close()
