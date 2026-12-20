"""Resume points and progress of the corpus-wide maintenance jobs (``maintenance_jobs``).

The embedding backfill, the full-text reindex and the full link graph rebuild
page through their tables by id (``WHERE id > :last ORDER BY id LIMIT :batch``)
and commit every batch in a transaction of its own, so none of them holds a
transaction, or ``xmin``, for more than one batch. Each batch moves the job's
cursor with :func:`advance` in the same transaction as its work, so the
cursor never runs ahead of, or behind, what was committed.

Resume rule (:func:`start`): a run of a job and scope continues from the
stored cursor when the previous run of that job and scope did not finish (it
failed, or its worker died while the row still says ``running``) and was
started with the same parameters. A run after a finished one, a run with other
parameters, and a run asked with ``restart`` start from the beginning.

Callers hold the job's run locks (Redis run lock, advisory lock) before they
call :func:`start`, so two runs never advance the same row.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from celery.exceptions import SoftTimeLimitExceeded
from fastapi import Request
from sqlalchemy import and_, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.error_text import describe_error
from specivo.core.task_limits import soft_limit_reached
from specivo.models.maintenance_job import JOB_DONE, JOB_FAILED, JOB_RUNNING, MaintenanceJob
from specivo.models.user import User
from specivo.services.api_key_scope import is_global_admin

logger = logging.getLogger(__name__)

#: Job names.
JOB_EMBEDDING_BACKFILL = "embedding_backfill"
JOB_FTS_REINDEX = "fts_reindex"
JOB_LINK_REBUILD = "link_rebuild"
#: Retiring an embedding model: its vector partitions detached and dropped, then its row deleted.
JOB_MODEL_RETIRE = "embedding_model_retire"

#: Longest error text kept on a failed job.
_ERROR_MAX = 1000


def instance_scope() -> str:
    return "instance"


def project_scope(project_id: int | None) -> str:
    """``project:<id>``, or ``instance`` for no project."""
    return instance_scope() if project_id is None else f"project:{project_id}"


def model_scope(model_id: int) -> str:
    return f"model:{model_id}"


@dataclass
class JobRun:
    """A run in progress: where it stands, mirrored in its ``maintenance_jobs`` row."""

    job: str
    scope: str
    cursor: dict[str, Any] = field(default_factory=dict)
    processed: int = 0
    total: int | None = None
    stats: dict[str, Any] = field(default_factory=dict)
    resumed: bool = False
    task_id: str | None = None


class JobTakenOverError(RuntimeError):
    """The job's row names another run now: this one must stop (its committed batches stay)."""


@dataclass(frozen=True, slots=True)
class Requested:
    """Who asked for a run and the choices beyond ``restart`` (None and False: the instance started it)."""

    by_id: int | None = None
    force: bool | None = None

    def columns(self, *, restart: bool) -> dict[str, Any]:
        """The row's ``requested_by_id`` and ``run_options`` for a run started with *restart*."""
        options: dict[str, Any] = {"restart": restart}
        if self.force is not None:
            options["force"] = self.force
        return {"requested_by_id": self.by_id, "run_options": options}


@dataclass(frozen=True, slots=True)
class RunAsked:
    """A run someone asked for, as its audit row records it."""

    job: str
    scope: str
    task_id: str
    restart: bool
    force: bool | None = None
    project_id: int | None = None


async def audit_request(session: AsyncSession, user: User, asked: RunAsked, request: Request | None = None) -> None:
    """Write the ``maintenance_run_requested`` row of *asked* (after the response, in a request)."""
    from specivo.services.audit_principal import principal_details
    from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

    details: dict[str, Any] = {
        "job": asked.job,
        "scope": asked.scope,
        "task_id": asked.task_id,
        "restart": asked.restart,
    }
    if asked.force is not None:
        details["force"] = asked.force
    await SecurityAuditService().log_event(
        session,
        AuditEvent.MAINTENANCE_RUN_REQUESTED,
        user_id=user.id,
        project_id=asked.project_id,
        details=details | principal_details(user),
        request=request,
    )


async def estimate_rows(session: AsyncSession, table: str) -> int:
    """Rows in *table* by the planner's statistics (``pg_class.reltuples``); a count when it was never analyzed."""
    estimate = await session.scalar(
        text("SELECT reltuples::bigint FROM pg_class WHERE oid = to_regclass(:table)"), {"table": table}
    )
    if estimate is not None and estimate >= 0:
        return int(estimate)
    # Never vacuumed or analyzed: a new, so small, table.
    return int(await session.scalar(text(f"SELECT count(*) FROM {table}")) or 0)  # noqa: S608 - a table name of ours


