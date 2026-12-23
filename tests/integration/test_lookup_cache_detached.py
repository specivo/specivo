"""The lookup cache keeps copies in no session, so a rollback where it was loaded cannot spoil it.

A request that reads the lookups and then fails rolls its session back, and a
rollback expires every instance of the session. Had the cache kept those
instances, every later reader in the worker would get a
``DetachedInstanceError`` on the first attribute of a tracker or status until
the copy ran out (a flaky page test under ``-n 2`` showed it).
"""

from __future__ import annotations

import pytest
from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from specivo.core import lookup_cache
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.usefixtures("pinned_lookup_cache"),
]


async def test_the_cache_survives_a_rollback_of_the_session_that_loaded_it(
    db_session: AsyncSession, _test_connection: AsyncConnection
) -> None:
    status = StatusFactory.build(name="LCD New", position=1)
    db_session.add(status)
    await db_session.flush()
    db_session.add_all(
        [
            TrackerFactory.build(name="LCD Bug", default_status_id=status.id),
            PriorityFactory.build(name="LCD Normal", position=1),
        ]
    )
    await db_session.commit()

    # A request's session on the test connection: it reads the lookups, then fails and rolls back.
    await _test_connection.begin_nested()
    request_session = AsyncSession(bind=_test_connection, expire_on_commit=False)
    try:
        loaded = await lookup_cache.get_lookups(request_session)
        await request_session.rollback()
    finally:
        await request_session.close()

    cached = await lookup_cache.get_lookups(db_session)
    assert cached is loaded
    assert "LCD Bug" in [t.name for t in cached.trackers]
    assert "LCD New" in [s.name for s in cached.statuses]
    assert "LCD Normal" in [p.name for p in cached.priorities]
    for row in [*cached.trackers, *cached.statuses, *cached.priorities, *cached.activities]:
        state = inspect(row)
        assert state.detached and not state.expired_attributes, row
