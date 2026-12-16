"""Tracker credentials: declared in the config, stored in `state_dir/credentials.json` (design workflow.md section 5C.1).

The file is a JSON object name -> string, mode 0600 in a 0700 directory. `tracker.run` reads it on every call and puts the
declared names of its own tracker in the adapter's environment; the page sets and clears values; nothing returns a secret's value."""
import json
import os
import re
import secrets as token_source
import threading
import urllib.parse

NAME = re.compile(r"[A-Z][A-Z0-9_]*")
MAX_VALUE_BYTES = 4096
MIN_SECRET_CHARS = 8
# Names whose value changes what a process runs or where its traffic goes, whatever the prefix (compared in capitals).
DENIED_PREFIXES = ("LD_", "DYLD_", "PYTHON", "SWITCHYARD_", "GIT_", "NODE_", "PERL", "RUBY", "JAVA_", "BASH_", "SSL_", "LC_")
DENIED_SUFFIXES = ("_PROXY", "_CA_BUNDLE", "_CERT_FILE")
DENIED_NAMES = {"PATH", "HOME", "USER", "SHELL", "LANG", "TERM", "IFS", "ENV", "TMPDIR", "PWD", "LOGNAME"}
FILE = "credentials.json"
LOCK = threading.Lock()


class CredentialsError(RuntimeError):
    pass


def path(state_dir):
    return os.path.join(state_dir, FILE)


def check_name(where, tracker, name):
    """ConfigError text for a declared name that is not allowed, else None."""
    if not isinstance(name, str) or not NAME.fullmatch(name):
        return f"{where}: {name!r} must match [A-Z][A-Z0-9_]*"
    prefix = re.sub(r"[^A-Z0-9]", "_", tracker.upper()) + "_"
    if not name.startswith(prefix) or name == prefix:
        return f"{where}: {name!r} must begin with {prefix!r} (the table's id) and continue"
    if name in DENIED_NAMES or name.startswith(DENIED_PREFIXES) or name.endswith(DENIED_SUFFIXES):
        return f"{where}: {name!r} could change what the adapter runs or where its traffic goes"
    return None


def read(state_dir):
    """The stored values, {} when there is no file. A file that is not an object of non-empty strings is an error: a
    half-trusted file is worse than a clear message."""
    try:
        with open(path(state_dir)) as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as err:
        raise CredentialsError(f"cannot read {path(state_dir)}: {err}") from None
    if not isinstance(data, dict) or not all(isinstance(k, str) and isinstance(v, str) and v and "\0" not in v for k, v in data.items()):
        raise CredentialsError(f"{path(state_dir)} must be a JSON object of non-empty strings")
    return data


def write_all(state_dir, data):
    """Atomic: a random temporary file in the same directory (0600, never an existing one), fsync, rename, fsync of the directory."""
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    st = os.stat(state_dir)
    if st.st_mode & 0o777 != 0o700:
        if st.st_uid != os.getuid():
            raise CredentialsError(f"{state_dir} is not yours and is not mode 0700: not storing credentials there")
        os.chmod(state_dir, 0o700)
    target = path(state_dir)
    temp = f"{target}.{token_source.token_hex(8)}.tmp"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.rename(temp, target)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    dir_fd = os.open(state_dir, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def declared(config):
    """Every declared name, once: [{"name", "secret", "trackers"}], in config order."""
    seen = {}
    for tracker_id, command in config.trackers.items():
        for names, secret in ((getattr(command, "env", ()), False), (getattr(command, "secrets", ()), True)):
            for name in names:
                seen.setdefault(name, {"name": name, "secret": secret, "trackers": []})["trackers"].append(tracker_id)
    return list(seen.values())


def valid_value(entry, value):
    if not isinstance(value, str) or not value:
        return "a value is a non-empty string"
    if "\0" in value or len(value.encode()) > MAX_VALUE_BYTES:
        return f"a value has no NUL and at most {MAX_VALUE_BYTES} bytes"
    if entry["secret"] and len(value) < MIN_SECRET_CHARS:
        return f"a secret has at least {MIN_SECRET_CHARS} characters"
    return None


def set_value(config, name, value):
    """Store one declared name. Returns None, or the reason it was refused. Names the config no longer declares are dropped."""
    entry = next((d for d in declared(config) if d["name"] == name), None)
    if entry is None:
        return f"{name!r} is not declared by any tracker in the config"
    problem = valid_value(entry, value)
    if problem:
        return problem
    with LOCK:
        data = {k: v for k, v in read(config.server.state_dir).items() if k in {d["name"] for d in declared(config)}}
        data[name] = value
        write_all(config.server.state_dir, data)
    return None


def clear_value(config, name):
    if not any(d["name"] == name for d in declared(config)):
        return f"{name!r} is not declared by any tracker in the config"
    with LOCK:
        data = {k: v for k, v in read(config.server.state_dir).items() if k in {d["name"] for d in declared(config)} and k != name}
        write_all(config.server.state_dir, data)
    return None


def listing(config):
    """For the page: each declared name with its source. A secret's value is never in it."""
    try:
        stored = read(config.server.state_dir)
        error = None
    except CredentialsError as err:
        stored, error = {}, str(err)
    out = []
    for entry in declared(config):
        name = entry["name"]
        source = "stored" if name in stored else "environment" if os.environ.get(name) else "unset"
        row = dict(entry, source=source)
        if not entry["secret"] and name in stored:
            row["value"] = stored[name]
        out.append(row)
    return {"credentials": out, "error": error}


def env_for(command, environ=os.environ):
    """The environment for one tracker call: the server's, plus the stored values of this tracker's own declared names."""
    env = dict(environ)
    names = [*getattr(command, "env", ()), *getattr(command, "secrets", ())]
    state_dir = getattr(command, "state_dir", None)
    if names and state_dir:
        stored = read(state_dir)                      # CredentialsError: the call fails with the file's problem
        env.update({n: stored[n] for n in names if n in stored})
    return env


def scrub(text, command, environ=os.environ):
    """`text` with every declared secret's value (stored or from the environment: raw, URL-quoted, JSON-escaped) as `***`."""
    names = getattr(command, "secrets", ())
    if not names or not text:
        return text
    values = set()
    try:
        stored = read(command.state_dir) if getattr(command, "state_dir", None) else {}
    except CredentialsError:
        stored = {}
    for name in names:
        for value in (stored.get(name), environ.get(name)):
            if value:
                values.update((value, urllib.parse.quote(value, safe=""), json.dumps(value)[1:-1]))
    for value in sorted(values, key=len, reverse=True):      # the longest first: a short one inside a long one must not split it
        text = text.replace(value, "***")
    return text
