"""Live terminal of a background Claude session over a WebSocket. Design: docs/designs/workflow.md section 4.2.

The browser's WebSocket API cannot set headers, so the token is the first text message. After it, text messages
are control messages (`{"resize": [cols, rows]}`) and binary messages are input bytes for the PTY; output bytes
go to the browser as binary messages. The PTY runs `claude attach <id>`, or, for a trust terminal (assistant.md
8.2), plain `claude` in a folder. When the socket closes, the PTY's process group gets SIGHUP: an attached
background session keeps running, and a trust terminal's `claude` ends.

Framing follows RFC 6455: server frames are never masked, client frames always are (section 5.1).
"""
import base64
import fcntl
import hashlib
import hmac
import json
import os
import pty
import signal
import socket
import sqlite3
import struct
import termios
import threading
import time

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"       # RFC 6455 section 1.3
TOKEN_WAIT_S = 5
EXIT_WAIT_S = 5                # after SIGHUP, how long `claude attach` gets to exit before SIGKILL
TAKEOVER_WAIT_S = EXIT_WAIT_S + 1
MAX_MESSAGE = 65536            # a pasted block of text; the PTY takes it in one write
READ_CHUNK = 65536
# The stage environment allow-list of switchyard.md section 7.2, with the terminal type xterm.js emulates.
ENV_KEYS = ("HOME", "PATH", "LANG", "USER")
CLOSE_NORMAL, CLOSE_GOING_AWAY, CLOSE_PROTOCOL, CLOSE_TOO_BIG = 1000, 1001, 1002, 1009
CLOSE_FAILED = 1011                                  # RFC 6455 section 7.4.1: the server met an error
CLOSE_TOKEN, CLOSE_TAKEN_OVER = 4401, 4409
OP_CONT, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA


class ProtocolError(Exception):
    def __init__(self, code, reason):
        super().__init__(reason)
        self.code = code


class Closed(Exception):
    """The peer sent a close frame or the connection ended."""


def accept_key(key):
    """Sec-WebSocket-Accept for a Sec-WebSocket-Key (RFC 6455 section 4.2.2)."""
    return base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()


def key_ok(key):
    """A Sec-WebSocket-Key is the base64 of 16 bytes (RFC 6455 section 4.1)."""
    try:
        return len(base64.b64decode(key, validate=True)) == 16
    except (ValueError, TypeError):
        return False


def frame(opcode, payload=b""):
    """One final, unmasked server frame."""
    n = len(payload)
    if n < 126:
        head = struct.pack("!BB", 0x80 | opcode, n)
    elif n < 65536:
        head = struct.pack("!BBH", 0x80 | opcode, 126, n)
    else:
        head = struct.pack("!BBQ", 0x80 | opcode, 127, n)
    return head + payload


def read_exact(rfile, n):
    data = rfile.read(n)
    if len(data) != n:
        raise Closed()
    return data


def read_frame(rfile):
    """(fin, opcode, payload) of one client frame; client frames must be masked (RFC 6455 section 5.1)."""
    b0, b1 = read_exact(rfile, 2)
    if b0 & 0x70:
        raise ProtocolError(CLOSE_PROTOCOL, "reserved bits set")
    if not b1 & 0x80:
        raise ProtocolError(CLOSE_PROTOCOL, "client frame not masked")
    n = b1 & 0x7F
    if n == 126:
        n = struct.unpack("!H", read_exact(rfile, 2))[0]
    elif n == 127:
        n = struct.unpack("!Q", read_exact(rfile, 8))[0]
    if n > MAX_MESSAGE:
        raise ProtocolError(CLOSE_TOO_BIG, "message too big")
    mask = read_exact(rfile, 4)
    data = read_exact(rfile, n)
    return bool(b0 & 0x80), b0 & 0x0F, bytes(b ^ mask[i % 4] for i, b in enumerate(data))


def read_message(rfile, send):
    """(opcode, payload) of the next data message, joining fragments and answering pings on the way."""
    opcode, parts = None, []
    while True:
        fin, op, payload = read_frame(rfile)
        if op == OP_CLOSE:
            raise Closed()
        if op == OP_PING:
            send(frame(OP_PONG, payload))
            continue
        if op == OP_PONG:
            continue
        if op in (OP_TEXT, OP_BINARY) and opcode is None:
            opcode = op
        elif op != OP_CONT or opcode is None:
            raise ProtocolError(CLOSE_PROTOCOL, f"unexpected opcode {op}")
        parts.append(payload)
        if sum(map(len, parts)) > MAX_MESSAGE:
            raise ProtocolError(CLOSE_TOO_BIG, "message too big")
        if fin:
            return opcode, b"".join(parts)


