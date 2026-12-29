"""The read side of a request's connection, with a deadline (S§9.2): a client that sends nothing, or a byte now and then, does not
hold its server thread for ever. A socket timeout alone would not do: it starts again with every read.
"""
import io
import socket
import time


class RequestReader(io.RawIOBase):
    """Between `expect` and `done` every read must finish by one deadline, else it raises TimeoutError. Outside them a read
    waits as long as it takes, as the terminal's do."""

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.until = None

    def expect(self, seconds):
        self.until = time.monotonic() + seconds

    def done(self):
        self.until = None
        self.sock.settimeout(None)

    def readable(self):
        return True

    def readinto(self, buffer):
        if self.until is not None:
            left = self.until - time.monotonic()
            if left <= 0:
                raise TimeoutError("the request did not arrive in time")
            self.sock.settimeout(left)
        return self.sock.recv_into(buffer)
