"""Indexing the conversations that were there before the search index was, or that older rules cut.

Runs by itself: when a worker starts, and daily. Every conversation is one
transaction under its row lock, so a run that stops goes on where it stopped,
and a second run finds nothing to do. New passages of a conversation that
waits are indexed as they come.
"""

from __future__ import annotations

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.exceptions import NotFoundError
from specivo.core.task_limits import raise_if_soft_limit_reached

logger = logging.getLogger(__name__)

_BATCH = 100


async def run(session: AsyncSession) -> int:
    """Index what waits; how many conversations. Commits each."""
    done, last = 0, 0
    while ids := await conversations.unindexed_conversations(session, last, _BATCH):
        for conversation_id in ids:
            raise_if_soft_limit_reached()
            done += await _index(session, conversation_id)
            last = conversation_id
    await session.commit()
    if done:
        logger.info("Indexed %d conversations for search", done)
    return done


async def _index(session: AsyncSession, conversation_id: int) -> bool:
    try:
        conversation = await conversations.lock(session, await conversations.get(session, conversation_id))
    except NotFoundError:  # deleted meanwhile
        await session.rollback()
        return False
    await conversations.rebuild_search_index(session, conversation)
    await session.commit()
    session.expunge_all()
    return True
