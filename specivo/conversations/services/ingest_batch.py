"""What the events of one ingest call share: the known messages, speakers and threads, and what the call did.

Everything known is read once for the whole batch, under the conversation's
row lock, which every writer of these rows holds. An event that fails is
undone alone: the caller puts :meth:`Batch.known` back (:meth:`Batch.restore`).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation, MessageKey, Thread
from specivo.conversations.models.identity import ChatIdentity
from specivo.conversations.models.passage import Passage, Speaker, normalize_label
from specivo.conversations.models.source import Source
from specivo.conversations.schemas.ingest import (
    DeleteEvent,
    EventOut,
    MemberEvent,
    MessageEvent,
    NoticeEvent,
    ReactionEvent,
    Sender,
    ThreadIn,
)
from specivo.conversations.services import chat_text
from specivo.conversations.services.ingest_hooks import IngestedMessage
from specivo.core.constants import TRANSCRIPT_MAX_SPEAKER_CHARS

if TYPE_CHECKING:
    from specivo.models.user import User

type AnyEvent = MessageEvent | DeleteEvent | ReactionEvent | MemberEvent | NoticeEvent

STORED: Final = "stored"
UPDATED: Final = "updated"
DUPLICATE: Final = "duplicate"
STALE: Final = "stale"
INVALID: Final = "invalid"
DROPPED: Final = "dropped"
#: Not taken because of a pause or a missing notice, and sent again later: it has no count of its own, only
#: ``events`` includes it.
PAUSED: Final = "paused"
RESULTS: Final = (STORED, UPDATED, DUPLICATE, STALE, INVALID, DROPPED)

REASON_TOO_OLD = "too_old_for_retention"
REASON_REDACTED = "redacted"
REASON_EXPIRED = "expired"
REASON_DELETED = "deleted"
REASON_UNKNOWN = "unknown_message"

#: The label of an account that sent no name: its id can be a phone number.
UNNAMED = "Unknown sender"


@dataclass(frozen=True, slots=True)
class Key:
    """What ``conv.message_keys`` says about a message."""

    passage_id: uuid.UUID | None
    number: int | None
    version: int
    state: str
    imported: bool = False
    #: A person made it part of a request while only a file had it.
    marked: bool = False


@dataclass(frozen=True, slots=True)
class Account:
    """The speaker of a sender's account: its label, and whether anybody or anything said who it is."""

    speaker_id: int
    label: str
    mapped: bool
    is_bot: bool = False


class Former(NamedTuple):
    """A retired speaker, and the period of its account it stands for."""

    started_at: datetime | None  # None: from the account's first message on
    retired_at: datetime
    speaker_id: int


type Retired = tuple[Former, ...]


@dataclass(frozen=True, slots=True)
class Seen:
    """What the batch says about an account: when it was active, its names sent last, whether it wrote and is a bot."""

    first: datetime
    last: datetime
    display_name: str | None
    username: str | None
    wrote: bool
    is_bot: bool = False

    def merged(self, other: Seen) -> Seen:
        older, newer = (self, other) if other.last >= self.last else (other, self)
        return Seen(
            first=min(self.first, other.first),
            last=newer.last,
            display_name=newer.display_name or older.display_name,
            username=newer.username or older.username,
            wrote=self.wrote or other.wrote,
            is_bot=self.is_bot or other.is_bot,
        )


class Reaction(NamedTuple):
    """A reaction the batch added to a message."""

    number: int
    speaker_id: int
    at: datetime


