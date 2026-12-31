"""`switchyard doctor`: what Switchyard needs, one line per check (design section 9.6).

Checks are data (CHECKS). Command checks run only the tools' own version and status commands: nothing here
opens a Claude or Codex credential file (C1, C2).
"""
import errno
import json
import os
import socket
import stat
import subprocess
import sys
import time
import urllib.request
from dataclasses import astuple, dataclass
from typing import Any, Callable, Iterator

from ..configuration import config as config_module
from ..core import credentials, endpoint, logs
from . import preflight
from ..agents import selftest
from ..integrations import githost, tracker
from ..core.model import CLOSED_CATEGORIES
from ..runs import records
from ..runs.store import Store

TIMEOUT_S = 30
MB = 1_000_000                  # log_max_mb and the sizes shown are decimal megabytes


@dataclass(frozen=True)
class Check:
    name: str                          # printed first on its line
    argv: tuple[str, ...]              # command run, exit 0 passes; "{claude}"/"{codex}" is the configured command
    required: bool                     # False: a failure is a warning
    fix: str                           # one line printed when it fails
    test: Callable | None = None       # checks done in Python: test(config) returns None or the failure
    needs: str | None = None           # agent that must be in the config, else the check is skipped
    needs_config: bool = False         # skipped when the config did not parse
    applies: Callable | None = None    # applies(config) false: the check is left out of the output (nothing to check yet)


def python_version(_config):
    return None if sys.version_info >= (3, 11) else f"Python {sys.version.split()[0]}"


def trackers_answer(config):
    """One `states` call per tracker, for its first project: the adapter runs and reaches its tracker. For every
    project that names `state_in_progress` or `state_in_review`, the name must be one of its states and not a
    closed one (design workflow.md section 5B.3)."""
    failures, seen = [], set()
    for project in config.projects:
        names = {"state_in_progress": project.state_in_progress, "state_in_review": project.state_in_review, "state_done": project.state_done}
        if project.tracker in seen and not any(names.values()):
            continue
        seen.add(project.tracker)
        try:
            states = {s.name: s for s in tracker.list_states(config.trackers[project.tracker], project.tracker_project)}
        except (tracker.TrackerError, ValueError) as err:
            failures.append(f"{project.tracker} for {project.id}: {err}")
            continue
        for key, name in names.items():
            if name is None:
                continue
            if name not in states:
                failures.append(f"{project.id}.{key} {name!r} is not a state of its tracker project")
            elif states[name].category in CLOSED_CATEGORIES and key != "state_done":      # Mark done is the one state that closes (5D.7)
                failures.append(f"{project.id}.{key} {name!r} is a {states[name].category} state")
            elif key == "state_done" and states[name].category not in CLOSED_CATEGORIES:
                failures.append(f"{project.id}.state_done {name!r} is a {states[name].category} state, not a closed one")
    return "; ".join(failures) or None


def git_hooks_path(config, scratch=True):
    """Every project's `core.hooksPath` is set: Switchyard refuses to dispatch without it (design section 10), because
    the project's own hooks are what refuse a default-branch push from any process. Only when pipelines are configured.
    And the hooks there really refuse a commit on and a push to the project's default branch, tried in a scratch repository."""
    unset, refusing = [], []
    for project in config.projects:
        try:
            proc = subprocess.run(["git", "-C", project.repo, "config", "--type=path", "--get", "core.hooksPath"], capture_output=True, text=True,
                                  timeout=TIMEOUT_S, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired) as err:
            return f"cannot run git for {project.id}: {err}"
        if proc.returncode != 0 or not proc.stdout.strip():
            unset.append(project.id)
            continue
        value = proc.stdout.strip()
        if not scratch:
            continue
        problem = preflight.hooks_refuse(value if os.path.isabs(value) else os.path.join(project.repo, value), project.default_branch)
        if problem:
            refusing.append(f"{project.id}: {problem}")
    found = ([f"core.hooksPath is unset in {', '.join(unset)}"] if unset else []) + refusing
    return "; ".join(found) or None


