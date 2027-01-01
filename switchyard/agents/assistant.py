"""The assistant's background session (assistant.md sections 8, 3.2 and 3.4): what it is started with (its argument list, MCP
config and deny rules), and starting, listing and stopping the sessions Switchyard started, kept in `state_dir/assistants.json`.

There is one assistant per project, in the project's repository, and a general one (project None) in `<state_dir>/assistant`.
"""
import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, replace

from . import grants, term
from .drivers import claude
from ..core import credentials, endpoint, logs
from ..core.paths import PACKAGE_PARENT, PROMPT_DIR
from ..configuration import schema

LOG = logs.logger("web")
PROMPT_FILE = os.path.join(PROMPT_DIR, "assistant.md")
NAME = "switchyard-assistant"
TOOLS = "Read,Glob,Grep"                      # no tool that writes (assistant.md 8.1)
MCP_TOOLS = "mcp__switchyard__*"
DIRECTORY = "assistant"                       # <state_dir>/assistant: the general assistant's empty working directory
MCP_FILE = "assistant-mcp{}.json"             # this and the settings are in state_dir, outside the general working directory
SETTINGS_FILE = "assistant-settings-{}.json"   # named by its content: a later start cannot change the rules an argv points at
SECRET_FILES = (".env", ".env.*", "*.pem", "*.key", "*credentials*.json")      # no Read in the working directory or any grant
FILE = "assistants.json"                      # the sessions Switchyard started
LOCK_FILE = FILE + ".lock"
START_TIMEOUT_S = 60
LIST_TRIES, LIST_WAIT_S = 5, 0.5              # for a session just started to appear in `claude agents`


class Refused(ValueError):
    """Why no assistant is started here: the folder of its working directory may not be read by it."""


class StartError(RuntimeError):
    """`claude` did not start the session, or the session cannot be found. The text is for the owner."""


class TrustError(StartError):
    """Claude Code refused to start because it does not trust a folder. `folders`: those of the start it may have meant."""

    def __init__(self, message, folders):
        super().__init__(message)
        self.folders = tuple(folders)
        self.offer: "TrustOffer | None" = None      # set by a `start` that was given the page's offers


class AssistantFileError(RuntimeError):
    pass


@dataclass(frozen=True)
class TrustOffer:
    id: str                    # what the page opens the terminal by; new with every refused start
    project: str | None
    folder: str                # where plain `claude` runs: one of the refused start's own folders, never a request's


class TrustOffers:
    """The folders the page may open plain `claude` in, after a start refused for trust (assistant.md 8.2). In memory: one offer
    for each assistant until its next start. The owner answers the trust prompt; Switchyard only runs `claude` there."""

    def __init__(self):
        self.lock = threading.Lock()
        self.offers: dict[str | None, TrustOffer] = {}
        self.last: dict[str | None, str] = {}      # the folder of the last terminal opened since the last start that worked

    def offer(self, project, folders):
        """The offer for a refused start: the folder after the one the last terminal was opened in, round and round; else the
        first. A refusal that names no folder leaves all of them, and whether a prompt was answered is not known, so each one
        comes round again."""
        with self.lock:
            last = self.last.get(project)
            folder = folders[(folders.index(last) + 1) % len(folders)] if last in folders else folders[0]
            made = self.offers[project] = TrustOffer("trust-" + secrets.token_hex(12), project, folder)
        return made

    def get(self, offer_id):
        with self.lock:
            return next((o for o in self.offers.values() if o.id == offer_id), None)

    def opened(self, offer):
        with self.lock:
            self.last[offer.project] = offer.folder

    def drop(self, project, started=False):
        """A new start ends the offer of the one before it; one that worked also forgets where the last terminal was."""
        with self.lock:
            self.offers.pop(project, None)
            if started:
                self.last.pop(project, None)

    @contextlib.contextmanager
    def around(self, project):
        """One start: it ends the offer before it, and makes one when it is refused for trust. `start` holds its lock around this,
        so a refused start cannot offer after a later start that worked."""
        self.drop(project)
        try:
            yield
        except TrustError as err:
            err.offer = self.offer(project, err.folders)
            raise
        else:
            self.drop(project, started=True)


