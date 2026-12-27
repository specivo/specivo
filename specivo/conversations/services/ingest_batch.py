"""What the events of one ingest call share: the known messages, speakers and threads, and what the call did.

Everything known is read once for the whole batch, under the conversation's
row lock, which every writer of these rows holds. An event that fails is
undone alone: the caller puts :meth:`Batch.known` back (:meth:`Batch.restore`).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation, MessageKey, Thread
from specivo.conversations.models.passage import Passage, Speaker, normalize_label
from specivo.conversations.models.source import Source
from specivo.conversations.schemas.ingest import (
    DeleteEvent,
    EventOut,
    MemberEvent,
    MessageEvent,
    ReactionEvent,
    Sender,
    ThreadIn,
)
from specivo.conversations.services import chat_text
from specivo.conversations.services.ingest_hooks import IngestedMessage
from specivo.core.constants import TRANSCRIPT_MAX_SPEAKER_CHARS

if TYPE_CHECKING:
    from specivo.models.user import User

type AnyEvent = MessageEvent | DeleteEvent | ReactionEvent | MemberEvent

STORED: Final = "stored"
UPDATED: Final = "updated"
DUPLICATE: Final = "duplicate"
STALE: Final = "stale"
INVALID: Final = "invalid"
DROPPED: Final = "dropped"
RESULTS: Final = (STORED, UPDATED, DUPLICATE, STALE, INVALID, DROPPED)

REASON_TOO_OLD = "too_old_for_retention"
REASON_REDACTED = "redacted"
REASON_EXPIRED = "expired"
REASON_DELETED = "deleted"
REASON_UNKNOWN = "unknown_message"

#: The label of an account that sent no name: its id can be a phone number.
UNNAMED = "Unknown sender"
THREAD_TITLE_MAX = 255


@dataclass(frozen=True, slots=True)
class Key:
    """What ``conv.message_keys`` says about a message."""

    passage_id: uuid.UUID | None
    number: int | None
    version: int
    state: str


@dataclass(frozen=True, slots=True)
class Account:
    """The speaker of a sender's account, and whether it has a name yet."""

    speaker_id: int
    named: bool


@dataclass(frozen=True, slots=True)
class ThreadState:
    """A thread, its title and the message the title came from."""

    id: int
    title: str | None = None
    title_at: datetime | None = None
    title_number: int | None = None


@dataclass(slots=True)
class Batch:
    """See the module docstring."""

    session: AsyncSession
    conversation: Conversation
    source: Source
    actor: User
    batch_id: int
    floor: datetime | None
    #: Events after this have a wrong clock.
    latest: datetime
    #: Events before this are too old for any chat.
    oldest: datetime
    #: The known messages among the batch's, by external id.
    keys: dict[str, Key]
    speakers: dict[str, Account]
    threads: dict[str, ThreadState]
    stored: list[IngestedMessage] = field(default_factory=list)
    updated: list[IngestedMessage] = field(default_factory=list)
    #: Those of ``updated`` whose words changed, and those hidden because the source deleted them.
    changed: list[IngestedMessage] = field(default_factory=list)
    removed: list[IngestedMessage] = field(default_factory=list)
    #: The numbers of the messages deleted at the source.
    deleted: list[int] = field(default_factory=list)
    #: The numbers of the messages whose edit was not taken because something in them is hidden.
    suppressed: set[int] = field(default_factory=set)
    #: External ids whose answers, or whose own answered message, may now be known.
    reply_ids: set[str] = field(default_factory=set)
    #: The numbers of the known messages with hidden text.
    redacted: set[int] = field(default_factory=set)
    #: The threads whose title is newer than the stored one.
    renamed: set[str] = field(default_factory=set)

    def known(self) -> tuple[dict[str, Account], dict[str, ThreadState]]:
        """A copy of what an event may add before it fails."""
        return dict(self.speakers), dict(self.threads)

    def restore(self, known: tuple[dict[str, Account], dict[str, ThreadState]]) -> None:
        self.speakers, self.threads = known

    def forget_title(self, number: int) -> None:
        """Message *number* is deleted: no thread takes the title it brought from this batch either."""
        self.threads = {k: ThreadState(t.id) if t.title_number == number else t for k, t in self.threads.items()}


def dropped(out: EventOut, reason: str) -> EventOut:
    out.result, out.reason = DROPPED, reason
    return out


async def passage_of(batch: Batch, key: Key) -> Passage | None:
    """The message *key* names; None when its month is gone."""
    if key.passage_id is None:
        return None
    return await batch.session.scalar(
        select(Passage).where(Passage.kind == batch.conversation.kind, Passage.id == key.passage_id)
    )


# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------


async def known_keys(session: AsyncSession, conversation_id: int, events: Sequence[AnyEvent]) -> dict[str, Key]:
    """The stored messages among *events*."""
    rows = await session.execute(
        select(
            MessageKey.external_id, MessageKey.passage_id, MessageKey.number, MessageKey.version, MessageKey.state
        ).where(
            MessageKey.conversation_id == conversation_id,
            MessageKey.external_id.in_({e.external_id for e in events if not isinstance(e, MemberEvent)}),
        )
    )
    return {r.external_id: Key(r.passage_id, r.number, r.version, r.state) for r in rows}


