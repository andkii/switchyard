"""The checks of `doctor` as actions on the page (docs/designs/workflow.md 5C.3, P2m-3): hooks and the selftest.

Nothing here is automatic: each function runs on an owner's click, after the page showed the exact command.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading

from ..configuration import config as config_module
from ..agents import selftest
from ..configuration.config import ConfigError
from ..core import logs
from ..core.paths import HOOK_TEMPLATES_DIR

LOG = logs.logger("web")           # the selftest job is the page's

HOOK_NAMES = ("pre-commit", "pre-push")
SAFE_BRANCH = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._/-]*")          # no leading dash, no space or quote: it is written into a shell script
SAFE_ID = re.compile(r"[A-Za-z0-9._-]+")
TEMPLATES = HOOK_TEMPLATES_DIR
PLACEHOLDER = "__DEFAULT_BRANCH__"


class HooksNotSet(ConfigError):
    """`git config core.hooksPath` ran and failed. A `ConfigError` like the refusals, told apart so that the failure is recorded."""


def hooks_dir(state_dir, project_id):
    return os.path.join(state_dir, "hooks", project_id)


def clean_env():
    """The environment for git in a scratch repository: no GIT_* (a GIT_DIR from an IDE or a hook would aim it at another repository)."""
    return dict({k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, GIT_NO_REPLACE_OBJECTS="1")


def git(*args, cwd=None):
    return subprocess.run(["git", *args], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL, cwd=cwd, env=clean_env())


def current_value(repo):
    """`core.hooksPath` of the repository as configured, or None."""
    proc = git("-C", repo, "config", "--type=path", "--get", "core.hooksPath")      # git expands ~ in a path value
    return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None


def check_project(project):
    if not SAFE_ID.fullmatch(project.id) or not project.id.strip("."):
        raise ConfigError(f"the project id {project.id!r} is not usable in a directory name (letters, digits, . _ -)")
    if not SAFE_BRANCH.fullmatch(project.default_branch) or ".." in project.default_branch:
        raise ConfigError(f"the default branch {project.default_branch!r} cannot be written into a hook")


def write_hooks(state_dir, project):
    """The two hooks of this project, from the shipped templates with its default branch, mode 0755. Returns their directory."""
    check_project(project)
    target = hooks_dir(state_dir, project.id)
    if os.path.realpath(target).startswith(os.path.realpath(project.repo) + os.sep):
        raise ConfigError(f"{target} is inside the repository {project.repo}: the hooks are never written there")
    os.makedirs(target, mode=0o700, exist_ok=True)
    for name in HOOK_NAMES:
        with open(os.path.join(TEMPLATES, name), encoding="utf-8") as f:
            text = f.read().replace(PLACEHOLDER, project.default_branch)
        out = os.path.join(target, name)
        with open(out, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(out, 0o755)
    return target


def plan(config, project_id):
    """What the hooks action would do for one project: {project, directory, command, current, refused}. `refused` is the
    reason when `core.hooksPath` is already set to something else (the owner decides; it is never overwritten)."""
    project = next((p for p in config.projects if p.id == project_id), None)
    if project is None:
        raise ConfigError(f"no project {project_id!r}")
    check_project(project)
    directory = hooks_dir(config.server.state_dir, project.id)
    current = current_value(project.repo)
    refused = None
    if current and os.path.normpath(os.path.join(project.repo, current)) != os.path.normpath(directory):
        refused = f"core.hooksPath is already set to {current!r} in {project.repo}: change it yourself if you want these hooks instead"
    return {"project": project.id, "repo": project.repo, "directory": directory,
            "command": ["git", "-C", project.repo, "config", "core.hooksPath", directory], "current": current, "refused": refused,
            "replaces": os.path.isdir(directory)}


def apply(config, project_id):
    """Write the hooks and set `core.hooksPath` (after the page showed `plan`). Never edits a file inside the repository."""
    what = plan(config, project_id)
    if what["refused"]:
        raise ConfigError(what["refused"])
    project = next(p for p in config.projects if p.id == project_id)
    write_hooks(config.server.state_dir, project)
    proc = git("-C", project.repo, "config", "core.hooksPath", what["directory"])
    if proc.returncode != 0:
        raise HooksNotSet(f"git config failed: {proc.stderr.strip()[-200:]}")
    return what


def hooks_refuse(directory, branch):
    """Run the hooks in a scratch repository: a commit on `branch` and a push to it must be refused. Returns None, or what is wrong.
    It runs the hook files of `directory` as git would, so the page does it only when asked. Whether other branches are refused is the
    project's business and is not judged: the setup commit is made with --no-verify."""
    if not os.path.isdir(directory):
        return f"{directory} does not exist"
    root = tempfile.mkdtemp(prefix="switchyard-hooks-")
    try:
        repo, remote = os.path.join(root, "repo"), os.path.join(root, "remote.git")
        env = ["-c", "user.name=switchyard", "-c", "user.email=switchyard@localhost", "-c", "commit.gpgsign=false",
               "-c", "init.templateDir=", "-c", f"core.hooksPath={directory}"]
        if git("init", "-q", "--bare", remote).returncode != 0 or git(*env, "init", "-q", "-b", branch, repo).returncode != 0:
            return "could not make a scratch repository"
        if git(*env, "commit", "-q", "--allow-empty", "-m", "x", cwd=repo).returncode == 0:
            return f"the hooks in {directory} do not refuse a commit on {branch}"
        if git(*env, "checkout", "-q", "-b", "switchyard-scratch", cwd=repo).returncode != 0 or \
                git(*env, "commit", "-q", "--no-verify", "--allow-empty", "-m", "x", cwd=repo).returncode != 0:
            return "could not make a scratch commit"
        if git(*env, "push", "-q", remote, f"HEAD:refs/heads/{branch}", cwd=repo).returncode == 0:
            return f"the hooks in {directory} do not refuse a push to {branch}"
        return None
    except (OSError, subprocess.TimeoutExpired) as err:
        return f"could not run git: {err}"
    finally:
        shutil.rmtree(root, ignore_errors=True)


