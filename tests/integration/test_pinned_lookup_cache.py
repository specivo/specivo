"""The ``pinned_lookup_cache`` fixture keeps statement counts stable when the lookup cache ages.

A worker carries the process-local lookup cache from test to test and it expires after
``TTL_SECONDS``. When that happens between a warm-up and a counted request, the counted
one reads the four lookup tables again. These tests age the cache on purpose, once
without the fixture (to show the problem is real) and once with it.
"""

from __future__ import annotations

import time

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import lookup_cache

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

# Trackers, statuses, priorities and time entry activities.
LOOKUP_TABLE_READS = 4


async def _statements_of_a_read(db: AsyncSession) -> int:
    statements: list[str] = []

    def _record(conn, cursor, statement, *args) -> None:
        if not statement.lstrip().upper().startswith(("SAVEPOINT", "RELEASE SAVEPOINT", "ROLLBACK TO SAVEPOINT")):
            statements.append(statement)

    engine = db.bind.sync_engine  # type: ignore[union-attr]
    event.listen(engine, "before_cursor_execute", _record)
    try:
        await lookup_cache.get_lookups(db)
    finally:
        event.remove(engine, "before_cursor_execute", _record)
    return len(statements)


def _age_the_cache() -> None:
    """Make the cached copy an hour old."""
    lookup_cache._loaded_at = time.monotonic() - 3600.0


async def test_an_aged_cache_reads_the_tables_again_without_the_fixture(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lookup_cache, "TTL_SECONDS", 60.0)
    lookup_cache.invalidate_lookups()
    try:
        assert await _statements_of_a_read(db_session) == LOOKUP_TABLE_READS
        assert await _statements_of_a_read(db_session) == 0
        _age_the_cache()
        assert await _statements_of_a_read(db_session) == LOOKUP_TABLE_READS
    finally:
        lookup_cache.invalidate_lookups()


@pytest.mark.usefixtures("pinned_lookup_cache")
async def test_the_pinned_cache_keeps_the_count_stable_when_it_is_aged(db_session: AsyncSession) -> None:
    assert await _statements_of_a_read(db_session) == LOOKUP_TABLE_READS
    _age_the_cache()
    assert await _statements_of_a_read(db_session) == 0


@pytest.mark.usefixtures("pinned_lookup_cache")
async def test_the_pinned_cache_starts_empty_whatever_an_earlier_test_left(db_session: AsyncSession) -> None:
    assert await _statements_of_a_read(db_session) == LOOKUP_TABLE_READS


async def test_the_fixture_sets_an_infinite_time_to_live_while_it_is_active(pinned_lookup_cache: None) -> None:
    del pinned_lookup_cache
    assert lookup_cache.TTL_SECONDS == float("inf")
