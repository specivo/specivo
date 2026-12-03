"""What the background jobs on a meeting's recording share: their state in a JSONB column, queueing, writes.

The probe (``meeting_media_probe``) and the conversion (``meeting_media_convert``)
each keep a status column and a JSONB state column on ``meetings`` holding
``attempts``, ``queued_at`` and, once failed, ``error`` and ``at``. These
helpers read that state in SQL, write meetings with single ``UPDATE``
statements (which never move ``lock_version``), and queue a job's task for
``(meeting_id, attachment_id)`` pairs without ever failing the caller.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, Integer, func, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.models.meeting import Meeting

logger = logging.getLogger(__name__)


def attempts(state: Any) -> ColumnElement[int]:
    """The ``attempts`` count of the JSONB state column *state* (0 when unset)."""
    return func.coalesce(state["attempts"].astext.cast(Integer), 0)


def since(state: Any, field: str) -> ColumnElement[datetime]:
    """The timestamp *field* (``queued_at``, ``at``) of the JSONB state column *state*."""
    moment: ColumnElement[datetime] = state[field].astext.cast(DateTime(timezone=True))
    return moment


async def update_meetings(session: AsyncSession, where: ColumnElement[bool], values: dict[str, Any]) -> int:
    """One ``UPDATE`` of the meetings *where* selects; how many rows it changed."""
    done = await session.execute(
        update(Meeting).where(where).values(**values).execution_options(synchronize_session=False)
    )
    return int(done.rowcount or 0)  # type: ignore[attr-defined]


def queue_each(task: Any, items: list[tuple[int, int]], expires: int, what: str) -> int:
    """Queue *task* for each ``(meeting_id, attachment_id)``; how many went. Never raises."""
    queued = 0
    for meeting_id, attachment_id in sorted(set(items)):
        try:
            task.apply_async(args=[meeting_id, attachment_id], expires=expires, retry=False)
        except Exception as exc:  # noqa: BLE001 - a dead broker must not fail anything; the sweep retries
            logger.warning("Could not queue the %s of meeting %d (%s)", what, meeting_id, type(exc).__name__)
            continue
        queued += 1
    return queued
