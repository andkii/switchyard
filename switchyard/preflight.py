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

from . import config as config_module
from . import selftest
from .config import ConfigError

HOOK_NAMES = ("pre-commit", "pre-push")
SAFE_BRANCH = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._/-]*")          # no leading dash, no space or quote: it is written into a shell script
SAFE_ID = re.compile(r"[A-Za-z0-9._-]+")
TEMPLATES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hooks")
PLACEHOLDER = "__DEFAULT_BRANCH__"


def hooks_dir(state_dir, project_id):
    return os.path.join(state_dir, "hooks", project_id)


def git(*args, cwd=None):
    return subprocess.run(["git", *args], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL, cwd=cwd)


def current_value(repo):
    """`core.hooksPath` of the repository as configured, or None."""
    proc = git("-C", repo, "config", "--get", "core.hooksPath")
    return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None


def check_project(project):
    if not SAFE_ID.fullmatch(project.id):
        raise ConfigError(f"the project id {project.id!r} is not usable in a directory name (letters, digits, . _ -)")
    if not SAFE_BRANCH.fullmatch(project.default_branch) or ".." in project.default_branch:
        raise ConfigError(f"the default branch {project.default_branch!r} cannot be written into a hook")


def write_hooks(state_dir, project):
    """The two hooks of this project, from the shipped templates with its default branch, mode 0755. Returns their directory."""
    check_project(project)
    target = hooks_dir(state_dir, project.id)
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
            "command": ["git", "-C", project.repo, "config", "core.hooksPath", directory], "current": current, "refused": refused}


def apply(config, project_id):
    """Write the hooks and set `core.hooksPath` (after the page showed `plan`). Never edits a file inside the repository."""
    what = plan(config, project_id)
    if what["refused"]:
        raise ConfigError(what["refused"])
    project = next(p for p in config.projects if p.id == project_id)
    write_hooks(config.server.state_dir, project)
    proc = git("-C", project.repo, "config", "core.hooksPath", what["directory"])
    if proc.returncode != 0:
        raise ConfigError(f"git config failed: {proc.stderr.strip()[-200:]}")
    return what


def hooks_refuse(directory, branch):
    """Run the hooks in a scratch repository: a commit on `branch` and a push to it must be refused, a commit on another branch
    and a push to another must not be. Returns None, or what is wrong. Runs the hook files of `directory` as git would."""
    if not os.path.isdir(directory):
        return f"{directory} does not exist"
    root = tempfile.mkdtemp(prefix="switchyard-hooks-")
    try:
        repo, remote = os.path.join(root, "repo"), os.path.join(root, "remote.git")
        env = ["-c", "user.name=switchyard", "-c", "user.email=switchyard@localhost", "-c", f"core.hooksPath={directory}"]
        if git("init", "-q", "--bare", remote).returncode != 0 or git("init", "-q", "-b", branch, repo).returncode != 0:
            return "could not make a scratch repository"
        on_default = git(*env, "commit", "-q", "--allow-empty", "-m", "x", cwd=repo)
        if on_default.returncode == 0:
            return f"the hooks in {directory} do not refuse a commit on {branch}"
        git("-C", repo, "checkout", "-q", "-b", "work")
        if git(*env, "commit", "-q", "--allow-empty", "-m", "x", cwd=repo).returncode != 0:
            return f"the hooks in {directory} refuse a commit on another branch"
        if git(*env, "push", "-q", remote, f"HEAD:refs/heads/{branch}", cwd=repo).returncode == 0:
            return f"the hooks in {directory} do not refuse a push to {branch}"
        if git(*env, "push", "-q", remote, "HEAD:refs/heads/other", cwd=repo).returncode != 0:
            return f"the hooks in {directory} refuse a push to another branch"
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
    return sorted(p["id"] for p in listed if isinstance(p, dict) and isinstance(p.get("id"), str)) if isinstance(listed, list) else []


class SelftestJob:
    """The selftest run from the page, one at a time, in a thread; its lines are read by polling."""

    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.lines, self.code = [], None

    class Out:
        def __init__(self, job):
            self.job = job

        def write(self, text):
            with self.job.lock:
                self.job.lines.extend(t for t in text.splitlines() if t)

        def flush(self):
            pass

    def start(self, config, run=None):
        with self.lock:
            if self.running:
                return False
            self.running, self.lines, self.code = True, [], None
        threading.Thread(target=self.work, args=(config, run or selftest.run), daemon=True).start()
        return True

    def work(self, config, run):
        code = 1
        try:
            code = run(config, out=self.Out(self))
        except Exception as err:      # the thread must end and say why, not leave the page waiting
            self.Out(self).write(f"selftest: {type(err).__name__}: {err}")
        finally:
            with self.lock:
                self.running, self.code = False, code

    def status(self):
        with self.lock:
            return {"running": self.running, "lines": list(self.lines), "code": self.code}
