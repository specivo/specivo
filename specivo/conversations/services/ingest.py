"""Messages from a bot service: a batch of events into a chat, stored once whatever comes twice, late or in any order.

:func:`ingest` locks the source (shared) and the conversation, checks again
what the route checked (:mod:`~specivo.conversations.services.ingest_access`)
and takes the events one by one, each in a savepoint of its own, so a bad
event leaves nothing behind and does not stop the others.

One event is the whole state of one message:

- ``conv.message_keys`` decides whether the message is known: its rows are read
  for the whole batch under the conversation's lock, which every writer of them
  holds, and their primary key stands behind it. A new message takes the
  conversation's next number and becomes a passage whose id carries the time it
  was sent; an account that wrote nothing before gets a speaker.
- A known message is compared by ``version``: the same is ``duplicate``, a
  lower one ``stale``, a higher one replaces what is stored (``updated``)
  except the time, which places the message in its month. An edit that arrives
  before its message is stored as the message, and the first form is ``stale``
  when it comes.
- Only a value the database refuses makes an event ``invalid`` there. Any other
  database error fails the call, so the bot sends the batch again.
- A message with a redaction takes no new text (``dropped``, ``redacted``):
  it could bring the hidden words back. One whose passage is gone is
  ``expired``, one older than the conversation keeps is
  ``too_old_for_retention``.

Then, for the whole batch: answers and the messages they answer find each
other, whichever came first; the conversation's last message time and totals
move by plain SQL, so nobody's open edit of the chat goes stale; the batch
row (who sent it) gets its counts; the hooks run
(:mod:`~specivo.conversations.services.ingest_hooks`).
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from pydantic import ValidationError as EventInvalidError
from sqlalchemy import func, insert, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import access, ports
from specivo.conversations.ids import id_lower_bound, uuid7_at
from specivo.conversations.models.conversation import Conversation, MessageKey
from specivo.conversations.models.passage import STATE_LIVE, Passage, Speaker, normalize_label
from specivo.conversations.models.source import IngestBatch, Source
from specivo.conversations.policy import EVENT_INGESTED
from specivo.conversations.schemas.ingest import EventOut, EventsOut, FieldProblem, MessageEvent, Sender
from specivo.conversations.services import (
    conversation_service,
    ingest_access,
    ingest_hooks,
    passage_hooks,
    transcript_redaction,
)
from specivo.conversations.services.ingest_hooks import IngestedMessage
from specivo.conversations.transcripts.text import normalize
from specivo.core.constants import TRANSCRIPT_MAX_PASSAGE_CHARS, TRANSCRIPT_MAX_SPEAKER_CHARS

if TYPE_CHECKING:
    from specivo.models.user import User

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

#: How far ahead of this server's clock a message may be.
CLOCK_AHEAD = timedelta(hours=1)
#: How old a message may be. Each month with a message costs a set of partitions for good, so a bot
#: with a broken clock must not reach far back.
OLDEST = timedelta(days=3653)
#: How much earlier than the message it answers an answer may claim to be.
REPLY_SKEW = timedelta(days=1)
#: The label of an account that sent no name: its id can be a phone number.
UNNAMED = "Unknown sender"


@dataclass(frozen=True, slots=True)
class _Key:
    """What ``conv.message_keys`` says about a stored message."""

    passage_id: uuid.UUID
    number: int | None
    version: int
    state: str


@dataclass(frozen=True, slots=True)
class _Account:
    """The speaker of a sender's account, and whether it has a name yet."""

    speaker_id: int
    named: bool


@dataclass(slots=True)
class _Batch:
    """What the events of one call share, and what they did."""

    session: AsyncSession
    conversation: Conversation
    batch_id: int
    floor: datetime | None
    #: Messages sent after this have a wrong clock.
    latest: datetime
    #: Messages sent before this are too old for any chat.
    oldest: datetime
    #: The stored messages among the batch's, by external id.
    keys: dict[str, _Key]
    speakers: dict[str, _Account]
    stored: list[IngestedMessage] = field(default_factory=list)
    updated: list[IngestedMessage] = field(default_factory=list)
    #: External ids whose answers, or whose own answered message, may now be known.
    reply_ids: set[str] = field(default_factory=set)


