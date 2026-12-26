"""The download behind the external images copy mode: SSRF checks on every hop, caps, sniffing."""

from __future__ import annotations

import httpx
import pytest

from specivo.services.external_image_fetch import MAX_REDIRECTS, CopyStatus, fetch_image, sniff_image

pytestmark = pytest.mark.unit

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
GIF = b"GIF89a" + b"\x00" * 64
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"\x00" * 64
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'

PUBLIC = {"images.example.com": ["93.184.216.34"], "cdn.example.org": ["2606:2800:220:1::1"]}


async def resolver(host: str, _port: int) -> list[str]:
    table = {**PUBLIC, "inside.example.com": ["10.0.0.5"], "mixed.example.com": ["93.184.216.35", "127.0.0.1"]}
    if host not in table:
        raise OSError("no such host")
    return table[host]


class _Body(httpx.AsyncByteStream):
    """A body sent as a network stream would be (``content=`` is read and decoded at once)."""

    def __init__(self, body: bytes) -> None:
        self.body = body

    async def __aiter__(self):
        yield self.body


def answer(code: int, body: bytes = b"", headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(code, headers={"content-length": str(len(body)), **(headers or {})}, stream=_Body(body))


def transport(handler) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


async def fetch(url: str, handler, max_bytes: int = 10_000):
    return await fetch_image(url, max_bytes, transport=transport(handler), resolver=resolver)


@pytest.mark.parametrize(
    ("head", "expected"),
    [(PNG, "image/png"), (JPEG, "image/jpeg"), (GIF, "image/gif"), (WEBP, "image/webp"), (SVG, None), (b"", None)],
)
def test_only_png_jpeg_gif_and_webp_are_images(head: bytes, expected: str | None) -> None:
    assert sniff_image(head[:16]) == expected


async def test_an_image_is_fetched_from_the_checked_address_with_the_original_host() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer(200, PNG, {"content-type": "text/html"})

    result = await fetch("https://images.example.com/a.png?x=1", handler)
    assert result.status is CopyStatus.OK
    assert result.content_type == "image/png"  # the bytes decide, not the header
    assert result.body == PNG
    assert seen[0].url.host == "93.184.216.34"
    assert seen[0].url.path == "/a.png" and seen[0].url.query == b"x=1"
    assert seen[0].headers["host"] == "images.example.com"
    assert seen[0].extensions["sni_hostname"] == "images.example.com"
    assert "cookie" not in seen[0].headers and "authorization" not in seen[0].headers


async def test_an_ipv6_address_is_bracketed() -> None:
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return answer(200, GIF)

    assert (await fetch("https://cdn.example.org/a.gif", handler)).status is CopyStatus.OK
    assert hosts == ["2606:2800:220:1::1"]


@pytest.mark.parametrize(
    "url",
    [
        "https://inside.example.com/a.png",
        "https://mixed.example.com/a.png",
        "http://127.0.0.1/a.png",
        "http://[::1]/a.png",
        "http://169.254.169.254/latest/meta-data",
        "http://[::ffff:10.0.0.1]/a.png",
        "ftp://images.example.com/a.png",
        "file:///etc/passwd",
        "https://user:secret@images.example.com/a.png",
    ],
)
async def test_a_blocked_address_is_never_contacted(url: str) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("contacted")

    result = await fetch(url, handler)
    assert result.status is CopyStatus.BLOCKED_ADDRESS
    assert not result.retryable


@pytest.mark.parametrize(
    "location",
    ["http://10.0.0.1/a.png", "https://inside.example.com/a.png", "http://[::1]/", "file:///etc/passwd", "gopher://x/"],
)
async def test_every_redirect_hop_is_checked(location: str) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(302, headers={"location": location})

    result = await fetch("https://images.example.com/a.png", handler)
    assert result.status is CopyStatus.BLOCKED_ADDRESS
    assert len(calls) == 1  # the redirect target was never contacted


async def test_a_relative_redirect_is_followed_and_checked() -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/old.png":
            return httpx.Response(301, headers={"location": "/new.png"})
        return answer(200, JPEG)

    result = await fetch("https://images.example.com/old.png", handler)
    assert result.status is CopyStatus.OK and paths == ["/old.png", "/new.png"]


async def test_too_many_redirects_fail() -> None:
    count = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal count
        count += 1
        return httpx.Response(302, headers={"location": f"/r{count}.png"})

    result = await fetch("https://images.example.com/r0.png", handler)
    assert result.status is CopyStatus.FAILED and not result.retryable
    assert count == MAX_REDIRECTS + 1


async def test_a_declared_size_over_the_cap_is_refused_unread() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return answer(200, PNG, {"content-length": "999999"})

    assert (await fetch("https://images.example.com/a.png", handler, max_bytes=100)).status is CopyStatus.TOO_LARGE


async def test_a_body_past_the_cap_is_abandoned_while_streaming() -> None:
    class Endless(httpx.AsyncByteStream):
        sent = 0

        async def __aiter__(self):
            yield PNG
            while True:
                self.sent += 1
                if self.sent > 1000:
                    raise AssertionError("read past the cap")
                yield b"\x00" * 1024

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=Endless())

    assert (await fetch("https://images.example.com/a.png", handler, max_bytes=5000)).status is CopyStatus.TOO_LARGE


@pytest.mark.parametrize("body", [SVG, b"<html>not an image</html>", b""])
async def test_anything_but_a_raster_image_is_refused(body: bytes) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return answer(200, body, {"content-type": "image/png"})

    result = await fetch("https://images.example.com/a.png", handler)
    assert result.status is CopyStatus.NOT_IMAGE and not result.retryable


