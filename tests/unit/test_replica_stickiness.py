"""Valkey failures must keep reads on the primary."""

import pytest
from redis.exceptions import ConnectionError

from specivo.core import database, replica_stickiness


@pytest.mark.asyncio
async def test_disabled_replica_skips_engine_and_valkey(monkeypatch):
    def unused(*args, **kwargs):
        pytest.fail("replica infrastructure used while disabled")

    monkeypatch.setattr(database.get_settings(), "database_replica_url", "")
    monkeypatch.setattr(database, "_make_engine", unused)
    monkeypatch.setattr(replica_stickiness, "get_redis", unused)
    async with database.replica_lifespan(), database.read_session(None, "caller") as session:
        assert session is None
        assert database.replica_status() is None


@pytest.mark.asyncio
async def test_valkey_failure_pins_reads_and_recent_failed_writes(monkeypatch):
    async def down():
        raise ConnectionError("Valkey unavailable")

    monkeypatch.setattr(replica_stickiness, "_primary_until", 0.0)
    monkeypatch.setattr(replica_stickiness, "get_redis", down)
    assert await replica_stickiness.pinned("caller")
    await replica_stickiness.pin("caller")

    def unexpected():
        pytest.fail("tried Valkey again before the failed write's marker would expire")

    monkeypatch.setattr(replica_stickiness, "get_redis", unexpected)
    assert await replica_stickiness.pinned("caller")
