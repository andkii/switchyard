"""The folders granted to the assistant: list, add, remove (assistant.md 3.4). Page only (`router.py`).

A mixin of `Handler` (`web/__init__.py`): its methods use the same `self` (request, server, send_json).
"""
from dataclasses import asdict

from ...agents import assistant, grants
from ...agents.drivers import claude
from ...core import credentials
from .base import RouteBase


class GrantRoutes(RouteBase):
    def grant_failure(self, err):
        """The grants file could not be read or written."""
        self.failure("background_error", {"where": "folder grants", "error_type": type(err).__name__, "error": str(err)})
        return self.send_json(500, {"error": str(err)})

    def granted(self):
        """(path, project or None) of the body {path, project?}; or None, with the refusal already sent."""
        body, error = self.read_json_body()
        if error:
            self.send_json(error[0], {"error": error[1]})
            return None
        if (not isinstance(body, dict) or not isinstance(body.get("path"), str)
                or not isinstance(body.get("project"), (str, type(None)))):
            self.send_json(400, {"error": "body must be {path, project?}"})
            return None
        return body["path"], body.get("project")

    def show_grants(self):
        """GET /api/grants."""
        try:
            listed = grants.read(self.server.collector.config.server.state_dir)
        except grants.GrantFileError as err:
            return self.grant_failure(err)
        return self.send_json(200, {"grants": [asdict(g) for g in listed]})

    def add_grant(self):
        """POST /api/grants {path, project?}: 400 says why a folder is refused, 404 that the config has no such project."""
        config_path = self.server.config_path
        if config_path is None:
            return self.send_json(404, {"error": "the server was not started from a config file"})
        wanted = self.granted()
        if wanted is None:
            return
        folder, project = wanted
        config = self.server.collector.config
        if project is not None and all(p.id != project for p in config.projects):
            why = f"no project {self.plain(str(project), self.MAX_FIELD)!r}"
            self.log_message("folder not granted: %s", why)
            return self.send_json(404, {"error": why})
        try:
            grant = grants.add(config.server.state_dir, config_path, folder, project)
        except grants.GrantError as err:
            return self.send_json(400, {"error": str(err)})
        except (grants.GrantFileError, credentials.CredentialsError, OSError) as err:
            return self.grant_failure(err)
        self.log_message("folder granted: %s, project %s", grant.path, grant.project)
        return self.send_json(200, asdict(grant))

    def remove_grant(self):
        """POST /api/grants/remove {path, project?}: the grant of this folder to this project, or the one with no project."""
        wanted = self.granted()
        if wanted is None:
            return
        folder, project = wanted
        try:
            removed = grants.remove(self.server.collector.config.server.state_dir, folder, project)
        except (grants.GrantFileError, credentials.CredentialsError, OSError) as err:
            return self.grant_failure(err)
        if not removed:
            return self.send_json(404, {"error": "no grant of this folder to this project"})
        self.log_message("folder grant removed: %s, project %s", folder, project)
        return self.send_json(200, dict(self.stop_readers(project), removed=folder))

    def stop_readers(self, project):
        """A running assistant keeps the folders it started with, so those that read a removed grant are stopped."""
        config = self.server.collector.config
        if "claude" not in config.agents:
            return {}
        try:
            stopped = assistant.stop_reading(config.agents["claude"].command, config.server.state_dir, project)
        except (claude.ClaudeError, assistant.AssistantFileError, credentials.CredentialsError, OSError) as err:
            self.failure("background_error", {"where": "assistant", "what": "stop after a grant was removed",
                                              "error_type": type(err).__name__, "error": str(err)})
            return {"warning": f"a running assistant may still read the folder; stop it by hand ({err})"}
        for name in stopped:
            self.log_message("assistant %s stopped: a folder grant was removed", name)
        return {"stopped": stopped} if stopped else {}
