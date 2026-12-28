"""What the pages of a chat say about it besides its messages: where it comes from, and how far back it goes.

The caller has checked that the reader may open the chat.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.source import SOURCE_ACTIVE, SOURCE_PAUSED, Source
from specivo.conversations.schemas.chat_people import AccountSourceOut
from specivo.conversations.services import retention
from specivo.core.sql_ids import id_in


@dataclass(frozen=True, slots=True)
class ChatFacts:
    """``source``: None for a chat made by hand, which takes no messages.

    ``reads_all``: whether the bot sees every message; None when it did not say.
    ``history_starts_at``: when the record begins; ``kept_from``: the time before which nothing is kept.
    """

    source: AccountSourceOut | None
    source_paused: bool
    reads_all: bool | None
    history_starts_at: datetime | None
    kept_from: datetime | None

    @property
    def expired(self) -> bool:
        """Whether older messages were there and are deleted, or go with the next run."""
        starts, floor = self.history_starts_at, self.kept_from
        return starts is not None and floor is not None and starts <= floor


async def facts_of(session: AsyncSession, chat: Conversation) -> ChatFacts:
    source = await session.get(Source, chat.source_id) if chat.source_id is not None else None
    reads_all = chat.source_facts.get("can_read_all")
    return ChatFacts(
        source=_source_out(source) if source is not None else None,
        source_paused=source is not None and source.status == SOURCE_PAUSED,
        reads_all=reads_all if isinstance(reads_all, bool) else None,
        history_starts_at=chat.history_starts_at,
        kept_from=await retention.floor_of(session, chat),
    )


async def sources_of(session: AsyncSession, chats: Iterable[Conversation]) -> dict[int, AccountSourceOut]:
    """Where each of *chats* comes from, by the chat's id; a chat made by hand is left out."""
    named = {chat.id: chat.source_id for chat in chats if chat.source_id is not None}
    if not named:
        return {}
    found = {
        s.id: _source_out(s) for s in await session.scalars(select(Source).where(id_in(Source.id, named.values())))
    }
    return {chat_id: found[source_id] for chat_id, source_id in named.items() if source_id in found}


async def active_sources(session: AsyncSession) -> list[tuple[AccountSourceOut, int]]:
    """Every source of the instance that takes messages, by name, with its service account.

    Not a read check: the caller keeps to those that work in a project of the reader.
    """
    rows = await session.scalars(select(Source).where(Source.status == SOURCE_ACTIVE).order_by(Source.name, Source.id))
    return [(_source_out(row), row.service_account_id) for row in rows if row.service_account_id is not None]


def _source_out(source: Source) -> AccountSourceOut:
    return AccountSourceOut(id=source.id, kind=source.kind, name=source.name)
