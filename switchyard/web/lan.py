"""Which `Host` the server accepts besides its loopback ones and public_origin while [server] local_network is on, and from which
client addresses (S§9.2).

A private or link-local IP address literal, or this computer's own name or its first label, each with or without `.local`, at any port. No other domain name
is accepted, so a page that rebinds its own name to this computer's address is still refused. The client writes `Host`, so its
address is checked too: the server listens on every interface, one that the internet reaches included.
"""
import ipaddress
import re

NETWORKS = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",       # RFC 1918
                                                   "169.254.0.0/16", "fc00::/7", "fe80::/10"))
HOST = re.compile(r"(?:\[([0-9A-Fa-f:.]+)\]|([A-Za-z0-9_.-]+))(?::([0-9]{1,5}))?")


def names(hostname):
    """The names this computer answers to, in lower case as a browser writes them."""
    base = hostname.lower().removesuffix(".local")
    return frozenset(name for label in (base, base.partition(".")[0]) if label for name in (label, label + ".local"))


def accepts_peer(peer, reached):
    """Whether a client at the address `peer`, which reached this computer at its address `reached`, is on the local network:
    a loopback, private or link-local one, or an IPv6 one in the same /64 as `reached` (a home network with global IPv6 addresses)."""
    address = ipaddress.ip_address(peer.partition("%")[0])
    if address.version == 6 and address.ipv4_mapped:          # an IPv4 client of the dual-stack socket
        address = address.ipv4_mapped
    if address.is_loopback or any(address in network for network in NETWORKS):
        return True
    return address.version == 6 and address in ipaddress.ip_network(reached.partition("%")[0] + "/64", strict=False)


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
