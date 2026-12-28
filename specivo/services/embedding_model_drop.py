"""Dropping an embedding model: its vectors dropped without holding up search, then its row deleted.

A model being built (to abandon it) or a retired one can be dropped; the
active model cannot. An administrator's ``DELETE /admin/embedding-models/{id}/``
(or the ``embedding_models drop`` command, or the daily task once a retired
model's grace period is over) only records the drop (:func:`request_drop`: a
``maintenance_jobs`` row, job ``embedding_model_drop``, scope ``model:<id>``,
and an ``embedding_model_drop_requested`` audit row) and queues the
``drop_embedding_model`` task. The task (:func:`run`):

1. takes the model's backfill advisory lock, so no backfill writes to the
   partitions meanwhile (a backfill holding it makes the task try later), and
   marks the job alive (``last_batch_at``);
2. stops when the model is the default (the active one);
3. detaches each vector partition of the model concurrently and drops it
   (:func:`specivo.search.vectors.drop_model_storage_concurrently`): the
   parents are never locked against searches. A lock that stays busy raises
   :class:`VectorStorageBusyError` and the task retries with a growing delay
   (:func:`retry_delay`); an interrupted detach is finished by the next try;
   The vectors of conversation chunks share partitions with other models':
   their index is dropped and the rows deleted, a partition at a time;
4. deletes the model's row, marks the job done and audits the outcome
   (``embedding_model_dropped``, or ``embedding_model_drop_failed`` after
   the last try). The row is re-read ``FOR UPDATE`` first: a model made the
   default meanwhile (only by hand: activation refuses a model being dropped) keeps its row, gets empty storage back,
   and the job fails with ``embedding_model_made_default`` (it needs a
   backfill). Holding the row for the whole drop is not possible: dropping
   a partition locks the tables its foreign keys point at against row locks.

While the job is running, or failed, the model is "dropping": a backfill of
it is refused, the seed leaves it alone, and :func:`status` says how far it
got. A failed drop is started again by another ``DELETE``; so is a running
one whose task was lost (:func:`is_stale`).
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.conversations import api as conversations
from specivo.core.exceptions import AppError
from specivo.core.lock_namespaces import LockNamespace
from specivo.core.locks import try_advisory_lock
from specivo.models.maintenance_job import JOB_DONE, JOB_RUNNING
from specivo.models.search import EmbeddingModel
from specivo.models.user import User
from specivo.search import vectors
from specivo.services import embedding_model_runs
from specivo.services import maintenance_jobs as jobs
from specivo.services.audit_principal import principal_details
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

logger = logging.getLogger(__name__)

JOB = jobs.JOB_MODEL_DROP
#: The steps of a drop, shown as its progress: one per vector table, then the model's row.
STEPS = len(vectors.PARTITIONED_TABLES) + 1

#: Tries of a drop after the first, and the delay before the first retry (doubled each time, up to the
#: ceiling): about three and a half hours in all, long enough for a backfill of the model to finish. The
#: ceiling stays well under the broker's visibility timeout (an hour), which would deliver a waiting
#: retry a second time.
MAX_RETRIES = 12
FIRST_RETRY_SECONDS = 30
MAX_RETRY_SECONDS = 1800
#: A running drop whose job has not moved for this long, with no live task, lost its task: the longest
#: wait between two tries, and a margin for a busy queue.
STALE_AFTER = timedelta(seconds=MAX_RETRY_SECONDS + 900)
#: Celery states of a task that is queued, waiting for a retry, or running (tasks are not tracked as
#: STARTED), or unknown: the same as a lost one, so only the job's age tells them apart.
_UNFINISHED_TASK_STATES = frozenset({"PENDING", "RETRY"})

#: Why a drop was asked: by an administrator (or the command line), or by the daily task after the grace period.
REASON_REQUESTED = "requested"
REASON_GRACE_PERIOD = "grace_period"

_audit = SecurityAuditService()


def retry_delay(retries: int) -> int:
    """Seconds before the retry that follows *retries* earlier retries."""
    return int(min(FIRST_RETRY_SECONDS * 2**retries, MAX_RETRY_SECONDS))


def refuse_active(model: EmbeddingModel) -> None:
    """Raise 409 for the default (active) model: search and suggested links read it."""
    if model.is_default:
        raise AppError(
            code="embedding_model_is_default",
            message=f"Embedding model {model.name} is the active model; activate another model first",
            status_code=409,
        )


async def status(session: AsyncSession, model_id: int) -> dict[str, Any] | None:
    """The drop job of *model_id* as shown to an administrator, or None when none was asked."""
    return await jobs.describe(session, JOB, jobs.model_scope(model_id))


def is_stale(job: dict[str, Any] | None, task_state: str, now: datetime | None = None) -> bool:
    """Whether the running drop *job* lost its task (a worker killed, the queue flushed).

    Its task is unfinished or unknown to Celery (*task_state*), and the job
    has not moved for longer than :data:`STALE_AFTER`: every try marks it
    alive, and tries are at most ``MAX_RETRY_SECONDS`` apart.
    """
    if job is None or job["state"] != JOB_RUNNING or task_state not in _UNFINISHED_TASK_STATES:
        return False
    moved = job["last_batch_at"] or job["started_at"]
    if moved is None:
        return False
    return (now or datetime.now(UTC)) - datetime.fromisoformat(moved) > STALE_AFTER


async def is_dropping(session: AsyncSession, model_id: int) -> bool:
    """Whether a drop of *model_id* was asked and has not finished (running, or failed)."""
    job = await status(session, model_id)
    return job is not None and job["state"] != JOB_DONE


async def dropping_ids(session: AsyncSession) -> set[int]:
    """The models whose drop was asked and has not finished."""
    return {
        int(job["scope"].removeprefix("model:"))
        for job in await jobs.list_jobs(session, JOB)
        if job["state"] != JOB_DONE and job["scope"].startswith("model:")
    }


async def start(session: AsyncSession, model: EmbeddingModel, task_id: str, *, requested_by: int | None = None) -> None:
    """Record the drop of *model* as running under *task_id* (the active model is refused); the caller commits."""
    refuse_active(model)

    async def total() -> tuple[int, bool]:
        return STEPS, False

    params = {"requested_by": requested_by}
    await jobs.start(
        session, JOB, jobs.model_scope(model.id), params=params, restart=True, task_id=task_id, total=total
    )


async def request(
    session: AsyncSession,
    model: EmbeddingModel,
    actor: User | None,
    task_id: str,
    *,
    restarted: bool = False,
    reason: str = REASON_REQUESTED,
) -> None:
    """Record the drop of *model* asked by *actor*, to run under *task_id*, and audit it; the caller commits.

    The active model is refused. *restarted*: a failed or lost drop of it is
    started again. *actor* None: the command line (``reason`` requested) or the
    instance itself (``reason`` grace_period).
    """
    await start(session, model, task_id, requested_by=actor.id if actor is not None else None)
    details = {
        "model_id": model.id,
        "model_name": model.name,
        "task_id": task_id,
        "restarted": restarted,
        "reason": reason,
    }
    if actor is not None:
        who = principal_details(actor)
    else:
        who = {"autonomous": True} if reason == REASON_GRACE_PERIOD else {"cli": True}
    await _audit.log_event(
        session,
        AuditEvent.EMBEDDING_MODEL_DROP_REQUESTED,
        user_id=actor.id if actor is not None else None,
        resource_type="embedding_model",
        resource_id=model.id,
        details=details | who,
    )


async def drop_status(session: AsyncSession, model_id: int) -> dict[str, Any]:
    """Whether the model still exists, whether its drop task is running, and the drop job's progress.

    ``stale``: the job says running but its task is gone (another request starts it anew).
    """
    from specivo.core.locks import FINISHED_TASK_STATES

    job = await status(session, model_id)
    task_id = job["task_id"] if job else None
    state = embedding_model_runs.task_state(task_id) if task_id else "IDLE"
    stale = is_stale(job, state)
    exists = await session.scalar(select(EmbeddingModel.id).where(EmbeddingModel.id == model_id)) is not None
    running = job is not None and job["state"] == JOB_RUNNING and state not in FINISHED_TASK_STATES and not stale
    return {
        "model_id": model_id,
        "exists": exists,
        "task_id": task_id,
        "state": state,
        "running": running,
        "stale": stale,
        "job": job,
    }


async def request_drop(
    session: AsyncSession, model: EmbeddingModel, actor: User | None, *, reason: str = REASON_REQUESTED
) -> dict[str, Any]:
    """Record and queue the drop of *model*; its :func:`drop_status`. Commits.

    Refused with 409 for the active model and while a backfill of it runs.
    Asked again while a drop runs, it answers with that drop's status; after a
    failed one, or a running one whose task was lost, it starts it again. 503
    ``queue_unavailable`` when the task cannot be queued (the job is marked failed).
    """
    from specivo.tasks.vector_storage import drop_embedding_model

    # Queued behind an activation or a rebuild of the same row (they lock it too), then judged on what they committed.
    model = await embedding_model_runs.get_model(session, model.id, for_update=True)
    await session.refresh(model)
    refuse_active(model)
    if (await embedding_model_runs.backfill_status(session, model.id))["running"]:
        raise AppError(
            code="embedding_backfill_running",
            message=f"A backfill of embedding model {model.name} is running; drop it once that is done.",
            status_code=409,
        )
    current = await drop_status(session, model.id)
    if current["running"]:
        return current
    task_id = str(uuid.uuid4())
    restarted = current["job"] is not None and current["job"]["state"] != JOB_DONE
    await request(session, model, actor, task_id, restarted=restarted, reason=reason)
    await session.commit()
    try:
        drop_embedding_model.apply_async(args=[model.id], task_id=task_id)
    except Exception as exc:
        await fail_request(session, model.id, task_id, exc)
        await session.commit()
        raise AppError(
            code="queue_unavailable",
            message="Cannot drop the model right now: the task queue is unavailable.",
            status_code=503,
        ) from exc
    return await drop_status(session, model.id)


async def run(engine: AsyncEngine, model_id: int, task_id: str | None) -> bool:
    """Drop *model_id* (see the module docstring); False when there was nothing left to do or it was refused.

    Raises :class:`VectorStorageBusyError` when a backfill of the model runs
    or a table lock stayed busy: the task tries again later, and the next try
    picks up where this one stopped. Raises :class:`JobTakenOverError` when a
    newer drop of the model took the job over.
    """
    run_ = jobs.JobRun(JOB, jobs.model_scope(model_id), total=STEPS, task_id=task_id)
    async with try_advisory_lock(engine, int(LockNamespace.EMBEDDING_BACKFILL), model_id) as acquired:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            await jobs.heartbeat(session, run_)
            await session.commit()
            if not acquired:
                raise vectors.VectorStorageBusyError(f"a backfill of embedding model {model_id} is running")
            if await session.scalar(select(EmbeddingModel.is_default).where(EmbeddingModel.id == model_id)):
                return await _refuse(session, run_, model_id, "embedding_model_is_default")
            await session.commit()
            dropped = await vectors.drop_model_storage_concurrently(engine, model_id)
            if await conversations.forget_embedding_model(session, model_id):
                dropped.append(conversations.EMBEDDINGS_TABLE)
            # Re-read under a row lock, in the transaction that deletes the row: the row cannot become
            # the default between this check and the delete.
            model = await session.scalar(select(EmbeddingModel).where(EmbeddingModel.id == model_id).with_for_update())
            if model is not None and model.is_default:
                return await _made_default_meanwhile(session, run_, model)
            await jobs.advance(session, run_, {"dropped": dropped}, len(vectors.PARTITIONED_TABLES))
            deleted = await session.execute(
                delete(EmbeddingModel).where(EmbeddingModel.id == model_id).execution_options(synchronize_session=False)
            )
            await jobs.advance(session, run_, {"dropped": dropped, "row": "deleted"}, 1)
            await jobs.finish(session, run_)
            await _audit_outcome(session, run_, model_id, AuditEvent.EMBEDDING_MODEL_DROPPED, dropped=dropped)
            await session.commit()
    logger.info("Dropped embedding model %d: dropped %s", model_id, ", ".join(dropped) or "no partitions")
    return bool(dropped) or bool(getattr(deleted, "rowcount", 0))


async def _refuse(session: AsyncSession, run_: jobs.JobRun, model_id: int, code: str) -> bool:
    """Fail the drop *run_* with the error *code* and audit it; False."""
    await jobs.fail(session, run_, AppError(code, "the model is the default"))
    await _audit_outcome(session, run_, model_id, AuditEvent.EMBEDDING_MODEL_DROP_FAILED, error=True)
    await session.commit()
    return False


async def _made_default_meanwhile(session: AsyncSession, run_: jobs.JobRun, model: EmbeddingModel) -> bool:
    """The model was made the default while its storage was dropped: give it empty storage again, and say so.

    Only by hand: the seed leaves a model being dropped alone. Its vectors are
    gone, so it needs a backfill.
    """
    logger.error(
        "Embedding model %s was made the default while it was being dropped; its vectors were dropped. "
        "Its storage is created again, empty: run a backfill of it.",
        model.name,
    )
    await vectors.ensure_model_storage(session, model)
    return await _refuse(session, run_, model.id, "embedding_model_made_default")


async def fail(engine: AsyncEngine, model_id: int, task_id: str | None, exc: BaseException) -> None:
    """Mark the drop of *model_id* failed by *exc* (its last try) and audit it; another ``DELETE`` starts it again."""
    run_ = jobs.JobRun(JOB, jobs.model_scope(model_id), total=STEPS, task_id=task_id)
    async with AsyncSession(engine) as session:
        await jobs.fail(session, run_, exc)
        await _audit_outcome(session, run_, model_id, AuditEvent.EMBEDDING_MODEL_DROP_FAILED, error=True)
        await session.commit()


async def fail_request(session: AsyncSession, model_id: int, task_id: str, exc: BaseException) -> None:
    """Mark the drop just started under *task_id* failed (its task could not be queued); the caller commits."""
    await jobs.fail(session, jobs.JobRun(JOB, jobs.model_scope(model_id), total=STEPS, task_id=task_id), exc)


async def _audit_outcome(
    session: AsyncSession,
    run_: jobs.JobRun,
    model_id: int,
    event: AuditEvent,
    *,
    dropped: list[str] | None = None,
    error: bool = False,
) -> None:
    """Audit how the drop *run_* ended: who asked for it, and what was dropped or the job's error."""
    job = await jobs.describe(session, run_.job, run_.scope)
    params = (job or {}).get("params") or {}
    details: dict[str, Any] = {
        "model_id": model_id,
        "task_id": run_.task_id,
        "requested_by": params.get("requested_by"),
    }
    if dropped is not None:
        details["dropped"] = dropped
    if error:
        details["error"] = (job or {}).get("error")
    await _audit.log_event(
        session, event, resource_type="embedding_model", resource_id=model_id, details=details | {"autonomous": True}
    )
