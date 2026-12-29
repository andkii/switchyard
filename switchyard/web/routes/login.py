"""The login code: the page without a token exchanges it for the token, and the owner sets it in Settings (S§9.2).

A mixin of `Handler` (`web/__init__.py`). The code is in request bodies only: no line, event or answer here carries it.
"""
from ...core import credentials
from .. import login
from .base import RouteBase

MAX_LOGIN_BODY = 1024          # {code} with room to spare: whoever reaches the server can send this body, without a token


class LoginRoutes(RouteBase):
    def login(self):
        """POST /api/login {code}: {token} for the right code. The one /api/ route with a body that needs no token."""
        body, problem = self.read_json_body(MAX_LOGIN_BODY)
        if problem:
            return self.send_json(problem[0], {"error": problem[1]})
        if not isinstance(body, dict) or not isinstance(body.get("code"), str):
            return self.send_json(400, {"error": "body must be {code}"})
        if not login.CODE.fullmatch(body["code"]):      # a slip of the finger that no code could be: it costs no try
            return self.send_json(400, {"error": "a login code is 6 characters"})
        try:
            outcome, wait = login.attempt(self.server.collector.config.server.state_dir, body["code"])
        except (login.LoginError, credentials.CredentialsError, OSError) as err:
            self.failure("background_error", {"where": "login", "error_type": type(err).__name__, "error": str(err)}, throttle=True)
            return self.send_json(500, {"error": "the login code cannot be checked: see the log"})
        if outcome == "ok":
            self.log_message("login: a client logged in with the code")
            return self.send_json(200, {"token": self.server.token})
        if outcome == "closed":
            return self.send_json(403, {"error": "no login code is set: open the URL that switchyard url prints"})
        if outcome == "locked":
            return self.send_json(429, {"error": f"too many wrong codes: try again in {wait} seconds"})
        return self.send_json(403, {"error": "wrong code" + (f": try again in {wait} seconds" if wait else "")})

    def show_login_code(self):
        """GET /api/login_code: whether a code is set, never the code or its hash."""
        try:
            return self.send_json(200, {"set": login.read(self.server.collector.config.server.state_dir) is not None})
        except login.LoginError as err:
            self.log_message("%s", err)
            return self.send_json(500, {"error": str(err)})

    def set_login_code(self):
        """POST /api/login_code {code, confirm}: set the code, or close the exchange with a null. Guarded: without `confirm: true`
        it changes nothing."""
        body, problem = self.read_json_body()
        if problem:
            return self.send_json(problem[0], {"error": problem[1]})
        if not isinstance(body, dict) or "code" not in body:
            return self.send_json(400, {"error": "body must be {code, confirm}"})
        code = body["code"]
        if code is not None and not (isinstance(code, str) and login.CODE.fullmatch(code)):
            return self.send_json(400, {"error": "a login code is 6 characters: letters, digits or punctuation, without spaces"})
        if body.get("confirm") is not True:
            return self.send_json(409, {"error": "the login code is a guarded setting: send it again with confirm"})
        state_dir = self.server.collector.config.server.state_dir
        try:
            if code is None:
                login.clear(state_dir)
            else:
                login.set_code(state_dir, code)
        except (credentials.CredentialsError, OSError) as err:
            self.failure("background_error", {"where": "login code write", "error_type": type(err).__name__, "error": str(err)})
            return self.send_json(500, {"error": str(err)})
        action = "clear" if code is None else "set"
        self.log_message("login code %s", action)
        if self.server.runner is not None:
            self.server.runner.store.event("settings_changed", {"what": "login_code", "action": action, "name": "login code"})
        return self.send_json(200, {"set": code is not None})
