"""Agent sessions read model tasks: rebuild client sessions after ingest, refresh the active windows' rows.

``rebuild_agent_work_sessions`` is queued after a usage or work activity
ingest, or a person's change to a usage entry with a session id, commits
(``specivo.services.agent_work_session_rebuilds``). It rebuilds each named
client session of the user in a transaction of its own, so one failure
leaves the others built.

``refresh_active_agent_work_sessions`` runs every five minutes from beat
under a Redis lock. A window's last activity, end and client name are not
written to the read model live, so it rebuilds the rows of the agent windows
active in the last :data:`REFRESH_WINDOW_SECONDS`, newest first and at most
:data:`REFRESH_LIMIT` per run: the client session of a window that declares
one, the client sessions a window without one is matched to by its issue
marks, else the window's own "connection only" row.

``backfill_agent_work_sessions`` builds the rows of data stored before the
read model existed (``specivo.services.agent_work_session_backfill``). The
application start queues it when the stored version marker is behind. Each
run works for :data:`BACKFILL_SLICE_SECONDS` under the backfill's advisory
lock, stores its position and queues the next run, until a run finishes and
sets the marker. A failed slice is retried with a growing delay; the
refresh beat task queues a new chain when the marker is behind and no chain
has refreshed its Redis key for ten minutes.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import timedelta
from typing import TYPE_CHECKING

from specivo.core.locks import beat_lock
from specivo.tasks import celery_app
from specivo.tasks._async import run_async

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

    from specivo.services.agent_work_session_backfill import BackfillCounts

logger = logging.getLogger(__name__)

#: How often beat runs the refresh (mirrored in ``specivo/tasks/__init__.py``).
REFRESH_INTERVAL_SECONDS = 300
#: Windows active this recently are refreshed (two intervals, so a late run misses none).
REFRESH_WINDOW_SECONDS = 2 * REFRESH_INTERVAL_SECONDS
#: At most this many windows per run.
REFRESH_LIMIT = 200

_REFRESH_LOCK_KEY = "specivo:refresh_active_agent_work_sessions"
_REFRESH_LOCK_TIMEOUT = 240  # seconds, less than the interval


@celery_app.task(ignore_result=True)
def rebuild_agent_work_sessions(user_id: int, external_session_ids: Sequence[str]) -> None:
    """Rebuild the read model rows of *user_id*'s client sessions *external_session_ids*."""
    try:
        run_async(rebuild_agent_work_sessions_async(user_id, list(external_session_ids)))
    except Exception:
        logger.exception("Rebuilding agent sessions of user %d failed", user_id)


async def rebuild_agent_work_sessions_async(user_id: int, external_session_ids: list[str]) -> int:
    """Rebuild each client session in a transaction of its own; returns how many were rebuilt."""
    from specivo.core.redis import get_redis
    from specivo.services.agent_work_session_rebuilds import dedup_key
    from specivo.services.agent_work_session_service import AgentWorkSessionService
    from specivo.tasks._async import task_session

    unique = sorted(set(external_session_ids))
    try:
        # Before anything is read: a commit after this queues a new run, one before is read by this run.
        redis = await get_redis()
        await redis.delete(*(dedup_key(user_id, external) for external in unique))
    except Exception as exc:  # noqa: BLE001 - the keys expire on their own
        logger.warning("Could not clear queued agent session rebuilds in Redis (%s)", type(exc).__name__)
    service = AgentWorkSessionService()
    built = 0
    async with task_session() as session:
        for external in unique:
            try:
                await service.rebuild(session, user_id, external)
                await session.commit()
            except Exception:
                await session.rollback()
                logger.exception("Rebuilding agent session %r of user %d failed", external, user_id)
                continue
            built += 1
    return built


@celery_app.task(ignore_result=True)
def refresh_active_agent_work_sessions() -> None:
    """Rebuild the read model rows of the agent windows active lately."""
    try:
        run_async(refresh_active_agent_work_sessions_async())
    except Exception:
        logger.exception("Refreshing active agent sessions failed")


