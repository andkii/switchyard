"""Sessions: their logs and transcripts, the terminal, and stopping one (S§9.4).

A mixin of `Handler` (`web/__init__.py`): its methods use the same `self` (request, server, send_json).
"""

import re

from ...agents import assistant, term
from ...agents.drivers import claude
from ...core import logs

from .base import RouteBase

LOG = logs.logger("web")


class SessionRoutes(RouteBase):
    def session(self, match):
        """The first session in the current list for which `match` holds, or None. Only ids found here reach a
        CLI's argv or a file path."""
        if "claude" not in self.server.collector.config.agents:
            return None
        _, state = self.server.collector.snapshot()
        return next((s for s in state["hand_sessions"] if match(s)), None)

    def show_transcript(self, session_id):
        """GET /api/sessions/<session id>/transcript[?since=<offset>]: messages of a session's transcript after a
        byte offset, and the offset to ask for next (workflow.md section 4.1). The session is one in the current list, or one of
        a stage of a stored run."""
        runner = self.server.runner
        stages = runner.store.stages_of_session(session_id) if runner is not None else []
        if not stages and self.session(lambda s: s.get("session_id") == session_id) is None:
            return self.send_json(404, {"error": f"no session {session_id!r}"})
        since = self.query.get("since", [None])[0]
        if since is not None and not re.fullmatch(r"[0-9]+", since):     # str.isdigit accepts "²", int() does not
            return self.send_json(400, {"error": "since must be a byte offset"})
        path = claude.transcript_path(session_id)
        if path is None:
            # a stage that has not written its file yet: an empty transcript, so that the window goes on asking
            if any(s["status"] in ("queued", "running") for s in stages):
                return self.send_json(200, {"id": session_id, "messages": [], "next": 0, "truncated": False})
            return self.send_json(404, {"error": f"no transcript for session {session_id!r}"})
        try:
            result = claude.read_transcript(path, None if since is None else int(since))
        except OSError as err:
            LOG.warn(f"transcript {session_id}: {err}")
            return self.send_json(502, {"error": str(err)})
        return self.send_json(200, dict(result, id=session_id))

    def terminal(self, session_id):
        """GET /api/sessions/<id>/term: a WebSocket to `claude attach <id>` for a live background session
        (workflow.md section 4.2), or, for the id of a trust offer, to plain `claude` in the offer's folder (assistant.md 8.2).
        Every refusal is an HTTP status, before any upgrade."""
        if not self.origin_ok():
            return self.send_json(403, {"error": "Origin not allowed"})
        offer = self.server.trust.get(session_id)
        if offer is not None:
            if self.from_mcp():
                self.log_message("terminal %s refused: a trust terminal is for the page only", session_id)
                return self.send_json(403, {"error": "a trust terminal is for the page only"})
            why = assistant.folder_gone(offer.folder)
            if why:
                self.log_message("terminal %s refused: %s", session_id, why)
                return self.send_json(404, {"error": why})
        if self.server.restarting:
            return self.send_json(409, {"error": "the server is restarting to apply settings"})
        key = self.headers.get("Sec-WebSocket-Key", "")
        if (self.headers.get("Upgrade", "").lower() != "websocket"
                or "upgrade" not in self.headers.get("Connection", "").lower().replace(" ", "").split(",")
                or self.headers.get("Sec-WebSocket-Version") != "13" or not term.key_ok(key)):
            return self.send_json(400, {"error": "not a WebSocket version 13 upgrade"})
        if (offer is None and self.session(lambda s: s.get("id") == session_id and s.get("status") is not None) is None
                and not self.attachable_assistant(session_id)):
            return self.send_json(404, {"error": f"no running background session {session_id!r}"})
        terminals = self.server.terminals
        if terminals is None:
            self.log_message("terminal %s refused: no claude agent is configured", session_id)
            return self.send_json(404, {"error": "no claude agent is configured, so there are no terminals"})
        if not terminals.reserve(session_id):
            self.log_message("terminal %s refused: %d terminals open", session_id, terminals.max_open)
            return self.send_json(429, {"error": f"{terminals.max_open} terminals are open already"})
        self.protocol_version = "HTTP/1.1"           # RFC 6455 4.2.2; Firefox refuses an upgrade answered with HTTP/1.0
        try:
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", term.accept_key(key))
            self.end_headers()
        except OSError:                              # the client left during the upgrade: `serve` will not run
            terminals.unreserve()
            raise                                    # the server's handle_error logs it
        self.close_connection = True
        if offer is None:
            terminals.serve(session_id, self.connection, self.rfile, self.log_message)
        else:
            terminals.serve(session_id, self.connection, self.rfile, self.log_message, folder=offer.folder,
                            opening=lambda: self.record_trust_terminal(offer))

    def record_trust_terminal(self, offer):
        """The record of a trust terminal, written once the token is accepted and before `claude` runs: a record that cannot be
        written starts nothing. Why not, when a later start ended the offer while the token was awaited."""
        if self.server.trust.get(offer.id) is None:
            return "this offer has ended"
        runner = self.server.runner
        if runner is not None:
            runner.store.event("owner_action", {"action": "open trust terminal", "project": offer.project, "folder": offer.folder})
        self.log_message("terminal %s: the owner opens claude in %s, to answer its trust prompt", offer.id, offer.folder)
        self.server.trust.opened(offer)

    def attachable_assistant(self, session_id):
        """The terminal's rule for an assistant: `state["hand_sessions"]` is up to one refresh old, so a recorded assistant that
        was just started is asked of `claude agents` now."""
        config = self.server.collector.config
        if "claude" not in config.agents:
            return False
        try:
            return assistant.attachable(config.agents["claude"].command, config.server.state_dir, session_id)
        except (claude.ClaudeError, assistant.AssistantFileError) as err:
            self.log_message("terminal %s: cannot tell whether it is an assistant: %s", session_id, err)
            return False

    def check_session(self, session_id):
        if self.session(lambda s: s.get("id") == session_id) is None:
            return 404, f"no background session {session_id!r}"
        return None, None

    def session_stop(self, session_id):
        """POST /api/sessions/<id>/stop."""
        return self.send_json(*self.stop_session(session_id))

    def stop_session(self, session_id):
        """`claude stop <id>` for a background session in the current list: (status, answer)."""
        code, message = self.check_session(session_id)
        if code:
            return code, {"error": message}
        try:
            claude.stop_session(session_id, self.server.collector.config.agents["claude"].command)
        except claude.ClaudeError as err:
            self.log_message("session %s stop: %s", session_id, err)
            self.failure("run_error", {"what": "stop session", "error": str(err)})
            return 502, {"error": str(err)}
        self.log_message("session %s stopped", session_id)
        return 200, {"id": session_id, "stopped": True}

    def session_logs(self, session_id):
        """GET /api/sessions/<id>/logs: `claude logs <id>` for a background session in the current list only,
        so no other value reaches the CLI's argv."""
        if self.session(lambda s: s.get("id") == session_id) is None:
            return self.send_json(404, {"error": f"no background session {session_id!r}"})
        try:
            text = claude.session_logs(session_id, self.server.collector.config.agents["claude"].command)
        except claude.ClaudeError as err:
            self.log_message("session %s logs: %s", session_id, err)
            # the session is in `what`, so the throttle holds back a repeat for this session only
            self.failure("run_error", {"what": f"session logs:{session_id}", "error": str(err)}, throttle=True)
            return self.send_json(502, {"error": str(err)})
        return self.send_json(200, {"id": session_id, "text": text})
