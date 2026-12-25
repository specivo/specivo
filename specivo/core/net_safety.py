"""Server-side request forgery guards for outgoing HTTP calls to user-supplied URLs.

A URL entered by a user (an outgoing webhook) must reach the public internet
only. :func:`is_public_address` checks global unicast reachability, including
the IPv4 address carried by mapped, 6to4, compatible and well-known NAT64
addresses. Site-local IPv6 and the local-use NAT64 prefix are refused.

Checking the host when the URL is saved is not enough: its DNS records can
change afterwards (DNS rebinding). :func:`resolve_public_addresses` resolves
the host right before a request and refuses it when any address is not
public; the caller then connects to an address it returned, not to the name.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

_IPV4_COMPATIBLE = ipaddress.IPv6Network("::/96")
_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL_USE = ipaddress.IPv6Network("64:ff9b:1::/48")

#: Resolves ``(host, port)`` to addresses; injectable for tests.
Resolver = Callable[[str, int], Awaitable[list[str]]]


class BlockedAddressError(ValueError):
    """The host is, or resolves to, an address outgoing requests may not reach."""


class UnresolvableHostError(OSError):
    """The host name did not resolve; may be temporary."""


def unwrap_ipv4(ip: IPAddress) -> IPAddress:
    """Return the embedded IPv4 address if present, or the original address."""
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = ip.ipv4_mapped or ip.sixtofour
        if embedded is not None:
            return embedded
        # The IPv6 unspecified and loopback addresses keep their own meaning.
        if ip in _NAT64_WELL_KNOWN or (ip in _IPV4_COMPATIBLE and int(ip) > 1):
            return ipaddress.IPv4Address(ip.packed[-4:])
    return ip


def is_public_address(ip: IPAddress) -> bool:
    """Whether *ip* is a globally routable unicast address."""
    # RFC 8215 reserves the local-use block without a fixed IPv4 layout.
    if isinstance(ip, ipaddress.IPv6Address) and (ip.is_site_local or ip in _NAT64_LOCAL_USE):
        return False
    ip = unwrap_ipv4(ip)
    return ip.is_global and not ip.is_multicast


def is_blocked_literal(host: str) -> bool:
    """True when *host* is an IP literal that is not public; host names return False."""
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return not is_public_address(ip)


async def system_resolver(host: str, port: int) -> list[str]:
    """Resolve *host* with the system resolver, without blocking the event loop."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


async def resolve_public_addresses(host: str, port: int, resolver: Resolver | None = None) -> list[IPAddress]:
    """Resolve *host* and return its addresses, all of them public.

    Raises :class:`UnresolvableHostError` when the host does not resolve and
    :class:`BlockedAddressError` when any of its addresses is not public: one
    bad record is enough to refuse, so a resolver cannot be steered into
    picking it.
    """
    try:
        literal = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        try:
            raw = await (resolver or system_resolver)(host, port)
        except (OSError, UnicodeError, ValueError) as exc:
            # UnicodeError: a label too long for IDNA, raised before any lookup.
            raise UnresolvableHostError(f"cannot resolve {host!r}") from exc
        addresses = [ipaddress.ip_address(a.split("%", 1)[0]) for a in raw]
    else:
        addresses = [literal]
    if not addresses:
        raise UnresolvableHostError(f"cannot resolve {host!r}")
    for ip in addresses:
        if not is_public_address(ip):
            raise BlockedAddressError(f"{host!r} resolves to a non-public address")
    # Keep order, drop duplicates (one address per socket type and protocol).
    return list(dict.fromkeys(addresses))
