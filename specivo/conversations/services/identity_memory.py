"""Who the accounts of a source were in a project's earlier chats: the memory of chats.

Written when somebody maps a speaker by hand (:func:`remember`, a mapping
listener): an external participant is kept for the project, the source and
the account's id; a user or nobody clears it, because a mapping by hand does
not prove whose an account is. Read when the account writes in another chat
of the same project (:func:`recall`, a memory of
:mod:`~specivo.conversations.services.speaker_memory`).

A memory lasts while some chat of the project still maps a speaker to that
person (:func:`let_go`), so the directory's rule, which looks at speakers,
covers it too: nobody is kept by a memory alone.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import TYPE_CHECKING

from sqlalchemy import delete, exists, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.conversations import ports
from specivo.conversations.models.conversation import ACCESS_MEMBERS, KIND_CHAT, Conversation
from specivo.conversations.models.identity import IdentityMemory
from specivo.conversations.models.passage import Speaker
from specivo.conversations.ports import PersonKey
from specivo.conversations.services.speaker_memory import register_memory
from specivo.conversations.services.speaker_service import OnMapped, register_mapping_listener

if TYPE_CHECKING:
    from specivo.models.user import User


async def recall(
    session: AsyncSession, conversation: Conversation, speakers: Sequence[Speaker]
) -> dict[int, PersonKey]:
    """Who the unmapped *speakers* are to the project, by speaker id.

    In a chat open to the whole project only people such a chat names already:
    somebody known from closed chats is not shown to everybody by a machine.
    """
    accounts = {s.external_user_id: s.id for s in speakers if s.external_user_id is not None}
    if conversation.kind != KIND_CHAT or conversation.source_id is None or not accounts:
        return {}
    stmt = select(IdentityMemory.external_user_id, IdentityMemory.external_participant_id).where(
        IdentityMemory.project_id == conversation.project_id,
        IdentityMemory.source_id == conversation.source_id,
        IdentityMemory.external_user_id.in_(accounts),
    )
    if conversation.access != ACCESS_MEMBERS:
        stmt = stmt.where(_named_openly(conversation.project_id))
    rows = await session.execute(stmt)
    return {accounts[account]: ("external", person_id) for account, person_id in rows.all()}


def _named_openly(project_id: int) -> ColumnElement[bool]:
    """The remembered person is named in a chat the whole project may open already."""
    return exists(
        select(Speaker.id)
        .join(Conversation, Conversation.id == Speaker.conversation_id)
        .where(
            Conversation.project_id == project_id,
            Conversation.kind == KIND_CHAT,
            Conversation.access != ACCESS_MEMBERS,
            Speaker.external_participant_id == IdentityMemory.external_participant_id,
        )
        .correlate(IdentityMemory)
    )


async def remember(
    session: AsyncSession,
    conversation: Conversation,
    actor: User,  # noqa: ARG001
) -> OnMapped | None:
    """What to keep of a hand mapping in a chat of a source; None for any other conversation."""
    if conversation.kind != KIND_CHAT or conversation.source_id is None:
        return None
    project_id, source_id = conversation.project_id, conversation.source_id

    async def keep(speaker: Speaker, key: PersonKey | None) -> None:
        # A retired speaker says who the account was, not who writes with it now.
        if speaker.external_user_id is not None and speaker.retired_at is None:
            await _keep(session, (project_id, source_id, speaker.external_user_id), key)

    return keep


async def _keep(session: AsyncSession, account: tuple[int, int, str], key: PersonKey | None) -> None:
    project_id, source_id, external_user_id = account
    if key is None or key[0] != "external":
        await session.execute(
            delete(IdentityMemory).where(
                IdentityMemory.project_id == project_id,
                IdentityMemory.source_id == source_id,
                IdentityMemory.external_user_id == external_user_id,
            )
        )
        return
    stmt = insert(IdentityMemory).values(
        project_id=project_id,
        source_id=source_id,
        external_user_id=external_user_id,
        external_participant_id=key[1],
    )
    await session.execute(
        stmt.on_conflict_do_update(
            constraint="identity_memory_pkey",
            set_={"external_participant_id": stmt.excluded.external_participant_id},
        )
    )


async def forget_account(session: AsyncSession, source_id: int, external_user_id: str) -> None:
    """The account's verified link changed, so it may have changed hands: no project knows it any more."""
    await session.execute(
        delete(IdentityMemory).where(
            IdentityMemory.source_id == source_id, IdentityMemory.external_user_id == external_user_id
        )
    )


async def named_in(session: AsyncSession, conversation_id: int) -> set[int]:
    """The external participants the conversation's speakers are mapped to."""
    rows = await session.scalars(
        select(Speaker.external_participant_id).where(
            Speaker.conversation_id == conversation_id, Speaker.external_participant_id.is_not(None)
        )
    )
    return {int(person_id) for person_id in rows if person_id is not None}


async def let_go(session: AsyncSession, conversation: Conversation, ids: Collection[int]) -> None:
    """External people *ids* lost a speaker of the chat: forget those no chat of the project maps any more.

    If only a chat open to its members named one of them, that person goes
    from the project's directory too, where everybody would see them now.
    The caller holds the project's guest lock (``People.lock_external_changes``).
    """
    if not ids:
        return
    still_named = (
        select(Speaker.id)
        .join(Conversation, Conversation.id == Speaker.conversation_id)
        .where(
            Conversation.project_id == conversation.project_id,
            Conversation.kind == KIND_CHAT,
            Speaker.external_participant_id == IdentityMemory.external_participant_id,
        )
        .correlate(IdentityMemory)
    )
    await session.execute(
        delete(IdentityMemory)
        .where(
            IdentityMemory.project_id == conversation.project_id,
            IdentityMemory.external_participant_id.in_(sorted(ids)),
            ~still_named.exists(),
        )
        .execution_options(synchronize_session=False)
    )
    if conversation.access == ACCESS_MEMBERS:
        await ports.people().prune_externals(session, conversation.project_id, sorted(ids))


register_memory(recall)
register_mapping_listener(remember)
