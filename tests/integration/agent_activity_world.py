"""Work activity rows for the timeline world (``agent_timeline_world``), for the Agents tab activity tests.

Not a test module. Rows are written straight to ``agent_work_activities`` and
anchored to a usage entry, as the ingest would store them after its checks.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.agent_work_activity import AgentWorkActivity
from specivo.models.ai_usage_entry import AiUsageEntry


async def entry_of(db: AsyncSession, external_session_id: str, *, excluded: bool = False) -> AiUsageEntry:
    """The (first) usage entry with *external_session_id*, counted or excluded."""
    stmt = select(AiUsageEntry).where(AiUsageEntry.external_session_id == external_session_id)
    stmt = stmt.where(AiUsageEntry.excluded_at.is_not(None) if excluded else AiUsageEntry.excluded_at.is_(None))
    return (await db.execute(stmt.order_by(AiUsageEntry.id).limit(1))).scalar_one()


def iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def activity(
    entry: AiUsageEntry,
    *,
    level: str = "counts",
    thread: str | None = None,
    thread_kind: str = "main",
    usage_date: date | None = None,
    categories: dict[str, Any] | None = None,
    timeline: list[list[str]] | None = None,
    details: dict[str, Any] | None = None,
    **counters: int,
) -> AgentWorkActivity:
    """An activity row anchored to *entry*, of its user, tool and session."""
    day = usage_date or entry.usage_date
    key = hashlib.sha256(
        f"v1|activity|{entry.tool_slug}|{entry.external_session_id}|{thread or '-'}|{day}|{entry.id}".encode()
    ).hexdigest()
    return AgentWorkActivity(
        user_id=entry.user_id,
        reporter_user_id=entry.reporter_user_id,
        idempotency_key=key,
        usage_entry_id=entry.id,
        tool_slug=entry.tool_slug,
        external_session_id=entry.external_session_id or "time-matched",
        thread=thread,
        thread_kind=thread_kind,
        usage_date=day,
        level=level,
        activity_version=1,
        categories=categories if categories is not None else {"edit": {"count": 4, "seconds": 120}},
        timeline=timeline if timeline is not None else [],
        details=details or {},
        **counters,
    )


def span(minutes_ago_start: int, minutes_ago_end: int, category: str) -> list[str]:
    now = utcnow()
    return [iso(now - timedelta(minutes=minutes_ago_start)), iso(now - timedelta(minutes=minutes_ago_end)), category]
