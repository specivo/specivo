"""Fixtures shared by the integration tests.

``canary`` is the canary world of the meetings leak suite (``leak_world``), built afresh for each test.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import valkey_memory
from specivo.services import conversation_partitions
from tests.integration.leak_world import MEETINGS_SOURCE, CanaryWorld, prepare
from tests.integration.meeting_world import forget_audit_throttle


@pytest.fixture
def steady_readings(pinned_lookup_cache: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """No reading kept in the process outlives the test before, or expires during this one.

    The leak suites compare two answers to one request. The lists of trackers and statuses and the
    health check's readings are kept for up to a minute: on a slow machine one ran out between the
    two answers, which then differed for a reason that has nothing to do with the hidden item.
    """
    for module in (conversation_partitions, valkey_memory):
        monkeypatch.setattr(module, "_last", None)
        monkeypatch.setattr(module, "_clock", lambda: 0.0)


@pytest.fixture
async def canary(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    steady_readings: None,
) -> CanaryWorld:
    """The canary world: a restricted meeting whose every field carries a canary string, and its readers."""
    await forget_audit_throttle()
    return await MEETINGS_SOURCE.build(client, db_session, prepare(monkeypatch, tmp_path))


@pytest.fixture(autouse=True)
def _replica_visibility_sweep(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Opt in to the replica branch for visibility tests with an uncommitted canary world.

    A second pool cannot see the fixtures' uncommitted data. Bind the read
    session to a savepoint on the test connection, retaining PostgreSQL's
    read-only enforcement. Separate-engine routing is covered independently.
    """
    import os
    from time import monotonic

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from specivo.core import database, replica_stickiness
    from specivo.core.replica_lag import ReplicaLag

    if os.environ.get("SPECIVO_TEST_REPLICA_SWEEP") != "1" or "db_session" not in request.fixturenames:
        yield
        return

    async def unpinned(*_keys: str) -> bool:
        return False

    connection = request.getfixturevalue("_test_connection")
    sessions = async_sessionmaker(
        connection,
        sync_session_class=database.ReplicaSession,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    lag = ReplicaLag(10, state="ok", good_checks=2, valid_until=monotonic() + 600)
    monkeypatch.setattr(database, "_replica", database.Replica(sessions, lag))
    monkeypatch.setattr(database.get_settings(), "database_replica_url", database.get_settings().database_url)
    monkeypatch.setattr(replica_stickiness, "pinned", unpinned)
    yield
    assert lag.status == "ok", "the replica sweep fell back at checkout"
