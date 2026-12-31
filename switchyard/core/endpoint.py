"""The endpoint file: `<state_dir>/endpoint`, `{"url": ..., "token": ...}`, mode 0600 (design section 9.6).

`serve` keeps its stable token here and reuses it on every start (section 9.2); `switchyard mcp` finds the
running server through it. To rotate the token, stop `serve` and delete the file.

The address `serve` listens on is here too, since `doctor` probes the same one (section 9.2).
"""
import json
import os
import socket

NAME = "endpoint"
# A started assistant's key (assistant.md 8.3): in its MCP config's environment, and sent in this header instead of the token.
KEY_ENV = "SWITCHYARD_ASSISTANT_KEY"
KEY_HEADER = "X-Switchyard-Assistant-Key"


def listen_address(local_network):
    """(address family, address) that `serve` binds, and `doctor` probes: the loopback address, or with [server] local_network every
    interface, IPv6 and IPv4 on one socket where the system can (`dual_stack`)."""
    if not local_network:
        return socket.AF_INET, "127.0.0.1"
    return (socket.AF_INET6, "::") if socket.has_dualstack_ipv6() else (socket.AF_INET, "0.0.0.0")


def dual_stack(sock):
    """Before the bind: an IPv6 socket takes IPv4 clients too."""
    if sock.family == socket.AF_INET6:
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)


def listens_on(local_network, port):
    """Where `serve` listens, as a message says it."""
    return f"all interfaces, port {port}" if local_network else f"127.0.0.1:{port}"


def path(state_dir):
    return os.path.join(state_dir, NAME)


def read(state_dir):
    """The file's {url, token}, or None when it is missing or does not hold both as strings."""
    try:
        with open(path(state_dir), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if isinstance(data, dict) and all(isinstance(data.get(k), str) and data[k] for k in ("url", "token")):
        return data
    return None


def write(state_dir, url, token_value):
    """Replace the file atomically; at no moment can another user read it."""
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    target = path(state_dir)
    temp = f"{target}.{os.getpid()}.tmp"
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"url": url, "token": token_value}, f)
        os.replace(temp, target)
    except BaseException:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass
        raise
