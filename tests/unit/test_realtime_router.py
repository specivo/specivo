"""Handshake origin rule and runtime construction of the realtime route (no database)."""

from __future__ import annotations

import asyncio

import pytest

from specivo.realtime import router as router_module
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


def test_a_broker_reconnect_reaches_the_runtime():
    runtime = create_runtime()
    assert runtime.broker is not None
    assert runtime.broker.on_reconnect == runtime.on_broker_reconnect


@pytest.mark.asyncio(loop_scope="function")
async def test_reconnect_resyncs_and_rechecks_sessions(monkeypatch, caplog):
    runtime = create_runtime(with_broker=False)
    calls: list[str] = []
    monkeypatch.setattr(runtime.hub, "resync_all", lambda: calls.append("resync"))

    async def failing_recheck() -> tuple[int, bool]:
        calls.append("recheck")
        raise RuntimeError("boom")

    monkeypatch.setattr(runtime, "_check_sessions", failing_recheck)
    runtime.on_broker_reconnect()
    assert calls == ["resync"]  # the re-check runs as a task, after the callback returns
    assert runtime._reconnect_check is not None
    await runtime._reconnect_check
    assert calls == ["resync", "recheck"]
    assert "after a broker reconnect failed" in caplog.text


@pytest.mark.asyncio(loop_scope="function")
async def test_reconnects_during_a_recheck_run_it_once_more(monkeypatch):
    runtime = create_runtime(with_broker=False)
    monkeypatch.setattr(runtime.hub, "resync_all", lambda: None)
    started = asyncio.Event()
    release = asyncio.Event()
    runs = 0

    async def slow_recheck() -> tuple[int, bool]:
        nonlocal runs
        runs += 1
        started.set()
        await release.wait()
        return 0

    monkeypatch.setattr(runtime, "_check_sessions", slow_recheck)
    runtime.on_broker_reconnect()
    first = runtime._reconnect_check
    await started.wait()
    runtime.on_broker_reconnect()
    runtime.on_broker_reconnect()
    assert runtime._reconnect_check is first  # no second task
    release.set()
    assert first is not None
    await first
    assert runs == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_stop_cancels_a_reconnect_recheck(monkeypatch):
    runtime = create_runtime(with_broker=False)
    monkeypatch.setattr(runtime.hub, "resync_all", lambda: None)

    async def endless() -> tuple[int, bool]:
        await asyncio.Event().wait()
        return 0

    monkeypatch.setattr(runtime, "_check_sessions", endless)
    runtime.on_broker_reconnect()
    task = runtime._reconnect_check
    await asyncio.sleep(0)
    await runtime.stop()
    assert task is not None and task.cancelled()
    assert runtime._reconnect_check is None


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(("skipped", "runs"), [([False], 1), ([True, True, False], 3), ([True] * 6 + [False], 7)])
async def test_a_reconnect_recheck_without_the_database_runs_again_until_it_reaches_it(monkeypatch, skipped, runs):
    runtime = create_runtime(with_broker=False)
    monkeypatch.setattr(runtime.hub, "resync_all", lambda: None)
    monkeypatch.setattr(router_module, "RECONNECT_RECHECK_RETRY_SECONDS", (0.0, 0.0, 0.0))
    monkeypatch.setattr(router_module, "RECONNECT_RECHECK_LATER_SECONDS", 0.0)
    answers = iter(skipped)
    calls = 0

    async def check() -> tuple[int, bool]:
        nonlocal calls
        calls += 1
        return 0, next(answers)

    monkeypatch.setattr(runtime, "_check_sessions", check)
    runtime.on_broker_reconnect()
    assert runtime._reconnect_check is not None
    await runtime._reconnect_check
    assert calls == runs


@pytest.mark.asyncio(loop_scope="function")
async def test_a_reconnect_during_the_retry_wait_runs_the_recheck_at_once(monkeypatch):
    runtime = create_runtime(with_broker=False)
    monkeypatch.setattr(runtime.hub, "resync_all", lambda: None)
    monkeypatch.setattr(router_module, "RECONNECT_RECHECK_RETRY_SECONDS", (3600.0,))
    answers = iter([True, False])
    calls = 0
    checked = asyncio.Event()

    async def check() -> tuple[int, bool]:
        nonlocal calls
        calls += 1
        checked.set()
        return 0, next(answers)

    monkeypatch.setattr(runtime, "_check_sessions", check)
    runtime.on_broker_reconnect()
    await checked.wait()  # the first one could not reach the database: now waiting an hour
    runtime.on_broker_reconnect()
    task = runtime._reconnect_check
    assert task is not None
    await asyncio.wait_for(task, timeout=5)
    assert calls == 2


def test_recheck_sessions_returns_the_count(monkeypatch):
    runtime = create_runtime(with_broker=False)

    async def check() -> tuple[int, bool]:
        return 3, True

    monkeypatch.setattr(runtime, "_check_sessions", check)
    assert asyncio.run(runtime.recheck_sessions()) == 3
