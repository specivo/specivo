"""Deleting a chat message: its text goes for good, or is hidden from all but administrators.

- :func:`purge`: the message keeps its row, number, time, sender and thread,
  so answers and links still find it, but its text reads ``[deleted]``. No
  word of it stays in this schema: its attachments and reactions go, and the
  texts in its history, the originals its redactions kept and the redactions'
  own text with them (``purge.forget_history``). Old row
  versions, the WAL and backups are out of reach, as for a purged redaction.
- :func:`hide`: a redaction of the whole message, reason ``source_deleted``;
  a signed-in administrator can still read it.

The source says that a message was deleted, and its setting
``on_source_delete`` chooses. A person with ``manage_conversations`` deletes
one here with :func:`delete_message`, always for good; when text of it is
hidden, only who may purge a redaction (``redaction_rights.require_purge``),
since the words kept for administrators go too. A deletion in the chat is not
held up by that: ``purge`` promises that no copy stays, and a source that
should keep one is set to ``hide``. A legal hold is stronger than both: a person's
deletion is refused (409), and the source's only hides (:func:`at_source`). Either way the
message's key is ``deleted``: nothing the source sends later brings it back.

The caller holds the conversation's row lock and audits
(``conversation_passage_deleted``: numbers, never text).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import ports
from specivo.conversations.ids import timestamp_of
from specivo.conversations.models.conversation import Conversation, MessageKey
from specivo.conversations.models.passage import DELETED_PLACEHOLDER, REDACTED_PLACEHOLDER, STATE_DELETED, Passage
from specivo.conversations.policy import EVENT_CONVERSATION_PASSAGE_DELETED, TranscriptOwner, policy_for
from specivo.conversations.services import (
    ingest_hooks,
    message_attachments,
    message_reactions,
    passage_hooks,
    passage_revisions,
    redaction_rights,
    request_tracking,
    retention,
    transcript_redaction,
)
from specivo.conversations.services.ingest_hooks import IngestedMessage
from specivo.conversations.services.purge import forget_history
from specivo.core.exceptions import NotFoundError
from specivo.core.i18n import gettext as _

if TYPE_CHECKING:
    from specivo.models.user import User

PURGE = "purge"
HIDE = "hide"
BY_PERSON = "person"
BY_SOURCE = "source"


async def audit(
    session: AsyncSession, conversation: Conversation, actor: User, numbers: list[int], **details: Any
) -> None:
    await ports.journal().audit(
        session, conversation, actor, EVENT_CONVERSATION_PASSAGE_DELETED, {"numbers": numbers, **details}
    )


async def close_key(session: AsyncSession, conversation: Conversation, external_id: str) -> None:
    """The message with this id at the source is deleted, whatever is sent about it later."""
    await session.execute(
        update(MessageKey)
        .where(MessageKey.conversation_id == conversation.id, MessageKey.external_id == external_id)
        .values(state=STATE_DELETED)
        .execution_options(synchronize_session=False)
    )


async def purge(session: AsyncSession, conversation: Conversation, passage: Passage, actor: User, origin: str) -> None:
    """Delete the message for good; *origin* says who wanted it."""
    old_length = len(passage.text)
    passage.text, passage.state, passage.truncated = DELETED_PLACEHOLDER, STATE_DELETED, False
    passage_revisions.record(
        session,
        conversation,
        actor,
        "delete",
        at=timestamp_of(passage.id),
        passage_number=passage.number,
        details={"origin": origin},
    )
    await session.flush()
    await forget_history(session, conversation, {passage.number}, DELETED_PLACEHOLDER, actor.id)
    await message_attachments.remove(session, passage)
    await message_reactions.remove(session, passage)
    if passage.external_id is not None:
        await close_key(session, conversation, passage.external_id)
    # For what points at the message, the whole text was replaced by a placeholder.
    await passage_hooks.on_redact(session, passage.id, 0, old_length, len(DELETED_PLACEHOLDER))


async def hide(
    session: AsyncSession, conversation: Conversation, owner: TranscriptOwner, passage: Passage, actor: User
) -> None:
    """Hide the message its source deleted; what a person had hidden of it already stays hidden."""
    what = transcript_redaction.Hide(passage.number, passage, reason=transcript_redaction.REASON_SOURCE_DELETED)
    redaction = await transcript_redaction.apply(session, conversation, owner, actor, what)
    if passage.external_id is not None:
        await close_key(session, conversation, passage.external_id)
    if redaction is not None and redaction.text is not None:
        await passage_hooks.on_redact(session, passage.id, 0, redaction.end or 0, len(REDACTED_PLACEHOLDER))


def at_source(conversation: Conversation, setting: str) -> str:
    """What a deletion at the source does here: what its *setting* says, but only hide while a legal hold keeps it."""
    return HIDE if conversation.legal_hold else setting


async def hidden_numbers(session: AsyncSession, conversation: Conversation) -> set[int]:
    """The messages deleted, here or at the source, and those with hidden text."""
    deleted = await session.scalars(
        select(Passage.number).where(
            Passage.kind == conversation.kind,
            Passage.conversation_id == conversation.id,
            Passage.state == STATE_DELETED,
        )
    )
    return set(deleted) | await transcript_redaction.redacted_numbers(session, conversation)


async def delete_message(session: AsyncSession, conversation: Conversation, number: int, actor: User) -> None:
    """A person, or an agent, deletes message *number* here; 404 for an unknown one, nothing for a deleted one.

    403 when text of it is hidden and *actor* may not purge that. All of it
    is decided under the row lock ``begin_write`` takes, which a redaction
    takes too.
    """
    policy = policy_for(conversation.kind)
    owner = await policy.begin_write(session, conversation, actor)
    passage = await session.scalar(
        select(Passage)
        .where(Passage.kind == conversation.kind, Passage.conversation_id == conversation.id, Passage.number == number)
        .execution_options(populate_existing=True)
    )
    if passage is None:
        raise NotFoundError(_("The conversation has no message with this number"))
    if passage.state == STATE_DELETED:
        return
    await retention.refuse_held(session, conversation.id, conversation.project_id, actor)
    if await transcript_redaction.redacted_among(session, conversation, [number], kept=True):
        await redaction_rights.require_purge(session, actor, conversation.project_id)
    await purge(session, conversation, passage, actor, BY_PERSON)
    await audit(session, conversation, actor, [number], mode=PURGE, origin=BY_PERSON)
    await ingest_hooks.after_change(session, conversation, removed=[IngestedMessage.of(passage)])
    requests = ["requests"] if await request_tracking.follow_deleted(session, conversation, [number]) else []
    await policy.announce(session, owner, actor, ["transcript", *requests])
