"""Settings, setup, the checks and the credentials: what the page's Settings and Set up drawers read and write (S§9.1, workflow.md 5C).

A mixin of `Handler` (`web/__init__.py`): its methods use the same `self` (request, server, send_json).
"""

import os
import re
import subprocess
import threading
from dataclasses import asdict
from typing import Any

from ...configuration import config as config_module, schema, settings, setup as setup_module
from ...core import credentials, logs
from ...cli import doctor, preflight
from ...agents import selftest
from ...integrations import tracker
from .base import RouteBase

LOGIN_IN_URL = re.compile(r"(://)[^/\s]*@")
BASE_CHANGED = "the settings file or overlay changed since the card was made: propose it again"
PAGE_BASE_CHANGED = "the settings file or overlay changed since these settings were loaded: open Settings again and make the change there"


def redacted(value, secrets) -> Any:
    """`value` of a config with each secret value, and a login in a URL, replaced by `***` in every string and key (assistant.md 3.5)."""
    if isinstance(value, str):
        return LOGIN_IN_URL.sub(r"\1***@", credentials.scrub_values(value, secrets))
    if isinstance(value, dict):
        return {redacted(k, secrets): redacted(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [redacted(v, secrets) for v in value]
    return value


class SettingsRoutes(RouteBase):
    def secret_values(self, *raws):
        """What a model must not be shown: the server token, the stored values but those of names declared as non-secret, and the
        environment values of the declared secrets. `raws` are configs whose trackers may declare names the running one does not yet.
        Raises CredentialsError: with the store unreadable nothing can be told apart."""
        config = self.server.collector.config
        declared = credentials.declared(config)
        names = {d["name"] for d in declared if d["secret"]}
        public = {d["name"] for d in declared if not d["secret"]}
        for raw in raws:
            trackers = raw.get("trackers")
            for table in trackers.values() if isinstance(trackers, dict) else ():
                listed = table.get("secrets") if isinstance(table, dict) else None
                names.update(n for n in (listed if isinstance(listed, list) else ()) if isinstance(n, str))
        stored = credentials.read(config.server.state_dir)
        return [self.server.token, *(value for name, value in stored.items() if name in names or name not in public),
                *(os.environ[name] for name in names if os.environ.get(name))]

    def read_settings(self):
        """GET /api/settings/read: the settings for a model (assistant.md 3.5), with no secret value. `GET /api/settings` is the page's."""
        server = self.server
        if server.config_path is None:
            return self.send_json(404, {"error": "the server was not started from a config file"})
        try:
            file_raw, overlay, merged = config_module.load_layers(server.config_path)
            secrets = self.secret_values(file_raw, merged)
        except (config_module.ConfigError, credentials.CredentialsError) as err:
            self.failure("background_error", {"where": "settings read", "error_type": type(err).__name__, "error": str(err)})
            return self.send_json(500, {"error": str(err)})
        values = redacted({"settings": merged, "overlay": overlay, "from_overlay": settings.sources(overlay)}, secrets)
        return self.send_json(200, dict(values, restart_pending=merged != server.running, restart_blocker=server.restart_refusal(),
                                        setup=server.setup, schema=schema.json_schema()))

    def write_failure(self, where, err):
        """A write of the settings or of a credential failed: a `background_error` whose `where` says which."""
        self.failure("background_error", {"where": where, "error_type": type(err).__name__, "error": str(err)})

    def settings_event(self, action, name):
        """The change is logged by name only (never a value); with a store it is also an event."""
        self.log_message("credential %s: %s", action, name)
        runner = self.server.runner
        if runner is not None:
            runner.store.event("settings_changed", {"what": "credential", "action": action, "name": name})

    def show_settings(self):
        """GET /api/settings: the file's values, the overlay and the merge, whether the running config differs from the merge, and the JSON Schema of the tables that have a model (configuration/schema.py)."""
        server = self.server
        if server.config_path is None:
            return self.send_json(404, {"error": "the server was not started from a config file"})
        try:
            file_raw, overlay, merged = config_module.load_layers(server.config_path)
        except config_module.ConfigError as err:
            return self.send_json(500, {"error": str(err)})
        blocker = server.restart_refusal()
        return self.send_json(200, {"file": file_raw, "overlay": overlay, "merged": merged, "from_overlay": settings.sources(overlay),
                                    "restart_pending": merged != server.running, "restart_possible": blocker is None,
                                    "restart_blocker": blocker, "restarting": server.restarting,
                                    "restart_can_wait": blocker is not None and blocker == server.busy_reason(),
                                    "restart_waiting": server.restart_waiting, "restart_note": server.restart_note, "restart_why": server.kept_why,
                                    "base": settings.base_digest(file_raw, overlay), "schema": schema.json_schema()})

    def save_settings(self):
        """POST /api/settings {overlay, confirm?, base?}: validate the merge; a guarded change needs the digest of what it shows."""
        server = self.server
        if server.config_path is None:
            return self.send_json(404, {"error": "the server was not started from a config file"})
        body, error = self.read_json_body()
        if error:
            return self.send_json(error[0], {"error": error[1]})
        if not isinstance(body, dict) or not isinstance(body.get("overlay"), dict):
            return self.send_json(400, {"error": "body must be {overlay, confirm?}"})
        with server.settings_lock:                   # the plan, its confirmation and the write are one step
            if server.restarting:
                return self.send_json(409, {"error": "the server is restarting: save again after it is back"})
            try:
                plan = server.plan_save(body["overlay"])
            except config_module.ConfigError as err:
                return self.send_json(400, {"error": str(err), "problems": err.problems})        # `problems`: the settings that are wrong, for the page to mark
            if plan["state_dir"] != server.collector.config.server.state_dir:
                return self.send_json(409, {"error": "[server].state_dir in the file differs from the running server's: restart the server first"})
            # `base` is what the page's Settings, or a confirmed card (assistant.md 3.5), were made from, compared under the lock: an
            # overlay made from an older one would undo what was saved since.
            if body.get("base") is not None and body["base"] != settings.base_digest(plan["file"], plan["overlay"]):
                return self.send_json(409, {"error": BASE_CHANGED if self.answered is not None else PAGE_BASE_CHANGED})
            if plan["guarded"] and body.get("confirm") != plan["digest"]:
                return self.send_json(409, {"error": "this changes guarded settings: check them and send the save again with the digest",
                                            "guarded": plan["guarded"], "digest": plan["digest"]})
            try:
                settings.write(plan["state_dir"], body["overlay"])
            except (credentials.CredentialsError, OSError) as err:
                self.write_failure("settings write", err)
                return self.send_json(500, {"error": str(err)})
            try:
                applied = server.apply_live(plan["new_merged"], plan["config"], self.connection, plan["live"])        # under the lock: the last save written is the one in use
            except Exception as err:            # the overlay is written: the save is answered and recorded, and says that it is not in use
                self.failure("background_error", {"where": "settings apply", "error_type": type(err).__name__, "error": str(err)})
                server.held, applied = None, []             # a save that waited is older than this one
                server.kept_why = f"they could not be put into the running server ({type(err).__name__}: {err}): restart"
                server.collector.poke()
        paths = [".".join(c["path"]) for c in plan["changes"]]
        paths += [p for p in applied if p not in paths]        # an edit of the file that this save applied is a change too
        self.log_message("settings saved: %s", ", ".join(paths) or "no change")
        if applied:
            self.log_message("the server now uses the saved: %s", ", ".join(applied))
            server.collector.poke()                  # the page shows what the new settings give
        if server.runner is not None:
            server.runner.store.event("settings_changed", {"what": "settings", "paths": paths})
        return self.send_json(200, {"saved": True, "changed": paths, "restart_pending": plan["new_merged"] != server.running,
                                    "selftest_needed": not selftest.marker_current(plan["config"])})

    def restart(self):
        """POST /api/restart: re-exec the server with the saved overlay, when nothing is running but runs that wait at the usage gate (workflow.md 5C.2).
        The page's {when: "idle"} asks for it once no run is active, and {when: "cancel"} takes that back."""
        server = self.server
        if self.replayed is None and self.headers.get("Content-Length") not in (None, "", "0"):
            body, error = self.read_json_body()
            if error:
                return self.send_json(error[0], {"error": error[1]})
            when = body.get("when") if isinstance(body, dict) else False
            if when not in (None, "idle", "cancel"):
                return self.send_json(400, {"error": 'body must be empty, or {when: "idle" or "cancel"}'})
            if when == "cancel" or (when == "idle" and server.restart_blocker() == server.busy_reason()):
                if not server.restart_when_idle(when == "idle"):
                    return self.send_json(409, {"error": "the restart is already under way: it can no longer be cancelled"})
                self.log_message("restart once no run is active: %s", "asked for" if when == "idle" else "cancelled")
                return self.send_json(200, {"waiting": server.restart_waiting})
            # nothing is active (or something else holds it): as a restart asked for now

        def changed():
            if self.replayed is None or self.replayed.get("base") is None:
                return None
            try:
                file_raw, overlay, _ = config_module.load_layers(server.config_path)
                if self.replayed["base"] == settings.base_digest(file_raw, overlay):
                    return None
            except config_module.ConfigError as err:
                self.log_message("restart: the settings could not be read again: %s", err)
            return 409, BASE_CHANGED

        status, why = server.prepare_restart(self.orphaned_runs, changed)
        if status is not None:
            return self.send_json(status, {"error": why})

        def shut_down():
            threading.Thread(target=server.shutdown, daemon=True).start()
        if self.answered is not None:          # a confirmed card: `settle_pending` sends the answer, and the server stops after that
            self.after_answer = shut_down
            return self.send_json(200, {"restarting": True, "started": server.started})
        try:
            self.send_json(200, {"restarting": True, "started": server.started})
        finally:                                             # a browser that went away does not cancel it: the flags above already hold every run
            shut_down()

    def orphaned_runs(self):
        """`Server.orphaned_runs`, for the restart and its card."""
        return self.server.orphaned_runs()

    def show_credentials(self):
        """GET /api/credentials: which of the declared credentials are set (never a value)."""
        return self.send_json(200, credentials.listing(self.server.collector.config))

    def show_selftest(self):
        """GET /api/setup/selftest: the state of the selftest the page started."""
        return self.send_json(200, self.server.selftest_job.status())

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
                if isinstance(err, preflight.HooksNotSet):          # git failed; the other ConfigErrors are refusals
                    self.failure("git_error", {"what": "set hooks", "error": str(err)})
                return self.send_json(409 if "already set" in str(err) else 400, {"error": str(err)})
            except (OSError, subprocess.SubprocessError) as err:
                self.failure("git_error", {"what": "set hooks", "error": str(err)})
                return self.send_json(500, {"error": str(err)})
            self.log_message("hooks set for %s", body["project"])
            return self.send_json(200, {"plan": done, "confirmed": True})
        if server.setup:
            return self.send_json(409, {"error": "finish the setup and restart first: the selftest needs the agent's roles and the pipelines"})
        if server.runner is not None and server.runner.active:
            return self.send_json(409, {"error": "a run is active or being set up: wait for it or stop it"})
        if not server.selftest_job.start(config, store=server.runner.store if server.runner is not None else None):
            return self.send_json(409, {"error": "a selftest is already running"})
        self.log_message("selftest started from the page")
        return self.send_json(202, server.selftest_job.status())

    def setup_post(self, what):
        """POST /api/setup/<step>: tracker {adapter, arguments?}, projects {tracker}, states {tracker, project}, agent {name},
        project {id, repo, tracker, tracker_project, ...}, defaults, finish {confirm?}. Only in setup mode (workflow.md 5C.3)."""
        server = self.server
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
                self.write_failure("settings write", err)
                return self.send_json(500, {"error": str(err)})
            logs.forget_secrets()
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
                self.write_failure("settings write", err)
                return self.send_json(500, {"error": str(err)})
            logs.forget_secrets()
        self.log_message("setup: finished, %d settings", len(plan["changes"]))
        blocker = server.restart_blocker()
        return self.send_json(200, {"saved": True, "restart_possible": blocker is None, "restart_blocker": blocker,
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
            self.write_failure("credentials write", err)
            return self.send_json(500, {"error": str(err)})
        if problem:
            return self.send_json(400, {"error": problem})
        logs.forget_secrets()
        self.settings_event("set", body["name"])
        return self.send_json(200, {"name": body["name"], "stored": True})

    def clear_credential(self, name):
        try:
            problem = credentials.clear_value(self.server.collector.config, name)
        except (credentials.CredentialsError, OSError) as err:
            self.write_failure("credentials write", err)
            return self.send_json(500, {"error": str(err)})
        if problem:
            return self.send_json(404, {"error": problem})
        logs.forget_secrets()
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