async def open_for_events(session: AsyncSession, source: Source, external_chat_id: str, actor: User) -> Conversation:
    """Check, before the body is read, that *actor* may store messages in the chat."""
    chat = await ingest_access.open_chat(session, source, external_chat_id, actor)
    await ingest_access.require_active(session, source, chat, actor)
    return chat


async def ingest(
    session: AsyncSession, source_id: int, external_chat_id: str, events: Sequence[Any], mode: str, actor: User
) -> EventsOut:
    """Store *events* (parsed JSON, each checked here) in the order given; one result per event."""
    source = await ingest_access.open_source(session, source_id, actor, lock_for="send")
    chat = await ingest_access.open_chat(session, source, external_chat_id, actor, locked=True)
    await ingest_access.require_active(session, source, chat, actor)
    projects = await ports.facts().facts(session, {chat.project_id})
    ref = access.format_ref(chat.kind, projects[chat.project_id].key, chat.number)
    if not events:
        return EventsOut(ref=ref, results=[])

    row = await _open_batch(session, chat, len(events), mode, actor)
    parsed = [_parse(event) for event in events]
    now = datetime.now(UTC)
    batch = _Batch(
        session=session,
        conversation=chat,
        batch_id=row.id,
        floor=await ingest_hooks.retention_floor(session, chat),
        latest=now + CLOCK_AHEAD,
        oldest=now - OLDEST,
        keys=await _known_keys(session, chat.id, parsed),
        speakers=await _known_speakers(session, chat.id, parsed),
    )
    results = [await _take(batch, index, event) for index, event in enumerate(parsed)]
    await _finish(batch, row, results)
    counts = _counts(results)
    if batch.stored or batch.updated:
        await ingest_hooks.after_ingest(session, chat, batch.stored, batch.updated, mode)
    await ports.journal().audit_ingest(
        session, source.id, chat, actor, EVENT_INGESTED, {"mode": mode, **counts, "totals": chat.ingest_totals}
    )
    return EventsOut(ref=ref, results=results)


def _counts(results: Sequence[EventOut]) -> dict[str, int]:
    found = Counter(r.result for r in results)
    return {name: found[name] for name in RESULTS}


async def _open_batch(session: AsyncSession, chat: Conversation, events: int, mode: str, actor: User) -> IngestBatch:
    """The row that says who sends this batch; the messages it stores name it."""
    principal = ports.access().principal(actor)
    row = IngestBatch(
        received_at=datetime.now(UTC),
        conversation_id=chat.id,
        mode=mode,
        events=events,
        api_key_id=principal.api_key_id if principal else None,
        agent_session_id=principal.agent_session_id if principal else None,
        on_behalf_of_id=access.acts_for_person(actor),
        autonomous=bool(principal and principal.autonomous),
    )
    session.add(row)
    await session.flush()
    return row