async def add_key(batch: Batch, external_id: str, key: Key) -> None:
    """Record a message id for the first time.

    Nobody else can have added it since it was looked up, under the
    conversation's lock. If somebody did, the primary key fails the whole
    call, and the bot's retry finds the message.
    """
    await batch.session.execute(
        insert(MessageKey).values(
            conversation_id=batch.conversation.id,
            external_id=external_id,
            passage_id=key.passage_id,
            number=key.number,
            version=key.version,
            state=key.state,
        )
    )


async def set_key(batch: Batch, external_id: str, **values: Any) -> None:
    await batch.session.execute(
        update(MessageKey)
        .where(MessageKey.conversation_id == batch.conversation.id, MessageKey.external_id == external_id)
        .values(**values)
        .execution_options(synchronize_session=False)
    )


# ---------------------------------------------------------------------------
# Speakers and threads
# ---------------------------------------------------------------------------


async def known_speakers(session: AsyncSession, conversation_id: int, events: Sequence[AnyEvent]) -> dict[str, Account]:
    """The speakers of the accounts that wrote *events*, where there are any yet."""
    accounts = {e.sender.external_user_id for e in events if not isinstance(e, DeleteEvent) and e.sender is not None}
    if not accounts:
        return {}
    rows = await session.execute(
        select(Speaker.external_user_id, Speaker.id, Speaker.label).where(
            Speaker.conversation_id == conversation_id, Speaker.external_user_id.in_(accounts)
        )
    )
    return {str(account): Account(speaker_id, label != UNNAMED) for account, speaker_id, label in rows.all()}


async def speaker_of(batch: Batch, sender: Sender) -> int:
    """The speaker of the sender's account, a new one mapped to nobody."""
    known = batch.speakers.get(sender.external_user_id)
    if known is not None and known.named:
        return known.speaker_id
    names = (chat_text.one_line(name, TRANSCRIPT_MAX_SPEAKER_CHARS) for name in (sender.display_name, sender.username))
    name = next(filter(None, names), None)
    label = name or UNNAMED
    if known is not None:
        if name is not None:  # the account's first message had no name
            await batch.session.execute(
                update(Speaker)
                .where(Speaker.id == known.speaker_id)
                .values(label=label, label_normalized=normalize_label(label))
            )
            batch.speakers[sender.external_user_id] = replace(known, named=True)
        return known.speaker_id
    speaker = Speaker(
        conversation_id=batch.conversation.id,
        label=label,
        label_normalized=normalize_label(label),
        external_user_id=sender.external_user_id,
        is_bot=sender.is_bot,
    )
    batch.session.add(speaker)
    await batch.session.flush()
    batch.speakers[sender.external_user_id] = Account(speaker.id, name is not None)
    return speaker.id


async def known_threads(
    session: AsyncSession, conversation_id: int, events: Sequence[AnyEvent]
) -> dict[str, ThreadState]:
    """The threads *events* name, where there are any yet."""
    wanted = {e.thread.external_id for e in events if isinstance(e, MessageEvent) and e.thread is not None}
    if not wanted:
        return {}
    rows = await session.execute(
        select(Thread.external_thread_id, Thread.id, Thread.title, Thread.title_at, Thread.title_number).where(
            Thread.conversation_id == conversation_id, Thread.external_thread_id.in_(wanted)
        )
    )
    return {str(external_id): ThreadState(tid, title, at, number) for external_id, tid, title, at, number in rows.all()}


async def thread_of(batch: Batch, sent: ThreadIn | None, at: datetime, number: int) -> int | None:
    """The thread of message *number*, sent *at*, a new one if need be.

    The latest message with a title names it (of two sent at the same time,
    the higher number), and an edit of that message can rename it. A title
    sent again belongs to the message that brought it first, so it goes with
    that one.
    """
    if sent is None:
        return None
    title = chat_text.one_line(sent.title, THREAD_TITLE_MAX)
    known = batch.threads.get(sent.external_id)
    if known is None:
        row = Thread(
            conversation_id=batch.conversation.id,
            external_thread_id=sent.external_id,
            title=title,
            title_at=at if title is not None else None,
            title_number=number if title is not None else None,
        )
        batch.session.add(row)
        await batch.session.flush()
        batch.threads[sent.external_id] = ThreadState(row.id, title, row.title_at, row.title_number)
        return row.id
    if title is not None and (known.title_at is None or (at, number) >= (known.title_at, known.title_number or 0)):
        batch.threads[sent.external_id] = ThreadState(
            known.id, title, at, known.title_number if title == known.title else number
        )
        batch.renamed.add(sent.external_id)
    return known.id


async def store_titles(batch: Batch) -> None:
    for external_id in sorted(batch.renamed & batch.threads.keys()):
        thread = batch.threads[external_id]
        await batch.session.execute(
            update(Thread)
            .where(Thread.id == thread.id)
            .values(title=thread.title, title_at=thread.title_at, title_number=thread.title_number)
        )
