"""Vector storage for the embedding models tests register.

A model's partitions are created in the test's own transaction (rolled back
with it), as the seed and the backfill create them. Attaching a partition
locks ``search_chunks``, ``search_sources`` and ``embedding_models`` against
writes until the transaction ends, so two tests doing it at once, each having
written content first, would deadlock. A module that registers models is
marked ``vector_storage``: its tests take one advisory lock before anything
else (``tests/conftest.py``) and queue behind each other; :func:`ensure_storage`
refuses to run without it.

The advisory lock does not queue the other tests: any test that writes content
holds ``search_sources`` (``ROW EXCLUSIVE``) until its own transaction ends, and
some (the leak sweeps) run for longer than the product's 10 s
``LOCK_TIMEOUT``. The ``vector_storage`` tests wait for the tables up to
:data:`TEST_LOCK_TIMEOUT` instead (the lock fixture sets it for the whole test,
so the seed and the backfill wait as long as :func:`ensure_storage`), and such
a neighbour on another xdist worker delays the test rather than failing it.

The lock fixture also takes the tables partition creation locks
(:func:`lock_vector_tables`) right after the advisory lock, before the test
writes anything. Taken later, after the fixtures wrote, two waits could close
a cycle: a test on another worker waiting for a row this test inserted, or one
that wrote the tables in another order (a test's transaction writes them in
any order, unlike the product's short ones), while this test waits for its
table lock. Postgres then aborted one of them with a deadlock error.
"""

from __future__ import annotations

import asyncio
import time

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.search import EmbeddingModel
from specivo.search import vectors

#: The key of the advisory lock the ``vector_storage`` tests take first; the same in every worker.
VECTOR_TESTS_LOCK = 0x5EC7_0823
#: How long a test's partition creation waits for the tables a test on another worker writes to.
TEST_LOCK_TIMEOUT_SECONDS = 300
TEST_LOCK_TIMEOUT = f"{TEST_LOCK_TIMEOUT_SECONDS}s"


#: The tables partition creation locks, in the order the product locks them.
VECTOR_TABLES = tuple(dict.fromkeys(name for table in (vectors.CHUNKS, vectors.ENTITIES) for name in table.locks_first))
#: How long one attempt at :data:`VECTOR_TABLES` waits: below ``deadlock_timeout`` (1 s), so the
#: attempt gives the tables it got back before a writer waiting on them is taken for a deadlock.
_ATTEMPT_TIMEOUT = "500ms"


async def lock_vector_tables(session: AsyncSession) -> None:
    """Take ``SHARE ROW EXCLUSIVE`` on :data:`VECTOR_TABLES` for the rest of the test's transaction.

    ``LOCK TABLE`` takes the tables one after another. Each attempt runs in a
    savepoint with a short lock timeout; a failed one rolls back, which gives
    back the tables it had, and tries again until :data:`TEST_LOCK_TIMEOUT`.

    The test then holds the tables until it ends: anything in it that writes to
    them must go through the test's own connection (patch ``task_session`` or
    ``get_session_factory``), or it waits for this test until the timeout.
    """
    deadline = time.monotonic() + TEST_LOCK_TIMEOUT_SECONDS
    pause = 0.05
    previous = await session.scalar(text("SELECT current_setting('lock_timeout')"))
    while True:
        try:
            async with session.begin_nested():
                await _set_lock_timeout(session, _ATTEMPT_TIMEOUT)
                await session.execute(text(f"LOCK TABLE {', '.join(VECTOR_TABLES)} IN SHARE ROW EXCLUSIVE MODE"))
            break
        except DBAPIError as exc:
            if "lock timeout" not in str(exc) or time.monotonic() > deadline:
                raise
            # Growing pauses: each attempt holds back the other workers' writers while it waits.
            await asyncio.sleep(pause)
            pause = min(pause * 2, 1.0)
    await _set_lock_timeout(session, previous)


async def _set_lock_timeout(session: AsyncSession, value: str) -> None:
    await session.execute(text("SELECT set_config('lock_timeout', :value, true)"), {"value": value})


async def _holds_lock(session: AsyncSession) -> bool:
    return bool(
        await session.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
                " AND granted AND ((classid::bigint << 32) | objid::bigint) = :key)"
            ),
            {"key": VECTOR_TESTS_LOCK},
        )
    )


async def ensure_storage(session: AsyncSession, *models: EmbeddingModel) -> None:
    """Create the vector partitions of *models* in the test's transaction."""
    assert await _holds_lock(session), "mark the test module pytest.mark.vector_storage (see tests/conftest.py)"
    for model in models:
        await vectors.ensure_model_storage(session, model)


async def add_model(session: AsyncSession, **fields: object) -> EmbeddingModel:
    """Register a model with *fields* and create its vector storage."""
    model = EmbeddingModel(**fields)
    session.add(model)
    await session.flush()
    await ensure_storage(session, model)
    return model
