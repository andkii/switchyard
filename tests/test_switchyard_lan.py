"""The local network switch: which `Host` it adds (switchyard/web/lan.py), and doctor's port check with it (S§9.2). The server's
behaviour with the switch, the terminal included, is in test_switchyard_term.py.
Run: python3 -m unittest discover -s tests -v
"""
import os
import socket
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from switchyard.cli import doctor  # noqa: E402
from switchyard.web import lan  # noqa: E402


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
            self.assertIn("used by another program", check(True))


if __name__ == "__main__":
    unittest.main()
