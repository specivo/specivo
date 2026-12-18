"""A maintenance job stopped at its task's soft time limit is recorded as failed at its last batch and resumes.

Two ways a run stops (``specivo.tasks._async.run_async``): it sees the soft
limit's flag at the start of its next batch and raises ``SoftTimeLimitExceeded``,
the batch before it committed; or it is cancelled in the middle of a batch,
which rolls back. Either way the row must say 'failed' with the cursor at the
last committed batch, so the task's retry resumes there (a row left 'running'
makes the retry give up).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from typing import Any

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from specivo.core import task_limits
from specivo.models.maintenance_job import MaintenanceJob
from specivo.services import entity_link_digest as link_digest
from specivo.services import link_graph_admin_service as admin
from specivo.services import maintenance_jobs as jobs
from specivo.services.search_reindex_service import reindex_fts
from tests.integration.link_graph_helpers import World, build_world, issue

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_ADVANCE = jobs.advance


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "SLR")


@pytest.fixture(autouse=True)
def flag_cleared() -> Any:
    task_limits.reset_soft_limit()
    yield
    task_limits.reset_soft_limit()


async def _issues(db: AsyncSession, world: World) -> list[int]:
    """Three issue ids (ids, not objects: a run's rollback expires the test session's objects)."""
    return [(await issue(db, world, world.home, f"Pump station {n}", "Check the valves.")).id for n in range(3)]


async def _job(db: AsyncSession, job: str, project_id: int) -> dict:
    row = await jobs.describe(db, job, f"project:{project_id}")
    assert row is not None
    return row


def _stall_on_second_advance(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """The second batch stalls after its rows are written, before its cursor; the event says it is there.

    It waits outside the database: a cancel in the middle of a statement makes
    SQLAlchemy drop the connection, which the test's rolled-back outer
    transaction cannot recover from (a run's own session can, see
    ``test_record_failure_after_a_cancel_in_a_statement``).
    """
    in_flight = asyncio.Event()
    calls: list[int] = []

    async def advance(session: AsyncSession, run: jobs.JobRun, *args: Any, **kwargs: Any) -> None:
        calls.append(1)
        if len(calls) == 2:
            in_flight.set()
            await asyncio.sleep(30)
        await _ADVANCE(session, run, *args, **kwargs)

    monkeypatch.setattr(jobs, "advance", advance)
    return in_flight


async def _cancel_when(in_flight: asyncio.Event, task: asyncio.Task) -> None:
    await asyncio.wait_for(in_flight.wait(), 10)
    task_limits.mark_soft_limit_reached()  # as run_async does when the signal comes, before the cancel
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    task_limits.reset_soft_limit()  # the retry is a new task


class TestReindex:
    async def test_the_flag_stops_it_before_the_next_batch_and_keeps_the_last(self, db_session, world):
        first, second, third = await _issues(db_session, world)
        home = world.home.id
        reports: list[int] = []

        def progress(counts: dict[str, int]) -> None:
            reports.append(counts["issues"])
            task_limits.mark_soft_limit_reached()  # the signal comes while the first batch is reported

        with pytest.raises(SoftTimeLimitExceeded):
            await reindex_fts(db_session, project_id=home, batch_size=1, progress_cb=progress)

        assert reports == [1]
        job = await _job(db_session, jobs.JOB_FTS_REINDEX, home)
        # The batch in hand was finished and kept: the cursor is past it.
        assert (job["state"], job["processed"], job["cursor"]) == (
            "failed",
            1,
            {"target": "issues", "last_id": first},
        )
        assert job["error"] == "SoftTimeLimitExceeded"

        task_limits.reset_soft_limit()  # the retry is a new task
        seen: list[int] = []
        counts = await reindex_fts(
            db_session, project_id=home, batch_size=1, progress_cb=lambda c: seen.append(c["issues"])
        )
        assert seen[:2] == [2, 3]  # the first issue is not done again
        assert counts["issues"] == 3
        job = await _job(db_session, jobs.JOB_FTS_REINDEX, home)
        assert (job["state"], job["attempts"]) == ("done", 2)
        assert second < third

    async def test_a_cancel_mid_batch_leaves_it_failed_at_the_last_cursor(self, db_session, world, monkeypatch):
        first, _second, _third = await _issues(db_session, world)
        home = world.home.id
        in_flight = _stall_on_second_advance(monkeypatch)

        task = asyncio.create_task(reindex_fts(db_session, project_id=home, batch_size=1))
        await _cancel_when(in_flight, task)

        job = await _job(db_session, jobs.JOB_FTS_REINDEX, home)
        assert (job["state"], job["processed"], job["cursor"]) == (
            "failed",
            1,
            {"target": "issues", "last_id": first},
        )
        assert job["error"] == "SoftTimeLimitExceeded"

        monkeypatch.setattr(jobs, "advance", _ADVANCE)
        seen: list[int] = []
        counts = await reindex_fts(
            db_session, project_id=home, batch_size=1, progress_cb=lambda c: seen.append(c["issues"])
        )
        assert seen[0] == 2 and counts["issues"] == 3
        job = await _job(db_session, jobs.JOB_FTS_REINDEX, home)
        assert (job["state"], job["attempts"]) == ("done", 2)


class TestLinkRebuild:
    @pytest.fixture(autouse=True)
    def one_source_a_batch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(link_digest, "STALE_MARGIN", timedelta(0))
        monkeypatch.setattr(admin, "LINK_SCAN_PAGE", 1)

    @staticmethod
    def _factory(db: AsyncSession) -> async_sessionmaker[AsyncSession]:
        return async_sessionmaker(bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint")

    async def test_the_flag_stops_it_before_the_next_batch_and_keeps_the_last(self, db_session, world):
        first, _second, _third = await _issues(db_session, world)
        home = world.home.id
        factory = self._factory(db_session)

        async def progress(_processed: int, _total: int) -> None:
            task_limits.mark_soft_limit_reached()

        with pytest.raises(SoftTimeLimitExceeded):
            await admin.run_full_rebuild(factory, home, progress=progress)

        job = await _job(db_session, jobs.JOB_LINK_REBUILD, home)
        assert (job["state"], job["processed"], job["cursor"]) == ("failed", 1, {"phase": "issue", "last_id": first})
        assert job["resumable"]

        task_limits.reset_soft_limit()
        summary = await admin.run_full_rebuild(factory, home)
        assert (summary["sources"], summary["resumed"]) == (3, True)
        job = await _job(db_session, jobs.JOB_LINK_REBUILD, home)
        assert (job["state"], job["attempts"]) == ("done", 2)

    async def test_a_cancel_mid_batch_leaves_it_failed_at_the_last_cursor(self, db_session, world, monkeypatch):
        first, _second, _third = await _issues(db_session, world)
        home = world.home.id
        factory = self._factory(db_session)
        in_flight = _stall_on_second_advance(monkeypatch)

        task = asyncio.create_task(admin.run_full_rebuild(factory, home))
        await _cancel_when(in_flight, task)

        job = await _job(db_session, jobs.JOB_LINK_REBUILD, home)
        assert (job["state"], job["processed"], job["cursor"]) == ("failed", 1, {"phase": "issue", "last_id": first})

        monkeypatch.setattr(jobs, "advance", _ADVANCE)
        summary = await admin.run_full_rebuild(factory, home)
        assert (summary["sources"], summary["resumed"]) == (3, True)


async def test_record_failure_after_a_cancel_in_a_statement(db_engine: AsyncEngine) -> None:
    """Cancelled in the middle of a statement, a run's own session still records the failure (on a new connection)."""
    scope = f"test:{uuid.uuid4().hex}"
    async with AsyncSession(db_engine, expire_on_commit=False) as session:
        run = await jobs.start(session, jobs.JOB_FTS_REINDEX, scope)
        await session.commit()

        async def batch() -> None:
            try:
                await session.execute(text("SELECT pg_sleep(30)"))
            except jobs.STOPPED as exc:
                await jobs.record_failure(session, run, exc)
                raise

        task = asyncio.create_task(batch())
        await asyncio.sleep(0.5)  # the statement has reached the server
        task_limits.mark_soft_limit_reached()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    try:
        async with AsyncSession(db_engine) as session:
            row = await jobs.describe(session, jobs.JOB_FTS_REINDEX, scope)
            assert row is not None
            assert (row["state"], row["error"]) == ("failed", "SoftTimeLimitExceeded")
    finally:
        async with AsyncSession(db_engine) as session:
            await session.execute(delete(MaintenanceJob).where(MaintenanceJob.scope == scope))
            await session.commit()
