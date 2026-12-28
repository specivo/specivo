"""Conversation partitions as core sees them: the daily run with its audit rows, the health status, the overview.

The partitions themselves are the conversations package's
(``conversations.api.ensure_partitions`` and friends, built on
:mod:`specivo.core.partitioning`); the registry is
:mod:`specivo.tasks.partition_management`.

- :func:`ensure_and_audit`: the daily task and the worker start. One audit
  event ``conversation_partitions_created`` per kind that got partitions
  (autonomous: no person started it); nothing when nothing changed.
- :func:`ensure_soon`: the same run right after the caller commits (a new
  source puts chats in use), instead of the next day.
- :func:`record_blocked`: the months a history row of another month points
  into (which keeps them in the default partition and refuses their drop;
  ``conversations.api.blocked_partition_months``), read by the daily run
  and the worker start (a scan of the history tables) and kept in Valkey
  with the time of the reading.
- :func:`recent_status`: ``ok``, ``missing`` (a kind in use lacks next
  month's partition, a catalog lookup), ``blocked`` (the last recorded
  reading names a month) or ``unknown`` (no recent reading, or Valkey did
  not answer). Reused for :data:`HEALTH_CACHE_SECONDS` per process; one
  reading at a time (concurrent health requests wait for it), so a flood
  of health requests costs one.
- :func:`overview`: per kind, the months with row estimates and sizes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import weakref
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.after_commit import AfterCommitQueue
from specivo.core.error_text import describe_error
from specivo.core.lock_timeout import local_lock_timeout
from specivo.core.redis import CACHE_READ_ERRORS, REDIS_ERRORS, get_redis
from specivo.models.meeting import MODULE_MEETINGS
from specivo.models.project import PROJECT_STATUS_ACTIVE, EnabledModule, Project
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

#: How long the dashboard waits for a partition a change has locked (the sizes need a lock on each).
OVERVIEW_LOCK_TIMEOUT = "500ms"
#: How long the health endpoint reuses a partition status.
HEALTH_CACHE_SECONDS = 60.0
STATUS_OK = "ok"
STATUS_MISSING = "missing"
STATUS_BLOCKED = "blocked"
STATUS_UNKNOWN = "unknown"
#: Where :func:`record_blocked` keeps its reading, how long Valkey keeps it, and when it is too old to trust.
BLOCKED_CACHE_KEY = "specivo:conversation_partitions:blocked"
BLOCKED_CACHE_TTL = 7 * 86400
BLOCKED_STALE_SECONDS = 2 * 86400
#: The statuses that make ``/health/`` answer ``degraded``.
DEGRADED = frozenset({STATUS_MISSING, STATUS_BLOCKED})

_audit = SecurityAuditService()
logger = logging.getLogger(__name__)
_last: tuple[float, str] | None = None
_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()
#: The clock of that reuse (a test can patch it here).
_clock = time.monotonic


def _queue_ensure(_items: list[bool]) -> None:
    from specivo.tasks.conversations import ensure_conversation_partitions

    # With the broker down this fails and is logged; the daily run makes them then.
    ensure_conversation_partitions.apply_async(retry=False)


_ensure_queue: AfterCommitQueue[bool] = AfterCommitQueue("specivo.conversation_partitions.ensure", _queue_ensure)


def ensure_soon(session: AsyncSession) -> None:
    """Run the partitions task once *session* commits."""
    _ensure_queue.append(session, True)


async def ensure_and_audit(
    session: AsyncSession, *, today: date | None = None, commit: bool = False
) -> dict[str, list[str]]:
    """Create the partitions of the kinds in use, audit what was created, and record the blocked months.

    With *commit* (the task) every partition step is committed on its own,
    so its locks are held only for that step; the audit rows are added after
    them. The caller commits (the audit rows, and everything without *commit*).
    Returns the names created per kind.
    """
    created = await conversations.ensure_partitions(session, today=today, commit=commit)
    await record_blocked(session)
    for kind, names in created.items():
        await _audit.log_event(
            session,
            AuditEvent.CONVERSATION_PARTITIONS_CREATED,
            details={"kind": kind, "created": names, "autonomous": True},
        )
    return created


async def record_blocked(session: AsyncSession) -> dict[str, list[date]]:
    """Read the blocked months of the kinds in use and keep them for :func:`status`; the months per kind.

    A failure to keep them is logged: the health status then reads ``unknown``
    once the last reading is too old.
    """
    blocked = await conversations.blocked_partition_months(session)
    if blocked:
        logger.warning("Conversation months pointed into from another month (kept, not dropped): %s", blocked)
    payload = {"at": time.time(), "months": {kind: [m.isoformat() for m in months] for kind, months in blocked.items()}}
    try:
        await (await get_redis()).set(BLOCKED_CACHE_KEY, json.dumps(payload), ex=BLOCKED_CACHE_TTL)
    except REDIS_ERRORS as exc:  # the reading is a cache for the status page; the months are logged above
        logger.warning("Could not keep the blocked conversation months: %s", describe_error(exc))
    return blocked


async def recorded_blocked() -> tuple[float, dict[str, list[str]]] | None:
    """The last reading of :func:`record_blocked` (time, months per kind); None if absent, stale or unreadable."""
    try:
        raw = await (await get_redis()).get(BLOCKED_CACHE_KEY)
        if raw is None:
            return None
        payload = json.loads(raw)
        at, months = float(payload["at"]), dict(payload["months"])
    except CACHE_READ_ERRORS as exc:  # unreachable or unreadable: no reading
        logger.warning("Could not read the blocked conversation months: %s", describe_error(exc))
        return None
    if time.time() - at > BLOCKED_STALE_SECONDS:
        logger.warning("The blocked conversation months were last read %.0f hours ago", (time.time() - at) / 3600)
        return None
    return at, months


async def kinds_to_maintain(session: AsyncSession) -> list[str]:
    """Kinds with data, a chat source, or a module ready to create its first conversation."""
    by_module = {MODULE_MEETINGS: conversations.KIND_MEETING, conversations.MODULE: conversations.KIND_CHAT}
    modules = await session.scalars(
        select(EnabledModule.name)
        .join(Project, Project.id == EnabledModule.project_id)
        .where(
            EnabledModule.name.in_(by_module),
            Project.status == PROJECT_STATUS_ACTIVE,
            Project.deleting_at.is_(None),
        )
        .distinct()
    )
    needed = set(await conversations.partition_kinds_in_use(session))
    needed.update(by_module[module] for module in modules)
    return sorted(needed)


async def status(session: AsyncSession, *, today: date | None = None) -> str:
    """The partitions' state for ``/health/``.

    ``missing`` when a kind in use lacks next month's partition of any
    sibling table (asked of the catalog); else, from the last reading the
    daily run kept (:func:`record_blocked`), ``blocked`` when it names a
    month, ``ok`` when it names none, ``unknown`` without a recent one.
    """
    used = await kinds_to_maintain(session)
    if await conversations.missing_partitions_next_month(session, today=today, used=used):
        return STATUS_MISSING
    reading = await recorded_blocked()
    if reading is None:
        return STATUS_UNKNOWN
    return STATUS_BLOCKED if any(reading[1].get(kind) for kind in used) else STATUS_OK


async def recent_status(session: AsyncSession) -> str:
    """:func:`status`, reusing a reading younger than :data:`HEALTH_CACHE_SECONDS`; one reading at a time."""
    global _last
    if _last is not None and _clock() - _last[0] < HEALTH_CACHE_SECONDS:
        return _last[1]
    async with _reading_lock():
        if _last is None or _clock() - _last[0] >= HEALTH_CACHE_SECONDS:  # another request may have read it
            _last = (_clock(), await status(session))
        return _last[1]


def _reading_lock() -> asyncio.Lock:
    """The lock of this event loop (a lock belongs to the loop it first waited in)."""
    loop = asyncio.get_running_loop()
    lock = _locks.get(loop)
    if lock is None:
        lock = _locks[loop] = asyncio.Lock()
    return lock


def forget_status() -> None:
    """Drop the reused reading (tests)."""
    global _last
    _last = None


async def overview(session: AsyncSession, *, today: date | None = None) -> list[conversations.KindPartitions]:
    """The dashboard's partitions per kind (see ``conversations.api.partition_overview``).

    Empty, and logged, when it cannot be read (a partition locked by a change for longer than
    :data:`OVERVIEW_LOCK_TIMEOUT`, or any error): the dashboard renders without the section.
    """
    try:
        # The savepoint keeps the dashboard's transaction usable after a failure; the limit is put
        # back after the read, as releasing the savepoint would keep it for the rest of the page.
        async with session.begin_nested(), local_lock_timeout(session, OVERVIEW_LOCK_TIMEOUT):
            return await conversations.partition_overview(session, today=today)
    except Exception:  # the dashboard must render without it
        logger.warning("Could not read the conversation partitions", exc_info=True)
        return []