def folder_gone(folder):
    """Why no terminal opens in an offer's folder any more, or None."""
    if os.path.realpath(folder) != folder or not os.path.isdir(folder):
        return f"{folder} is gone or leads elsewhere: start the assistant again"
    return None


@dataclass(frozen=True)
class Launch:
    argv: tuple[str, ...]
    cwd: str
    name: str
    folders: tuple[str, ...]                  # the granted folders in argv
    left_out: tuple[tuple[str, str], ...]     # (granted path, why it is not in argv)
    key_hash: str                             # of the session key in the MCP config; the key itself is kept nowhere else


@dataclass(frozen=True)
class Assistant:
    project: str | None        # None: the general one
    id: str                    # the background session's id, for `claude attach` and `claude stop`
    session_id: str
    name: str
    cwd: str                   # resolved
    started_at: float
    key_hash: str | None = None    # SHA-256 of the session's key (assistant.md 8.3); None: no key is accepted for it

    def shown(self):
        """What an answer says of it: the hash stays in the file."""
        return {name: value for name, value in asdict(self).items() if name != "key_hash"}


def hash_key(key):
    return hashlib.sha256(key.encode()).hexdigest()


def by_key(state_dir, key):
    """The recorded assistant whose session holds `key`, or None: the server takes the project from this, never from the model."""
    given = hash_key(key)
    return next((a for a in read(state_dir) if a.key_hash and hmac.compare_digest(a.key_hash, given)), None)


def session_name(project):
    return NAME if project is None else f"{NAME}-{project}"


def mcp_file(project):
    """A file of its own for each assistant. A project id is any string, so one that is no plain file name is named by its digest;
    `~` is in no plain id."""
    if project is None:
        return MCP_FILE.format("")
    plain = re.fullmatch(schema.NAME_PATTERN, project)
    return MCP_FILE.format("-" + (project if plain else "~" + hashlib.sha256(project.encode()).hexdigest()[:16]))


def mcp_config(config_path, key):
    """The one MCP server. It reads the URL from the endpoint file and sends `key`, the session's own, instead of the token, so no
    token is here. PYTHONPATH: the package is found from the working directory, installed or not. `-P`: the working directory,
    a repository others write to, is not searched for modules."""
    return {"mcpServers": {"switchyard": {"command": sys.executable,
                                          "args": ["-P", "-m", "switchyard", "mcp", "--config", os.path.abspath(config_path)],
                                          "env": {"PYTHONPATH": PACKAGE_PARENT, endpoint.KEY_ENV: key}}}}


def deny_rules(folders):
    """The `permissions.deny` rules for the folders the session reads, in the syntax of `core.enforce.deny_rules`: `//` marks an
    absolute path. `**/` also matches no directory at all (gitignore(5)), so the top of a folder is covered. There is no rule for
    writing: the session has no tool that writes."""
    return [f"Read(/{folder.rstrip('/')}/**/{name})" for folder in dict.fromkeys(folders) for name in SECRET_FILES]


def usable(state_dir, config_path, project=None):
    """(the granted folders that can be passed on, the others with why): those granted to the project, or every grant for the
    general assistant (project None). Each is checked again as when it was granted: since then it may be gone, or be a
    symbolic link to somewhere else."""
    folders, left_out = [], []
    for path in dict.fromkeys(g.path for g in grants.read(state_dir) if project is None or g.project == project):
        try:
            if grants.resolve(path, state_dir, config_path) != path:
                raise grants.GrantError(f"{path} now leads elsewhere: remove the grant and add the folder again")
        except grants.GrantError as err:
            LOG.warn(f"assistant: a granted folder is left out: {err}")
            left_out.append((path, str(err)))
        else:
            folders.append(path)
    return folders, left_out


def working_directory(state_dir, config_path, repo):
    """The session's working directory, resolved: `<state_dir>/assistant` for the general one (repo None), else the project's
    repository, which must be a folder that could be granted (assistant.md 8.2); else Refused with the reason."""
    if repo is None:
        return os.path.realpath(os.path.join(state_dir, DIRECTORY))
    try:
        return grants.resolve(repo, state_dir, config_path)
    except grants.GrantError as err:
        raise Refused(f"no assistant for this project: {err}") from None


