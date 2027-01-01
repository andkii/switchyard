"""Tests for the session terminal (switchyard/term.py) and transcripts, over a real socket on 127.0.0.1 with a fake
`claude`. The WebSocket client below follows RFC 6455: client frames are masked, server frames are not.
Design: docs/designs/workflow.md sections 4 and 7 (P2a).
Run: python3 -m unittest discover -s tests -v
"""
import base64
import http.client
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from switchyard.runs import collector, store
from switchyard.configuration import config
from switchyard.agents import term
from switchyard import web  # noqa: E402
from switchyard.agents.drivers import claude  # noqa: E402

TOKEN = "test-token-0123456789"
RFC_KEY, RFC_ACCEPT = "dGhlIHNhbXBsZSBub25jZQ==", "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="     # RFC 6455 section 1.3
FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "claude-transcript.jsonl")
FIXTURE_SESSION = "11111111-2222-4333-8444-555555555555"

# A fake `claude attach <id>`: writes its pid, then answers lines typed into its terminal.
FAKE_CLAUDE = """
    import fcntl, os, struct, sys, termios
    if sys.argv[1] != "attach":
        sys.exit(2)
    with open(os.path.join({tmp!r}, "pid-" + sys.argv[2]), "w") as f:
        f.write(str(os.getpid()))
    print("attached " + sys.argv[2] + " TERM=" + os.environ.get("TERM", "") + " KEYS=" + ",".join(sorted(os.environ)),
          flush=True)
    for line in sys.stdin:
        if line.strip() == "size":
            rows, cols = struct.unpack("HHHH", fcntl.ioctl(1, termios.TIOCGWINSZ, b"\\0" * 8))[:2]
            print("size %d %d" % (cols, rows), flush=True)
        elif line.strip() == "quit":
            sys.exit(0)
        else:
            print("got:" + line.strip(), flush=True)
    """


def write_exe(directory, name, body):
    path = os.path.join(directory, name)
    with open(path, "w") as f:
        f.write(f"#!{sys.executable}\n" + textwrap.dedent(body))
    os.chmod(path, 0o755)
    return path


class Client:
    """A minimal RFC 6455 client."""

    def __init__(self, port, path, key=RFC_KEY, host=None, origin=None):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        headers = {"Host": host or f"127.0.0.1:{port}", "Upgrade": "websocket", "Connection": "Upgrade",
                   "Sec-WebSocket-Key": key, "Sec-WebSocket-Version": "13"}
        if origin:
            headers["Origin"] = origin
        self.sock.sendall((f"GET {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items())
                           + "\r\n").encode())
        self.buf, self.out = b"", b""       # unread socket bytes; terminal output not yet matched
        while b"\r\n\r\n" not in self.buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                break
            self.buf += chunk
        head, _, self.buf = self.buf.partition(b"\r\n\r\n")
        lines = head.decode().split("\r\n")
        self.version, status = lines[0].split()[:2]
        self.status = int(status)
        self.headers = {k.lower(): v for k, v in (line.split(": ", 1) for line in lines[1:])}

    def recv_exact(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError
            self.buf += chunk
        data, self.buf = self.buf[:n], self.buf[n:]
        return data

    def send(self, opcode, payload):
        mask = os.urandom(4)
        n = len(payload)
        head = (struct.pack("!BB", 0x80 | opcode, 0x80 | n) if n < 126 else
                struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, n))
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def text(self, s):
        self.send(term.OP_TEXT, s.encode())

    def binary(self, b):
        self.send(term.OP_BINARY, b)

    def frame(self):
        b0, b1 = self.recv_exact(2)
        n = b1 & 0x7F
        if n == 126:
            n = struct.unpack("!H", self.recv_exact(2))[0]
        elif n == 127:
            n = struct.unpack("!Q", self.recv_exact(8))[0]
        return b0 & 0x0F, self.recv_exact(n)

    def output_until(self, marker):
        """Terminal output up to and including `marker`; fails on a close frame first."""
        while marker not in self.out:
            opcode, payload = self.frame()
            if opcode == term.OP_CLOSE:
                raise AssertionError(f"closed {struct.unpack('!H', payload[:2])[0]} before {marker!r}: {self.out!r}")
            self.out += payload
        end = self.out.index(marker) + len(marker)
        out, self.out = self.out[:end], self.out[end:]
        return out

    def close_code(self):
        """The code of the server's close frame, skipping any output before it."""
        while True:
            opcode, payload = self.frame()
            if opcode == term.OP_CLOSE:
                return struct.unpack("!H", payload[:2])[0]

    def close(self):
        self.sock.close()


