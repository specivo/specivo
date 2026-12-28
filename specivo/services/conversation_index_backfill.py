"""Indexing the conversations that were there before the search index was, or that older rules cut.

Runs by itself: when a worker starts, and daily. Every conversation is one
transaction under its row lock, so a run that stops goes on where it stopped,
and a second run finds nothing to do. One that cannot be indexed is logged and
left for the next run, and stops none of the others. New passages of a conversation that
waits are indexed as they come.
"""

from __future__ import annotations

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.error_text import describe_error
from specivo.core.exceptions import NotFoundError
from specivo.core.task_limits import raise_if_soft_limit_reached

logger = logging.getLogger(__name__)

_BATCH = 100


async def run(session: AsyncSession) -> int:
    """Index what waits; how many conversations. Commits each. ``RuntimeError`` at the end if some failed."""
    done, failed, last = 0, 0, 0
    while ids := await conversations.unindexed_conversations(session, last, _BATCH):
        for conversation_id in ids:
            raise_if_soft_limit_reached()
            last = conversation_id
            try:
                done += await _index(session, conversation_id)
            except Exception as exc:  # noqa: BLE001 - logged without its content, and the others go on
                await session.rollback()
                failed += 1
                logger.warning("Could not index conversation %d: %s", conversation_id, describe_error(exc))
    await session.commit()
    if done:
        logger.info("Indexed %d conversations for search", done)
    if failed:
        raise RuntimeError(f"{failed} conversations could not be indexed")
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