def build(claude_command, state_dir, config_path, model, project=None, repo=None):
    """Write the MCP config and the settings (0600), make the general working directory, and return the Launch."""
    cwd = working_directory(state_dir, config_path, repo)
    with grants.locked(state_dir):
        folders, left_out = usable(state_dir, config_path, project)
        settings = {"permissions": {"deny": deny_rules([cwd, *folders])}}
        settings_file = SETTINGS_FILE.format(hashlib.sha256(json.dumps(settings).encode()).hexdigest()[:16])
        key = secrets.token_urlsafe(32)
        credentials.write_private(state_dir, mcp_file(project), mcp_config(config_path, key))
        credentials.write_private(state_dir, settings_file, settings)
    if repo is None:
        os.makedirs(cwd, mode=0o700, exist_ok=True)
    with open(PROMPT_FILE, encoding="utf-8") as f:
        system_prompt = f.read()
    if project is not None:
        system_prompt += f"\nYou manage one project: {project!r}, its id in Switchyard. Act on no other project unless the owner names it.\n"
    name = session_name(project)
    folders = tuple(f for f in folders if f != cwd)        # the working directory is read without being added
    argv = [claude_command, "--bg", "--restricted", "--permission-mode", "manual", "--tools", TOOLS,
            "--strict-mcp-config", "--mcp-config", os.path.join(state_dir, mcp_file(project)), "--allowedTools", MCP_TOOLS,
            "--model", model]
    for folder in folders:
        argv += ["--add-dir", folder]
    argv += ["--settings", os.path.join(state_dir, settings_file), "--append-system-prompt", system_prompt, "--name", name]
    return Launch(argv=tuple(argv), cwd=cwd, name=name, folders=folders, left_out=tuple(left_out), key_hash=hash_key(key))


def untrusted(output, folders):
    """The folders a trust refusal may mean: those it names; when it names none of ours, all of them, since which one it means
    is then not known."""
    named = [f for f in folders if re.search(r"""(?<![^\s`'"(])""" + re.escape(f) + r"""/?(?=$|[\s`'",:;)]|\.(?:\s|$))""", output)]
    return named or list(folders)


def trust_message(output, folders):
    """What to tell the owner when Claude Code refused a folder it does not trust: the folders to run `claude` in once."""
    listed = ", ".join(untrusted(output, folders))
    return (f"Claude Code does not trust a folder yet. Run `claude` once in {listed} and accept the trust prompt, then start the "
            f"assistant again. Switchyard never sets trust. Claude Code said: {output}")


def read(state_dir):
    """The recorded assistants; [] when there is no file."""
    path = os.path.join(state_dir, FILE)
    try:
        with open(path) as f:
            data = json.load(f)
        if not isinstance(data, list):
            raise ValueError("not a list")
        found = [Assistant(**entry) for entry in data]
        if not all(isinstance(a.id, str) and isinstance(a.cwd, str) for a in found):
            raise ValueError("an id or a directory that is not a string")
        if not all(a.key_hash is None or isinstance(a.key_hash, str) and a.key_hash.isascii() for a in found):
            raise ValueError("a key hash that is not a string")
    except FileNotFoundError:
        return []
    except (OSError, ValueError, TypeError) as err:
        raise AssistantFileError(f"cannot read {path}: {type(err).__name__}; correct or delete it") from None
    return found


def write(state_dir, assistants):
    credentials.write_private(state_dir, FILE, [asdict(a) for a in assistants])