class Known(NamedTuple):
    """What :meth:`Batch.known` keeps."""

    speakers: dict[str, Account]
    retired: dict[str, Retired]
    threads: dict[str, int]
    seen: dict[str, Seen]
    #: How many messages were changed, removed and deleted.
    done: tuple[int, int, int]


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
    #: The retired speakers of those accounts.
    retired: dict[str, Retired]
    #: Since when each of those accounts is whose it is now; absent before a second change of its link.
    periods: dict[str, datetime]
    #: Why only deletions are taken (a pause, or no notice anywhere yet), None when everything is.
    paused: str | None
    #: Whether the source's chats have to be told before they are recorded (``chat_notice``).
    notice_required: bool
    #: The accounts whose events are not stored, and why (``erasure_blocks``).
    unrecorded: dict[str, str]
    #: The threads the batch names, by their id at the source.
    threads: dict[str, int]
    #: Read from an export file, which only adds messages (``ingest.store_history``).
    imported: bool = False
    #: For an import: since when an account that was not recorded once is recorded again.
    recorded_since: dict[str, datetime] = field(default_factory=dict)
    #: The accounts that did something in the batch.
    seen: dict[str, Seen] = field(default_factory=dict)
    stored: list[IngestedMessage] = field(default_factory=list)
    updated: list[IngestedMessage] = field(default_factory=list)
    #: Those of ``updated`` whose words, sender or thread changed, and those hidden because the source deleted them.
    changed: list[IngestedMessage] = field(default_factory=list)
    removed: list[IngestedMessage] = field(default_factory=list)
    #: The numbers of the messages only a file had brought, which the source has now sent too.
    claimed: list[int] = field(default_factory=list)
    reactions: list[Reaction] = field(default_factory=list)
    #: The numbers of the messages deleted at the source.
    deleted: list[int] = field(default_factory=list)
    #: The numbers of the messages whose edit was not taken because something in them is hidden.
    suppressed: set[int] = field(default_factory=set)
    #: The numbers of the messages only a file had brought, which were deleted here and which the source sent now.
    kept_deleted: set[int] = field(default_factory=set)
    #: Those of ``claimed`` that the source first sent as an edit, however old they are.
    claimed_by_edit: set[int] = field(default_factory=set)
    #: Messages of a file that were hidden or deleted here, and the source's other message that has their id now.
    replaced: dict[int, int] = field(default_factory=dict)
    #: External ids whose answers, or whose own answered message, may now be known.
    reply_ids: set[str] = field(default_factory=set)
    #: Whether the chat has another notice now, or the same one pinned or unpinned.
    notice_changed: bool = False
    #: The notices the chat did not have yet, as the audit names them.
    notices: list[dict[str, Any]] = field(default_factory=list)
    #: The numbers of the known messages with hidden text.
    redacted: set[int] = field(default_factory=set)

    def known(self) -> Known:
        """A copy of what an event may add before it fails."""
        done = len(self.changed), len(self.removed), len(self.deleted)
        return Known(dict(self.speakers), dict(self.retired), dict(self.threads), dict(self.seen), done)

    def restore(self, known: Known) -> None:
        self.speakers, self.retired, self.threads, self.seen, (changed, removed, deleted) = known
        del self.changed[changed:], self.removed[removed:], self.deleted[deleted:]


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
            MessageKey.external_id,
            MessageKey.passage_id,
            MessageKey.number,
            MessageKey.version,
            MessageKey.state,
            MessageKey.imported,
            MessageKey.marked,
        ).where(
            MessageKey.conversation_id == conversation_id,
            MessageKey.external_id.in_({e.external_id for e in events if not isinstance(e, MemberEvent | NoticeEvent)}),
        )
    )
    return {r.external_id: Key(r.passage_id, r.number, r.version, r.state, r.imported, r.marked) for r in rows}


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
            imported=key.imported,
            marked=key.marked,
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


def sender_of(event: AnyEvent) -> str | None:
    """The account an event comes from; a deletion and a notice name none."""
    if isinstance(event, DeleteEvent | NoticeEvent) or event.sender is None:
        return None
    return event.sender.external_user_id


def senders(events: Sequence[AnyEvent]) -> set[str]:
    return {account for event in events if (account := sender_of(event)) is not None}


async def known_speakers(
    session: AsyncSession, chat: Conversation, events: Sequence[AnyEvent]
) -> tuple[dict[str, Account], dict[str, Retired], dict[str, datetime]]:
    """Of the accounts that wrote *events*: ``speakers``, ``retired`` and ``periods`` of :class:`Batch`."""
    accounts = senders(events)
    known: dict[str, Account] = {}
    retired: dict[str, Retired] = {}
    if not accounts:
        return known, retired, {}
    rows = await session.execute(
        select(
            Speaker.external_user_id,
            Speaker.id,
            Speaker.label,
            Speaker.mapped_by,
            Speaker.is_bot,
            Speaker.period_started_at,
            Speaker.retired_at,
        ).where(Speaker.conversation_id == chat.id, Speaker.external_user_id.in_(accounts))
    )
    for account, speaker_id, label, mapped_by, is_bot, started_at, retired_at in rows.all():
        if retired_at is None:
            known[str(account)] = Account(speaker_id, label, mapped_by is not None, is_bot)
        else:
            retired[str(account)] = (*retired.get(str(account), ()), Former(started_at, retired_at, speaker_id))
    changed = await session.execute(
        select(ChatIdentity.external_user_id, ChatIdentity.period_started_at).where(
            ChatIdentity.source_id == chat.source_id,
            ChatIdentity.external_user_id.in_(accounts),
            ChatIdentity.period_started_at.is_not(None),
        )
    )
    return known, retired, {account: since for account, since in changed.all() if since is not None}