async def test_429_is_rate_limited_with_the_asked_pause() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"retry-after": "120"})

    result = await fetch("https://images.example.com/a.png", handler)
    assert result.status is CopyStatus.RATE_LIMITED and result.retryable and result.retry_after == 120


@pytest.mark.parametrize(("code", "retryable"), [(404, False), (403, False), (500, True), (503, True)])
async def test_other_answers_fail(code: int, retryable: bool) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(code)

    result = await fetch("https://images.example.com/a.png", handler)
    assert result.status is CopyStatus.FAILED and result.retryable is retryable


async def test_an_unresolvable_host_and_a_timeout_are_retryable() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    assert (await fetch("https://nowhere.example.com/a.png", handler)).retryable
    result = await fetch("https://images.example.com/a.png", handler)
    assert result.status is CopyStatus.FAILED and result.retryable


async def test_only_an_uncompressed_answer_is_asked_for() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer(200, PNG)

    await fetch("https://images.example.com/a.png", handler)
    assert seen[0].headers["accept-encoding"] == "identity"


@pytest.mark.parametrize("encoding", ["gzip", "br", "deflate", "gzip, identity"])
async def test_a_compressed_answer_is_refused_even_when_small(encoding: str) -> None:
    """A decompression bomb: a few kilobytes on the wire, far more once decoded."""
    import gzip

    bomb = gzip.compress(PNG + b"\x00" * 5_000_000)
    assert len(bomb) < 10_000

    def handler(_request: httpx.Request) -> httpx.Response:
        return answer(200, bomb, {"content-encoding": encoding})

    result = await fetch("https://images.example.com/a.png", handler, max_bytes=6_000_000)
    assert result.status is CopyStatus.COMPRESSED
    assert result.body == b""


async def test_identity_encoding_is_accepted() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return answer(200, PNG, {"content-encoding": "identity"})

    assert (await fetch("https://images.example.com/a.png", handler)).status is CopyStatus.OK


async def test_a_fetch_logs_no_url_query(caplog: pytest.LogCaptureFixture) -> None:
    """Image URLs can carry a token; the worker's logging setup keeps httpx and httpcore from logging them."""
    import logging

    from specivo.tasks import _redact_worker_logs

    _redact_worker_logs()
    caplog.set_level(logging.DEBUG)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    await fetch("https://images.example.com/a.png?token=s3cr3t-value", handler)
    await fetch("https://images.example.com/b.png?token=s3cr3t-value", lambda _r: answer(200, PNG))
    assert "s3cr3t-value" not in caplog.text


@pytest.mark.parametrize("header", ["retry-after", "content-length"])
async def test_a_non_ascii_digit_in_a_header_does_not_crash_the_try(header: str) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        code = 429 if header == "retry-after" else 200
        return httpx.Response(code, headers=[(header.encode(), "²".encode())], stream=_Body(PNG))

    result = await fetch("https://images.example.com/a.png", handler)
    assert result.status in (CopyStatus.RATE_LIMITED, CopyStatus.OK)


async def test_an_international_host_is_fetched_by_its_ascii_name() -> None:
    seen: list[httpx.Request] = []
    looked_up: list[str] = []

    async def thai(host: str, _port: int) -> list[str]:
        looked_up.append(host)
        return ["93.184.216.34"]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer(200, PNG)

    result = await fetch_image("https://รูปภาพ.example.th/a.png", 10_000, transport=transport(handler), resolver=thai)
    assert result.status is CopyStatus.OK
    ascii_host = "xn--s3cgfk1fub.example.th"
    assert looked_up == [ascii_host]
    assert seen[0].headers["host"] == ascii_host
    assert seen[0].extensions["sni_hostname"] == ascii_host


async def test_anything_unforeseen_ends_the_try_as_failed_for_good() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise RuntimeError("unexpected")

    result = await fetch("https://images.example.com/a.png", handler)
    assert result.status is CopyStatus.FAILED and not result.retryable


@pytest.mark.parametrize("url", ["https://images.example.com:22/a.png", "http://images.example.com:6379/a.png"])
async def test_only_web_ports_are_fetched(url: str) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("contacted")

    assert (await fetch(url, handler)).status is CopyStatus.BLOCKED_ADDRESS


async def test_web_ports_are_fetched() -> None:
    for url in ("https://images.example.com:8443/a.png", "http://images.example.com:8080/a.png"):
        assert (await fetch(url, lambda _r: answer(200, PNG))).status is CopyStatus.OK


async def test_no_cookie_is_carried_from_one_hop_to_the_next() -> None:
    cookies: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        cookies.append(request.headers.get("cookie"))
        if request.url.path == "/first.png":
            return httpx.Response(302, headers={"location": "/second.png", "set-cookie": "session=abc; Path=/"})
        return answer(200, PNG)

    assert (await fetch("https://images.example.com/first.png", handler)).status is CopyStatus.OK
    assert cookies == [None, None]


async def test_the_size_seen_is_reported_with_too_large() -> None:
    def declared(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-length": "999999"}, stream=_Body(PNG))

    assert (await fetch("https://images.example.com/a.png", declared, max_bytes=100)).size_seen == 999_999


async def test_the_task_time_limit_is_not_swallowed() -> None:
    from celery.exceptions import SoftTimeLimitExceeded

    def handler(_request: httpx.Request) -> httpx.Response:
        raise SoftTimeLimitExceeded()

    with pytest.raises(SoftTimeLimitExceeded):
        await fetch("https://images.example.com/a.png", handler)