def has_value(row):
    """Whether a [work.<kind>] row sets anything."""
    auto = row.auto is not None and any(v is not None for v in astuple(row.auto))
    return bool(row.model or row.effort or row.plugins or auto)


def unused_work(config):
    """A kind of work with a row that no stage names does nothing, and nothing else would say so."""
    used = {stage.work for pipeline in config.pipelines.values() for stage in pipeline.stages}
    unused = [kind for kind, row in config.work.items() if has_value(row) and kind not in used]
    return "; ".join(f"[work.{kind}] is not used: no stage of any pipeline has work = \"{kind}\"" for kind in unused) or None


def opens_prs(config):
    return bool(config.projects) and any(pipeline.opens_pr for pipeline in config.pipelines.values())


def gh_reads_repositories(config):
    """`gh` can read every project's repository: else a run does all its work and ends failed where it opens the pull request."""
    failures = []
    for project in config.projects:
        problem = githost.read_problem(project.repo)
        if problem:
            failures.append(f"{project.id}: {problem[0]}")
    return "; ".join(failures) or None


def guard_plugin(config):
    """The guard plugin the stages need is named in the config and installed (`claude plugin list --json`)."""
    agent = config.agents["claude"]
    if not agent.guard_plugin:
        return "[agents.claude].guard_plugin is not set, and every stage needs the guard"
    try:
        selftest.versions(config)
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as err:
        return str(err)
    return None


def runs_configured(config):
    return bool(config.pipelines) and "claude" in config.agents


def selftest_marker(config):
    return None if selftest.marker_current(config) else "no current selftest marker (or Claude Code, the guard plugin or a tool list changed)"


def port_free(config):
    """Free, or held by this Switchyard's own serve (it answers with the endpoint file's token)."""
    port, local = config.server.port, config.server.local_network
    family, address = endpoint.listen_address(local)
    where = endpoint.listens_on(local, port)
    with socket.socket(family) as s:
        # as serve binds: http.server.HTTPServer sets allow_reuse_address, so a port whose old connections are
        # in TIME_WAIT after a restart is free for serve and must count as free here
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        endpoint.dual_stack(s)
        try:
            s.bind((address, port))
            return None
        except OSError as err:
            if err.errno != errno.EADDRINUSE:
                return f"{where}: {err}"
    kept = endpoint.read(config.server.state_dir)
    if kept:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/state", headers={"X-Switchyard-Token": kept["token"]})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_S) as res:
                json.load(res)
            return None
        except (OSError, ValueError):
            pass
    return f"{where} is used by another program"


def credentials_status(config):
    """Names a tracker declares that have no value anywhere: neither stored on the Settings page nor in the environment."""
    listing = credentials.listing(config)
    unset = [row["name"] for row in listing["credentials"] if row["source"] == "unset"]
    return listing["error"] or (f"unset: {', '.join(unset)}" if unset else None)


def log_destination(config):
    """(warned, text): where the server logs, as `serve` wrote it in the state_dir, and a log file's size against `log_max_mb`."""
    try:
        with open(os.path.join(config.server.state_dir, logs.DESTINATION_FILE)) as f:
            data = json.load(f)
        kind, path = data["kind"], data["path"]
    except FileNotFoundError:
        return False, f"log: the destination is not known (serve has written no {logs.DESTINATION_FILE})"
    except (OSError, ValueError, KeyError, TypeError) as err:
        return False, f"log: the destination is not known ({logs.DESTINATION_FILE} cannot be read: {type(err).__name__})"
    others = {"journal": "log: journal, journald keeps and limits it", "terminal": "log: terminal (a tty)",
              "pipe": "log: pipe (a FIFO)", "null": "log: null (/dev/null), nothing is kept"}
    if kind != "file":
        return False, others.get(str(kind),f"log: the destination is not known (kind {kind!r})")
    if not isinstance(path, str) or not path:
        return False, "log: file, the path is not known"
    try:
        found = os.stat(path)
    except (OSError, ValueError):
        found = None
    if found is None or not stat.S_ISREG(found.st_mode):
        return False, "log: file, the size is not readable"
    limit, size = config.retention.log_max_mb, f"{found.st_size / MB:.1f} MB"
    if limit and found.st_size > limit * MB:
        return True, (f"log: file {path}: the log is {size}, over the limit of {limit} MB (log_max_mb); Switchyard does not rotate or trim "
                      "a file it did not create: run the service so journald keeps it, or rotate the file yourself")
    return False, f"log: file {path}, {size}" + (", not rotated by Switchyard" if limit else "")


