"""The pinned transport of the speech client: every request is checked by what its host resolves to, then pinned.

- Link-local, cloud metadata (also IPv4-mapped and NAT64 forms), unspecified
  and multicast addresses are never contacted; loopback only with
  ``SPEECH_ALLOW_LOOPBACK``; plain http only when every answer is private.
- One bad answer refuses the request (a resolver cannot be steered into it).
- The request goes to the checked address, with the host name kept in the
  ``Host`` header and as the TLS server name; the next answer is tried only
  when connecting fails.
"""

from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest

from specivo.core.config import get_settings
from specivo.services.speech.transport import BlockedTargetError, PinnedTransport

pytestmark = pytest.mark.asyncio(loop_scope="function")


class Dns:
    def __init__(self, answers: dict[str, list[str]]) -> None:
        self.answers = answers
        self.asked: list[str] = []

    async def __call__(self, host: str, port: int) -> list[str]:
        self.asked.append(host)
        if host not in self.answers:
            raise OSError("no such host")
        return self.answers[host]


@pytest.fixture
def seen() -> list[httpx.Request]:
    return []


@pytest.fixture
def loopback(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(get_settings(), "speech_allow_loopback", True)
    yield


def _transport(
    seen: list[httpx.Request], answers: dict[str, list[str]], fail: set[str] | None = None
) -> PinnedTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        if fail and request.url.host in fail:
            raise httpx.ConnectError("refused", request=request)
        seen.append(request)
        return httpx.Response(200, json={})

    return PinnedTransport(httpx.MockTransport(handle), resolver=Dns(answers))


async def _get(transport: PinnedTransport, url: str) -> httpx.Response:
    async with httpx.AsyncClient(transport=transport) as client:
        return await client.get(url)


async def test_the_request_goes_to_the_checked_address_with_the_name_kept(seen: list[httpx.Request]) -> None:
    transport = _transport(seen, {"speech.example.test": ["198.51.100.20"]})
    assert (await _get(transport, "https://speech.example.test/v1/capabilities")).status_code == 200
    [request] = seen
    assert request.url.host == "198.51.100.20"
    assert request.headers["host"] == "speech.example.test"
    assert request.extensions["sni_hostname"] == "speech.example.test"


async def test_the_next_answer_is_tried_only_when_connecting_fails(seen: list[httpx.Request]) -> None:
    transport = _transport(seen, {"speech.example.test": ["10.0.0.5", "10.0.0.6"]}, fail={"10.0.0.5"})
    assert (await _get(transport, "http://speech.example.test/v1/capabilities")).status_code == 200
    assert [r.url.host for r in seen] == ["10.0.0.6"]


@pytest.mark.parametrize(
    "answers",
    [
        ["169.254.169.254"],
        ["10.0.0.5", "169.254.169.254"],
        ["fd00:ec2::254"],
        ["::ffff:169.254.169.254"],
        ["64:ff9b::a9fe:a9fe"],  # NAT64 link-local
        ["::a9fe:1"],  # IPv4-compatible link-local
        ["100.100.100.200"],
        ["fe80::1"],
        ["0.0.0.0"],
        ["::"],
        ["64:ff9b::"],  # NAT64 unspecified
        ["224.0.0.1"],
        ["2002:e000:1::"],  # 6to4 multicast
        ["127.0.0.1"],
        ["::1"],
    ],
)
async def test_always_bad_and_loopback_answers_are_refused(seen: list[httpx.Request], answers: list[str]) -> None:
    transport = _transport(seen, {"speech.example.test": answers})
    with pytest.raises(BlockedTargetError):
        await _get(transport, "https://speech.example.test/v1/capabilities")
    assert seen == []


async def test_loopback_is_allowed_when_switched_on(seen: list[httpx.Request], loopback: None) -> None:
    transport = _transport(seen, {})
    assert (await _get(transport, "http://127.0.0.1:8100/v1/capabilities")).status_code == 200
    with pytest.raises(BlockedTargetError):
        await _get(transport, "http://169.254.169.254/v1/capabilities")


@pytest.fixture(params=["::1", "::7f00:1", "::ffff:7f00:1", "64:ff9b::7f00:1", "2002:7f00:1::"])
def ipv6_loopback_transport(seen: list[httpx.Request], request: pytest.FixtureRequest) -> PinnedTransport:
    return _transport(seen, {"speech.example.test": [request.param]})


async def test_ipv6_loopback_http_is_refused_when_switched_off(
    seen: list[httpx.Request], ipv6_loopback_transport: PinnedTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "speech_allow_loopback", False)
    with pytest.raises(BlockedTargetError, match="loopback address"):
        await _get(ipv6_loopback_transport, "http://speech.example.test/v1/capabilities")
    assert seen == []


async def test_ipv6_loopback_http_is_allowed_when_switched_on(
    ipv6_loopback_transport: PinnedTransport, loopback: None
) -> None:
    assert (await _get(ipv6_loopback_transport, "http://speech.example.test/v1/capabilities")).status_code == 200


@pytest.mark.parametrize(("url", "ok"), [("http://10.0.0.5", True), ("http://93.184.215.14", False)])
async def test_plain_http_needs_a_private_address(seen: list[httpx.Request], url: str, ok: bool) -> None:
    transport = _transport(seen, {})
    if ok:
        assert (await _get(transport, f"{url}/v1/capabilities")).status_code == 200
    else:
        with pytest.raises(BlockedTargetError):
            await _get(transport, f"{url}/v1/capabilities")


async def test_https_may_go_to_a_public_or_a_private_address(seen: list[httpx.Request]) -> None:
    transport = _transport(seen, {"a.example.test": ["93.184.215.14"], "b.example.test": ["192.168.1.20"]})
    for host in ("a.example.test", "b.example.test"):
        assert (await _get(transport, f"https://{host}/v1/capabilities")).status_code == 200


async def test_a_name_that_does_not_resolve_is_a_connect_error(seen: list[httpx.Request]) -> None:
    with pytest.raises(httpx.ConnectError):
        await _get(_transport(seen, {}), "https://nowhere.example.test/v1/capabilities")


async def test_the_name_is_resolved_on_every_request(seen: list[httpx.Request]) -> None:
    dns = Dns({"speech.example.test": ["198.51.100.20"]})
    transport = PinnedTransport(httpx.MockTransport(lambda r: httpx.Response(200)), resolver=dns)
    async with httpx.AsyncClient(transport=transport) as client:
        await client.get("https://speech.example.test/v1/capabilities")
        dns.answers["speech.example.test"] = ["169.254.169.254"]
        with pytest.raises(BlockedTargetError):
            await client.get("https://speech.example.test/v1/capabilities")
    assert dns.asked == ["speech.example.test", "speech.example.test"]
