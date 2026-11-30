"""The broker's reconnect loop with a fake Redis: resync after any failure, retries, and the backoff."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from specivo.realtime import broker as broker_module
from specivo.realtime.broker import Broker

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.unit]


class FakePubSub:
    def __init__(self, *, fail_subscribe: bool = False, drop_after_subscribe: bool = False) -> None:
        self.fail_subscribe = fail_subscribe
        self.drop_after_subscribe = drop_after_subscribe

    async def subscribe(self, channel: str) -> None:
        if self.fail_subscribe:
            raise ConnectionError("refused")

    async def get_message(self, **kwargs: Any) -> None:
        if self.drop_after_subscribe:
            raise ConnectionError("connection reset")
        await asyncio.sleep(0.01)

    async def aclose(self) -> None:
        pass


class FakeClient:
    async def aclose(self) -> None:
        pass


class ScriptedBroker(Broker):
    """``_open`` follows a script: "raise" (client creation fails), "refuse", "drop" or "ok"."""

    def __init__(self, script: list[str], **kwargs: Any) -> None:
        self.resyncs = 0
        super().__init__(lambda _m: None, self._resync, redis_url="redis://unused", **kwargs)
        self.script = list(script)
        self.opened = 0

    def _resync(self) -> None:
        self.resyncs += 1

    def _open(self) -> tuple[Any, Any]:
        self.opened += 1
        step = self.script.pop(0) if self.script else "ok"
        if step == "raise":
            raise ValueError("bad URL")
        return FakeClient(), FakePubSub(fail_subscribe=step == "refuse", drop_after_subscribe=step == "drop")


@pytest.fixture
def waits(monkeypatch):
    """Record each backoff ceiling and do not actually wait."""
    recorded: list[float] = []

    def uniform(low: float, high: float) -> float:
        recorded.append(high)
        return 0.0

    monkeypatch.setattr(broker_module.random, "uniform", uniform)
    return recorded


async def run_until(broker: Broker, condition) -> None:
    await broker.start()
    try:
        for _ in range(500):
            if condition():
                return
            await asyncio.sleep(0.005)
        raise AssertionError("condition not met in time")
    finally:
        await broker.stop()


async def test_clean_first_connect_sends_no_resync(waits):
    broker = ScriptedBroker(["ok"])
    await run_until(broker, broker.connected.is_set)
    assert broker.resyncs == 0
    assert broker.reconnects == 0


async def test_first_connect_after_failures_sends_resync(waits):
    broker = ScriptedBroker(["refuse", "refuse", "ok"])
    await run_until(broker, broker.connected.is_set)
    assert broker.resyncs == 1
    assert broker.reconnects == 1


async def test_failure_while_creating_the_client_is_retried(waits):
    broker = ScriptedBroker(["raise", "ok"])
    await run_until(broker, broker.connected.is_set)
    assert broker.opened == 2
    assert broker.resyncs == 1


async def test_flapping_connection_keeps_backing_off(waits):
    broker = ScriptedBroker(["drop"] * 5, backoff_initial=0.5, backoff_max=4.0, stable_seconds=60)
    await run_until(broker, lambda: broker.opened >= 6 and broker.connected.is_set())
    assert waits == [0.5, 1.0, 2.0, 4.0, 4.0]
    assert broker.resyncs == 5


async def test_stable_connection_resets_the_backoff(waits):
    broker = ScriptedBroker(["refuse", "refuse", "drop", "drop"], backoff_initial=0.5, stable_seconds=0)
    await run_until(broker, lambda: broker.opened >= 5 and broker.connected.is_set())
    # Two refusals grow the delay; each connection that came up (stable at once here) starts it over.
    assert waits == [0.5, 1.0, 0.5, 0.5]
