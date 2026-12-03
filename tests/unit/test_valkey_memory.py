"""Valkey memory: the warning threshold, the beat task, and the warning it logs."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import patch

import pytest

from specivo.core import valkey_memory
from specivo.core.valkey_memory import (
    ValkeyMemory,
    check_valkey_memory,
    read_valkey_memory,
    recent_valkey_memory,
    warn_threshold,
)

pytestmark = pytest.mark.unit

MIB = 1024 * 1024


class _Redis:
    def __init__(self, info: dict[str, Any]) -> None:
        self._info = info

    async def info(self, section: str) -> dict[str, Any]:
        assert section == "memory"
        return self._info


@pytest.mark.parametrize(
    ("warn_mb", "maxmemory", "expected"),
    [
        (512, 0, 512 * MIB),  # no server limit: the setting
        (512, 100 * MIB, 80 * MIB),  # a server limit lower than the setting: 80% of it
        (10, 100 * MIB, 10 * MIB),  # the setting lower: the setting
        (0, 100 * MIB, 80 * MIB),  # the setting off: only the server limit warns
        (0, 0, 0),  # neither: no warning
    ],
)
def test_the_threshold(warn_mb: int, maxmemory: int, expected: int) -> None:
    assert warn_threshold(warn_mb, maxmemory) == expected


def test_high_only_past_a_threshold() -> None:
    assert ValkeyMemory(used=10 * MIB, maxmemory=0, warn_at=10 * MIB).status == "high"
    assert ValkeyMemory(used=10 * MIB - 1, maxmemory=0, warn_at=10 * MIB).status == "ok"
    assert ValkeyMemory(used=10**12, maxmemory=0, warn_at=0).status == "ok"


async def test_a_reading() -> None:
    memory = await read_valkey_memory(_Redis({"used_memory": 600 * MIB, "maxmemory": 0}), 512)
    assert memory == ValkeyMemory(used=600 * MIB, maxmemory=0, warn_at=512 * MIB)
    assert memory.high


async def test_the_check_warns_past_the_threshold(caplog: pytest.LogCaptureFixture) -> None:
    async def redis() -> _Redis:
        return _Redis({"used_memory": 90 * MIB, "maxmemory": 100 * MIB})

    with patch("specivo.core.redis.get_redis", redis), caplog.at_level(logging.WARNING, "specivo.core.valkey_memory"):
        memory = await check_valkey_memory(512)
    assert memory is not None and memory.high
    assert "Valkey uses 90 MiB of memory, past the warning threshold of 80 MiB (maxmemory: 100 MiB)" in caplog.text


async def test_the_check_is_quiet_below_it_and_never_raises(caplog: pytest.LogCaptureFixture) -> None:
    async def low() -> _Redis:
        return _Redis({"used_memory": MIB, "maxmemory": 0})

    async def down() -> _Redis:
        raise ConnectionError("Valkey is down")

    with caplog.at_level(logging.WARNING, "specivo.core.valkey_memory"):
        with patch("specivo.core.redis.get_redis", low):
            assert (await check_valkey_memory(512)) == ValkeyMemory(used=MIB, maxmemory=0, warn_at=512 * MIB)
        assert "past the warning threshold" not in caplog.text
        with patch("specivo.core.redis.get_redis", down):
            assert await check_valkey_memory(512) is None
    assert "Valkey unavailable" in caplog.text


def test_beat_runs_the_check_every_five_minutes() -> None:
    from specivo.tasks import celery_app
    from specivo.tasks.valkey_memory import CHECK_INTERVAL_SECONDS

    entry = celery_app.conf.beat_schedule["check-valkey-memory"]
    assert entry["task"] == "specivo.tasks.valkey_memory.check_valkey_memory"
    assert entry["schedule"] == CHECK_INTERVAL_SECONDS == 300


def test_the_task_checks_with_the_setting() -> None:
    from specivo.core.config import get_settings
    from specivo.tasks.valkey_memory import check_valkey_memory as task

    seen: list[int] = []

    async def check(warn_mb: int) -> ValkeyMemory:
        seen.append(warn_mb)
        return ValkeyMemory(used=5, maxmemory=0, warn_at=0)

    with patch("specivo.core.valkey_memory.check_valkey_memory", check):
        assert task() == 5
    assert seen == [get_settings().valkey_memory_warn_mb]


async def test_the_health_reading_is_reused_for_a_few_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class Counting(_Redis):
        async def info(self, section: str) -> dict[str, Any]:
            calls.append(section)
            return await super().info(section)

    clock = [100.0]
    monkeypatch.setattr(valkey_memory, "_last", None)
    monkeypatch.setattr(valkey_memory, "_clock", lambda: clock[0])
    redis = Counting({"used_memory": MIB, "maxmemory": 0})
    for _ in range(3):
        await recent_valkey_memory(redis, 512)
    assert len(calls) == 1
    clock[0] += valkey_memory.HEALTH_CACHE_SECONDS
    await recent_valkey_memory(redis, 512)
    assert len(calls) == 2
