"""What the administration shows beside a source: how many chats it feeds, and when it last sent something."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import KIND_CHAT, STATUS_ARCHIVED, Conversation
from specivo.conversations.models.source import ORIGIN_SOURCE, IngestBatch
from specivo.core.sql_ids import id_in


@dataclass(frozen=True, slots=True)
class SourceFacts:
    """*chats* are the connected ones, *archived* of them included; *last_ingest_at* is None before the first batch."""

    chats: int = 0
    archived: int = 0
    last_ingest_at: datetime | None = None


async def facts(session: AsyncSession, source_ids: Collection[int]) -> dict[int, SourceFacts]:
    """The facts of each of *source_ids*, the ones without a chat too. An import from a file is no ingest."""
    if not source_ids:
        return {}
    # One index lookup for each chat: the batches themselves are many, and partitioned by month.
    latest = (
        select(IngestBatch.received_at)
        .where(IngestBatch.conversation_id == Conversation.id, IngestBatch.origin == ORIGIN_SOURCE)
        .order_by(IngestBatch.received_at.desc())
        .limit(1)
        .correlate(Conversation)
        .scalar_subquery()
    )
    each = (
        select(Conversation.source_id, Conversation.status, latest.label("latest"))
        .where(Conversation.kind == KIND_CHAT, id_in(Conversation.source_id, source_ids))
        .subquery()
    )
    rows = await session.execute(
        select(
            each.c.source_id,
            func.count(),
            func.count().filter(each.c.status == STATUS_ARCHIVED),
            func.max(each.c.latest),
        ).group_by(each.c.source_id)
    )
    found = {sid: SourceFacts(chats, archived, last) for sid, chats, archived, last in rows.tuples()}
    return {sid: found.get(sid, SourceFacts()) for sid in source_ids}
