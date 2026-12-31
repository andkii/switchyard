"""The folders granted to the assistant: list, add, remove (assistant.md 3.4). Page only (`router.py`).

A mixin of `Handler` (`web/__init__.py`): its methods use the same `self` (request, server, send_json).
"""
from dataclasses import asdict

from ...agents import grants
from ...core import credentials
from .base import RouteBase


class GrantRoutes(RouteBase):
    def grant_failure(self, err):
        """The grants file could not be read or written."""
        self.failure("background_error", {"where": "folder grants", "error_type": type(err).__name__, "error": str(err)})
        return self.send_json(500, {"error": str(err)})

    def granted_path(self):
        """The `path` of the body {path}; or None, with the refusal already sent."""
        body, error = self.read_json_body()
        if error:
            self.send_json(error[0], {"error": error[1]})
            return None
        if not isinstance(body, dict) or not isinstance(body.get("path"), str):
            self.send_json(400, {"error": "body must be {path}"})
            return None
        return body["path"]

    def show_grants(self):
        """GET /api/grants."""
        try:
            listed = grants.read(self.server.collector.config.server.state_dir)
        except grants.GrantFileError as err:
            return self.grant_failure(err)
        return self.send_json(200, {"grants": [asdict(g) for g in listed]})

    def add_grant(self):
        """POST /api/grants {path}: 400 says why a folder is refused."""
        config_path = self.server.config_path
        if config_path is None:
            return self.send_json(404, {"error": "the server was not started from a config file"})
        folder = self.granted_path()
        if folder is None:
            return
        try:
            grant = grants.add(self.server.collector.config.server.state_dir, config_path, folder)
        except grants.GrantError as err:
            return self.send_json(400, {"error": str(err)})
        except (grants.GrantFileError, credentials.CredentialsError, OSError) as err:
            return self.grant_failure(err)
        self.log_message("folder granted: %s", grant.path)
        return self.send_json(200, asdict(grant))

    def remove_grant(self):
        """POST /api/grants/remove {path}."""
        folder = self.granted_path()
        if folder is None:
            return
        try:
            removed = grants.remove(self.server.collector.config.server.state_dir, folder)
        except (grants.GrantFileError, credentials.CredentialsError, OSError) as err:
            return self.grant_failure(err)
        if not removed:
            return self.send_json(404, {"error": "no grant of this folder"})
        self.log_message("folder grant removed: %s", folder)
        return self.send_json(200, {"removed": folder})
