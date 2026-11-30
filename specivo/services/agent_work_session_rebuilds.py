"""Queue rebuilds of the agent sessions read model after the data they read is committed.

A usage or work activity ingest, and a person moving, excluding or deleting
a usage entry, change what one client session's rows should be. The writer
calls :func:`queue_rebuild` with the entry's user and client session id; the
ids are kept on the session (:class:`~specivo.core.after_commit.AfterCommitQueue`)
and, once the outermost transaction commits, handed to the Celery task
``rebuild_agent_work_sessions`` (one per user). A rollback drops them.

The hand-off runs on a worker thread, never on the event loop, and never
fails the request: a dead broker or Redis is logged. Each ``(user, client
session)`` is queued at most once per :data:`DEDUP_SECONDS`: the first
hand-off sets a Redis key, later ones within the window skip it. The task
deletes the keys of its client sessions before it reads anything, so data
committed after that queues a new run, and data committed before is read
by this one. When Redis cannot be asked every rebuild is queued.

The ingest itself runs no query for this: the ids come from the rows it
wrote.
"""

from __future__ import annotations

import contextlib
import logging
import threading
from collections import defaultdict
from collections.abc import Iterable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, wait
from typing import TYPE_CHECKING

from specivo.core.after_commit import AfterCommitQueue

if TYPE_CHECKING:
    from redis import Redis
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

#: A client session is queued at most once in this many seconds.
DEDUP_SECONDS = 30
#: The task waits this long, so the usage and activity batches of one push are read by one run.
REBUILD_DELAY_SECONDS = 5
#: How long :func:`wait_for_hand_offs` waits.
HAND_OFF_WAIT_SECONDS = 5.0

_PENDING_KEY = "agent_work_session_rebuilds"
_DEDUP_PREFIX = "specivo:agent_work_session_rebuild:"

_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="agent-session-rebuild")
_inflight: set[Future[int]] = set()
_inflight_lock = threading.Lock()
_redis_client: Redis | None = None


def dedup_key(user_id: int, external_session_id: str) -> str:
    """The Redis key that marks ``(user, client session)`` as queued."""
    return f"{_DEDUP_PREFIX}{user_id}:{external_session_id}"


def queue_rebuild(session: AsyncSession | Session, user_id: int | None, external_session_id: str | None) -> None:
    """Rebuild client session ``(user_id, external_session_id)`` once *session*'s transaction commits.

    A no-op without a session id. Dropped on rollback, or when queued inside
    a savepoint that is rolled back.
    """
    if user_id is None or not external_session_id:
        return
    _pending.append(session, (user_id, external_session_id))


def pending_rebuilds(session: AsyncSession | Session) -> list[tuple[int, str]]:
    """The rebuilds queued on *session*'s transaction so far (tests and diagnostics)."""
    return _pending.pending(session)


def _sync_redis() -> Redis:
    global _redis_client
    if _redis_client is None:
        from redis import Redis

        from specivo.core.config import get_settings

        _redis_client = Redis.from_url(get_settings().redis_url, socket_timeout=2, socket_connect_timeout=2)
    return _redis_client


def _not_queued_yet(items: Sequence[tuple[int, str]]) -> list[tuple[int, str]]:
    """The items no hand-off queued within :data:`DEDUP_SECONDS`; marks them queued. All when Redis fails."""
    try:
        client = _sync_redis()
        pipe = client.pipeline(transaction=False)
        for user_id, external in items:
            pipe.set(dedup_key(user_id, external), "1", nx=True, ex=DEDUP_SECONDS)
        taken = pipe.execute()
    except Exception as exc:  # noqa: BLE001 - Redis down: queue them all, the task is idempotent
        logger.warning("Could not check queued agent session rebuilds in Redis (%s)", type(exc).__name__)
        return list(items)
    return [item for item, fresh in zip(items, taken, strict=True) if fresh]


def hand_off(items: Iterable[tuple[int, str]]) -> int:
    """Queue ``rebuild_agent_work_sessions`` for *items* (one task per user). Never raises; returns tasks queued."""
    unique = sorted(set(items))
    if not unique:
        return 0
    by_user: dict[int, list[str]] = defaultdict(list)
    for user_id, external in _not_queued_yet(unique):
        by_user[user_id].append(external)
    queued = 0
    for user_id, externals in by_user.items():
        try:
            from specivo.tasks.agent_sessions import rebuild_agent_work_sessions

            rebuild_agent_work_sessions.apply_async(
                args=[user_id, externals], countdown=REBUILD_DELAY_SECONDS, retry=False
            )
        except Exception as exc:  # noqa: BLE001 - a dead broker must not fail the request
            logger.warning(
                "Could not queue the agent session rebuild of %d client session(s) of user %d (%s)",
                len(externals),
                user_id,
                type(exc).__name__,
            )
            _forget_keys(user_id, externals)
            continue
        queued += 1
    return queued


def _forget_keys(user_id: int, externals: Sequence[str]) -> None:
    """Drop the dedup keys of a hand-off that failed, so the next commit queues it again."""
    with contextlib.suppress(Exception):  # the key expires on its own
        _sync_redis().delete(*(dedup_key(user_id, external) for external in externals))


def _submit(items: list[tuple[int, str]]) -> None:
    """Run :func:`hand_off` on a worker thread: Redis and the broker must not block the event loop."""
    with _inflight_lock:
        future = _executor.submit(hand_off, items)
        _inflight.add(future)
    future.add_done_callback(_done)


def _done(future: Future[int]) -> None:
    with _inflight_lock:
        _inflight.discard(future)


def wait_for_hand_offs(timeout: float = HAND_OFF_WAIT_SECONDS) -> None:
    """Wait for hand-offs still running (tests, and a process about to stop)."""
    with _inflight_lock:
        pending = list(_inflight)
    if pending:
        wait(pending, timeout=timeout)


#: Client sessions whose sources the transaction changed, handed off once the outermost transaction commits.
_pending: AfterCommitQueue[tuple[int, str]] = AfterCommitQueue(_PENDING_KEY, _submit)