def kept_history(config):
    """(warned, text): the oldest run whose files are kept and the number of unseen error events. A store that does not
    exist is not made here."""
    state_dir = config.server.state_dir
    database = os.path.join(state_dir, "switchyard.sqlite3")
    oldest, unseen = "none", 0
    if os.path.exists(database):
        try:
            store = Store(database)
            try:
                for run in store.runs():            # oldest first
                    if os.path.isdir(os.path.join(state_dir, "logs", run["id"])):
                        started = time.strftime("%Y-%m-%d", time.localtime(run["started_at"]))
                        oldest = f"{run['id'][:8]} ({run['project']}/{run['task_ref']}, started {started})"
                        break
                unseen = records.unseen_errors(store, limit=0)["count"]
            finally:
                store.close()
        except Exception as err:                    # doctor says what it could not read; it does not stop on it
            return True, f"the store cannot be read: {type(err).__name__}: {err}"
    return unseen > 0, f"oldest run with files: {oldest}; unseen error events: {unseen}"


def log_report(config):
    """(warned, text) of the `logs` check: the log's destination, then what is kept (observability.md 4.5)."""
    found = (log_destination(config), kept_history(config))
    return any(warned for warned, _ in found), "; ".join(text for _, text in found)


CHECKS: tuple[Check, ...] = (
    Check("python >= 3.11", (), True, "install Python 3.11 or later (tomllib)", test=python_version),
    Check("config", (), True, "run `switchyard init`, or fix the file"),
    Check("git", ("git", "--version"), True, "install git"),
    Check("gh", ("gh", "--version"), True, "install the GitHub CLI (https://cli.github.com)"),
    Check("gh auth", ("gh", "auth", "status"), True, "run `gh auth login`"),
    Check("claude", ("{claude}", "--version"), True, "install Claude Code, then sign in with `claude`", needs="claude"),
    Check("codex", ("{codex}", "--version"), True, "install Codex, or remove [agents.codex] from the config",
          needs="codex"),
    Check("credentials", (), False, "enter the values on the Settings page, or set them in the environment of `switchyard serve`",
          test=credentials_status, needs_config=True, applies=lambda c: bool(credentials.declared(c))),
    Check("tracker", (), True, "GitHub Issues needs no key: install `gh` and run `gh auth login`. Plane: set PLANE_API_KEY, "
          "PLANE_BASE_URL and PLANE_WORKSPACE_SLUG (for the service, ~/.config/switchyard/env). Another adapter: check its environment", test=trackers_answer, needs_config=True),
    Check("gh repository", (), True, "point a remote of the repository at a host gh knows, or run `gh auth login --hostname <host>` for its host; "
          "if the network is down, run the checks again when it is back", test=gh_reads_repositories, needs_config=True, applies=opens_prs),
    Check("work rows", (), False, "set `work` on the stages that should use the row (in [pipelines.<kind>].stages), or remove the row",
          test=unused_work, needs_config=True, applies=lambda c: any(has_value(row) for row in c.work.values())),
    Check("git hooks", (), True, "set `git config core.hooksPath <dir>` in each project, with hooks that refuse default-branch pushes",
          test=git_hooks_path, needs_config=True, applies=lambda c: bool(c.pipelines)),
    Check("guard plugin", (), True, "install the plugin (`claude plugin install <id>`) and set [agents.claude].guard_plugin",
          test=guard_plugin, needs_config=True, applies=lambda c: runs_configured(c)),
    Check("selftest", (), False, "run `switchyard selftest`; no run is dispatched without it", test=selftest_marker, needs_config=True, applies=lambda c: runs_configured(c)),
    Check("port", (), True, "set another [server] port, or stop the program that holds it", test=port_free,
          needs_config=True),
    Check("logs", (), False, "for a log over the limit, run the service so journald keeps it, or rotate the file; for unseen error "
          "events, read them with `switchyard events --errors`", test=log_report, needs_config=True),
)


