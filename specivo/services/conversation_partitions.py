"""Conversation partitions as core sees them: the daily run with its audit rows, the health status, the overview.

The partitions themselves are the conversations package's
(``conversations.api.ensure_partitions`` and friends, built on
:mod:`specivo.core.partitioning`); the registry is
:mod:`specivo.tasks.partition_management`.

- :func:`ensure_and_audit`: the daily task and the worker start. One audit
  event ``conversation_partitions_created`` per kind that got partitions
  (autonomous: no person started it); nothing when nothing changed.
- :func:`recent_status`: ``ok``, ``missing`` (a kind in use lacks next
  month's partition) or ``blocked`` (a history row of another month points
  into a month, which keeps it in the default partition and refuses its
  drop; ``conversations.api.blocked_partition_months``), reused for
  :data:`HEALTH_CACHE_SECONDS` per process, so a flood of health requests
  costs one reading at a time.
- :func:`overview`: per kind, the months with row estimates and sizes.
"""

from __future__ import annotations

import logging
import time
from datetime import date

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

#: How long the dashboard waits for a partition a change has locked (the sizes need a lock on each).
OVERVIEW_LOCK_TIMEOUT = "500ms"
#: How long the health endpoint reuses a partition status.
HEALTH_CACHE_SECONDS = 60.0
STATUS_OK = "ok"
STATUS_MISSING = "missing"
STATUS_BLOCKED = "blocked"
#: The statuses that make ``/health/`` answer ``degraded``.
DEGRADED = frozenset({STATUS_MISSING, STATUS_BLOCKED})

_audit = SecurityAuditService()
logger = logging.getLogger(__name__)
_last: tuple[float, str] | None = None
#: The clock of that reuse (a test can patch it here).
_clock = time.monotonic


async def ensure_and_audit(
    session: AsyncSession, *, today: date | None = None, commit: bool = False
) -> dict[str, list[str]]:
    """Create the partitions of the kinds in use and audit what was created; the names per kind.

    With *commit* (the task) every partition step is committed on its own,
    so its locks are held only for that step; the audit rows are added after
    them. The caller commits (the audit rows, and everything without *commit*).
    """
    created = await conversations.ensure_partitions(session, today=today, commit=commit)
    for kind, names in created.items():
        await _audit.log_event(
            session,
            AuditEvent.CONVERSATION_PARTITIONS_CREATED,
            details={"kind": kind, "created": names, "autonomous": True},
        )
    return created


async def status(session: AsyncSession, *, today: date | None = None) -> str:
    """The partitions' state for ``/health/``.

    ``missing`` when a kind in use lacks next month's partition of any
    sibling table; else ``blocked`` when a month is pointed into from another
    month (logged with the months); else ``ok``.
    """
    used = await conversations.partition_kinds_in_use(session)
    if await conversations.missing_partitions_next_month(session, today=today, used=used):
        return STATUS_MISSING
    blocked = await conversations.blocked_partition_months(session, used=used)
    if blocked:
        logger.warning("Conversation months pointed into from another month (kept, not dropped): %s", blocked)
        return STATUS_BLOCKED
    return STATUS_OK


async def recent_status(session: AsyncSession) -> str:
    """:func:`status`, reusing a reading younger than :data:`HEALTH_CACHE_SECONDS`."""
    global _last
    now = _clock()
    if _last is None or now - _last[0] >= HEALTH_CACHE_SECONDS:
        _last = (now, await status(session))
    return _last[1]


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
        async with session.begin_nested():
            await session.execute(text(f"SET LOCAL lock_timeout = '{OVERVIEW_LOCK_TIMEOUT}'"))
            return await conversations.partition_overview(session, today=today)
    except Exception:  # the dashboard must render without it
        logger.warning("Could not read the conversation partitions", exc_info=True)
        return []
