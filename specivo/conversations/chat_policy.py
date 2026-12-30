"""The ``chat`` policy: a conversation that owns itself.

A meeting's conversation follows its meeting; a chat has no other record, so
its own row says who may open it, and its members (origin ``person``) are the
truth, not a mirror.

- **access**: a write takes the steps of :mod:`specivo.conversations.access`
  with ``manage_conversations``; the owner's row lock is the conversation's;
- **reading order** by time (``reads_by_time``): messages arrive late and are
  edited at the source, and have no position;
- **no review**: a chat is a record of what was written elsewhere, so there
  is no import of a file over it, split, merge, text edit or verify, and no
  passage cap (``reviewable`` False). Redaction works as in a meeting;
- **audit and events**: a redaction is ``conversation_passage_redacted``, and
  readers get ``conversation.updated`` with the changed field ``passages``;
- **people**: mapping a speaker by hand is ``conversation_speaker_mapped`` and
  lets nobody in; an external participant only a ``members`` chat named goes
  from the directory when it stops naming them.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import exists, false, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.conversations import access, ports
from specivo.conversations.models.conversation import (
    KIND_CHAT,
    ORIGIN_PERSON,
    Conversation,
    ConversationMember,
)
from specivo.conversations.policy import (
    EVENT_CONVERSATION_PASSAGE_REDACTED,
    EVENT_CONVERSATION_SPEAKER_MAPPED,
    EVENT_SPEAKER_MAPPED,
    EVENT_TRANSCRIPT_REDACTED,
    ExpectedAccess,
    TranscriptOwner,
    not_reviewable,
    register_policy,
)
from specivo.conversations.services import identity_memory

if TYPE_CHECKING:
    from fastapi import Request

    from specivo.conversations.ports import PersonKey
    from specivo.models.user import User

#: The passage services speak of a transcript; a chat's readers are told its passages changed.
_FIELDS = {"transcript": "passages"}
_EVENTS = {
    EVENT_TRANSCRIPT_REDACTED: EVENT_CONVERSATION_PASSAGE_REDACTED,
    EVENT_SPEAKER_MAPPED: EVENT_CONVERSATION_SPEAKER_MAPPED,
}


@dataclass(slots=True)
class ChatOwner:
    """A chat as the owner of its passages: never verified, never imported."""

    conversation: Conversation
    status: str
    transcript_status: str = "none"
    verified_by_id: int | None = None
    verified_at: datetime | None = None
    transcript_warning_counts: dict[str, int] | None = None

    @property
    def id(self) -> int:
        return self.conversation.id

    @property
    def project_id(self) -> int:
        return self.conversation.project_id

    @property
    def lock_version(self) -> int:
        return self.conversation.lock_version


def _chat(owner: TranscriptOwner) -> Conversation:
    if not isinstance(owner, ChatOwner):
        raise TypeError("not the owner of a chat")
    return owner.conversation


class ChatPolicy:
    """See the module docstring."""

    kind = KIND_CHAT
    passage_cap: int | None = None
    import_text_origin = "typed"
    reviewable = False
    reads_by_time = True

    async def owner(self, session: AsyncSession, conversation: Conversation) -> TranscriptOwner:  # noqa: ARG002
        return ChatOwner(conversation, conversation.status)

    async def lock_owner(self, session: AsyncSession, conversation: Conversation) -> TranscriptOwner:
        # The owner is the conversation, whose row lock every caller takes next (after the users' where it needs them).
        return await self.owner(session, conversation)

    async def begin_write(self, session: AsyncSession, conversation: Conversation, actor: User) -> TranscriptOwner:
        await access.guard(session, actor, access.MANAGE, conversation.project_id, conversation=conversation)
        locked = await access.recheck_under_lock(session, actor, access.MANAGE, conversation)
        return ChatOwner(locked, locked.status)

    async def begin_import(
        self,
        session: AsyncSession,  # noqa: ARG002
        conversation: Conversation,  # noqa: ARG002
        actor: User,  # noqa: ARG002
        request: Request | None,  # noqa: ARG002
    ) -> TranscriptOwner:
        raise not_reviewable()

    async def confirm_after_write(self, session: AsyncSession, owner: TranscriptOwner, actor: User) -> None:
        await access.person_opens(session, actor, access.MANAGE, _chat(owner))

    def passage_time(self, owner: TranscriptOwner, start_ms: int | None) -> datetime:  # noqa: ARG002
        return self.base_time(owner)

    def base_time(self, owner: TranscriptOwner) -> datetime:
        chat = _chat(owner)
        return chat.last_message_at or chat.created_at

    async def audit(
        self, session: AsyncSession, owner: TranscriptOwner, actor: User, event: str, details: dict[str, Any]
    ) -> None:
        await ports.journal().audit(session, _chat(owner), actor, _EVENTS[event], details)

    async def audit_refusal(
        self, session: AsyncSession, owner: TranscriptOwner, actor: User, event: str, details: dict[str, Any]
    ) -> None:
        """Nothing: the only refusals audited this way are an import's, which a chat does not take."""

    async def announce(self, session: AsyncSession, owner: TranscriptOwner, actor: User, fields: list[str]) -> None:
        chat = _chat(owner)
        readers = await access.reader_ids(session, chat)
        await ports.journal().changed(session, chat, actor, readers, [_FIELDS.get(f, f) for f in fields])

    async def announce_import(self, session: AsyncSession, owner: TranscriptOwner, actor: User) -> None:
        await self.announce(session, owner, actor, ["transcript"])

    async def announce_speakers(self, session: AsyncSession, owner: TranscriptOwner, actor: User) -> None:
        await self.announce(session, owner, actor, ["speakers"])

    def roster_user_clause(self, owner: TranscriptOwner, user_id: Any) -> ColumnElement[bool]:
        return exists(
            select(ConversationMember.id).where(
                ConversationMember.conversation_id == owner.id, ConversationMember.user_id == user_id
            )
        )

    def roster_external_clause(
        self,
        owner: TranscriptOwner,  # noqa: ARG002
        external_participant_id: Any,  # noqa: ARG002
    ) -> ColumnElement[bool]:
        return false()

    async def add_to_roster(
        self,
        session: AsyncSession,  # noqa: ARG002
        owner: TranscriptOwner,  # noqa: ARG002
        key: PersonKey,  # noqa: ARG002
        actor: User,  # noqa: ARG002
    ) -> bool:
        """Never: naming a speaker must not let anybody into a chat; members are added on purpose."""
        return False

    async def prune_external_people(self, session: AsyncSession, owner: TranscriptOwner, ids: Sequence[int]) -> None:
        """Forget those no chat of the project names any more (``identity_memory.let_go``)."""
        await identity_memory.let_go(session, _chat(owner), ids)

    async def expected_access(self, session: AsyncSession, conversation: Conversation) -> ExpectedAccess:
        """What the chat says itself: there is no other record it could have drifted from."""
        rows = await session.execute(
            select(ConversationMember.user_id, ConversationMember.role).where(
                ConversationMember.conversation_id == conversation.id, ConversationMember.origin == ORIGIN_PERSON
            )
        )
        return ExpectedAccess(
            access=conversation.access, origin=ORIGIN_PERSON, roles={uid: role for uid, role in rows.all()}
        )


register_policy(ChatPolicy())
