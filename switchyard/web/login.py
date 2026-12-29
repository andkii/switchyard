"""The short login code that the page exchanges for the token (S§9.2).

`state_dir/login.json` (0600) holds a salted PBKDF2 hash of the code, never the code, with the count of wrong tries and the time
until which further tries are refused. The count is one for all clients and is in the file, so a restart does not clear it.
"""
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import threading
import time
from typing import Any

from ..core import credentials

FILE = "login.json"
CODE = re.compile(r"[!-~]{6}")          # six printable ASCII characters, no space
ITERATIONS = 600_000
MAX_ITERATIONS = 10_000_000             # a stored count above this is damage: one try would hold the lock too long
HASH_BYTES = 32                         # SHA-256
FREE_TRIES = 5                          # the wrong code that reaches this count starts the first wait
FIRST_WAIT_S = 60                       # doubled by every wrong code after it
MAX_WAIT_S = 86400
LOCK = threading.Lock()                 # one try at a time, so parallel requests cannot outrun the count


class LoginError(RuntimeError):
    pass


def path(state_dir):
    return os.path.join(state_dir, FILE)


def digest(code, salt, iterations):
    return hashlib.pbkdf2_hmac("sha256", code.encode("utf-8", "surrogatepass"), salt, iterations)


def read(state_dir) -> dict[str, Any] | None:
    """The stored record, None when no code is set. A file that cannot be used is a LoginError: the exchange stays closed."""
    try:
        with open(path(state_dir)) as f:
            data = json.load(f)
        if data is None:
            raise ValueError("empty record")
        record = {"salt": bytes.fromhex(data["salt"]), "hash": bytes.fromhex(data["hash"]), "iterations": int(data["iterations"]),
                  "failures": int(data["failures"]), "locked_until": float(data["locked_until"])}
        if not (len(record["hash"]) == HASH_BYTES and 1 <= record["iterations"] <= MAX_ITERATIONS and record["failures"] >= 0
                and math.isfinite(record["locked_until"])):
            raise ValueError("a value no try can use")
        return record
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as err:      # OverflowError: int() of an infinite number
        raise LoginError(f"cannot read {path(state_dir)}: {type(err).__name__}; set the login code again") from None


def write(state_dir, record):
    credentials.write_private(state_dir, FILE, dict(record, salt=record["salt"].hex(), hash=record["hash"].hex()))


def set_code(state_dir, code):
    """Store the hash of `code` (which matches CODE) with no wrong tries."""
    salt = secrets.token_bytes(16)
    with LOCK:
        write(state_dir, {"salt": salt, "hash": digest(code, salt, ITERATIONS), "iterations": ITERATIONS, "failures": 0, "locked_until": 0})


def clear(state_dir):
    with LOCK:
        try:
            os.unlink(path(state_dir))
        except FileNotFoundError:
            pass


def attempt(state_dir, code):
    """One try. (outcome, seconds until the next try is taken): outcome is "ok", "wrong", "locked" (the code was not looked at)
    or "closed" (no code is set). A failure to store the count raises, so no try goes uncounted."""
    with LOCK:
        record = read(state_dir)
        if record is None:
            return "closed", 0
        now = time.time()
        if now < record["locked_until"]:
            return "locked", int(record["locked_until"] - now) + 1
        if hmac.compare_digest(digest(code, record["salt"], record["iterations"]), record["hash"]):
            if record["failures"]:
                write(state_dir, dict(record, failures=0, locked_until=0))
            return "ok", 0
        failures = record["failures"] + 1
        wait = 0 if failures < FREE_TRIES else min(FIRST_WAIT_S * 2 ** min(failures - FREE_TRIES, 20), MAX_WAIT_S)
        write(state_dir, dict(record, failures=failures, locked_until=now + wait if wait else 0))
        return "wrong", wait