class Terminal(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        fake = write_exe(d, "claude", FAKE_CLAUDE.format(tmp=d))
        self.cfg_raw = {
            "usage": {"ceiling_pct": {"five_hour": 80, "seven_day": 85}, "max_age_s": 900},
            "agents": {"claude": {"command": fake}},
            "trackers": {"t": {"command": ["true"]}},
            "projects": [{"id": "ex", "repo": d, "default_branch": "main", "tracker": "t", "tracker_project": "P"}],
        }
        self.sessions = [{"id": "live1", "session_id": "s-live1", "kind": "background", "status": "idle"},
                         {"id": "live2", "session_id": "s-live2", "kind": "background", "status": "busy"},
                         {"id": "gone1", "session_id": "s-gone1", "kind": "background", "state": "done"}]
        self.start_server()

    def start_server(self, **extra):
        cfg = config.parse(dict(self.cfg_raw, **extra))
        c = collector.Collector(cfg, sources={"hand_sessions": lambda: self.sessions})
        c.run_source("hand_sessions")
        self.server = web.Server(0, c, token=TOKEN)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def pid_of(self, session_id):
        path = os.path.join(self.tmp.name, "pid-" + session_id)
        return int(open(path).read()) if os.path.exists(path) else None

    def connect(self, session_id="live1", **kw):
        return Client(self.port, f"/api/sessions/{session_id}/term", **kw)

    def opened(self, session_id="live1"):
        c = self.connect(session_id)
        self.assertEqual(c.status, 101)
        c.text(TOKEN)
        c.output_until(b"attached " + session_id.encode())
        return c

    def wait_gone(self, pid):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        self.fail(f"process {pid} still running")

    # AC1
    def test_accept_key_rfc_example(self):
        self.assertEqual(term.accept_key(RFC_KEY), RFC_ACCEPT)

    def test_handshake(self):
        c = self.connect()
        self.assertEqual(c.status, 101)
        self.assertEqual(c.version, "HTTP/1.1")          # Firefox refuses HTTP/1.0 (RFC 6455 4.2.2)
        self.assertEqual(c.headers["sec-websocket-accept"], RFC_ACCEPT)
        self.assertEqual(c.headers["upgrade"].lower(), "websocket")
        c.close()

    # AC2
    def test_no_token_no_pty(self):
        for first in (lambda c: c.binary(TOKEN.encode()), lambda c: c.text("wrong-token")):
            c = self.connect()
            self.assertEqual(c.status, 101)
            first(c)
            self.assertEqual(c.close_code(), term.CLOSE_TOKEN)
            c.close()
        self.assertIsNone(self.pid_of("live1"))

    def test_token_wait(self):
        saved, term.TOKEN_WAIT_S = term.TOKEN_WAIT_S, 0.3
        try:
            c = self.connect()
            self.assertEqual(c.close_code(), term.CLOSE_TOKEN)
            c.close()
        finally:
            term.TOKEN_WAIT_S = saved
        self.assertIsNone(self.pid_of("live1"))

    def test_token_deadline_not_extended_by_pings(self):
        saved, term.TOKEN_WAIT_S = term.TOKEN_WAIT_S, 0.5
        try:
            c = self.connect()
            started = time.monotonic()
            for _ in range(15):           # 3 s of pings, each well inside a per-read wait of 0.5 s
                try:
                    c.send(term.OP_PING, b"x")
                except OSError:
                    break                  # the server already closed the connection
                time.sleep(0.2)
            self.assertEqual(c.close_code(), term.CLOSE_TOKEN)
            self.assertLess(time.monotonic() - started, 2)
            c.close()
        finally:
            term.TOKEN_WAIT_S = saved
        self.assertIsNone(self.pid_of("live1"))

    def test_refused_before_upgrade(self):
        port = self.port
        cases = [({"host": "example.test"}, "live1", 403),
                 ({"origin": "http://example.test"}, "live1", 403),
                 ({"origin": f"http://127.0.0.1:{port + 1}"}, "live1", 403),
                 ({}, "nope", 404),
                 ({}, "gone1", 404),             # not running: its process is gone
                 ({}, "--help", 404),
                 ({"key": "short"}, "live1", 400)]
        for kw, session_id, status in cases:
            with self.subTest(kw=kw, session_id=session_id):
                c = self.connect(session_id, **kw)
                self.assertEqual(c.status, status)
                self.assertNotIn("sec-websocket-accept", c.headers)
                c.close()
        self.assertIsNone(self.pid_of("live1"))
        c = self.connect(origin=f"http://localhost:{port}")
        self.assertEqual(c.status, 101)
        c.close()

    # Remote access (S§9.2): [server] public_origin adds one Host and one Origin
    PUBLIC_HOST = "box.tailnet.example"

    def restart_with_public_origin(self, host=PUBLIC_HOST):
        self.server.shutdown()
        self.server.server_close()
        state_dir = os.path.join(self.tmp.name, "state")
        os.makedirs(state_dir, exist_ok=True)
        self.start_server(server={"state_dir": state_dir, "public_origin": f"https://{host}"})

    def status_of(self, method, path, host, origin=None, token=TOKEN):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Host": host, web.TOKEN_HEADER: token, **({"Origin": origin} if origin else {})}
        conn.request(method, path, headers=headers)
        res = conn.getresponse()
        res.read()
        conn.close()
        return res.status

    def test_the_public_origin_is_accepted_with_the_token_the_terminal_included(self):
        for host in (self.PUBLIC_HOST, self.PUBLIC_HOST + ":8443"):
            with self.subTest(host=host):
                self.restart_with_public_origin(host)
                origin = f"https://{host}"
                self.assertEqual(self.status_of("GET", "/", host), 200)
                self.assertEqual(self.status_of("GET", "/api/state", host, origin), 200)
                self.assertEqual(self.status_of("POST", "/api/layout/reset", host, origin), 200)      # a route of the page's own
                self.assertEqual(self.status_of("GET", "/api/state", host, origin, token="wrong-token"), 401)
                self.assertEqual(self.status_of("GET", "/api/state", f"127.0.0.1:{self.port}"), 200)       # loopback as before
                c = self.connect(host=host, origin=origin)
                self.assertEqual(c.status, 101)
                c.text(TOKEN)
                c.output_until(b"attached live1")
                c.close()

    def test_any_other_host_or_origin_is_refused_with_the_public_origin_set_or_not(self):
        public = f"https://{self.PUBLIC_HOST}"
        others = ["example.test", self.PUBLIC_HOST + ".example.test", self.PUBLIC_HOST + ":8443", "box", ""]

        def refused(hosts):
            for host in hosts:
                with self.subTest(host=host):
                    self.assertEqual(self.status_of("GET", "/", host), 403)
                    self.assertEqual(self.status_of("GET", "/api/state", host), 403)
                    c = Client(self.port, "/api/sessions/live1/term", host=host or "other.test")
                    self.assertEqual(c.status, 403)
                    c.close()

        refused(others + [self.PUBLIC_HOST])          # not set: the public host is any other host
        self.assertEqual(self.status_of("POST", "/api/layout/reset", f"127.0.0.1:{self.port}", public), 403)
        self.restart_with_public_origin()
        refused(others)
        for origin in (f"http://{self.PUBLIC_HOST}", public + ":8443", "https://example.test"):
            with self.subTest(origin=origin):
                self.assertEqual(self.status_of("POST", "/api/layout/reset", self.PUBLIC_HOST, origin), 403)
                c = self.connect(host=self.PUBLIC_HOST, origin=origin)
                self.assertEqual(c.status, 403)
                c.close()

    # Local network (S§9.2): [server] local_network listens on every interface and accepts this computer's local addresses
    def restart_with_local_network(self, on=True):
        self.server.shutdown()
        self.server.server_close()
        state_dir = os.path.join(self.tmp.name, "state")
        os.makedirs(state_dir, exist_ok=True)
        with mock.patch.object(socket, "gethostname", return_value="Box-1"):
            self.start_server(server={"state_dir": state_dir, "local_network": on})

    def test_with_the_switch_on_a_local_address_is_accepted_with_the_token_the_terminal_included(self):
        self.restart_with_local_network()
        self.assertIn(self.server.socket.getsockname()[0], ("::", "0.0.0.0"))
        port = self.port
        for host in (f"192.168.1.5:{port}", "10.1.2.3:9000", "[fd00::5]:8790", "[fe80::1]", f"box-1:{port}", f"box-1.local:{port}"):
            with self.subTest(host=host):
                origin = f"http://{host}"
                self.assertEqual(self.status_of("GET", "/", host), 200)
                self.assertEqual(self.status_of("GET", "/api/state", host, origin), 200)
                self.assertEqual(self.status_of("POST", "/api/layout/reset", host, origin), 200)      # a route of the page's own
                self.assertEqual(self.status_of("GET", "/api/state", host, origin, token="wrong-token"), 401)
                c = self.connect(host=host, origin=origin)
                self.assertEqual(c.status, 101)
                c.text(TOKEN)
                c.output_until(b"attached live1")
                c.close()
        self.assertEqual(self.status_of("GET", "/api/state", f"127.0.0.1:{port}", f"http://localhost:{port}"), 200)      # loopback as before

    def test_with_the_switch_on_other_hosts_and_other_origins_are_refused(self):
        self.restart_with_local_network()
        port = self.port
        for host in ("8.8.8.8", f"8.8.8.8:{port}", "[2001:db8::1]", "example.test", f"box-1.example.test:{port}", ""):
            with self.subTest(host=host):
                self.assertEqual(self.status_of("GET", "/", host), 403)
                self.assertEqual(self.status_of("GET", "/api/state", host), 403)
                c = Client(port, "/api/sessions/live1/term", host=host or "other.test")
                self.assertEqual(c.status, 403)
                c.close()
        host = f"192.168.1.5:{port}"
        for origin in (f"http://192.168.1.6:{port}", f"https://{host}", "http://192.168.1.5", f"http://box-1:{port}",
                       f"http://127.0.0.1:{port}", "http://example.test", "null"):
            with self.subTest(origin=origin):
                self.assertEqual(self.status_of("POST", "/api/layout/reset", host, origin), 403)
                c = self.connect(host=host, origin=origin)
                self.assertEqual(c.status, 403)
                c.close()
        self.assertEqual(self.status_of("POST", "/api/layout/reset", f"127.0.0.1:{port}", f"http://{host}"), 403)

    def test_with_the_switch_off_the_server_binds_loopback_and_accepts_no_local_address(self):
        self.restart_with_local_network(on=False)
        self.assertEqual(self.server.socket.getsockname()[0], "127.0.0.1")
        port = self.port
        for host in (f"192.168.1.5:{port}", "10.1.2.3", "[fd00::5]:8790", f"box-1:{port}", f"box-1.local:{port}"):
            with self.subTest(host=host):
                self.assertEqual(self.status_of("GET", "/", host), 403)
                self.assertEqual(self.status_of("GET", "/api/state", host), 403)
                c = self.connect(host=host)
                self.assertEqual(c.status, 403)
                c.close()
        for host in (f"127.0.0.1:{port}", f"localhost:{port}"):
            self.assertEqual(self.status_of("GET", "/api/state", host, f"http://{host}"), 200)

    def test_with_the_switch_on_a_client_from_elsewhere_is_refused_whatever_host_it_sends(self):
        self.restart_with_local_network()
        real = web.Server.get_request
        host = f"192.168.1.5:{self.port}"
        for peer, status in (("8.8.8.8", 403), ("::ffff:8.8.8.8", 403), ("::ffff:192.168.1.9", 200)):
            def get_request(server, peer=peer):
                return real(server)[0], (peer, 4000)
            with self.subTest(peer=peer), mock.patch.object(web.Server, "get_request", get_request):
                if status == 403:           # closed before a thread starts: nothing was sent, so no thread could answer or wait
                    with mock.patch.object(web.Server, "process_request") as started, \
                            socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
                        self.assertEqual(sock.recv(1), b"")
                    started.assert_not_called()
                    continue
                for sent in (host, f"127.0.0.1:{self.port}"):
                    self.assertEqual(self.status_of("GET", "/", sent), status)
                    self.assertEqual(self.status_of("GET", "/api/state", sent), status)
                self.assertEqual(self.status_of("POST", "/api/login", host), 413)      # an empty body
                c = self.connect(host=host, origin=f"http://{host}")
                self.assertEqual(c.status, 101)
                c.close()

    # A read deadline: a client that sends too little does not hold its thread, and what stays open is not cut off
    def answer_to(self, sent, trickle=b""):
        """What the server sends back to `sent`, then a byte of `trickle` every 0.1 s, until it closes."""
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
            sock.sendall(sent)
            got = b""
            try:
                for byte in trickle:
                    sock.settimeout(0.1)
                    try:
                        sock.recv(1, socket.MSG_PEEK)          # returns once the server answered or closed
                        break
                    except TimeoutError:
                        sock.sendall(bytes((byte,)))
                sock.settimeout(10)
                while chunk := sock.recv(4096):
                    got += chunk
            except ConnectionError:             # closed with a byte of ours unread: a reset, not an end
                pass
            return got

    def test_a_request_that_does_not_arrive_in_time_is_dropped(self):
        head = f"Host: 127.0.0.1:{self.port}\r\n".encode()
        with mock.patch.object(web, "REQUEST_WAIT_S", 0.5):
            for name, sent in (("nothing", b""), ("request line", b"GET / HT"), ("headers", b"GET / HTTP/1.1\r\n" + head)):
                with self.subTest(part=name):
                    self.assertEqual(self.answer_to(sent), b"")
            post = b"POST /api/login HTTP/1.1\r\n" + head + b"Content-Length: 100\r\n\r\n"
            self.assertIn(b" 408 ", self.answer_to(post).split(b"\r\n")[0])
            started = time.monotonic()          # a byte now and then does not extend it: 60 of them would take 6 s
            self.assertEqual(self.answer_to(b"GET / HTTP/1.1\r\nX: ", trickle=b"a" * 60), b"")
            self.assertLess(time.monotonic() - started, 4)

    def test_a_response_the_client_does_not_take_is_given_up(self):
        body = b"x" * (16 << 20)          # more than the socket buffers of both ends hold
        self.server.static["/app.css"] = (body, "text/css")
        gave_up = threading.Event()

        def log_error(_handler, format, *_args):
            if format.startswith("Request timed out"):
                gave_up.set()

        with mock.patch.object(web, "RESPONSE_WAIT_S", 0.5), mock.patch.object(web.Handler, "log_error", log_error), \
                socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
            sock.sendall(f"GET /app.css HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n\r\n".encode())
            self.assertTrue(gave_up.wait(10))          # nothing was read up to here
            got = 0
            try:
                while chunk := sock.recv(1 << 16):
                    got += len(chunk)
            except ConnectionError:
                pass
        self.assertLess(got, len(body))

    def test_the_event_stream_and_the_terminal_outlast_the_read_deadline(self):
        with mock.patch.object(web, "REQUEST_WAIT_S", 0.3), mock.patch.object(web, "KEEPALIVE_S", 0.2):
            c = self.opened()
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            self.addCleanup(conn.close)
            conn.request("GET", "/api/events", headers={web.TOKEN_HEADER: TOKEN})
            res = conn.getresponse()
            until = time.monotonic() + 1
            while time.monotonic() < until:
                self.assertTrue(res.readline())
            c.binary(b"still here\n")
            c.output_until(b"got:still here")
            c.close()

    def test_with_the_switch_on_and_no_dual_stack_the_server_binds_every_ipv4_interface(self):
        with mock.patch.object(socket, "has_dualstack_ipv6", return_value=False):
            self.restart_with_local_network()
        self.assertEqual(self.server.socket.getsockname()[0], "0.0.0.0")
        self.assertEqual(self.status_of("GET", "/api/state", f"192.168.1.5:{self.port}"), 200)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_the_page_opens_wss_on_an_https_page_and_ws_on_an_http_one(self):
        script = """
            const fs = require("fs"), vm = require("vm"), opened = [];
            for (const [protocol, host] of [["https:", "box.tailnet.example"], ["http:", "127.0.0.1:8790"]]) {
              vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), {
                Terminal: class { loadAddon() {} open() {} onData() {} onBinary() {} onResize() {} },
                FitAddon: {FitAddon: class { fit() {} }}, TextEncoder: class {},
                WebSocket: class { constructor(url) { opened.push(url); } },
                localStorage: {getItem: () => "t"}, document: {getElementById: () => ({})}, window: {addEventListener() {}},
                location: {protocol, host, pathname: "/term/live1"}});
            }
            console.log(JSON.stringify(opened));
        """
        page = os.path.join(os.path.dirname(__file__), "..", "switchyard", "static", "term.js")
        done = subprocess.run(["node", "-e", script, os.path.abspath(page)], capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), ["wss://box.tailnet.example/api/sessions/live1/term",
                                                   "ws://127.0.0.1:8790/api/sessions/live1/term"])

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_the_terminal_page_tells_its_frame_when_the_socket_closes(self):
        script = """
            const fs = require("fs"), vm = require("vm"), told = [], line = {};
            let ws;
            vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), {
              Terminal: class { loadAddon() {} open() {} onData() {} onBinary() {} onResize() {} },
              FitAddon: {FitAddon: class { fit() {} }}, TextEncoder: class {}, Event: class { constructor(type) { this.type = type; } },
              WebSocket: class { constructor() { ws = this; } },
              localStorage: {getItem: () => "t"}, document: {getElementById: () => line},
              window: {addEventListener() {}, frameElement: {dispatchEvent: e => told.push(e.type)}},
              location: {protocol: "http:", host: "h", pathname: "/term/trust-1"}});
            ws.onclose({code: 4409});
            ws.onclose({code: 1000});
            console.log(JSON.stringify([told, line.textContent]));
        """
        page = os.path.join(os.path.dirname(__file__), "..", "switchyard", "static", "term.js")
        done = subprocess.run(["node", "-e", script, os.path.abspath(page)], capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), [["terminal-taken", "terminal-closed"], "The terminal closed."])

    # AC3
    def test_echo_resize_close(self):
        c = self.opened()
        out = c.output_until(b"KEYS=")
        c.output_until(b"\n")
        self.assertIn(b"TERM=xterm-256color", out)
        c.binary(b"hello\n")
        c.output_until(b"got:hello")
        c.text(json.dumps({"resize": [101, 33]}))
        c.binary(b"size\n")
        c.output_until(b"size 101 33")
        pid = self.pid_of("live1")
        c.close()
        self.wait_gone(pid)

    def test_environment_is_the_allow_list(self):
        os.environ["SWITCHYARD_TEST_SECRET"] = "x"
        try:
            c = self.opened()
            line = c.output_until(b"\n")
        finally:
            del os.environ["SWITCHYARD_TEST_SECRET"]
        keys = set(line.split(b"KEYS=")[1].strip().decode().split(","))
        self.assertNotIn("SWITCHYARD_TEST_SECRET", keys)
        self.assertLessEqual(keys - {"LC_CTYPE"}, {"HOME", "PATH", "LANG", "USER", "TERM"})
        c.close()

    def test_bad_control_message(self):
        c = self.opened()
        pid = self.pid_of("live1")
        c.text('{"resize": [0, 5]}')
        self.assertEqual(c.close_code(), term.CLOSE_PROTOCOL)
        c.close()
        self.wait_gone(pid)

    def test_session_end_closes_socket(self):
        c = self.opened()
        c.binary(b"quit\n")
        self.assertEqual(c.close_code(), term.CLOSE_NORMAL)
        c.close()

    def test_second_viewer_takes_over(self):
        first = self.opened()
        first_pid = self.pid_of("live1")
        second = self.connect()
        second.text(TOKEN)
        self.assertEqual(first.close_code(), term.CLOSE_TAKEN_OVER)
        second.output_until(b"attached live1")
        self.wait_gone(first_pid)
        first.close()
        second.close()

    def test_max_open(self):
        self.server.shutdown()
        self.server.server_close()
        self.start_server(term={"max_open": 1})
        c = self.opened("live1")
        refused = self.connect("live2")
        self.assertEqual(refused.status, 429)
        refused.close()
        again = self.connect("live1")     # the same session is a takeover, not a new terminal
        self.assertEqual(again.status, 101)
        again.close()
        c.close()

    def test_a_server_with_no_claude_agent_has_no_terminals(self):
        self.server.terminals = None                       # what a config without [agents.claude] gives
        refused = self.connect("live1")
        self.assertEqual(refused.status, 404)
        refused.close()

    def test_a_client_that_leaves_during_the_upgrade_keeps_no_slot(self):
        def gone(handler):
            raise BrokenPipeError("client left")
        with mock.patch.object(web.Handler, "end_headers", gone), mock.patch.object(self.server, "handle_error", lambda *a: None):
            with self.assertRaises((EOFError, OSError, IndexError, ValueError)):
                self.connect().frame()
        self.assertEqual(self.server.terminals.waiting, 0)

    def test_max_open_counts_connections_waiting_for_the_token(self):
        self.server.shutdown()
        self.server.server_close()
        self.start_server(term={"max_open": 1})
        waiting = self.connect("live1")    # upgraded, token not sent yet
        self.assertEqual(waiting.status, 101)
        refused = self.connect("live2")
        self.assertEqual(refused.status, 429)
        refused.close()
        waiting.close()

    def test_waiting_connections_to_an_open_session_are_limited(self):
        self.server.shutdown()
        self.server.server_close()
        self.start_server(term={"max_open": 1})
        c = self.opened("live1")
        first = self.connect("live1")      # would take over; waits for its token
        self.assertEqual(first.status, 101)
        second = self.connect("live1")
        self.assertEqual(second.status, 429)
        second.close()
        first.close()
        c.close()

    def test_ping_and_fragments(self):
        c = self.opened()
        c.send(term.OP_PING, b"p1")
        while True:
            opcode, payload = c.frame()
            if opcode == term.OP_PONG:
                break
        self.assertEqual(payload, b"p1")
        mask = os.urandom(4)
        for first, opcode, part in ((True, term.OP_BINARY, b"frag"), (False, term.OP_CONT, b"ment\n")):
            fin = 0x80 if not first else 0
            c.sock.sendall(struct.pack("!BB", fin | opcode, 0x80 | len(part)) + mask
                           + bytes(b ^ mask[i % 4] for i, b in enumerate(part)))
        c.output_until(b"got:fragment")
        c.close()

    # AC6
    def test_csp(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        for path, csp in (("/term/live1", web.TERM_CSP), ("/", "default-src 'self'")):
            conn.request("GET", path)
            res = conn.getresponse()
            res.read()
            self.assertEqual((path, res.status, res.getheader("Content-Security-Policy")), (path, 200, csp))
        self.assertEqual(web.TERM_CSP, "default-src 'self'; style-src 'self' 'unsafe-inline'")
        for path in ("/term/", "/term/a/b", "/term/a.b"):
            conn.request("GET", path)
            res = conn.getresponse()
            res.read()
            self.assertEqual(res.status, 404, path)
        conn.close()


class Transcript(unittest.TestCase):
    """GET /api/sessions/<session id>/transcript over the recorded fixture (AC5)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        project = os.path.join(self.tmp.name, "projects", "-some-project")
        os.makedirs(project)
        self.path = os.path.join(project, FIXTURE_SESSION + ".jsonl")
        shutil.copy(FIXTURE, self.path)
        self.saved, claude.PROJECTS_DIR = claude.PROJECTS_DIR, os.path.join(self.tmp.name, "projects")
        cfg = config.parse({
            "usage": {"ceiling_pct": {"five_hour": 80, "seven_day": 85}, "max_age_s": 900},
            "agents": {"claude": {"command": "claude"}},
            "trackers": {"t": {"command": ["true"]}},
            "projects": [{"id": "ex", "repo": self.tmp.name, "default_branch": "main", "tracker": "t",
                          "tracker_project": "P"}],
        })
        sessions = [{"session_id": FIXTURE_SESSION, "kind": "interactive"},
                    {"session_id": "22222222-2222-4333-8444-555555555555", "kind": "interactive"}]
        c = collector.Collector(cfg, sources={"hand_sessions": lambda: sessions})
        c.run_source("hand_sessions")
        self.server = web.Server(0, c, token=TOKEN)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def tearDown(self):
        claude.PROJECTS_DIR = self.saved
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def get(self, path, token=TOKEN):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", path, headers={web.TOKEN_HEADER: token} if token else {})
        res = conn.getresponse()
        body = res.read()
        conn.close()
        return res.status, (json.loads(body) if res.getheader("Content-Type") == "application/json" else body)

    def test_fixture_and_follow(self):
        status, t = self.get(f"/api/sessions/{FIXTURE_SESSION}/transcript")
        self.assertEqual(status, 200)
        self.assertEqual([(m["role"], m["text"]) for m in t["messages"]],
                         [("user", "Reply with the single word READY. Do not use any tools."), ("assistant", "READY"),
                          ("user", "Reply with the single word SECOND."), ("assistant", "SECOND")])
        self.assertEqual((t["next"], t["truncated"]), (os.path.getsize(self.path), False))
        status, t2 = self.get(f"/api/sessions/{FIXTURE_SESSION}/transcript?since={t['next']}")
        self.assertEqual((status, t2["messages"], t2["next"]), (200, [], t["next"]))
        line = {"type": "assistant", "isSidechain": False, "timestamp": "2026-12-15T07:08:00.000Z",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "THIRD"}]}}
        with open(self.path, "a") as f:
            f.write(json.dumps(line) + "\n" + '{"type": "user", "message": {"rol')   # a line still being written
        status, t3 = self.get(f"/api/sessions/{FIXTURE_SESSION}/transcript?since={t['next']}")
        self.assertEqual([m["text"] for m in t3["messages"]], ["THIRD"])
        self.assertEqual(t3["next"], t["next"] + len(json.dumps(line)) + 1)

    def test_errors(self):
        self.assertEqual(self.get(f"/api/sessions/{FIXTURE_SESSION}/transcript", token=None)[0], 401)
        self.assertEqual(self.get("/api/sessions/nope/transcript")[0], 404)
        self.assertEqual(self.get("/api/sessions/22222222-2222-4333-8444-555555555555/transcript")[0], 404)
        self.assertEqual(self.get(f"/api/sessions/{FIXTURE_SESSION}/transcript?since=-1")[0], 400)
        self.assertEqual(self.get(f"/api/sessions/{FIXTURE_SESSION}/transcript?since=%C2%B2")[0], 400)   # "²"

    def test_the_session_of_a_stage_of_a_stored_run(self):
        """A stage's session is served though no list has it; any other unknown id stays 404 (SWYD-85)."""
        ended, running, unwritten = (f"{n}3333333-2222-4333-8444-555555555555" for n in "123")
        db = store.Store(os.path.join(self.tmp.name, "runs.sqlite3"))
        self.addCleanup(db.close)
        db.start_run("r1", "ex", "1", {"key": "EX-1"}, "claude", self.tmp.name, "agent/x", "abc")
        db.add_stage("r1", 1, "author", "claude", "succeeded", ended)
        db.add_stage("r1", 2, "review", "claude", "running", running)
        db.add_stage("r1", 3, "fix", "claude", "failed", unwritten)
        queued = "53333333-2222-4333-8444-555555555555"
        db.add_stage("r1", 4, "check", "claude", "queued", queued)
        shutil.copy(FIXTURE, os.path.join(os.path.dirname(self.path), ended + ".jsonl"))
        self.server.runner = SimpleNamespace(store=db)          # the route reads the store only
        try:
            status, t = self.get(f"/api/sessions/{ended}/transcript")
            self.assertEqual((status, t["id"], len(t["messages"])), (200, ended, 4))
            # it runs and has written no file yet: empty, so that the window asks again, and then its messages
            self.assertEqual(self.get(f"/api/sessions/{running}/transcript"), (200, {"id": running, "messages": [], "next": 0, "truncated": False}))
            shutil.copy(FIXTURE, os.path.join(os.path.dirname(self.path), running + ".jsonl"))
            self.assertEqual(len(self.get(f"/api/sessions/{running}/transcript?since=0")[1]["messages"]), 4)
            self.assertEqual(self.get(f"/api/sessions/{unwritten}/transcript")[0], 404)
            self.assertEqual(self.get(f"/api/sessions/{queued}/transcript"), (200, {"id": queued, "messages": [], "next": 0, "truncated": False}))
            unknown = "43333333-2222-4333-8444-555555555555"
            shutil.copy(FIXTURE, os.path.join(os.path.dirname(self.path), unknown + ".jsonl"))       # a file alone is not enough
            self.assertEqual(self.get(f"/api/sessions/{unknown}/transcript")[0], 404)
        finally:
            self.server.runner = None

    def test_blocks(self):
        record = {"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": "hidden"},
            {"type": "text", "text": "Looking."},
            {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "x" * 400}}]}}
        shown = claude.transcript_messages(record)
        self.assertEqual([m["role"] for m in shown], ["assistant", "tool"])
        self.assertEqual(len(shown[1]["text"]), claude.TOOL_TEXT + 1)
        self.assertEqual(shown[1]["id"], "toolu_1")
        result = {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_1", "is_error": True,
             "content": [{"type": "text", "text": "exit 1"}]}]}}
        self.assertEqual(claude.transcript_messages(result)[0], {"role": "tool_result", "tool_use_id": "toolu_1",
                                                                "error": True, "at": None, "text": "exit 1"})
        self.assertEqual(claude.transcript_messages(dict(record, isSidechain=True)), [])

    def test_notes(self):
        """User lines Claude Code writes itself become notes; the person's own stay user lines, with or without
        an `origin` (claude-notes.jsonl: one record of each shape, from real transcripts, text replaced)."""
        path = os.path.join(os.path.dirname(__file__), "fixtures", "claude-notes.jsonl")
        shown = [(m["role"], m.get("kind")) for m in claude.read_transcript(path)["messages"]]
        self.assertEqual(shown, [("user", None), ("note", "task"), ("note", "agent"), ("note", "summary"),
                                 ("note", "command"), ("note", "system"), ("user", None), ("note", "interrupt")])
        odd = {"type": "user", "origin": "human", "message": {"content": "Hi."}}     # not a dict: no crash
        self.assertEqual(claude.transcript_messages(odd)[0]["role"], "user")

    def test_tail(self):
        saved, claude.TRANSCRIPT_TAIL = claude.TRANSCRIPT_TAIL, 200
        try:
            t = claude.read_transcript(self.path)
        finally:
            claude.TRANSCRIPT_TAIL = saved
        self.assertTrue(t["truncated"])
        self.assertEqual(t["next"], os.path.getsize(self.path))
        self.assertLessEqual(len(t["messages"]), 1)


if __name__ == "__main__":
    unittest.main()
