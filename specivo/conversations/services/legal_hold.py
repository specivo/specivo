"""Legal holds: retention deletes nothing of a held conversation, and nobody deletes it, its messages or its project.

Set and cleared with ``manage_project``, on a chat and on a meeting's
conversation alike, by a person or a key that may open it (the steps of a
write, :mod:`specivo.conversations.access`). Audited
(``conversation_legal_hold_set``, ``_cleared``); who may read the
conversation is not told. A held meeting keeps its recording too
(``meeting_media_service``).

Setting one locks the project's row, then the owner's (a meeting's), then the
conversation's. Deleting a project, or a meeting's recording, takes the first
or the second and then looks for holds, so of the two the later is refused.

The erasure of a person refuses a held conversation, and one it is working on
cannot be held until it is done: both decide under the conversation's lock.

After a hold is cleared the next daily run deletes what is past its retention.
The edit history of a transcript that was replaced goes at once: only the hold
kept it (``purge.forget_replaced``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import access, ports
from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.passage import ERASED_PLACEHOLDER
from specivo.conversations.policy import EVENT_LEGAL_HOLD_CLEARED, EVENT_LEGAL_HOLD_SET, policy_for
from specivo.conversations.services import erasure, purge, retention

if TYPE_CHECKING:
    from specivo.models.user import User

#: The permission, as core names it.
PERMISSION = retention.HOLD_PERMISSION


async def set_hold(session: AsyncSession, conversation: Conversation, actor: User, *, held: bool) -> Conversation:
    """Set or clear the hold; no change and no audit row when it is so already."""
    await access.guard(session, actor, PERMISSION, conversation.project_id, conversation=conversation)
    if held:
        if not await ports.access().lock_project(session, conversation.project_id):
            raise access.conversation_not_found()
        await policy_for(conversation.kind).lock_owner(session, conversation)
    locked = await access.recheck_under_lock(session, actor, PERMISSION, conversation)
    if locked.legal_hold == held:
        return locked
    if held:
        await erasure.refuse_while_running(session, locked)
    locked.legal_hold = held
    await session.flush()
    if not held:
        await purge.forget_replaced(session, locked, (), ERASED_PLACEHOLDER, actor.id, by_import=True)
    await ports.journal().audit(session, locked, actor, EVENT_LEGAL_HOLD_SET if held else EVENT_LEGAL_HOLD_CLEARED, {})
    return locked


async def shown_to(session: AsyncSession, conversation: Conversation, reader: User) -> bool | None:
    """Whether it is held, for a reader who may set a hold; None for anybody else."""
    if await access.may_write(session, reader, conversation.project_id, PERMISSION):
        return conversation.legal_hold
    return None


async def held(session: AsyncSession) -> list[Conversation]:
    """Every conversation on hold, by project and number. Not a read check: who may know of a hold is the caller's."""
    rows = await session.scalars(
        select(Conversation)
        .where(Conversation.legal_hold)
        .order_by(Conversation.project_id, Conversation.kind, Conversation.number)
    )
    return list(rows)