async def start(
    session: AsyncSession,
    job: str,
    scope: str,
    *,
    params: dict[str, Any] | None = None,
    restart: bool = False,
    task_id: str | None = None,
    total: Callable[[], Awaitable[tuple[int | None, bool]]] | None = None,
    requested: Requested | None = None,
) -> JobRun:
    """Begin a run of *job* over *scope*: resume the unfinished one, or start over (see the module docstring).

    *total* is awaited for ``(rows, is_estimate)`` on a fresh start only; a
    resumed run keeps the total taken when its pass began. *requested* (who
    asked, and the ``force`` choice) is recorded on the row, with *restart*,
    on every start, a resume included. The caller commits.
    """
    params = params or {}
    who = (requested or Requested()).columns(restart=restart)
    row = await session.scalar(
        select(MaintenanceJob)
        .where(MaintenanceJob.job == job, MaintenanceJob.scope == scope)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is not None and _resumes(row, params, restart):
        return await _resume(session, row, task_id, who)

    rows, estimated = await total() if total is not None else (None, False)
    fresh = {
        "state": JOB_RUNNING,
        "params": params,
        "cursor": {},
        "stats": {},
        "processed": 0,
        "total": rows,
        "total_is_estimate": estimated,
        "attempts": 1,
        "task_id": task_id,
        "error": None,
        "started_at": func.now(),
        "last_batch_at": None,
        "finished_at": None,
        **who,
    }
    stmt = pg_insert(MaintenanceJob).values(job=job, scope=scope, **fresh)
    await session.execute(stmt.on_conflict_do_update(index_elements=["job", "scope"], set_=fresh))
    return JobRun(job, scope, total=rows, task_id=task_id)


def _resumes(row: MaintenanceJob, params: dict[str, Any], restart: bool) -> bool:
    """Whether a new run continues *row*: unfinished, same parameters, a batch done, no restart asked."""
    return not restart and row.state != JOB_DONE and row.params == params and bool(row.cursor)


async def _resume(session: AsyncSession, row: MaintenanceJob, task_id: str | None, who: dict[str, Any]) -> JobRun:
    await session.execute(
        update(MaintenanceJob)
        .where(MaintenanceJob.job == row.job, MaintenanceJob.scope == row.scope)
        .values(state=JOB_RUNNING, task_id=task_id, error=None, finished_at=None, attempts=row.attempts + 1, **who)
        .execution_options(synchronize_session=False)
    )
    logger.info("Resuming %s (%s) after %d row(s), at %s", row.job, row.scope, row.processed, row.cursor)
    return JobRun(
        row.job,
        row.scope,
        cursor=dict(row.cursor),
        processed=row.processed,
        total=row.total,
        stats=dict(row.stats),
        resumed=True,
        task_id=task_id,
    )


async def advance(
    session: AsyncSession, run: JobRun, cursor: dict[str, Any], processed: int, stats: dict[str, Any] | None = None
) -> None:
    """Record a batch: the new *cursor* and *processed* more rows; in the batch's own transaction.

    Raises :class:`JobTakenOverError` when the row names another run now (its
    run lock was lost and another run started): the caller's transaction must
    then roll back and the run stop.
    """
    cursor = dict(cursor)
    merged = dict(stats) if stats is not None else run.stats
    result = await session.execute(
        update(MaintenanceJob)
        .where(_owned_by(run))
        .values(cursor=cursor, processed=run.processed + processed, stats=merged, last_batch_at=func.now())
        .execution_options(synchronize_session=False)
    )
    if not getattr(result, "rowcount", 0):
        raise JobTakenOverError(f"{run.job} ({run.scope}) is run by another worker now")
    run.cursor = cursor
    run.processed += processed
    run.stats = merged


async def heartbeat(session: AsyncSession, run: JobRun) -> None:
    """Record that the run is alive (``last_batch_at``) without moving its progress; the caller commits.

    For a job whose tries are spread out (a task retried with a delay), so a
    reader can tell a waiting run from a lost one. Raises
    :class:`JobTakenOverError` when the row names another run now.
    """
    result = await session.execute(
        update(MaintenanceJob)
        .where(_owned_by(run))
        .values(last_batch_at=func.now())
        .execution_options(synchronize_session=False)
    )
    if not getattr(result, "rowcount", 0):
        raise JobTakenOverError(f"{run.job} ({run.scope}) is run by another worker now")


async def finish(session: AsyncSession, run: JobRun) -> None:
    """Mark the run done; the next run of the job and scope starts over. The caller commits."""
    await _set_state(session, run, JOB_DONE, None)


async def fail(session: AsyncSession, run: JobRun, exc: BaseException) -> None:
    """Mark the run failed by *exc*; its cursor stays, so the next run resumes. The caller commits.

    Only the error's name is stored (``describe_error``): admins see the row,
    and a database error's message quotes the statement's parameters. The full
    exception goes to the server log at DEBUG only, for the same reason. Leaves
    the row alone when another run owns it now.
    """
    reason = describe_error(exc)
    logger.error("Maintenance job %s (%s) failed: %s", run.job, run.scope, reason)
    logger.debug("Maintenance job %s (%s) failure", run.job, run.scope, exc_info=exc)
    await _set_state(session, run, JOB_FAILED, reason[:_ERROR_MAX] or "failed")


#: What a runner catches to record its failure: an error, or the cancellation at
#: its task's soft time limit (``specivo.tasks._async.run_async``).
STOPPED = (Exception, asyncio.CancelledError)


async def record_failure(session_or_factory: AsyncSession | Callable[[], Any], run: JobRun, exc: BaseException) -> None:
    """Mark *run* failed by *exc* and commit, shielded from a cancellation; for a runner's ``except STOPPED``.

    Given a session, rolls back the batch in flight in it first; given a
    session factory, writes in a session of its own. A run stopped at its
    task's soft time limit is recorded as failed like an error, with its
    cursor at the last committed batch, so the task's retry resumes there
    instead of finding a 'running' row and giving up. A failure to write is
    logged, not raised: the caller raises *exc* itself.
    """
    if isinstance(exc, asyncio.CancelledError) and soft_limit_reached():
        exc = SoftTimeLimitExceeded()  # what the row should say: the cancel came from the soft time limit

    async def write() -> None:
        if isinstance(session_or_factory, AsyncSession):
            await session_or_factory.rollback()
            await fail(session_or_factory, run, exc)
            await session_or_factory.commit()
            return
        async with session_or_factory() as session:
            await fail(session, run, exc)
            await session.commit()

    try:
        await asyncio.shield(write())
    except Exception:
        logger.warning("Could not record the failure of maintenance job %s (%s)", run.job, run.scope, exc_info=True)


def _owned_by(run: JobRun) -> Any:
    return and_(
        MaintenanceJob.job == run.job,
        MaintenanceJob.scope == run.scope,
        MaintenanceJob.task_id.is_not_distinct_from(run.task_id),
    )


async def _set_state(session: AsyncSession, run: JobRun, state: str, error: str | None) -> None:
    await session.execute(
        update(MaintenanceJob)
        .where(_owned_by(run))
        .values(state=state, error=error, stats=run.stats, finished_at=func.now())
        .execution_options(synchronize_session=False)
    )


async def describe(session: AsyncSession, job: str, scope: str) -> dict[str, Any] | None:
    """The job's row as shown to an admin, or None when it never ran."""
    row = await session.scalar(
        select(MaintenanceJob)
        .where(MaintenanceJob.job == job, MaintenanceJob.scope == scope)
        .execution_options(populate_existing=True)
    )
    return None if row is None else (await _serialized(session, [row]))[0]


async def list_jobs(session: AsyncSession, job: str | None = None) -> list[dict[str, Any]]:
    """Every job row (of *job*), most recently active first."""
    stmt = select(MaintenanceJob)
    if job is not None:
        stmt = stmt.where(MaintenanceJob.job == job)
    stmt = stmt.order_by(
        func.coalesce(MaintenanceJob.last_batch_at, MaintenanceJob.started_at).desc()
    ).execution_options(populate_existing=True)
    return await _serialized(session, list((await session.execute(stmt)).scalars()))


async def _serialized(session: AsyncSession, rows: list[MaintenanceJob]) -> list[dict[str, Any]]:
    """:func:`serialize` of each row, with ``requested_by_login`` (one query for all)."""
    ids = {row.requested_by_id for row in rows if row.requested_by_id is not None}
    logins: dict[int, str] = {}
    if ids:
        logins = {r.id: r.login for r in await session.execute(select(User.id, User.login).where(User.id.in_(ids)))}
    out = []
    for row in rows:
        data = serialize(row)
        data["requested_by_login"] = logins.get(row.requested_by_id) if row.requested_by_id is not None else None
        out.append(data)
    return out


def serialize(row: MaintenanceJob) -> dict[str, Any]:
    """Progress of a run: rows done out of the total, when it started and last moved, its state and error."""
    percent = None
    if row.total:
        percent = min(100.0, round(100.0 * row.processed / row.total, 1))
    if row.state == JOB_DONE:
        percent = 100.0
    return {
        "job": row.job,
        "scope": row.scope,
        "state": row.state,
        "processed": row.processed,
        "total": row.total,
        "total_is_estimate": row.total_is_estimate,
        "percent": percent,
        "attempts": row.attempts,
        "resumable": row.state != JOB_DONE and bool(row.cursor),
        "cursor": row.cursor,
        "params": row.params,
        "task_id": row.task_id,
        "requested_by_id": row.requested_by_id,
        "run_options": row.run_options,
        "stats": row.stats,
        "error": row.error,
        "started_at": _iso(row.started_at),
        "last_batch_at": _iso(row.last_batch_at),
        "finished_at": _iso(row.finished_at),
    }


#: What a job row tells beyond its progress: shown to global admins only (``for_viewer``).
_ADMIN_ONLY_FIELDS = frozenset({"cursor", "params", "task_id", "requested_by_id", "requested_by_login", "run_options"})


def for_viewer(job: dict[str, Any] | None, user: User) -> dict[str, Any] | None:
    """A serialized job as *user* may see it: a viewer who is not a global admin gets the progress only."""
    if job is None or is_global_admin(user):
        return job
    return {key: value for key, value in job.items() if key not in _ADMIN_ONLY_FIELDS}


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None