def installed_plugins(config):
    """The ids `claude plugin list --json` reports installed: the only plugins the page offers. Switchyard installs none."""
    agent = config.agents.get("claude")
    if agent is None:
        return []
    try:
        proc = subprocess.run([agent.command, "plugin", "list", "--json"], capture_output=True, text=True, timeout=30,
                              stdin=subprocess.DEVNULL)
        listed = json.loads(proc.stdout) if proc.returncode == 0 else []
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return []
    if not isinstance(listed, list):
        return []
    return sorted({p["id"] for p in listed if isinstance(p, dict) and isinstance(p.get("id"), str)})      # one entry per place it is installed


class SelftestJob:
    """The selftest run from the page, one at a time, in a thread; its lines are read by polling."""

    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.lines: list[str] = []
        self.code: int | None = None
        self.partial = ""

    class Out:
        def __init__(self, job):
            self.job = job

        def write(self, text):
            with self.job.lock:
                self.job.partial += text
                *whole, self.job.partial = self.job.partial.split("\n")          # a write that does not end a line waits for the rest
                self.job.lines.extend(t for t in whole if t)

        def flush(self):
            pass

    def start(self, config, run=None, store=None):
        """`store`: where a selftest that raises is recorded; None when runs are not configured."""
        with self.lock:
            if self.running:
                return False
            self.running, self.lines, self.code, self.partial = True, [], None, ""
        threading.Thread(target=self.work, args=(config, run or selftest.run, store), daemon=True).start()
        return True

    def work(self, config, run, store=None):
        code = 1
        try:
            code = run(config, out=self.Out(self))
        except Exception as err:      # the thread must end and say why, not leave the page waiting
            self.Out(self).write(f"selftest: {type(err).__name__}: {err}")
            if store is not None:
                store.failure("background_error", {"where": "selftest", "error_type": type(err).__name__, "error": str(err)})
            else:
                LOG.error(f"background_error: selftest: {type(err).__name__}: {err}")
        finally:
            with self.lock:
                if self.partial:
                    self.lines.append(self.partial)
                    self.partial = ""
                self.running, self.code = False, 1 if code is None else code

    def status(self):
        with self.lock:
            return {"running": self.running, "lines": list(self.lines), "code": self.code}
