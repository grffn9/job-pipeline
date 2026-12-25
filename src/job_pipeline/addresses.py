"""Which addresses the server may fetch from: only public ones.

A link may come from a person, a posting or an AI, so nothing it says is trusted to point at a
public site. is_public_url reads the link itself, for refusing it as it is entered; connect
checks what its host resolves to and connects to exactly the address it checked, so a name that
changes its answer in between gains nothing. http.py asks both, again for every redirect.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from urllib.parse import urlsplit

HOST_RE = re.compile(
    r"(?=.{4,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"(?:[a-z]{2,63}|xn--[a-z0-9-]{0,58}[a-z0-9])"
)
PRIVATE_SUFFIXES = (".local", ".localhost", ".internal", ".lan", ".home", ".corp", ".test")

_GLOBAL_V6 = ipaddress.ip_network("2000::/3")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")  # an IPv4 address as an IPv6-only network sees it
_TUNNELS = tuple(ipaddress.ip_network(n) for n in ("2001::/32", "2002::/16"))  # Teredo, 6to4


class NotPublicError(ValueError):
    """An address the server won't fetch from: it isn't a public one."""


def is_public_host(host: str) -> bool:
    """True for a public DNS name: never an IP address, localhost or an internal name."""
    try:
        name = host.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError:
        return False
    return bool(HOST_RE.fullmatch(name)) and not name.endswith(PRIVATE_SUFFIXES)


def is_public_url(url: str, path_ok: bool = True) -> bool:
    """True when url is a public http(s) URL without credentials, non-standard ports, or
    private/local addresses. path_ok=False: only an https origin, with no path."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return False
    if parts.scheme != "https" and not (path_ok and parts.scheme == "http"):
        return False
    if parts.username or parts.password or port not in (None, 443, 80):
        return False
    if not path_ok and (parts.path not in ("", "/") or parts.query or parts.fragment):
        return False
    return is_public_host(host)


def is_public_ip(text: str) -> bool:
    """Whether an IP address is a public one. An IPv6 address that carries an IPv4 one is as
    public as that is; tunnelled ones (6to4, Teredo) never count."""
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif ip not in _GLOBAL_V6 or any(ip in net for net in _TUNNELS):
            return False
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def resolve(host: str, port: int) -> list[str]:
    """The IP addresses host resolves to, IPv4 ones first: connect tries them in turn, and a
    network's IPv6 may go nowhere. NotPublicError if any of them isn't public, OSError
    if it has none."""
    found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ips = list(dict.fromkeys(str(info[4][0]) for info in found))
    if not ips:
        raise OSError(f"{host} has no address")
    if not all(is_public_ip(ip) for ip in ips):
        raise NotPublicError(f"{host} isn't at a public address")
    return sorted(ips, key=lambda ip: ":" in ip)


def connect(address: tuple[str, int], *args, **kwargs) -> socket.socket:
    """socket.create_connection, only ever to a public address."""
    host, port = address
    failed: OSError | None = None
    for ip in resolve(host, port):
        try:
            return socket.create_connection((ip, port), *args, **kwargs)
        except OSError as e:
            failed = e
    raise failed or OSError(f"Could not connect to {host}")