def close_frame(code, reason=""):
    return frame(OP_CLOSE, struct.pack("!H", code) + reason.encode()[:120])


def pty_env():
    env = {k: os.environ[k] for k in ENV_KEYS if k in os.environ}
    if os.environ.get("CLAUDE_CONFIG_DIR"):       # the sessions live there, and `claude agents` and `stop` inherit it
        env["CLAUDE_CONFIG_DIR"] = os.environ["CLAUDE_CONFIG_DIR"]
    env["TERM"] = "xterm-256color"
    return env


def shut_reads(sock):
    try:
        sock.shutdown(socket.SHUT_RD)
    except OSError:
        pass                           # the connection is already gone


def set_size(fd, cols, rows):
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


class Viewer:
    """One open terminal: a socket, and once the token is accepted, a PTY running `claude attach <id>`, or plain `claude` in
    `folder` when one is given (assistant.md 8.2): that process is the viewer's own and ends with it."""

    def __init__(self, session_id, sock, log, folder: str | None = None):
        self.session_id, self.sock, self.log, self.folder = session_id, sock, log, folder
        self.runs = "claude attach" if folder is None else "claude"      # for the log lines
        self.lock = threading.Lock()   # the PTY pump and the reader both send frames
        self.pid: int | None = None
        self.fd = -1                   # the PTY's descriptor once `start` has run
        self.pumper: threading.Thread | None = None
        self.done = threading.Event()  # set when the PTY process is gone
        # The PTY fd is closed by whichever of its two users ends last: the pump (reads) or the reader of the
        # socket (writes keystrokes and resizes). Closing it earlier would let the other use a reused fd number.
        self.fd_lock = threading.Lock()
        self.fd_users = 2

    def send(self, data):
        with self.lock:
            self.sock.sendall(data)

    def close(self, code, reason):
        """Send a close frame and end the connection; the reader then sees the socket end."""
        try:
            self.send(close_frame(code, reason))
        except OSError:
            pass
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def start(self, command):
        pid, fd = pty.fork()
        if pid == 0:                   # child: the session leader of a new session, with the PTY as its terminal
            try:
                if self.folder is not None:
                    os.chdir(self.folder)
                os.execvpe(command, [command] if self.folder is not None else [command, "attach", self.session_id], pty_env())
            finally:
                os._exit(127)
        self.pid, self.fd = pid, fd
        self.log("terminal %s: started %s (pid %d)", self.session_id, self.runs, pid)
        self.pumper = threading.Thread(target=self.pump, daemon=True)
        self.pumper.start()

    def pump(self):
        """PTY output to the socket until the PTY's process exits (EIO on the master) or the socket fails."""
        reason = "session ended"
        while True:
            try:
                data = os.read(self.fd, READ_CHUNK)
            except OSError:
                data = b""
            if not data:
                break
            try:
                self.send(frame(OP_BINARY, data))
            except OSError:
                reason = None
                break
        self.release_fd()
        if reason:
            self.log("terminal %s: %s exited", self.session_id, self.runs)
            self.close(CLOSE_NORMAL, reason)

    def release_fd(self):
        with self.fd_lock:
            self.fd_users -= 1
            if self.fd_users == 0:
                os.close(self.fd)

    def input(self, opcode, payload):
        if opcode == OP_BINARY:
            while payload:
                payload = payload[os.write(self.fd, payload):]
            return
        try:
            cols, rows = json.loads(payload)["resize"]
        except (ValueError, KeyError, TypeError):
            raise ProtocolError(CLOSE_PROTOCOL, "unknown control message") from None
        if not (isinstance(cols, int) and isinstance(rows, int) and 0 < cols < 1000 and 0 < rows < 1000):
            raise ProtocolError(CLOSE_PROTOCOL, "resize out of range")
        set_size(self.fd, cols, rows)

    def stop(self):
        """SIGHUP to the PTY's process group, as a closed terminal window does; an attached session keeps running."""
        if self.pid is None:
            self.done.set()
            return
        try:
            os.killpg(self.pid, signal.SIGHUP)
            deadline = time.monotonic() + EXIT_WAIT_S
            while os.waitpid(self.pid, os.WNOHANG) == (0, 0):
                if time.monotonic() > deadline:
                    self.log("terminal %s: %s ignored SIGHUP for %ds; killed", self.session_id, self.runs, EXIT_WAIT_S)
                    os.killpg(self.pid, signal.SIGKILL)
                    os.waitpid(self.pid, 0)
                    break
                time.sleep(0.05)
        except (ProcessLookupError, ChildProcessError):
            pass                       # it exited (and was reaped) between the checks
        finally:
            self.release_fd()          # the socket's reader is done with the fd
            self.log("terminal %s: detached", self.session_id)
            self.done.set()


