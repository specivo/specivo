"""Download one image from another site, safely, for the external images copy mode.

Only the Celery worker calls :func:`fetch_image`; a request never fetches.
Every hop (the URL and each redirect) is checked the same way:

- the scheme is http or https, the URL holds no user name or password;
- the host resolves to public addresses only (:mod:`specivo.core.net_safety`,
  which also refuses an address literal that is not public), and the
  connection goes to an address that check returned, not to the name, so a
  second DNS answer cannot steer it inside (DNS rebinding);
- at most :data:`MAX_REDIRECTS` redirects, one overall deadline, and per-read
  timeouts.

The body is read in chunks, as received (never decoded), and abandoned as
soon as it passes *max_bytes* (a ``Content-Length`` above it is refused
before reading). A ``Content-Encoding`` other than ``identity`` is refused
unread (``compressed``): a small compressed body can decode to far more than
the cap. What arrives is an
image only if its first bytes say so (PNG, JPEG, GIF or WebP); the
``Content-Type`` header is ignored, and SVG is never accepted (it can hold
script). No cookies, no proxy settings from the environment, no credentials.

Image URLs can carry a token in their query, so nothing here logs a URL, and
the logging setup keeps httpx and httpcore (which log each request URL) at
WARNING (:func:`specivo.core.logging.quiet_http_client_logs`).
"""

from __future__ import annotations

import asyncio
import email.utils
import ipaddress
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
import idna
from celery.exceptions import SoftTimeLimitExceeded

from specivo.core.net_safety import BlockedAddressError, Resolver, UnresolvableHostError, resolve_public_addresses

logger = logging.getLogger(__name__)

MAX_REDIRECTS = 5
#: The whole download, every hop included.
DEADLINE_SECONDS = 30.0
#: Connect and each read.
TIMEOUT = httpx.Timeout(10.0)
_REDIRECTS = {301, 302, 303, 307, 308}
_DEFAULT_PORTS = {"http": 80, "https": 443}
#: Ports an image is fetched from: the web's. Anything else (SSH, databases, admin panels on a
#: public host) is refused.
_WEB_PORTS = frozenset({80, 443, 8080, 8443})
_DIGITS = re.compile(r"[0-9]{1,12}")
_HEADERS = {
    "Accept": "image/png,image/jpeg,image/gif,image/webp",
    # Compressed bodies are refused (a few kilobytes can decode to gigabytes), so ask for none.
    "Accept-Encoding": "identity",
    "User-Agent": "Specivo image copy",
}


class CopyStatus(StrEnum):
    PENDING = "pending"
    OK = "ok"
    TOO_LARGE = "too_large"
    COMPRESSED = "compressed"
    NOT_IMAGE = "not_image"
    BLOCKED_ADDRESS = "blocked_address"
    FAILED = "failed"
    RATE_LIMITED = "rate_limited"
    OVER_QUOTA = "over_quota"


@dataclass(frozen=True)
class FetchResult:
    status: CopyStatus
    body: bytes = b""
    content_type: str | None = None
    #: Worth trying again later (a timeout, a 5xx answer, a host that did not resolve, 429).
    retryable: bool = False
    #: Seconds the site asked us to wait (``Retry-After`` of a 429 or 503).
    retry_after: float | None = None
    error: str = ""
    #: For ``too_large``: the bytes known when the cap was hit (the declared length, or what had
    #: arrived), so the caller can tell an image over the size limit from one over the quota's room.
    size_seen: int = 0


