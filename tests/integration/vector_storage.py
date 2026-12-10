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
``LOCK_TIMEOUT``. :func:`ensure_storage` waits for the tables up to
:data:`TEST_LOCK_TIMEOUT` instead, so such a neighbour on another xdist worker
delays the test rather than failing its setup.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import vector_partitions
from specivo.models.search import EmbeddingModel
from specivo.search import vectors

#: The key of the advisory lock the ``vector_storage`` tests take first; the same in every worker.
VECTOR_TESTS_LOCK = 0x5EC7_0823
#: How long a test's partition creation waits for the tables a test on another worker writes to.
TEST_LOCK_TIMEOUT = "300s"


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
    product_timeout = vector_partitions.LOCK_TIMEOUT
    vector_partitions.LOCK_TIMEOUT = TEST_LOCK_TIMEOUT
    try:
        for model in models:
            await vectors.ensure_model_storage(session, model)
    finally:
        vector_partitions.LOCK_TIMEOUT = product_timeout


async def add_model(session: AsyncSession, **fields: object) -> EmbeddingModel:
    """Register a model with *fields* and create its vector storage."""
    model = EmbeddingModel(**fields)
    session.add(model)
    await session.flush()
    await ensure_storage(session, model)
    return model
