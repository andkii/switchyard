"""The one log function (docs/designs/observability.md section 4.1): one line per message on stderr, in a fixed format,
with the known secrets replaced by `***`. It never raises and never calls the store. One thread writes the lines, so a
stderr that accepts nothing (a terminal that stopped reading) holds up that thread alone. `tell_owner` writes the instruction
lines of `serve` to stdout the same way, with a thread of its own; `drain` waits, for a limited time, for both.
"""
import atexit
import os
import select
import stat
import sys
import threading
import time
import traceback
from collections import deque
from collections.abc import Callable
from datetime import datetime

from . import credentials

SOURCES = ("collector", "scheduler", "tracker", "store", "runner", "workflow", "retention", "web")
MAX_MESSAGE = 2000          # characters of a message kept; the rest is counted in `…(+N)`
HOOK_MESSAGE_MAX = 300      # characters of an uncaught exception's message kept
HOOK_FRAMES = 12            # innermost frames of the main thread's uncaught exception that are logged
HOOK_CHAIN = 5              # exceptions of its chain that are logged
SECRETS_TTL_S = 5           # the provider is called at most this often
DESTINATION_FILE = "log-destination.json"    # in state_dir: {pid, started_at, kind, path}, where the server logs (observability.md 4.5)

MAX_PENDING = 1000          # lines that wait for the writer; a line logged while that many wait is dropped and counted
WRITE_WAIT_S = 0.5          # how long a log call waits for its line to be written before stderr counts as stalled
DRAIN_S = 2.0               # how long the end of the process and a restart wait for the lines still to be written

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


def _format(level, source, context, text):
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S%z")
    return f"{stamp} {level} {source} {context}{text}\n"


class _HalfLine(Exception):
    """A write failed after part of its text was taken: the stream now ends in the middle of a line."""


def _emit(stream, text):
    """Write `text` to `stream`, blocking for as long as it takes. A stream with a descriptor is written through the descriptor:
    a write blocked inside the stream's buffer would hold its lock, and a flush elsewhere (also the one at exit) would hang on it.
    Raises `_HalfLine` when the descriptor took part of `text` before the write failed."""
    try:
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError):       # no descriptor (an in-memory stream), or a closed one: write raises then
        stream.write(text)
        stream.flush()
        return
    data = text.encode(getattr(stream, "encoding", None) or "utf-8", "backslashreplace")
    size = len(data)
    try:
        while data:
            try:
                data = data[os.write(fd, data):]
            except BlockingIOError:         # another process made the terminal non-blocking: wait, so no line is left half written
                select.select([], [fd], [])
    except Exception as err:
        if len(data) < size:
            raise _HalfLine from err
        raise