class Terminals:
    """Open terminals, at most one per session and `max_open` in all."""

    def __init__(self, max_open, command, token):
        self.max_open, self.command, self.token = max_open, command, token
        self.lock = threading.Lock()
        self.open = {}                 # session id -> Viewer
        self.waiting = 0               # upgraded connections whose token has not come yet

    def close_all(self, code, reason):
        """Close every open viewer (the server is about to re-exec itself)."""
        with self.lock:
            viewers = list(self.open.values())
        for viewer in viewers:
            viewer.close(code, reason)

    def reserve(self, session_id):
        """Count a new connection toward max_open before its upgrade, so connections waiting for their token
        cannot add up past the limit. Opening a session already open replaces its viewer and needs no room of its
        own, but still counts while it waits, so waiting connections alone never exceed max_open."""
        with self.lock:
            if self._full(session_id):
                return False
            self.waiting += 1
            return True

    def _full(self, session_id):
        return self.waiting >= self.max_open or (session_id not in self.open and len(self.open) + self.waiting >= self.max_open)

    def full(self, session_id):
        """Whether `reserve` would refuse now."""
        with self.lock:
            return self._full(session_id)

    def unreserve(self):
        """Give back a `reserve` whose connection never reached `serve`."""
        with self.lock:
            self.waiting -= 1

    def serve(self, session_id, sock, rfile, log, folder=None, opening=None):
        """Run one terminal on an upgraded connection until either side ends it. `folder`: run plain `claude` there instead of
        attaching. `opening()` is called once the token is accepted, before the process starts and before a viewer already open is
        closed; if it raises, or returns why not, none starts and that one stays."""
        viewer = Viewer(session_id, sock, log, folder)
        waiting = True
        try:
            # One deadline for the whole wait: pings or slow bytes do not extend it. Shutting down the read side
            # ends the read with EOF and leaves the write side open for the close frame.
            deadline = threading.Timer(TOKEN_WAIT_S, shut_reads, (sock,))
            deadline.start()
            try:
                opcode, payload = read_message(rfile, viewer.send)
            except (Closed, OSError):
                opcode, payload = None, b""
            finally:
                deadline.cancel()
            if opcode != OP_TEXT or not hmac.compare_digest(payload, self.token.encode()):
                log("terminal %s: no token in the first message; closed", session_id)
                return viewer.close(CLOSE_TOKEN, "token required")
            if opening:
                try:
                    refused = opening()
                except sqlite3.Error as err:          # the record could not be written
                    log("terminal %s: not recorded, so nothing is started: %s", session_id, err)
                    return viewer.close(CLOSE_FAILED, "it could not be recorded, so nothing was started")
                if refused:
                    log("terminal %s: %s, so nothing is started", session_id, refused)
                    return viewer.close(CLOSE_FAILED, refused)
            with self.lock:
                previous = self.open.get(session_id)
                self.open[session_id] = viewer
                self.waiting -= 1
                waiting = False
            if previous:
                log("terminal %s: opened again; the previous viewer is closed", session_id)
                previous.close(CLOSE_TAKEN_OVER, "opened elsewhere")
                previous.done.wait(TAKEOVER_WAIT_S)
            viewer.start(self.command)
            while True:
                viewer.input(*read_message(rfile, viewer.send))
        except ProtocolError as err:
            log("terminal %s: %s", session_id, err)
            viewer.close(err.code, str(err))
        except Closed:
            viewer.close(CLOSE_NORMAL, "")
        except OSError as err:
            log("terminal %s: %s", session_id, err)
            viewer.close(CLOSE_NORMAL, "")
        finally:
            try:
                viewer.stop()
            finally:
                with self.lock:
                    if waiting:
                        self.waiting -= 1
                    if self.open.get(session_id) is viewer:
                        del self.open[session_id]
