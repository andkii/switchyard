"""Which `Host` the server accepts besides its loopback ones and public_origin while [server] local_network is on (S§9.2).

A private or link-local IP address literal, or this computer's own name with or without `.local`, at any port. No other domain name
is accepted, so a page that rebinds its own name to this computer's address is still refused.
"""
import ipaddress
import re

NETWORKS = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",       # RFC 1918
                                                   "169.254.0.0/16", "fc00::/7", "fe80::/10"))
HOST = re.compile(r"(?:\[([0-9A-Fa-f:.]+)\]|([A-Za-z0-9_.-]+))(?::([0-9]{1,5}))?")


def names(hostname):
    """The names this computer answers to, in lower case as a browser writes them."""
    base = hostname.lower().removesuffix(".local")
    return frozenset((base, base + ".local")) if base else frozenset()


def accepts(host, own_names):
    """Whether `host`, a `Host` header, is a local network address of this computer. `own_names` is `names()`."""
    found = HOST.fullmatch(host or "")
    if not found:
        return False
    ipv6, name, port = found.groups()
    if port is not None and not 0 < int(port) <= 65535:
        return False
    if name is not None and name.lower() in own_names:
        return True
    try:
        address = ipaddress.IPv6Address(ipv6) if ipv6 is not None else ipaddress.IPv4Address(name)
    except ValueError:
        return False
    return any(address in network for network in NETWORKS)
