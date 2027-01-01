"""The assistants: list, start, stop (assistant.md section 8). Page only (`router.py`).

A mixin of `Handler` (`web/__init__.py`): its methods use the same `self` (request, server, send_json).
"""
from ...agents import assistant, grants
from ...agents.drivers import claude
from ...core import credentials
from .base import RouteBase

# What reading or writing the assistant's files, or asking `claude`, may raise besides a refusal
FAILURES = (assistant.AssistantFileError, grants.GrantFileError, credentials.CredentialsError, OSError)


class AssistantRoutes(RouteBase):
    def assistant_failure(self, what, err, code=500):
        self.failure("background_error" if code == 500 else "run_error",
                     {"where": "assistant", "what": what, "error_type": type(err).__name__, "error": str(err)})
        return self.send_json(code, {"error": str(err)})

    def claude_command(self, what):
        """The configured `claude`, or None with the 404 sent."""
        agents = self.server.collector.config.agents
        if "claude" in agents:
            return agents["claude"].command
        self.log_message("%s: no claude agent is configured", what)
        self.send_json(404, {"error": "no claude agent in the config"})
        return None

    def show_assistants(self):
        """GET /api/assistants."""
        config = self.server.collector.config
        command = self.claude_command("assistants not listed")
        if command is None:
            return
        try:
            found = assistant.listing(config.server.state_dir, command)
        except claude.ClaudeError as err:
            return self.assistant_failure("list the assistants", err, 502)
        except FAILURES as err:
            return self.assistant_failure("list the assistants", err)
        return self.send_json(200, {"assistants": found})

    def start_assistant(self):
        """POST /api/assistants {project}: a project's id, or null for the general one. A running one is returned as it is."""
        config, config_path = self.server.collector.config, self.server.config_path

        def refused(code, why):
            self.log_message("assistant not started: %s", why)
            return self.send_json(code, {"error": why})

        if config_path is None:
            return refused(404, "the server was not started from a config file")
        command = self.claude_command("assistant not started")
        if command is None:
            return
        if self.server.restarting:
            return refused(409, "the server is restarting to apply settings")
        body, problem = self.read_json_body()
        if problem:
            return refused(*problem)
        if not isinstance(body, dict) or "project" not in body or not isinstance(body["project"], (str, type(None))):
            return refused(400, "body must be {project}, a project's id or null")
        project, wanted = None, body["project"]
        if wanted is not None:
            project = next((p for p in config.projects if p.id == wanted), None)
            if project is None:
                return refused(404, f"no project {self.plain(str(wanted), self.MAX_FIELD)!r}")
        over = []                     # the usage gate's refusal, which answers 429

        def usage():
            why = self.usage_refusal()
            if why:
                over.append(why)
            return why

        try:
            started, launch = assistant.start(command, config.server.state_dir, config_path,
                                              config.assistant_model, project=project.id if project else None,
                                              repo=project.repo if project else None, refusal=usage, offers=self.server.trust)
        except assistant.Refused as err:
            return refused(400, str(err))
        except assistant.TrustError as err:
            offer = err.offer
            assert offer is not None           # `start` was given the offers
            self.log_message("assistant not started: %s", err)
            return self.send_json(502, {"error": str(err), "trust": {"id": offer.id, "folder": offer.folder}})
        except assistant.StartError as err:
            return refused(429 if over else 502, str(err))
        except claude.ClaudeError as err:
            return self.assistant_failure("start", err, 502)
        except FAILURES as err:
            return self.assistant_failure("start", err)
        if launch is None:
            self.log_message("assistant %s runs already in session %s", started.name, started.id)
            return self.send_json(200, dict(started.shown(), already=True, left_out=[]))
        self.log_message("assistant %s started in session %s", started.name, started.id)
        return self.send_json(200, dict(started.shown(), already=False,
                                        left_out=[{"path": path, "why": why} for path, why in launch.left_out]))

    def show_trust_offer(self, offer_id):
        """GET /api/assistants/trust/<id>: whether a trust terminal can still be opened. The page asks before it opens one, as a
        browser's WebSocket cannot read why the terminal refused it."""
        offer = self.server.trust.get(offer_id)
        why = ("this offer has ended, as another start replaced it or the server restarted: start the assistant again"
               if offer is None else assistant.folder_gone(offer.folder))
        code = 404                                            # the offer is gone; any other refusal may pass, so the page keeps it
        terminals = self.server.terminals
        if not why:
            if self.server.restarting:
                code, why = 409, "the server is restarting to apply settings"
            elif terminals is None:
                code, why = 409, "no claude agent is configured, so there are no terminals"
            elif terminals.full(offer_id):
                code, why = 429, f"{terminals.max_open} terminals are open already"
        if why:
            self.log_message("trust terminal %s not offered: %s", self.plain(offer_id, self.MAX_FIELD), why)
            return self.send_json(code, {"error": why})
        return self.send_json(200, {"id": offer_id})

    def stop_assistant(self, session_id):
        """POST /api/assistants/<id>/stop: `claude stop <id>` for a session Switchyard started as an assistant, and no other."""
        config = self.server.collector.config
        command = self.claude_command("assistant not stopped")
        if command is None:
            return
        try:
            stopped = assistant.stop(command, config.server.state_dir, session_id)
        except claude.ClaudeError as err:
            return self.assistant_failure("stop", err, 502)
        except FAILURES as err:
            return self.assistant_failure("stop", err)
        if stopped is None:
            why = f"Switchyard started no assistant with the session id {self.plain(session_id, self.MAX_FIELD)!r}"
            self.log_message("assistant not stopped: %s", why)
            return self.send_json(404, {"error": why})
        self.log_message("assistant %s stopped, session %s", stopped.name, stopped.id)
        return self.send_json(200, {"id": stopped.id, "stopped": True})
