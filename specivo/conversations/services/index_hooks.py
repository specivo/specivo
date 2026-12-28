"""What keeps the search index in line with the passages: the hooks of transcripts and chats, filled in once.

Registered when the package's facade is imported, so every process that can
change a passage has them. Each runs in the transaction of the change, under
the conversation's row lock (:mod:`~specivo.conversations.services.index`).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation
from specivo.conversations.services import index
from specivo.conversations.services.ingest_hooks import (
    IngestedMessage,
    register_after_change,
    register_after_ingest,
)
from specivo.conversations.services.passage_hooks import Written, register_imported, register_reindex

if TYPE_CHECKING:
    from specivo.models.user import User


async def _transcript_changed(
    session: AsyncSession,
    conversation_id: int,
    changed: Sequence[uuid.UUID],
    removed: Sequence[uuid.UUID],
    _actor: User,
    _written: Written,
) -> None:
    conversation = await session.get(Conversation, conversation_id)
    if conversation is not None:
        await index.follow(session, conversation, {*changed, *removed})


async def _transcript_imported(session: AsyncSession, conversation_id: int, _actor: User, _written: Written) -> None:
    conversation = await session.get(Conversation, conversation_id)
    if conversation is not None:
        await index.rebuild(session, conversation)


async def _messages_stored(
    session: AsyncSession, conversation: Conversation, stored: Sequence[IngestedMessage], _mode: str
) -> None:
    await index.follow(session, conversation, {message.passage_id for message in stored})


async def _messages_changed(
    session: AsyncSession,
    conversation: Conversation,
    changed: Sequence[IngestedMessage],
    removed: Sequence[IngestedMessage],
) -> None:
    await index.follow(session, conversation, {message.passage_id for message in (*changed, *removed)})


def install() -> None:
    register_reindex(_transcript_changed)
    register_imported(_transcript_imported)
    register_after_ingest(_messages_stored)
    register_after_change(_messages_changed)


install()
