"""The local network switch: which `Host` and which clients it accepts (switchyard/web/lan.py), doctor's port check with it and what
`serve` says it listens on (S§9.2). The server's behaviour with the switch, the terminal included, is in test_switchyard_term.py.
Run: python3 -m unittest discover -s tests -v
"""
import contextlib
import io
import os
import socket
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from switchyard import web  # noqa: E402
from switchyard.cli import doctor  # noqa: E402
from switchyard.runs import collector  # noqa: E402
from switchyard.web import lan  # noqa: E402
from test_switchyard_logs import restore_globals, web_config  # noqa: E402


class Accepts(unittest.TestCase):
    NAMES = lan.names("Box-1")

    def test_private_and_link_local_addresses_and_the_computers_name_at_any_port(self):
        for host in ("10.0.0.1", "10.255.255.255:8790", "172.16.0.1:80", "172.31.255.254", "192.168.1.5:8790", "192.168.1.5:9000",
                     "169.254.10.10:8790", "[fc00::1]:8790", "[fd12:3456::1]", "[fe80::1]:8790", "box-1", "box-1:8790", "box-1.local",
                     "box-1.local:65535", "BOX-1.LOCAL:1"):
            with self.subTest(host=host):
                self.assertTrue(lan.accepts(host, self.NAMES))

    def test_anything_else_is_not(self):
        for host in (None, "", "8.8.8.8", "8.8.8.8:8790", "11.0.0.1", "172.15.255.255", "172.32.0.1", "192.169.0.1", "127.0.0.2", "0.0.0.0",
                     "100.64.0.1", "[2001:db8::1]", "[::1]", "[::]", "[::ffff:192.168.1.5]", "[fe80::1%25eth0]", "fd00::1", "[192.168.1.5]",
                     "192.168.001.005", "3232235781", "example.test", "box-1.example.test", "box-1.local.example.test", "box", "box-1.lan",
                     "box-1.", "192.168.1.5.example.test", "192.168.1.5:", "192.168.1.5:0", "192.168.1.5:65536", "192.168.1.5:x",
                     "user@192.168.1.5", "192.168.1.5/x"):
            with self.subTest(host=host):
                self.assertFalse(lan.accepts(host, self.NAMES))

    def test_a_host_name_given_with_local_answers_without_it_too(self):
        self.assertEqual(lan.names("Mac.local"), frozenset(("mac", "mac.local")))
        self.assertEqual(lan.names(""), frozenset())

    def test_a_dotted_host_name_answers_to_its_first_label_too(self):
        own = lan.names("Box.lan")
        for host in ("box.lan", "box", "box.local", "box:8790"):
            with self.subTest(host=host):
                self.assertTrue(lan.accepts(host, own))
        for host in ("lan", "lan.local", "box.example.test"):
            with self.subTest(host=host):
                self.assertFalse(lan.accepts(host, own))


class Peers(unittest.TestCase):
    def test_a_client_on_the_local_network_or_this_computer_is_accepted(self):
        for peer in ("127.0.0.1", "127.0.0.2", "::1", "10.1.2.3", "172.31.0.1", "192.168.1.5", "169.254.3.4", "fd00::5", "fe80::1%eth0",
                     "::ffff:192.168.1.5", "::ffff:127.0.0.1", "2001:db8:1:2::99"):
            with self.subTest(peer=peer):
                self.assertTrue(lan.accepts_peer(peer, "2001:db8:1:2::1"))

    def test_a_client_from_elsewhere_is_not(self):
        for peer, reached in (("8.8.8.8", "192.168.1.2"), ("::ffff:8.8.8.8", "::ffff:8.8.8.9"), ("100.64.0.1", "100.64.0.2"),
                              ("2001:db8:1:3::99", "2001:db8:1:2::1"), ("2001:db8::99", "::ffff:192.168.1.2")):
            with self.subTest(peer=peer, reached=reached):
                self.assertFalse(lan.accepts_peer(peer, reached))


class StartLines(unittest.TestCase):
    def test_serve_says_where_it_listens(self):
        for local in (False, True):
            with self.subTest(local_network=local), tempfile.TemporaryDirectory() as directory:
                restore_globals(self)
                cfg = web_config(directory, port=0, local_network=local)
                lines = []
                with mock.patch.object(web.Server, "serve_forever", lambda server: None), mock.patch.object(web, "make_runner", return_value=None), \
                        mock.patch.object(web.signal, "signal"), mock.patch.object(web.logs, "tell_owner", lines.append), \
                        contextlib.redirect_stderr(io.StringIO()):
                    web.serve(cfg, collector.Collector(cfg, sources={}))
                expected = "switchyard listening on all interfaces, port " if local else "switchyard listening on 127.0.0.1:"
                self.assertTrue(lines[0].startswith(expected), lines[0])
                self.assertEqual(any("127.0.0.1" in line for line in lines if "listening" in line), not local)


class DoctorPort(unittest.TestCase):
    """With the switch on, serve takes every address, so a program that holds the port on another one counts."""

    def test_a_port_held_on_another_address_is_taken_only_with_the_switch_on(self):
        with tempfile.TemporaryDirectory() as state_dir, socket.socket() as other:
            other.bind(("127.0.0.2", 0))
            other.listen()
            port = other.getsockname()[1]
            def check(local):
                return doctor.port_free(SimpleNamespace(server=SimpleNamespace(port=port, state_dir=state_dir, local_network=local)))
            self.assertIsNone(check(False))
            self.assertEqual(check(True), f"all interfaces, port {port} is used by another program")

    @unittest.skipUnless(socket.has_dualstack_ipv6(), "no dual-stack IPv6 here")
    def test_a_port_held_on_an_ipv6_address_only_is_taken_with_the_switch_on(self):
        with tempfile.TemporaryDirectory() as state_dir, socket.socket(socket.AF_INET6) as other:
            other.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            other.bind(("::1", 0))
            other.listen()
            port = other.getsockname()[1]
            config = SimpleNamespace(server=SimpleNamespace(port=port, state_dir=state_dir, local_network=True))
            self.assertIn("used by another program", doctor.port_free(config))


if __name__ == "__main__":
    unittest.main()
