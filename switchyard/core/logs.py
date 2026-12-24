"""The one log function (docs/designs/observability.md section 4.1): one line per message on stderr, in a fixed format,
with the known secrets replaced by `***`. It never raises and never calls the store.
"""
import os
import stat
import sys
import threading
import time
import traceback
from datetime import datetime

from . import credentials

SOURCES = ("collector", "scheduler", "tracker", "store", "runner", "workflow", "retention", "web")
MAX_MESSAGE = 2000          # characters of a message kept; the rest is counted in `…(+N)`
HOOK_MESSAGE_MAX = 300      # characters of an uncaught exception's message kept
HOOK_FRAMES = 12            # innermost frames of the main thread's uncaught exception that are logged
HOOK_CHAIN = 5              # exceptions of its chain that are logged
SECRETS_TTL_S = 5           # the provider is called at most this often
DESTINATION_FILE = "log-destination.json"    # in state_dir: {pid, started_at, kind, path}, where the server logs (observability.md 4.5)

_write_lock = threading.Lock()      # one line at a time, so two threads never interleave
_secrets_lock = threading.Lock()    # guards the four names below; never held while the provider runs
_generation = 0                     # moved by forget_secrets and set_secrets


class _Refreshing(threading.local):
    on = False


_refreshing = _Refreshing()
_provider = None
_values = ()
_fetched_at = None                  # time.monotonic() of the last call of the provider; None: call it on the next line


def set_secrets(provider):
    """`provider()` returns the strings to replace by `***`. Called by `serve` once; nothing is replaced until then."""
    global _provider, _values, _fetched_at, _generation
    with _secrets_lock:
        _provider, _values, _fetched_at, _generation = provider, (), None, _generation + 1


def forget_secrets():
    """Mark the cached values stale: the next line calls the provider again. The old values stay in use until then, and if the provider
    raises, so a line logged in between is still scrubbed of what was known."""
    global _fetched_at, _generation
    with _secrets_lock:
        _fetched_at = None
        _generation += 1            # a refresh under way may have read the old values: its answer is not cached


def _secrets():
    """The values to replace. Only a finished refresh counts, so a thread that finds the cache stale calls the provider itself,
    also while another thread does: it neither uses the older values nor waits (a waiter could hold the log handler's lock)."""
    global _values, _fetched_at
    with _secrets_lock:
        provider, now, generation = _provider, time.monotonic(), _generation
        if provider is None:
            return ()
        if _refreshing.on or (_fetched_at is not None and now - _fetched_at < SECRETS_TTL_S):
            return _values
    _refreshing.on = True           # a provider that logs is not called again from inside itself
    try:
        fresh = tuple(v for v in provider() if isinstance(v, str))
    except Exception:               # keep what was cached; the next line after the interval tries again
        fresh = None
    finally:
        _refreshing.on = False
    with _secrets_lock:
        if generation == _generation:
            _fetched_at = now
            if fresh is not None:
                _values = fresh
        return _values if fresh is None else fresh


def known_secrets():
    """The values to keep out of what is written (the cached provider answer; `()` before `set_secrets`). Never raises."""
    return _secrets()


def _cut(text):
    if len(text) > MAX_MESSAGE:
        text = f"{text[:MAX_MESSAGE]}…(+{len(text) - MAX_MESSAGE})"
    return text


def one_line(text):
    """`text` as one printable line: CR and LF become `\\n`, other unprintable characters `?`, cut at MAX_MESSAGE."""
    text = "".join("\\n" if ch in "\r\n" else ch if ch.isprintable() else "?" for ch in text.strip())
    return _cut(text) or "(no message)"


def _word(value, secrets, width=None):
    text = credentials.scrub_values(str(value), secrets)           # the whole value, before any cut
    if width:
        text = text[:width]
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
            context = " ".join(f"{name}={_word(value, secrets, width)}" for name, value, width in (("run", run, 8), ("wf", wf, 8),
                                                                                         ("task", task, None))
                               if value)
            stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S%z")
            line = f"{stamp} {level} {self.source} {f'[{context}] ' if context else ''}{one_line(text)}\n"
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


def destination():
    """Where descriptor 2, the log, goes (observability.md 4.5): {"kind": file, journal, terminal, pipe or null, "path": the file's
    path, or None where it is not a file or the system has no /proc}."""
    try:
        st = os.fstat(2)
    except OSError:                                 # closed: nothing is kept
        return {"kind": "null", "path": None}
    path = None
    if stat.S_ISREG(st.st_mode):
        kind = "file"
        try:
            path = os.readlink("/proc/self/fd/2")
        except OSError:                             # macOS and BSD have no /proc: doctor says the path is not known
            pass
    elif stat.S_ISSOCK(st.st_mode) and os.environ.get("JOURNAL_STREAM") == f"{st.st_dev}:{st.st_ino}":
        kind = "journal"
    elif os.isatty(2):
        kind = "terminal"
    elif stat.S_ISCHR(st.st_mode) and st.st_rdev == os.stat(os.devnull).st_rdev:
        kind = "null"
    else:                                           # a FIFO, or a socket that is not the journal's: another process reads it
        kind = "pipe"
    return {"kind": kind, "path": path}


def install_hooks(store):
    """Report an exception that nothing caught (observability.md 4.6): a `background_error` event and its ERROR line, or the line
    alone when there is no `store`. Replaces `threading.excepthook` and `sys.excepthook`. Python's default hook is not run: it would print the message and the
    traceback as they are, secrets included, also for a KeyboardInterrupt, whose chain may hold another exception. For the main thread
    further lines say where the exception and each one it was raised from or during came from."""
    def report(where, kind, value):
        try:
            try:
                message = str(value)
            except Exception:
                message = "(no message)"
            message = credentials.scrub_values(message, _secrets())[:HOOK_MESSAGE_MAX]      # the whole text, before it is cut
            if store is None:
                logger("web").error(f"uncaught exception in {where}: {kind.__name__}: {message}")
            else:                                   # writes the ERROR line itself, and never raises
                store.failure("background_error", {"where": where, "error_type": kind.__name__, "error": message}, throttle=True)
        except Exception:                           # a hook that raises would only hide what it was reporting
            pass

    def in_thread(args):
        if args.exc_type is not SystemExit:         # how a thread ends itself on purpose; the default hook ignores it too
            report(args.thread.name if args.thread else "thread", args.exc_type, args.exc_value)

    def in_main(kind, value, trace):
        interrupt = issubclass(kind, KeyboardInterrupt)     # no event: the owner or a signal stopped the server
        if not interrupt:
            report("main", kind, value)
        try:                                        # types, files, lines and functions only: neither messages nor source lines
            error, seen = value, set()
            what = "interrupted" if interrupt else "uncaught exception"
            while error is not None and id(error) not in seen and len(seen) < HOOK_CHAIN:
                frames = traceback.StackSummary.extract(traceback.walk_tb(trace), lookup_lines=False)[-HOOK_FRAMES:]
                logger("web").error(f"{what} in main: {type(error).__name__} raised at " + (" < ".join(
                    f"{os.path.basename(os.path.dirname(f.filename))}/{os.path.basename(f.filename)}:{f.lineno} {f.name}"
                    for f in reversed(frames)) or "an unknown place"))
                seen.add(id(error))
                error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
                trace = error.__traceback__ if error is not None else None
                what = "while handling, in the exception before it,"
        except Exception as failed:
            try:
                logger("web").error(f"where the exception in main came from could not be written: {type(failed).__name__}")
            except Exception:
                pass

    threading.excepthook = in_thread
    sys.excepthook = in_main
