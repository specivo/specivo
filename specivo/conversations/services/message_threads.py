"""The title of a thread, and the message it came from."""

from __future__ import annotations

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation, Thread


async def forget_title(session: AsyncSession, conversation: Conversation, number: int) -> None:
    """Message *number* is deleted or has hidden text: the thread title it brought goes too.

    Platforms without named threads name one after its first message. The
    next message that comes with a title names the thread again.
    """
    await session.execute(
        update(Thread)
        .where(Thread.conversation_id == conversation.id, Thread.title_number == number)
        .values(title=None, title_at=None, title_number=None)
        .execution_options(synchronize_session=False)
    )