async def refresh_active_agent_work_sessions_async() -> int:
    """One run under the beat lock; returns how many rows were rebuilt (0 when another worker holds it)."""
    from specivo.tasks._async import task_session

    async with beat_lock(_REFRESH_LOCK_KEY, _REFRESH_LOCK_TIMEOUT) as acquired:
        if not acquired:
            logger.debug("Agent sessions refresh skipped: another worker holds the lock")
            return 0
        async with task_session() as session:
            built = await refresh_active(session)
            # A backfill chain whose message was lost (a killed worker) is queued again here.
            from specivo.services.agent_work_session_backfill import enqueue_backfill_if_behind

            await enqueue_backfill_if_behind(session)
            return built


async def refresh_active(session: AsyncSession, *, limit: int = REFRESH_LIMIT) -> int:
    """Rebuild the rows of the agent windows active in the last :data:`REFRESH_WINDOW_SECONDS`; commits each."""
    from sqlalchemy import select

    from specivo.core.utils import utcnow
    from specivo.models.agent_session import AgentSession
    from specivo.models.agent_work_session import MATCH_MARKS, AgentWorkSession, AgentWorkSessionConnection
    from specivo.services.agent_work_session_service import CLIENT_KIND_AGENT, AgentWorkSessionService

    service = AgentWorkSessionService()
    since = utcnow() - timedelta(seconds=REFRESH_WINDOW_SECONDS)
    windows = (
        await session.execute(
            select(AgentSession.id, AgentSession.user_id, AgentSession.external_session_id)
            .where(AgentSession.client_kind == CLIENT_KIND_AGENT, AgentSession.last_activity_at >= since)
            .order_by(AgentSession.last_activity_at.desc(), AgentSession.id.desc())
            .limit(limit)
        )
    ).all()
    unnamed = [window_id for window_id, _user_id, external in windows if external is None]
    # A window matched by marks is refreshed through the client sessions it is matched to.
    matched: dict[int, list[str]] = {}
    if unnamed:
        rows = await session.execute(
            select(AgentWorkSessionConnection.agent_session_id, AgentWorkSession.external_session_id)
            .join(AgentWorkSession, AgentWorkSession.id == AgentWorkSessionConnection.work_session_id)
            .where(
                AgentWorkSessionConnection.agent_session_id.in_(unnamed),
                AgentWorkSessionConnection.match == MATCH_MARKS,
                AgentWorkSession.external_session_id.is_not(None),
            )
            .order_by(AgentWorkSessionConnection.agent_session_id, AgentWorkSession.external_session_id)
        )
        for window_id, external in rows.all():
            if external is not None:
                matched.setdefault(window_id, []).append(external)
    done: set[tuple[int, str]] = set()
    built = 0
    for window_id, user_id, external in windows:
        sessions = [external] if external is not None else matched.get(window_id, [])
        todo = [s for s in sessions if (user_id, s) not in done]
        if sessions and not todo:
            continue
        try:
            for name in todo:
                done.add((user_id, name))
                await service.rebuild(session, user_id, name)
            if not sessions:
                await service.rebuild_window(session, window_id)
            await session.commit()
        except Exception:
            await session.rollback()
            logger.exception("Refreshing the agent session row of window %d failed", window_id)
            continue
        built += 1
    return built


#: One run of the backfill task works this long, then queues the next run (a worker is never held for long).
BACKFILL_SLICE_SECONDS = 120
#: When another writing run holds the backfill lock (the command line), look again this much later.
BACKFILL_BUSY_RETRY_SECONDS = 300
#: The next slice waits this long, so rebuilds queued by ingest get a worker in between.
BACKFILL_NEXT_SLICE_SECONDS = 2
#: After a failed slice (a database restart, a dropped connection), retry this much later, times the attempt.
BACKFILL_ERROR_RETRY_SECONDS = 60
#: Failed slices in a row before the chain stops (the beat check queues a new one after its key expires).
BACKFILL_MAX_ERRORS = 5


