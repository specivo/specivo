"""The last shutdown step: control-message retries are drained before Redis closes."""

from __future__ import annotations

import pytest

import specivo.main as main_module
from specivo.realtime import publisher

pytestmark = [pytest.mark.unit, pytest.mark.asyncio(loop_scope="function")]


async def test_live_events_are_drained_before_redis_closes(monkeypatch):
    order: list[str] = []

    def step(name: str):
        async def run() -> None:
            order.append(name)

        return run

    class Engine:
        dispose = staticmethod(step("engine"))

    monkeypatch.setattr(main_module, "close_relay", step("relay"))
    monkeypatch.setattr(publisher, "drain", step("drain"))
    monkeypatch.setattr(main_module, "close_redis", step("redis"))
    monkeypatch.setattr(main_module, "get_engine", lambda: Engine())
    await main_module._close_shared_clients()
    assert order == ["relay", "drain", "redis", "engine"]
