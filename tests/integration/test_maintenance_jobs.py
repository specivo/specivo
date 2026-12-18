"""The resume points of the maintenance jobs: when a run resumes, when it starts over, and what an admin sees.

Rows are keyed by job and scope; these tests use job names of their own, so
they never meet the rows the real jobs write in other test modules.
"""

from __future__ import annotations

import json

import pytest
from httpx import AsyncClient
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.services import maintenance_jobs as jobs

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_JOB = "mjt_job"


def _total(rows: int, estimate: bool = False):
    async def total() -> tuple[int | None, bool]:
        return rows, estimate

    return total


async def _started(db: AsyncSession, scope: str = "instance", **options) -> jobs.JobRun:
    options.setdefault("total", _total(10))
    run = await jobs.start(db, _JOB, scope, **options)
    await db.commit()
    return run


class TestResume:
    async def test_a_first_run_starts_at_the_beginning(self, db_session):
        run = await _started(db_session)
        assert (run.cursor, run.processed, run.total, run.resumed) == ({}, 0, 10, False)
        row = await jobs.describe(db_session, _JOB, "instance")
        assert row is not None
        assert (row["state"], row["processed"], row["total"], row["percent"], row["attempts"]) == (
            "running",
            0,
            10,
            0.0,
            1,
        )
        assert row["started_at"] and row["last_batch_at"] is None

    async def test_an_unfinished_run_resumes_from_its_cursor(self, db_session):
        run = await _started(db_session, task_id="t1")
        await jobs.advance(db_session, run, {"last_id": 40}, 4, {"embedded": 4})
        await db_session.commit()
        await jobs.fail(db_session, run, RuntimeError("worker lost"))
        await db_session.commit()

        totals_asked: list[int] = []

        async def total() -> tuple[int | None, bool]:
            totals_asked.append(1)
            return 99, True

        again = await _started(db_session, task_id="t2", total=total)
        assert (again.cursor, again.processed, again.total, again.resumed) == ({"last_id": 40}, 4, 10, True)
        assert again.stats == {"embedded": 4}
        assert totals_asked == []  # a resumed pass keeps the total it began with
        row = await jobs.describe(db_session, _JOB, "instance")
        assert row is not None
        assert (row["state"], row["error"], row["attempts"], row["percent"]) == ("running", None, 2, 40.0)
        assert row["last_batch_at"]

    async def test_a_run_whose_worker_died_resumes_too(self, db_session):
        run = await _started(db_session)
        await jobs.advance(db_session, run, {"last_id": 7}, 7)
        await db_session.commit()
        # Nothing marked the row failed: it still says "running".
        again = await _started(db_session)
        assert again.resumed and again.cursor == {"last_id": 7}

    async def test_a_finished_run_is_followed_by_a_fresh_one(self, db_session):
        run = await _started(db_session)
        await jobs.advance(db_session, run, {"last_id": 10}, 10)
        await jobs.finish(db_session, run)
        await db_session.commit()
        row = await jobs.describe(db_session, _JOB, "instance")
        assert row is not None and (row["state"], row["percent"], row["resumable"]) == ("done", 100.0, False)

        again = await _started(db_session, total=_total(12))
        assert (again.cursor, again.processed, again.total, again.resumed) == ({}, 0, 12, False)

    async def test_restart_starts_over(self, db_session):
        run = await _started(db_session)
        await jobs.advance(db_session, run, {"last_id": 5}, 5)
        await db_session.commit()
        again = await _started(db_session, restart=True, total=_total(20))
        assert (again.cursor, again.processed, again.total, again.resumed) == ({}, 0, 20, False)
        row = await jobs.describe(db_session, _JOB, "instance")
        assert row is not None and (row["processed"], row["attempts"], row["last_batch_at"]) == (0, 1, None)

    async def test_other_parameters_start_over(self, db_session):
        run = await _started(db_session, params={"reembed": False})
        await jobs.advance(db_session, run, {"last_id": 5}, 5)
        await db_session.commit()
        again = await _started(db_session, params={"reembed": True})
        assert not again.resumed and again.cursor == {}

    async def test_scopes_are_kept_apart(self, db_session):
        run = await _started(db_session, scope=jobs.project_scope(41))
        await jobs.advance(db_session, run, {"last_id": 3}, 3)
        await db_session.commit()
        other = await _started(db_session, scope=jobs.project_scope(42))
        assert not other.resumed
        assert jobs.project_scope(None) == "instance" and jobs.model_scope(3) == "model:3"


class TestOwnership:
    async def test_a_run_whose_row_was_taken_over_cannot_advance(self, db_session):
        old = await _started(db_session, task_id="old")
        await jobs.advance(db_session, old, {"last_id": 1}, 1)
        await db_session.commit()
        new = await _started(db_session, task_id="new")
        assert new.resumed

        with pytest.raises(jobs.JobTakenOverError):
            await jobs.advance(db_session, old, {"last_id": 2}, 1)
        await db_session.rollback()
        # Nor can it mark the row failed under the new run.
        await jobs.fail(db_session, old, RuntimeError("stale"))
        await db_session.commit()
        row = await jobs.describe(db_session, _JOB, "instance")
        assert row is not None and (row["state"], row["error"], row["cursor"]) == ("running", None, {"last_id": 1})


async def test_estimate_rows_reads_the_planner_or_counts(db_session):
    assert await jobs.estimate_rows(db_session, "maintenance_jobs") >= 0


async def test_admin_lists_the_jobs(admin_client: AsyncClient, auth_client: AsyncClient, db_session):
    run = await _started(db_session, total=_total(4, estimate=True))
    await jobs.advance(db_session, run, {"last_id": 2}, 2)
    await db_session.commit()

    resp = await admin_client.get("/api/v1/admin/maintenance-jobs/", params={"job": _JOB})
    assert resp.status_code == 200, resp.text
    [row] = resp.json()
    assert (row["job"], row["scope"], row["state"], row["processed"], row["total"]) == (
        _JOB,
        "instance",
        "running",
        2,
        4,
    )
    assert row["total_is_estimate"] is True and row["percent"] == 50.0 and row["resumable"] is True

    assert (await auth_client.get("/api/v1/admin/maintenance-jobs/")).status_code == 403


class TestStoredErrors:
    """A failed run stores the error's name only: messages can quote row content or connection details."""

    async def test_a_database_error_is_stored_without_its_message_or_parameters(self, db_session):
        run = await _started(db_session, task_id="t1")
        await db_session.commit()
        driver = Exception("duplicate key: password=hunter2-secret host=db.internal")
        error = DBAPIError("INSERT INTO t (v) VALUES ($1)", ("hunter2-secret",), driver)
        await jobs.fail(db_session, run, error)
        await db_session.commit()

        row = await jobs.describe(db_session, _JOB, "instance")
        assert row is not None and row["state"] == "failed"
        assert row["error"].startswith("DBAPIError")
        assert "hunter2" not in json.dumps(row) and "db.internal" not in json.dumps(row)

    async def test_any_other_error_is_stored_by_name(self, db_session):
        run = await _started(db_session, task_id="t1")
        await db_session.commit()
        await jobs.fail(db_session, run, ValueError("token=hunter2-secret"))
        await db_session.commit()
        row = await jobs.describe(db_session, _JOB, "instance")
        assert row is not None and row["error"] == "ValueError"