def sniff_image(head: bytes) -> str | None:
    """The image type the first bytes of a file show, or None: PNG, JPEG, GIF and WebP only."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(head) >= 12 and head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    if _DIGITS.fullmatch(value.strip()):
        return float(value.strip())
    try:
        when = email.utils.parsedate_to_datetime(value)
    except TypeError, ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max((when - datetime.now(UTC)).total_seconds(), 0.0)


def _pinned_url(url: str, ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str:
    parts = urlsplit(url)
    host = f"[{ip}]" if ip.version == 6 else str(ip)
    netloc = f"{host}:{parts.port}" if parts.port else host
    return urlunsplit((parts.scheme, netloc, parts.path or "/", parts.query, ""))


@dataclass(frozen=True)
class _Hop:
    """A checked hop: where to connect and what to name."""

    url: str
    host: str
    netloc: str
    addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address]


async def _check_hop(url: str, resolver: Resolver | None) -> _Hop | FetchResult:
    try:
        parts = urlsplit(url)
        port = parts.port if parts.port is not None else _DEFAULT_PORTS.get(parts.scheme.lower(), 0)
    except ValueError:
        return FetchResult(CopyStatus.FAILED, error="The address is not a valid URL.")
    if parts.scheme.lower() not in _DEFAULT_PORTS or not parts.hostname:
        return FetchResult(CopyStatus.BLOCKED_ADDRESS, error="Only http and https addresses are fetched.")
    if parts.username is not None or parts.password is not None:
        return FetchResult(CopyStatus.BLOCKED_ADDRESS, error="Addresses with a user name are not fetched.")
    if port not in _WEB_PORTS:
        return FetchResult(CopyStatus.BLOCKED_ADDRESS, error="Only the web ports (80, 443, 8080, 8443) are fetched.")
    try:
        host = _ascii_host(parts.hostname)
    except UnicodeError, idna.IDNAError:
        return FetchResult(CopyStatus.FAILED, error="The host name is not valid.")
    try:
        addresses = await resolve_public_addresses(host, port, resolver)
    except BlockedAddressError:
        return FetchResult(CopyStatus.BLOCKED_ADDRESS, error="The host is a private, loopback or reserved address.")
    except UnresolvableHostError:
        return FetchResult(CopyStatus.FAILED, retryable=True, error="The host name did not resolve.")
    bracketed = f"[{host}]" if ":" in host else host
    netloc = bracketed if parts.port is None else f"{bracketed}:{parts.port}"
    return _Hop(url, host, netloc, addresses)


def _ascii_host(host: str) -> str:
    """*host* as it goes on the wire: UTS-46 mapped and punycoded, without a trailing dot."""
    host = host.rstrip(".")
    return host if host.isascii() else idna.encode(host, uts46=True).decode("ascii")


async def _send(client: httpx.AsyncClient, hop: _Hop) -> httpx.Response:
    """Send the GET to each checked address in turn; the first that connects answers."""
    # Cookies a previous hop set are dropped: the fetch sends none, to any host.
    client.cookies.clear()
    for index, address in enumerate(hop.addresses):
        request = client.build_request(
            "GET",
            _pinned_url(hop.url, address),
            headers={**_HEADERS, "Host": hop.netloc},
            extensions={"sni_hostname": hop.host},
        )
        try:
            return await client.send(request, stream=True)
        except httpx.ConnectError:
            if index == len(hop.addresses) - 1:
                raise
    raise httpx.ConnectError("no address to connect to")  # unreachable: resolve returns at least one


async def _read_image(response: httpx.Response, max_bytes: int) -> FetchResult:
    encoding = response.headers.get("content-encoding", "").strip().lower()
    if encoding not in ("", "identity"):
        return FetchResult(CopyStatus.COMPRESSED, error="The image was sent compressed, which is not accepted.")
    declared = response.headers.get("content-length", "").strip()
    if _DIGITS.fullmatch(declared) and int(declared) > max_bytes:
        return FetchResult(
            CopyStatus.TOO_LARGE, error=f"The image is larger than {max_bytes} bytes.", size_seen=int(declared)
        )
    chunks: list[bytes] = []
    size = 0
    # Raw bytes as received: nothing is decoded, so the cap counts what arrives.
    async for chunk in response.aiter_raw():
        size += len(chunk)
        if size > max_bytes:
            return FetchResult(
                CopyStatus.TOO_LARGE, error=f"The image is larger than {max_bytes} bytes.", size_seen=size
            )
        chunks.append(chunk)
    body = b"".join(chunks)
    content_type = sniff_image(body[:16])
    if content_type is None:
        return FetchResult(CopyStatus.NOT_IMAGE, error="The answer is not a PNG, JPEG, GIF or WebP image.")
    return FetchResult(CopyStatus.OK, body=body, content_type=content_type)


def _answer(response: httpx.Response) -> FetchResult | None:
    """The result of an answer that is neither a redirect nor a 200, else None."""
    code = response.status_code
    if code == 200:
        return None
    if code in (429, 503):
        status = CopyStatus.RATE_LIMITED if code == 429 else CopyStatus.FAILED
        return FetchResult(
            status, retryable=True, retry_after=_retry_after(response.headers.get("retry-after")), error=f"HTTP {code}."
        )
    return FetchResult(CopyStatus.FAILED, retryable=code >= 500, error=f"HTTP {code}.")


async def _follow(client: httpx.AsyncClient, url: str, max_bytes: int, resolver: Resolver | None) -> FetchResult:
    for _hop in range(MAX_REDIRECTS + 1):
        hop = await _check_hop(url, resolver)
        if isinstance(hop, FetchResult):
            return hop
        response = await _send(client, hop)
        try:
            location = response.headers.get("location")
            if response.status_code in _REDIRECTS and location:
                url = urljoin(url, location)
                continue
            return _answer(response) or await _read_image(response, max_bytes)
        finally:
            await response.aclose()
    return FetchResult(CopyStatus.FAILED, error=f"More than {MAX_REDIRECTS} redirects.")


async def fetch_image(
    url: str,
    max_bytes: int,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    resolver: Resolver | None = None,
) -> FetchResult:
    """Download the image at *url*: its bytes and sniffed type, or why not (see the module docstring)."""
    try:
        async with (
            asyncio.timeout(DEADLINE_SECONDS),
            httpx.AsyncClient(
                transport=transport,
                timeout=TIMEOUT,
                follow_redirects=False,
                trust_env=False,
                # Connections are pooled by address; a pooled TLS session checked for one host
                # must not carry a request for another host on the same address.
                limits=httpx.Limits(max_keepalive_connections=0),
            ) as client,
        ):
            return await _follow(client, url, max_bytes, resolver)
    except TimeoutError, httpx.TimeoutException:
        return FetchResult(CopyStatus.FAILED, retryable=True, error="Timed out.")
    except (httpx.HTTPError, OSError) as exc:
        return FetchResult(CopyStatus.FAILED, retryable=True, error=f"Connection failed: {type(exc).__name__}.")
    except SoftTimeLimitExceeded:
        raise  # the task's own time limit: let Celery end the task (the claim already counted the try)
    except Exception as exc:  # noqa: BLE001 - a try that raises would roll back uncounted and repeat for ever
        logger.warning("External image fetch from %s failed: %s", urlsplit(url).hostname, type(exc).__name__)
        return FetchResult(CopyStatus.FAILED, error=f"The download failed: {type(exc).__name__}.")