class _Writer:
    """The lines on their way to one stream (stderr; stdout has a writer of its own), in order, and the one thread that writes
    them. A line is dropped when MAX_PENDING
    wait already, when there is no writer thread and none can be started, or when writing it fails; the next line that can be
    written is preceded by one that says how many were. A writer with `tell` writes no such line to its stream: `tell(why)` is
    called for each line dropped, when it is dropped."""

    def __init__(self, tell: Callable[[str], None] | None = None):
        self.tell = tell
        self.ready = threading.Condition()      # guards the names below; never held during a write
        self.pending = deque()                  # (stream, line, lines dropped just before it, set when it was dealt with)
        self.overflow = 0                       # dropped since the last line that was queued
        self.stream: object = None              # the stream the dropped lines were meant for: another one is not told of them
        self.stalled = False                    # a caller waited in vain: none waits until the queue has run empty
        self.thread: threading.Thread | None = None
        self.busy = False                       # the thread has taken a line and has not finished with it
        self.cut: object = None                # the stream that ends in half a line; the writer thread's alone

    def put(self, stream, line):
        done, why = threading.Event(), None
        with self.ready:
            if stream is not self.stream:
                self.stream, self.overflow = stream, 0
            if self.thread is None or not self.thread.is_alive():      # also in a forked child, which has no writer
                thread = threading.Thread(target=self.run, name="log-writer", daemon=True)
                try:
                    thread.start()
                except Exception:       # no thread to be had: counted, not written here, where a stalled stderr would hold the caller
                    why = "no writer thread"
                else:
                    self.thread = thread
            if why is None and len(self.pending) >= MAX_PENDING:
                why = "too many lines wait"
            if why is None:
                self.pending.append((stream, line, self.overflow, done))
                self.overflow = 0
                self.ready.notify_all()         # a `drain` may wait on the same condition
            elif self.tell is None:
                self.overflow += 1
            wait = not self.stalled
        if why is not None:
            if self.tell is not None:       # outside the lock: it logs, which may wait for stderr
                self.tell(why)
            return
        if wait and not done.wait(WRITE_WAIT_S):     # written when the call returns, as long as stderr takes it
            with self.ready:
                if not done.is_set():
                    self.stalled = True

    def run(self):
        lost, last = 0, None                    # lines not yet told of, and the stream they were meant for
        while True:
            with self.ready:
                while not self.pending:
                    self.ready.wait()
                stream, line, gap, done = self.pending.popleft()
                self.busy = True
            if stream is not last:
                lost, last = 0, stream
            lost = self.report(stream, lost + gap)
            try:
                self.emit(stream, line)
            except Exception as err:            # closed or gone: nothing to report it to now, so it is counted
                if self.tell is None:
                    lost += 1
                else:                           # before `done` and `busy`, so that a `drain` waits for this too
                    self.tell(type(err.__cause__ or err).__name__)      # the type only: the line may hold the token
            else:
                with self.ready:
                    gap = 0
                    if not self.pending and self.stream is stream:      # nothing follows: say now what did not fit
                        gap, self.overflow = self.overflow, 0
                lost = self.report(stream, lost + gap)
            with self.ready:
                if not self.pending:
                    self.stalled = False
                done.set()                      # under the lock, so a caller that gives up now does not mark a stall
                self.busy = False
                self.ready.notify_all()

    def drain(self, timeout):
        """Wait until every line that was queued has been dealt with, `timeout` seconds at most."""
        with self.ready:
            if self.thread is not None and self.thread.is_alive():
                self.ready.wait_for(lambda: not self.pending and not self.busy, timeout)

    def emit(self, stream, text):
        """`_emit`, after ending the half line a failed write left on `stream`, so that `text` is not joined to it."""
        if stream is self.cut:
            _emit(stream, "\n")
            self.cut = None
        try:
            _emit(stream, text)
        except _HalfLine:
            self.cut = stream
            raise

    def report(self, stream, dropped):
        """Say that `dropped` lines are missing; returns the number still to be told of."""
        if dropped:
            try:
                self.emit(stream, _format("WARN", "web", "", f"{dropped} log line(s) could not be written and were dropped"))
            except Exception:
                return dropped
        return 0


def _owner_line_lost(why):
    """Say in the log, on stderr, that an instruction line is missing on stdout: stdout takes instructions, not log lines, and the
    start has no later line that could tell of it."""
    logger("web").warn(f"an instruction line could not be written to stdout ({why}); "
                       "`switchyard url` prints the page's URL with the token")


_writer = _Writer()             # stderr: the log
_owner = _Writer(_owner_line_lost)      # stdout: apart, so that a stdout nobody reads does not hold up the log


def tell_owner(text):
    """One instruction line of `serve` on stdout, as it is: no log line, and nothing replaced by `***`, since the URL carries the
    token on purpose. It holds up the caller as little as a log call does, and like one it never raises."""
    try:
        stream = sys.stdout
        if stream is None:
            _owner_line_lost("no stdout")
        else:
            _owner.put(stream, f"{text}\n")
    except Exception:           # a closed stdout leaves nobody to tell
        pass


def drain():
    """Wait until the lines for stderr and stdout are written, DRAIN_S in all at most: the writer threads end with the process,
    and their lines with them. Run at exit, and by the restart before it replaces the process, which runs no exit handler."""
    deadline = time.monotonic() + DRAIN_S
    for writer in (_writer, _owner):
        writer.drain(max(0.0, deadline - time.monotonic()))


atexit.register(drain)          # after the excepthook has logged a crash, while daemon threads still run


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
            line = _format(level, self.source, f"[{context}] " if context else "", one_line(text))
            stream = sys.stderr
            if stream is not None:
                _writer.put(stream, line)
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
