"""The one log function (docs/designs/observability.md section 4.1): one line per message on stderr, in a fixed format,
with the known secrets replaced by `***`. It never raises and never calls the store.
"""
import sys
import threading
import time
from datetime import datetime

from . import credentials

SOURCES = ("collector", "scheduler", "tracker", "store", "runner", "workflow", "retention", "web")
MAX_MESSAGE = 2000          # characters of a message kept; the rest is counted in `…(+N)`
SECRETS_TTL_S = 5           # the provider is called at most this often

_write_lock = threading.Lock()      # one line at a time, so two threads never interleave
_secrets_lock = threading.Lock()    # guards the four names below; never held while the provider runs
_provider = None
_values = ()
_fetched_at = None                  # time.monotonic() of the last call of the provider; None: call it on the next line


def set_secrets(provider):
    """`provider()` returns the strings to replace by `***`. Called by `serve` once; nothing is replaced until then."""
    global _provider, _values, _fetched_at
    with _secrets_lock:
        _provider, _values, _fetched_at = provider, (), None


def forget_secrets():
    """Drop the cached values: the next line calls the provider again."""
    global _values, _fetched_at
    with _secrets_lock:
        _values, _fetched_at = (), None


def _secrets():
    global _values, _fetched_at
    with _secrets_lock:
        provider, now = _provider, time.monotonic()
        if provider is None:
            return ()
        if _fetched_at is not None and now - _fetched_at < SECRETS_TTL_S:
            return _values
        _fetched_at = now           # claimed before the call: a provider that logs, or raises, is not called again at once
    try:
        fresh = tuple(v for v in provider() if isinstance(v, str))
    except Exception:               # keep what was cached; the next line after the interval tries again
        return _values
    with _secrets_lock:
        _values = fresh
    return fresh


def _cut(text):
    if len(text) > MAX_MESSAGE:
        text = f"{text[:MAX_MESSAGE]}…(+{len(text) - MAX_MESSAGE})"
    return text


def _one_line(text):
    text = "".join("\\n" if ch in "\r\n" else ch if ch.isprintable() else "?" for ch in text.strip())
    return _cut(text) or "(no message)"


def _word(value, secrets):
    text = credentials.scrub_values(str(value), secrets)
    return _cut("".join(ch if ch.isprintable() and not ch.isspace() else "_" for ch in text))


class Logger:
    def __init__(self, source):
        self.source = source

    def info(self, message, *, run=None, wf=None, task=None):
        self._write("INFO", message, run, wf, task)

    def warn(self, message, *, run=None, wf=None, task=None):
        self._write("WARN", message, run, wf, task)

    def error(self, message, *, run=None, wf=None, task=None):
        self._write("ERROR", message, run, wf, task)

    def _write(self, level, message, run, wf, task):
        try:
            secrets = _secrets()
            text = credentials.scrub_values(str(message), secrets)     # the whole text, before it is cut
            context = " ".join(f"{name}={_word(value, secrets)}" for name, value in (("run", run and str(run)[:8]),
                                                                           ("wf", wf and str(wf)[:8]), ("task", task))
                               if value)
            stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S%z")
            line = f"{stamp} {level} {self.source} {f'[{context}] ' if context else ''}{_one_line(text)}\n"
            with _write_lock:
                stream = sys.stderr
                stream.write(line)
                stream.flush()
        except Exception:           # a closed stderr leaves nothing to report to, and the log must not fail its caller
            pass


def logger(name):
    if name not in SOURCES:
        raise ValueError(f"unknown log source {name!r}: one of {', '.join(SOURCES)}")
    return Logger(name)
