"""Conversation partitions as core sees them: the daily run with its audit rows, the health status, the overview.

The partitions themselves are the conversations package's
(``conversations.api.ensure_partitions`` and friends, built on
:mod:`specivo.core.partitioning`); the registry is
:mod:`specivo.tasks.partition_management`.

- :func:`ensure_and_audit`: the daily task and the worker start. One audit
  event ``conversation_partitions_created`` per kind that got partitions
  (autonomous: no person started it); nothing when nothing changed.
- :func:`recent_status`: ``ok`` or ``missing`` (a kind in use lacks next
  month's partition), reused for :data:`HEALTH_CACHE_SECONDS` per process,
  so a flood of health requests costs one query at a time.
- :func:`overview`: per kind, the months with row estimates and sizes.
"""

from __future__ import annotations

import logging
import time
from datetime import date

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

#: How long the health endpoint reuses a partition status.
HEALTH_CACHE_SECONDS = 60.0
STATUS_OK = "ok"
STATUS_MISSING = "missing"

_audit = SecurityAuditService()
logger = logging.getLogger(__name__)
_last: tuple[float, str] | None = None
#: The clock of that reuse (a test can patch it here).
_clock = time.monotonic


async def ensure_and_audit(session: AsyncSession, *, today: date | None = None) -> dict[str, list[str]]:
    """Create the partitions of the kinds in use and audit what was created; the names per kind. The caller commits."""
    created = await conversations.ensure_partitions(session, today=today)
    for kind, names in created.items():
        await _audit.log_event(
            session,
            AuditEvent.CONVERSATION_PARTITIONS_CREATED,
            details={"kind": kind, "created": names, "autonomous": True},
        )
    return created


async def status(session: AsyncSession, *, today: date | None = None) -> str:
    """``missing`` when a kind in use lacks next month's partition of any sibling table, else ``ok``."""
    return STATUS_MISSING if await conversations.missing_partitions_next_month(session, today=today) else STATUS_OK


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

    Empty, and logged, when the catalog cannot be read: the dashboard renders without the section.
    """
    try:
        async with session.begin_nested():
            return await conversations.partition_overview(session, today=today)
    except DBAPIError:
        logger.warning("Could not read the conversation partitions", exc_info=True)
        return []