@contextlib.contextmanager
def locked(state_dir):
    """Held for a start or a stop, so two at once, also from a second `serve`, do not start two sessions of one assistant."""
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    with open(os.path.join(state_dir, LOCK_FILE), "a") as lock:
        os.chmod(lock.fileno(), 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def session_of(assistant, sessions):
    """The listed background session that is this assistant, or None."""
    return next((s for s in sessions if s.kind == "background" and s.id == assistant.id
                 and os.path.realpath(s.cwd) == assistant.cwd), None)


def listing(state_dir, claude_command):
    """Every recorded assistant with what `claude agents` says of it now. `running`: its process lives (it has a `status`).
    `listed`: `claude agents` has it at all, which is what the terminal needs to attach to it (`attachable`)."""
    recorded = read(state_dir)
    sessions = claude.hand_sessions(claude_command) if recorded else []
    out = []
    for assistant in recorded:
        session = session_of(assistant, sessions)
        out.append(dict(assistant.shown(), running=session is not None and session.status is not None, listed=session is not None,
                        state=session and session.state, status=session and session.status, waiting_for=session and session.waiting_for))
    return out


def attachable(claude_command, state_dir, session):
    """Whether the terminal may attach to `session` (the short id) as an assistant: Switchyard recorded it and `claude agents`
    lists it as running now. One with no process is started again from the page, which checks usage, repository and grants."""
    found = next((a for a in read(state_dir) if a.id == session), None)
    if found is None:
        return False
    listed = session_of(found, claude.hand_sessions(claude_command))
    return listed is not None and listed.status is not None


def start(claude_command, state_dir, config_path, model, project=None, repo=None, refusal=lambda: None, offers=None):
    """(the Assistant, the Launch, or None when it was running already). `refusal()` says why no new session may start now, or
    None; it is asked only when one would. `offers`: the page's TrustOffers, changed under the start's lock; a TrustError then
    carries the offer. Raises Refused, StartError, ClaudeError, or what the files raise."""
    with locked(state_dir), (offers or TrustOffers()).around(project):
        cwd = working_directory(state_dir, config_path, repo)
        recorded = read(state_dir)
        old = next((a for a in recorded if a.project == project), None)
        sessions = claude.hand_sessions(claude_command)
        session = session_of(old, sessions) if old else None
        if old and session and session.status is not None:
            if old.cwd == cwd:
                return old, None
        stray = unrecorded(sessions, recorded, session_name(project), cwd)
        if stray:                               # left by a start that failed: another beside it would be a second one
            raise StartError(f"a session named {session_name(project)} that Switchyard has not recorded runs in {cwd}: stop it by "
                             f"hand with `claude stop {stray.id}`, then start the assistant again")
        why = refusal()
        if why:
            raise StartError(why)
        if old and session:           # one assistant per project; still listed, so stopped before its record is replaced
            why = "had no running process" if session.status is None else "ran in another directory"
            try:
                claude.stop_session(old.id, claude_command)
            except claude.ClaudeError as err:
                if session.status is not None:
                    raise
                # one with no process must not keep the project from a new one
                LOG.warn(f"assistant {old.name}: session {old.id}, which {why}, was not stopped: {err}; stop it by hand with "
                         f"`claude stop {old.id}`")
            else:
                LOG.info(f"assistant {old.name}: stopped session {old.id}, which {why}")
        if old and old.key_hash:          # starting again ends the old session's key, also when this start then fails
            recorded = [replace(a, key_hash=None) if a == old else a for a in recorded]
            write(state_dir, recorded)
        launch = build(claude_command, state_dir, config_path, model, project, repo)
        before = {s.id for s in sessions}
        try:
            output = run(launch)
        except subprocess.TimeoutExpired:       # the session may have been made before `claude` stopped answering
            raise StartError(f"cannot start claude: no answer in {START_TIMEOUT_S} s. "
                             f"{abandon_unanswered(claude_command, launch, before)}") from None
        session = started(claude_command, launch, before, output)
        assert session.id is not None          # `started` returns a session with an id only
        assistant = Assistant(project=project, id=session.id, session_id=session.session_id, name=launch.name, cwd=launch.cwd,
                              started_at=time.time(), key_hash=launch.key_hash)
        try:
            write(state_dir, [*(a for a in recorded if a.project != project), assistant])
        except (OSError, credentials.CredentialsError) as err:     # unrecorded, it could not be stopped from the page
            raise StartError(f"cannot record the assistant: {type(err).__name__}: {err}. "
                             f"{abandon(claude_command, session.id, launch.name)}") from None
    return assistant, launch


def run(launch):
    """Run the start command and return what it printed, without terminal escapes. The environment is the allow-list the stages
    and the terminal run with (S§7.2): no tracker secret reaches the session. Raises TimeoutExpired when it does not answer."""
    try:
        proc = subprocess.run(list(launch.argv), cwd=launch.cwd, env=term.pty_env(), capture_output=True, text=True,
                              errors="replace", timeout=START_TIMEOUT_S, stdin=subprocess.DEVNULL)
    except OSError as err:
        raise StartError(f"cannot start claude: {type(err).__name__}: {err.strerror}") from None
    output = claude.strip_terminal(f"{proc.stdout}\n{proc.stderr}").strip()[-1000:]
    if proc.returncode != 0:
        if "not trusted" in output.lower():          # a path that names "trust" is no refusal
            folders = [launch.cwd, *launch.folders]
            raise TrustError(trust_message(output, folders), untrusted(output, folders))
        raise StartError(f"claude exited {proc.returncode}: {output}")
    return output


def started(claude_command, launch, before, output):
    """The session the start made: a background session that was not listed before, with our name and directory. A listing that
    fails is one of the tries."""
    failed = None
    for attempt in range(LIST_TRIES):
        if attempt:
            time.sleep(LIST_WAIT_S)
        try:
            sessions = claude.hand_sessions(claude_command)
        except claude.ClaudeError as err:
            LOG.warn(f"assistant {launch.name}: listing {attempt + 1} of {LIST_TRIES} after its start failed: {err}")
            failed = err
            continue
        found = [s for s in sessions if s.kind == "background" and s.id and s.id not in before
                 and s.name == launch.name and os.path.realpath(s.cwd) == launch.cwd]
        if len(found) > 1:
            found = [s for s in found if s.id in output]
        if len(found) == 1:
            return found[0]
    why = f" The last failed listing: {failed}." if failed else ""
    raise StartError(f"a session may have been started, but `claude agents` lists no one new session named {launch.name} in "
                     f"{launch.cwd}: look for it there and stop it by hand.{why} Claude Code said: {output or 'nothing'}")


def unrecorded(sessions, recorded, name, cwd):
    """A running background session with this name and directory that is in no record, or None."""
    ids = {a.id for a in recorded}
    return next((s for s in sessions if s.kind == "background" and s.id and s.id not in ids and s.status is not None
                 and s.name == name and os.path.realpath(s.cwd) == cwd), None)


def abandon(claude_command, session_id, name):
    """Stop the session that a failed start made. Returns what the owner is told of it."""
    try:
        claude.stop_session(session_id, claude_command)
    except claude.ClaudeError as err:
        LOG.error(f"assistant {name}: session {session_id} of a failed start was not stopped: {err}")
        return f"Session {session_id} was started and could not be stopped: stop it by hand with `claude stop {session_id}` ({err})."
    LOG.info(f"assistant {name}: stopped session {session_id}, which its failed start had made")
    return f"Session {session_id}, which was started, has been stopped."


def abandon_unanswered(claude_command, launch, before):
    """After a start that did not answer: stop the session it made, if one can be found. Returns what the owner is told."""
    try:
        session = started(claude_command, launch, before, "")
    except StartError as err:
        return str(err)
    assert session.id is not None
    return abandon(claude_command, session.id, launch.name)


def stop_reading(claude_command, state_dir, project):
    """Stop the assistants that read the grants of `project` (its own, and the general one, which reads every grant), after one
    of them was removed. Returns their names."""
    stopped = []
    for assistant in read(state_dir):
        if assistant.project in (project, None) and stop(claude_command, state_dir, assistant.id):
            stopped.append(assistant.name)
    return stopped


def stop(claude_command, state_dir, session):
    """Stop the recorded assistant with the session id `session` (the short id) and forget it. Returns the Assistant, or None
    when Switchyard started no assistant with this id. One that `claude agents` no longer lists is only forgotten."""
    with locked(state_dir):
        recorded = read(state_dir)
        assistant = next((a for a in recorded if a.id == session), None)
        if assistant is None:
            return None
        if session_of(assistant, claude.hand_sessions(claude_command)) is not None:
            claude.stop_session(assistant.id, claude_command)
        else:
            LOG.info(f"assistant {assistant.name}: session {assistant.id} is listed no longer; forgotten")
        write(state_dir, [a for a in recorded if a != assistant])
    return assistant