def run_command(argv):
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT_S, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as err:
        return str(err)
    if proc.returncode != 0:
        return f"exit {proc.returncode}: {(proc.stderr or proc.stdout).strip()[-200:]}"
    return None


def results(config, config_error, scratch_hooks=True) -> Iterator[dict[str, Any]]:
    """Every check as {name, status, problem, fix, required, ...}: status is ok, fail, warn or skip. `doctor` prints from this and
    the setup page shows it, so the two cannot disagree (workflow.md 5C.3). `credentials` also carries each name's source, and
    an ok `logs` carries its report as `detail` (a warn one has it as the problem)."""
    for check in CHECKS:
        row: dict[str, Any] = {"name": check.name, "fix": check.fix, "required": check.required, "problem": None}
        if check.name == "config":
            problem = config_error
        elif (check.needs_config or check.needs) and config is None:
            yield dict(row, status="skip", problem="no valid config")
            continue
        elif check.applies and not check.applies(config):
            continue
        elif check.needs and check.needs not in config.agents:
            if check.needs == "claude":        # the assistants and every stage need it
                problem = "no [agents.claude] in the config"
            else:
                continue
        elif check.name == "git hooks" and check.test:
            problem = check.test(config, scratch=scratch_hooks)
        elif check.name == "logs" and check.test:
            warned, text = check.test(config)
            problem = text if warned else None
            if not warned:
                row["detail"] = text
        elif check.test:
            problem = check.test(config)
        else:
            argv = [config.agents[check.needs].command if a == f"{{{check.needs}}}" else a for a in check.argv]
            problem = run_command(argv)
        if check.name == "credentials":        # each declared name and where its value comes from, never the value
            row["sources"] = {r["name"]: r["source"] for r in credentials.listing(config)["credentials"]}
        yield dict(row, status="ok" if problem is None else ("fail" if check.required else "warn"), problem=problem)


def load_for_checks(path):
    """(config, config_error) as `run` and the page need them: a config that is only incomplete is still checked."""
    try:
        return config_module.load(path), None
    except config_module.Incomplete as err:        # what is set is still checked, so a half-done setup shows what works
        try:
            return (config_module.parse_partial(config_module.load_layers(path)[2]),
                    f"not set up yet ({err}): run `switchyard serve` and open the page")
        except config_module.ConfigError as inner:
            return None, str(inner)
    except config_module.ConfigError as err:
        return None, str(err)


def run(path, out=sys.stdout):
    config, config_error = load_for_checks(path)
    failed = 0
    for row in results(config, config_error):
        if row["status"] == "skip":
            out.write(f"skip  {row['name']}: {row['problem']}\n")
            continue
        if row["status"] == "ok":
            out.write(f"ok    {row['name']}" + (f": {row['detail']}" if row.get("detail") else "") + "\n")
        else:
            failed += row["required"]
            out.write(f"{'FAIL' if row['required'] else 'warn'}  {row['name']}: {row['problem']}\n      fix: {row['fix']}\n")
        for name, source in row.get("sources", {}).items():
            out.write(f"      {name}: {source}\n")
    return 1 if failed else 0