@celery_app.task(ignore_result=True)
def backfill_agent_work_sessions(errors: int = 0) -> None:
    """Build the read model rows of stored data until the version marker is current, a slice per run."""
    try:
        outcome = run_async(backfill_agent_work_sessions_async())
    except Exception as exc:
        logger.error("Agent sessions backfill slice failed (%s)", type(exc).__name__)
        logger.debug("Details", exc_info=True)
        outcome = "error"
    queue_next_slice(outcome, errors)


def queue_next_slice(outcome: str, errors: int) -> None:
    """Queue the chain's next slice for *outcome* of this one; never raises."""
    if outcome == "continue":
        kwargs: dict[str, object] = {"countdown": BACKFILL_NEXT_SLICE_SECONDS}
    elif outcome == "busy":
        kwargs = {"countdown": BACKFILL_BUSY_RETRY_SECONDS}
    elif outcome == "error" and errors + 1 < BACKFILL_MAX_ERRORS:
        kwargs = {"countdown": BACKFILL_ERROR_RETRY_SECONDS * (errors + 1), "kwargs": {"errors": errors + 1}}
    else:
        return  # finished, current, or too many errors in a row
    try:
        backfill_agent_work_sessions.apply_async(retry=False, **kwargs)
    except Exception as exc:  # noqa: BLE001 - the beat check queues the chain again once its key expires
        logger.warning("Could not queue the next agent sessions backfill slice (%s)", type(exc).__name__)


async def backfill_agent_work_sessions_async(slice_seconds: float = BACKFILL_SLICE_SECONDS) -> str:
    """One slice of the backfill on an engine of its own (see ``specivo.tasks._async``).

    Returns ``"current"`` (the marker is current, nothing to do),
    ``"finished"``, ``"continue"`` (the slice ran out of time; the cursor is
    stored) or ``"busy"`` (another writing run holds the lock).
    """
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from specivo.core.config import get_settings

    engine = create_async_engine(get_settings().database_url, poolclass=NullPool)
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        return await run_backfill_slice(engine, factory, slice_seconds)
    finally:
        from specivo.services.agent_work_session_rebuilds import wait_for_hand_offs

        wait_for_hand_offs()
        await engine.dispose()


async def run_backfill_slice(
    engine: AsyncEngine, factory: async_sessionmaker[AsyncSession], slice_seconds: float
) -> str:
    """The body of :func:`backfill_agent_work_sessions_async` for a given engine (tests pass their own)."""
    import time

    from specivo.core.locks import try_advisory_lock
    from specivo.services.agent_work_session_backfill import (
        BACKFILL_LOCK_NAMESPACE,
        backfill,
        is_behind,
        keep_chain_alive,
    )

    # This chain is alive: no start or beat check queues a second one while it runs or polls.
    await keep_chain_alive()

    async with try_advisory_lock(engine, BACKFILL_LOCK_NAMESPACE, 0) as acquired:
        if not acquired:
            logger.info("Agent sessions backfill: another run holds the lock, trying again later")
            return "busy"
        async with factory() as session:
            behind = await is_behind(session)
            await session.commit()
        if not behind:
            return "current"

        async def progress(phase: str, counts: BackfillCounts) -> None:
            _log_progress(phase, counts)

        counts = await backfill(factory, apply=True, deadline=time.monotonic() + slice_seconds, progress=progress)
    _log_progress("done" if counts.finished else "paused", counts)
    return "finished" if counts.finished else "continue"


def _log_progress(phase: str, counts: BackfillCounts) -> None:
    logger.info(
        "Agent sessions backfill (%s): %d marks, %d client sessions, %d windows, %d stale rows, "
        "%d failed, %d rows written, %.1fs",
        phase,
        counts.marks,
        counts.sessions,
        counts.windows,
        counts.stale,
        counts.failed,
        counts.rows_written,
        counts.seconds,
    )
