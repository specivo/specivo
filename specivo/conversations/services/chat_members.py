"""The members a verified link gives a chat, and takes back.

Whoever proved that an account of a source is theirs reads the chats that
account writes in anyway, so they become members of them: plain members with
the origin ``verified_identity``, never owners. People decide over it:

- somebody who is a member already keeps their row as it is;
- somebody taken out by hand stays out (``conv.member_removals``) until they
  are added by hand;
- when the link goes, only a row it gave goes. A role changed by hand makes
  the row a person's (``chat_service``).

Callers hold the conversation's row lock, and the users' before it.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING, Any

from sqlalchemy import String, delete, func, literal, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import access, ports
from specivo.conversations.models.conversation import (
    ORIGIN_VERIFIED_IDENTITY,
    ROLE_MEMBER,
    Conversation,
    ConversationMember,
)
from specivo.conversations.models.identity import MemberRemoval
from specivo.conversations.policy import EVENT_CONVERSATION_MEMBERS_CHANGED
from specivo.core.sql_ids import id_rows

if TYPE_CHECKING:
    from specivo.models.user import User


async def add_verified(session: AsyncSession, chat: Conversation, user_ids: Collection[int], actor: User) -> set[int]:
    """Make *user_ids* members of *chat* by their verified links; those who became one."""
    if not user_ids:
        return set()
    wanted = id_rows(ConversationMember.user_id, user_ids).c.node
    taken_out = select(MemberRemoval.user_id).where(
        MemberRemoval.conversation_id == chat.id, MemberRemoval.user_id == wanted
    )
    rows = select(
        literal(chat.id, ConversationMember.conversation_id.type),
        wanted,
        literal(ROLE_MEMBER, String),
        literal(ORIGIN_VERIFIED_IDENTITY, String),
    ).where(~taken_out.exists())
    stmt = (
        pg_insert(ConversationMember)
        .from_select(["conversation_id", "user_id", "role", "origin"], rows)
        .on_conflict_do_nothing(constraint="uq_conversation_members_conversation_user")
        .returning(ConversationMember.user_id)
    )
    added = set(await session.scalars(stmt))
    if added:
        await _changed(session, chat, actor, added=added)
    return added


async def withdraw_verified(session: AsyncSession, chat: Conversation, user_id: int, actor: User) -> bool:
    """Take back the membership a verified link gave *user_id*; whether there was one."""
    gone = await session.scalar(
        delete(ConversationMember)
        .where(
            ConversationMember.conversation_id == chat.id,
            ConversationMember.user_id == user_id,
            ConversationMember.origin == ORIGIN_VERIFIED_IDENTITY,
        )
        .returning(ConversationMember.user_id)
    )
    if gone is None:
        return False
    await _changed(session, chat, actor, removed={user_id})
    return True


async def note_by_hand(
    session: AsyncSession, chat: Conversation, *, added: Collection[int], removed: Collection[int]
) -> None:
    """Remember whom a person took out, and forget it for those a person added."""
    if added:
        await session.execute(
            delete(MemberRemoval).where(MemberRemoval.conversation_id == chat.id, MemberRemoval.user_id.in_(added))
        )
    if removed:
        await session.execute(
            pg_insert(MemberRemoval)
            .values([{"conversation_id": chat.id, "user_id": uid} for uid in sorted(removed)])
            .on_conflict_do_nothing()
        )


async def _changed(
    session: AsyncSession,
    chat: Conversation,
    actor: User,
    *,
    added: Collection[int] = (),
    removed: Collection[int] = (),
) -> None:
    # The list is part of the conversation: its version moves, so a stale page's change is refused.
    chat.updated_at = func.now()
    await session.flush()
    await session.refresh(chat)
    details: dict[str, Any] = {
        "access": chat.access,
        "status": chat.status,
        "added": sorted(added),
        "removed": sorted(removed),
        "role_changed": [],
        "origin": ORIGIN_VERIFIED_IDENTITY,
    }
    journal = ports.journal()
    await journal.audit(session, chat, actor, EVENT_CONVERSATION_MEMBERS_CHANGED, details)
    readers = await access.reader_ids(session, chat) | set(removed)
    await journal.changed(session, chat, actor, readers, ["members"])