async def speaker_of(batch: Batch, sender: Sender, at: datetime, *, wrote: bool = False) -> int:
    """The speaker of the sender's account, active *at* that time; a new one is mapped to nobody.

    What was done before the account's link changed belongs to who had it
    then, whenever it arrives: to a retired speaker, which it tells nothing
    new about. A changed name, and who the account is, are settled after the
    batch (:mod:`specivo.conversations.services.chat_identities`).
    """
    former = await _former_speaker(batch, sender, at)
    if former is not None:
        return former
    display_name, username = (
        chat_text.one_line(name, TRANSCRIPT_MAX_SPEAKER_CHARS) for name in (sender.display_name, sender.username)
    )
    account = sender.external_user_id
    seen = Seen(at, at, display_name, username, wrote, sender.is_bot)
    batch.seen[account] = batch.seen[account].merged(seen) if account in batch.seen else seen
    known = batch.speakers.get(account)
    if known is not None:
        return known.speaker_id
    label = display_name or username or UNNAMED
    speaker = await _add_speaker(batch, sender, label, _present_since(batch, account))
    batch.speakers[account] = Account(speaker.id, label, mapped=False, is_bot=sender.is_bot)
    return speaker.id


async def _former_speaker(batch: Batch, sender: Sender, at: datetime) -> int | None:
    """The speaker of whoever had the account *at* that time, None when it is the present period."""
    account = sender.external_user_id
    retired = batch.retired.get(account, ())
    for former in retired:
        if (former.started_at is None or former.started_at <= at) and at < former.retired_at:
            return former.speaker_id
    since = batch.periods.get(account)
    if since is None or at >= since:
        return None
    # Whoever had it then wrote nothing here so far, and nobody knows who it was: a speaker of its own, mapped
    # to nobody, for the time between the known ones.
    start = max((former.retired_at for former in retired if former.retired_at <= at), default=None)
    end = min([since, *(f.started_at for f in retired if f.started_at is not None and f.started_at > at)])
    speaker = await _add_speaker(batch, sender, _name_of(sender) or UNNAMED, start, end)
    batch.retired[account] = (*retired, Former(start, end, speaker.id))
    return speaker.id


def _present_since(batch: Batch, account: str) -> datetime | None:
    """When the present period of the account begins in this chat, None for its first message.

    A first link leaves no time on the account, but may have ended a speaker mapped to somebody else.
    """
    ends = [former.retired_at for former in batch.retired.get(account, ())]
    since = batch.periods.get(account)
    return max([*ends, *([since] if since is not None else [])], default=None)


async def _add_speaker(
    batch: Batch, sender: Sender, label: str, started_at: datetime | None, retired_at: datetime | None = None
) -> Speaker:
    speaker = Speaker(
        conversation_id=batch.conversation.id,
        label=label,
        label_normalized=normalize_label(label),
        external_user_id=sender.external_user_id,
        is_bot=sender.is_bot,
        period_started_at=started_at,
        retired_at=retired_at,
    )
    batch.session.add(speaker)
    await batch.session.flush()
    return speaker


def _name_of(sender: Sender) -> str | None:
    names = (chat_text.one_line(name, TRANSCRIPT_MAX_SPEAKER_CHARS) for name in (sender.display_name, sender.username))
    return next((name for name in names if name), None)


async def known_threads(session: AsyncSession, conversation_id: int, events: Sequence[AnyEvent]) -> dict[str, int]:
    """The threads *events* name, where there are any yet."""
    wanted = {e.thread.external_id for e in events if isinstance(e, MessageEvent) and e.thread is not None}
    if not wanted:
        return {}
    rows = await session.execute(
        select(Thread.external_thread_id, Thread.id).where(
            Thread.conversation_id == conversation_id, Thread.external_thread_id.in_(wanted)
        )
    )
    return {str(external_id): thread_id for external_id, thread_id in rows.all()}


async def thread_of(batch: Batch, sent: ThreadIn | None) -> int | None:
    """The thread a message names, a new one if need be."""
    if sent is None:
        return None
    if sent.external_id not in batch.threads:
        row = Thread(conversation_id=batch.conversation.id, external_thread_id=sent.external_id)
        batch.session.add(row)
        await batch.session.flush()
        batch.threads[sent.external_id] = row.id
    return batch.threads[sent.external_id]