async def _finish(batch: _Batch, row: IngestBatch, results: Sequence[EventOut]) -> None:
    """The batch's counts, the answers, and the conversation's times and totals."""
    session, chat = batch.session, batch.conversation
    counts = _counts(results)
    for name, count in counts.items():
        setattr(row, name, count)
    await session.flush()
    await _connect_replies(batch)
    totals = {name: int(chat.ingest_totals.get(name, 0)) + count for name, count in counts.items()}
    values: dict[str, Any] = {"ingest_totals": totals, "updated_at": Conversation.updated_at}
    if batch.stored:
        times = [m.occurred_at for m in batch.stored]
        values["last_message_at"] = func.greatest(Conversation.last_message_at, max(times))
        values["history_starts_at"] = func.least(Conversation.history_starts_at, min(times))
    await session.execute(
        update(Conversation)
        .where(Conversation.id == chat.id)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    await session.refresh(chat)


# ---------------------------------------------------------------------------
# One event
# ---------------------------------------------------------------------------


def _parse(event: Any) -> MessageEvent | list[FieldProblem]:
    """The event, or what is wrong with it by field; the values sent are never repeated."""
    try:
        return MessageEvent.model_validate(event)
    except EventInvalidError as exc:
        found = exc.errors(include_input=False, include_url=False, include_context=False)
        return [FieldProblem(field=".".join(map(str, e["loc"])) or "event", message=e["msg"]) for e in found[:20]]


def _event_id(event: MessageEvent | list[FieldProblem]) -> str | None:
    return event.external_id if isinstance(event, MessageEvent) else None


async def _take(batch: _Batch, index: int, event: MessageEvent | list[FieldProblem]) -> EventOut:
    out = EventOut(index=index, external_id=_event_id(event), result=INVALID)
    if isinstance(event, MessageEvent):
        problem = _content_problem(batch, event)
        if problem is None:
            return await _store(batch, out, event)
        event = [problem]
    out.errors = event
    return out


def _content_problem(batch: _Batch, event: MessageEvent) -> FieldProblem | None:
    if event.occurred_at > batch.latest:
        return FieldProblem(field="occurred_at", message="The time is in the future")
    if event.occurred_at < batch.oldest:
        return FieldProblem(field="occurred_at", message="The time is more than ten years ago")
    if not normalize(event.text):
        return FieldProblem(field="text", message="The text is empty")
    return None


async def _store(batch: _Batch, out: EventOut, event: MessageEvent) -> EventOut:
    if batch.floor is not None and event.occurred_at < batch.floor:
        return _dropped(out, REASON_TOO_OLD)
    key = batch.keys.get(event.external_id)
    if key is not None:
        out.number = key.number
        if key.state != STATE_LIVE:
            return _dropped(out, REASON_DELETED)
        if event.version <= key.version:
            out.result = DUPLICATE if event.version == key.version else STALE
            return out
    known_speakers = dict(batch.speakers)
    try:
        async with batch.session.begin_nested():
            return await (_new(batch, out, event) if key is None else _update(batch, out, event, key))
    except DBAPIError as exc:
        if not _is_bad_value(exc):
            raise  # a fault here, not in the event: the bot gets a 5xx and sends the batch again
        batch.speakers = known_speakers
        return EventOut(
            index=out.index,
            external_id=event.external_id,
            result=INVALID,
            errors=[FieldProblem(field="event", message="The message could not be stored")],
        )


def _is_bad_value(exc: DBAPIError) -> bool:
    """Whether the database refused a value (SQLSTATE class 22) that the checks let through."""
    return str(getattr(exc.orig, "sqlstate", None) or "").startswith("22")


def _dropped(out: EventOut, reason: str) -> EventOut:
    out.result, out.reason = DROPPED, reason
    return out


async def _new(batch: _Batch, out: EventOut, event: MessageEvent) -> EventOut:
    session, chat = batch.session, batch.conversation
    speaker_id = await _speaker(batch, event.sender)
    number = await conversation_service.take_numbers(session, chat, 1)
    text, truncated = _clean(event.text)
    key = _Key(uuid7_at(event.occurred_at), number, event.version, STATE_LIVE)
    # Nobody else can have added the key since it was looked up, under the conversation's lock. If
    # somebody did, the primary key fails the whole call, and the bot's retry finds the message.
    await session.execute(
        insert(MessageKey).values(
            conversation_id=chat.id,
            external_id=event.external_id,
            passage_id=key.passage_id,
            number=number,
            version=event.version,
            state=STATE_LIVE,
        )
    )
    session.add(
        Passage(
            id=key.passage_id,
            kind=chat.kind,
            conversation_id=chat.id,
            project_id=chat.project_id,
            number=number,
            speaker_id=speaker_id,
            occurred_at=event.occurred_at,
            text_origin=event.text_origin,
            external_id=event.external_id,
            source_version=event.version,
            reply_to_external_id=event.reply_to_external_id,
            truncated=truncated,
            ingest_batch_id=batch.batch_id,
            text=text,
        )
    )
    await session.flush()
    batch.keys[event.external_id] = key
    batch.stored.append(IngestedMessage(key.passage_id, number, event.occurred_at))
    batch.reply_ids.add(event.external_id)
    if event.reply_to_external_id is not None:
        batch.reply_ids.add(event.reply_to_external_id)
    out.result, out.number, out.truncated = STORED, number, truncated
    return out


async def _update(batch: _Batch, out: EventOut, event: MessageEvent, key: _Key) -> EventOut:
    """A higher version of a stored message: its state replaces the old one, but for the time it was sent."""
    session, chat = batch.session, batch.conversation
    if key.number is not None and await transcript_redaction.is_redacted(session, chat, key.number):
        return _dropped(out, REASON_REDACTED)
    passage = await session.scalar(select(Passage).where(Passage.kind == chat.kind, Passage.id == key.passage_id))
    if passage is None:
        return _dropped(out, REASON_EXPIRED)
    old_text = passage.text
    passage.text, passage.truncated = _clean(event.text)
    passage.text_origin, passage.source_version = event.text_origin, event.version
    passage.speaker_id = await _speaker(batch, event.sender)
    if passage.reply_to_external_id != event.reply_to_external_id:
        passage.reply_to_external_id, passage.reply_to_number = event.reply_to_external_id, None
    await session.flush()
    await session.execute(
        update(MessageKey)
        .where(MessageKey.conversation_id == chat.id, MessageKey.external_id == event.external_id)
        .values(version=event.version)
        .execution_options(synchronize_session=False)
    )
    if passage.text != old_text:
        await passage_hooks.on_edit(session, passage.id, old_text, passage.text)
    batch.keys[event.external_id] = replace(key, version=event.version)
    batch.updated.append(IngestedMessage(passage.id, passage.number, passage.occurred_at))
    if event.reply_to_external_id is not None:
        batch.reply_ids.add(event.reply_to_external_id)
    out.result, out.truncated = UPDATED, passage.truncated
    return out


def _clean(text: str) -> tuple[str, bool]:
    """The text as transcripts keep theirs, cut to a passage's length; whether it was cut."""
    clean = normalize(text)
    if len(clean) <= TRANSCRIPT_MAX_PASSAGE_CHARS:
        return clean, False
    return clean[:TRANSCRIPT_MAX_PASSAGE_CHARS].rstrip(), True


# ---------------------------------------------------------------------------
# Speakers and answers
# ---------------------------------------------------------------------------


async def _known_keys(
    session: AsyncSession, conversation_id: int, events: Sequence[MessageEvent | list[FieldProblem]]
) -> dict[str, _Key]:
    """The stored messages among *events*."""
    rows = await session.execute(
        select(
            MessageKey.external_id, MessageKey.passage_id, MessageKey.number, MessageKey.version, MessageKey.state
        ).where(
            MessageKey.conversation_id == conversation_id,
            MessageKey.external_id.in_({e.external_id for e in events if isinstance(e, MessageEvent)}),
        )
    )
    return {r.external_id: _Key(r.passage_id, r.number, r.version, r.state) for r in rows}


async def _known_speakers(
    session: AsyncSession, conversation_id: int, events: Sequence[MessageEvent | list[FieldProblem]]
) -> dict[str, _Account]:
    """The speakers of the accounts that wrote *events*, where there are any yet."""
    accounts = {e.sender.external_user_id for e in events if isinstance(e, MessageEvent) and e.sender is not None}
    if not accounts:
        return {}
    rows = await session.execute(
        select(Speaker.external_user_id, Speaker.id, Speaker.label).where(
            Speaker.conversation_id == conversation_id, Speaker.external_user_id.in_(accounts)
        )
    )
    return {str(account): _Account(speaker_id, label != UNNAMED) for account, speaker_id, label in rows.all()}


async def _speaker(batch: _Batch, sender: Sender | None) -> int | None:
    """The speaker of the sender's account, a new one mapped to nobody; None for what nobody sent."""
    if sender is None:
        return None
    known = batch.speakers.get(sender.external_user_id)
    if known is not None and known.named:
        return known.speaker_id
    names = (normalize(name or "") for name in (sender.display_name, sender.username))
    name = next(filter(None, names), None)
    label = (name or UNNAMED)[:TRANSCRIPT_MAX_SPEAKER_CHARS]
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
    batch.speakers[sender.external_user_id] = _Account(speaker.id, name is not None)
    return speaker.id


async def _connect_replies(batch: _Batch) -> None:
    """Give the number of the answered message to every answer this batch brought or was waited for by."""
    if not batch.reply_ids:
        return
    chat = batch.conversation
    # An answer is not older than its message, so only the months from the oldest message on are searched.
    since = min(m.occurred_at for m in (*batch.stored, *batch.updated)) - REPLY_SKEW
    await batch.session.execute(
        update(Passage)
        .where(
            Passage.kind == chat.kind,
            Passage.id >= id_lower_bound(since),
            Passage.conversation_id == chat.id,
            Passage.reply_to_external_id.in_(sorted(batch.reply_ids)),
            Passage.reply_to_number.is_(None),
            MessageKey.conversation_id == chat.id,
            MessageKey.external_id == Passage.reply_to_external_id,
            MessageKey.number.is_not(None),
        )
        .values(reply_to_number=MessageKey.number, updated_at=Passage.updated_at)
        .execution_options(synchronize_session=False)
    )
