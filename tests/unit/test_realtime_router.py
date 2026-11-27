"""Handshake origin rule and runtime construction of the realtime route (no database)."""

from __future__ import annotations

import pytest

from specivo.realtime.router import create_runtime, origin_allowed

pytestmark = pytest.mark.unit

APP_URL = "https://tracker.example.org"


@pytest.mark.parametrize(
    ("origin", "host", "allowed"),
    [
        ("https://tracker.example.org", "10.0.0.5:8030", True),  # APP_URL behind a proxy
        ("https://tracker.example.org:443", None, True),  # default port written out
        ("https://TRACKER.example.org", None, True),
        ("http://tracker.example.org", None, False),  # other scheme than APP_URL, no Host match
        ("http://localhost:8030", "localhost:8030", True),  # the request's own Host
        ("http://localhost:8030", "localhost:9000", False),
        ("http://test", "test:80", True),
        ("https://evil.example", "tracker.example.org", False),
        ("https://tracker.example.org.evil.example", "tracker.example.org", False),
        ("null", "tracker.example.org", False),
        ("", "tracker.example.org", False),
        (None, "tracker.example.org", False),
        ("ftp://tracker.example.org", "tracker.example.org", False),
        ("https://[::1]:8443", "[::1]:8443", True),
    ],
)
def test_origin_rule(origin, host, allowed):
    assert origin_allowed(origin, host, APP_URL) is allowed


def test_runtime_overrides_reach_the_hub_and_the_route():
    runtime = create_runtime(with_broker=False, max_subscriptions=3, auth_deadline_seconds=1.5)
    assert runtime.hub.limits.max_subscriptions == 3
    assert runtime.limits.auth_deadline_seconds == 1.5
    assert runtime.broker is None


def test_unknown_override_is_an_error():
    with pytest.raises(TypeError, match="no_such_limit"):
        create_runtime(with_broker=False, no_such_limit=1)


def test_unauthenticated_counter_is_per_address():
    runtime = create_runtime(with_broker=False, max_unauthenticated_per_ip=1)
    assert runtime.claim_unauthenticated("198.51.100.1")
    assert not runtime.claim_unauthenticated("198.51.100.1")
    assert runtime.claim_unauthenticated("198.51.100.2")
    runtime.release_unauthenticated("198.51.100.1")
    assert runtime.claim_unauthenticated("198.51.100.1")
    runtime.release_unauthenticated("198.51.100.1")
    runtime.release_unauthenticated("198.51.100.2")
    assert not runtime.unauthenticated


def test_uvicorn_is_started_with_a_websocket_frame_limit():
    """The route refuses messages over 4 KB; uvicorn drops frames over 64 KB before they are buffered."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    assert '"--ws-max-size", "65536"' in (root / "Dockerfile").read_text()
    for compose in root.glob("docker-compose*.yml"):
        for line in compose.read_text().splitlines():
            if "uvicorn specivo.main:app" in line:
                assert "--ws-max-size 65536" in line, compose.name
