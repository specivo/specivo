"""A failed try keeps its delivery row locked until the failure and its backoff are written.

Real transactions on separate connections (row locks), so ``serial``. A try
that outran its lease must not leave a gap in which the sweeper claims the
row and queues a task that runs before the backoff ends. Everything written
is deleted at the end.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.core.utils import utcnow
from specivo.models.project import Project
from specivo.models.repository import RepositoryDelivery
from specivo.services import repository_delivery_retry as retry
from specivo.services import repository_hooks
from tests.factories.project import ProjectFactory
from tests.fixtures.forge_hooks import make_integration

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]


class _DeadlockError(Exception):
    sqlstate = "40P01"


async def test_a_try_that_outran_its_lease_is_not_claimed_before_its_failure_is_written(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with AsyncSession(db_engine, expire_on_commit=False) as setup:
        project = ProjectFactory.build(key="RDLSE", identifier="rdlse", name="Delivery lease")
        setup.add(project)
        await setup.commit()
        integration = await make_integration(setup, project)
        row = RepositoryDelivery(
            integration_id=integration.id,
            provider="github",
            delivery_id="lease-overrun",
            event="push",
            status="accepted",
            payload={},
        )
        setup.add(row)
        await setup.commit()
    row_id = row.id

    real_start, real_record = retry.start_attempt, retry.record_failure
    claimed_meanwhile: list[tuple[int, int]] = []

    async def _start_long_ago(session, delivery, *, now=None):
        # The try started an hour ago: its lease ran out while the handler ran.
        return await real_start(session, delivery, now=utcnow() - timedelta(hours=1))

    async def _failing_dispatch(*_args, **_kwargs):
        raise OperationalError("UPDATE projects", {}, _DeadlockError("deadlock detected"))

    async def _record_while_the_sweeper_runs(session, delivery_pk, exc, **kwargs):
        # The sweeper runs on its own connection between the undo and the record.
        async with AsyncSession(db_engine) as sweeper:
            claimed_meanwhile.extend(c for c in await retry.claim_due(sweeper) if c[0] == row_id)
            await sweeper.commit()
        return await real_record(session, delivery_pk, exc, **kwargs)

    monkeypatch.setattr(retry, "start_attempt", _start_long_ago)
    monkeypatch.setattr(retry, "record_failure", _record_while_the_sweeper_runs)
    monkeypatch.setattr(repository_hooks, "_dispatch", _failing_dispatch)
    try:
        async with AsyncSession(db_engine, expire_on_commit=False) as work:
            result = await repository_hooks.process_delivery(work, row_id, None)
            await work.commit()
        assert result is not None and (result.status, result.reason) == ("accepted", "temporary_error")
        assert claimed_meanwhile == [], "the sweeper claimed the row before the failure was written"

        async with AsyncSession(db_engine) as check:
            stored = (
                await check.execute(select(RepositoryDelivery).where(RepositoryDelivery.id == row_id))
            ).scalar_one()
        assert (stored.status, stored.reason, stored.attempts) == ("accepted", "temporary_error", 1)
        # The backoff of the first failure (60 s) holds: not due, so the sweeper leaves it alone.
        assert stored.next_attempt_at is not None and stored.next_attempt_at > utcnow() + timedelta(seconds=30)
    finally:
        async with AsyncSession(db_engine) as cleanup:
            await cleanup.execute(delete(Project).where(Project.id == project.id))
            await cleanup.commit()
