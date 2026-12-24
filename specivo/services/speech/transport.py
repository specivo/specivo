"""Where a speech service may be, and the transport that holds every request to it.

The base URL is set only by a global administrator, and the service usually
runs on the operator's own network, so private addresses are allowed. Some
targets never are (:func:`target_problem`):

* link-local and cloud metadata addresses (``169.254.0.0/16``, ``fe80::/10``,
  ``fd00:ec2::254``, ``100.100.100.200``: :func:`specivo.services.sso.http.is_blocked_address`),
  the unspecified addresses (``0.0.0.0``, ``::``) and multicast;
* loopback (``127.0.0.0/8``, ``::1``) unless ``SPEECH_ALLOW_LOOPBACK`` is on.
  It is off by default: in the containers loopback is the Specivo container
  itself, never a speech service, and a host-run development instance can
  turn it on. ``DEBUG`` does not open it, since an operator may run with it;
* plain ``http`` to a public address: only ``https`` leaves the operator's
  network.

A check when the URL is saved is not enough, because the name's DNS records
can change afterwards. :class:`PinnedTransport` resolves the host once per
request, refuses the request when any answer is a target above, and connects
to the checked addresses (the ``Host`` header and the TLS server name stay
the host name, so certificates are still verified against it), so the address
cannot be swapped between the check and the connection. Answers are tried in
order; the next one only when connecting fails.
"""

from __future__ import annotations

import ipaddress
from typing import Any

import httpx

from specivo.core.config import get_settings
from specivo.core.net_safety import IPAddress, Resolver, is_public_address, system_resolver
from specivo.services.sso.http import is_blocked_address


class BlockedTargetError(httpx.TransportError):
    """The host is, or resolves to, an address a speech service may not be at; nothing was sent."""


def loopback_allowed() -> bool:
    return bool(get_settings().speech_allow_loopback)


def _carried(ip: IPAddress) -> IPAddress:
    """The IPv4 address an IPv4-mapped IPv6 address carries, else *ip*."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


#: What :func:`target_problem` found, for logs and error messages.
PROBLEMS = {
    "no_address": "the host has no address",
    "blocked": "a link-local, cloud metadata, unspecified or multicast address",
    "loopback": "a loopback address (SPEECH_ALLOW_LOOPBACK is off)",
    "public_http": "a public address over plain http",
}


def target_problem(addresses: list[IPAddress], scheme: str, *, allow_loopback: bool) -> str | None:
    """Why a request with *scheme* may not go to these addresses (a :data:`PROBLEMS` key; all are checked), or None."""
    if not addresses:
        return "no_address"
    for address in addresses:
        ip = _carried(address)
        if is_blocked_address(str(address)) or ip.is_unspecified or ip.is_multicast:
            return "blocked"
        if ip.is_loopback and not allow_loopback:
            return "loopback"
        if scheme == "http" and is_public_address(address):
            return "public_http"
    return None


def ip_literal(host: str) -> IPAddress | None:
    try:
        return ipaddress.ip_address(host.strip("[]").split("%", 1)[0])
    except ValueError:
        return None


async def resolve(host: str, port: int, resolver: Resolver | None) -> list[IPAddress]:
    """The addresses of *host* (an IP literal is its own); ``OSError`` when it does not resolve."""
    literal = ip_literal(host)
    if literal is not None:
        return [literal]
    try:
        raw = await (resolver or system_resolver)(host, port)
    except (UnicodeError, ValueError) as exc:
        raise OSError(f"cannot resolve {host!r}") from exc
    return list(dict.fromkeys(ipaddress.ip_address(a.split("%", 1)[0]) for a in raw))


class PinnedTransport(httpx.AsyncBaseTransport):
    """Checks each request's target (:func:`target_problem`) and connects to the checked addresses only."""

    def __init__(self, inner: httpx.AsyncBaseTransport, *, resolver: Resolver | None = None) -> None:
        self._inner = inner
        self._resolver = resolver

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        port = url.port or (443 if url.scheme == "https" else 80)
        try:
            addresses = await resolve(url.host, port, self._resolver)
        except OSError as exc:
            message = f"Could not resolve the speech service host {url.host!r}"
            raise httpx.ConnectError(message, request=request) from exc
        problem = target_problem(addresses, url.scheme, allow_loopback=loopback_allowed())
        if problem is not None:
            message = f"Refusing the speech service host {url.host!r}: {PROBLEMS[problem]}"
            raise BlockedTargetError(message, request=request)
        extensions: dict[str, Any] = dict(request.extensions)
        if url.scheme == "https" and ip_literal(url.host) is None:
            extensions["sni_hostname"] = url.host
        last_error: httpx.ConnectError | httpx.ConnectTimeout | None = None
        for address in addresses:
            pinned = httpx.Request(
                request.method,
                url.copy_with(host=str(address)),
                headers=request.headers,  # keeps the original Host header
                stream=request.stream,
                extensions=extensions,
            )
            try:
                return await self._inner.handle_async_request(pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                last_error = exc
        if last_error is None:  # pragma: no cover - target_problem refuses an empty list
            raise httpx.ConnectError(f"The speech service host {url.host!r} has no address", request=request)
        raise last_error

    async def aclose(self) -> None:
        await self._inner.aclose()
