"""Events from a bot service: a batch into a chat, stored once whatever comes twice, late or in any order.

:func:`ingest` locks the source (shared) and the conversation, checks again
what the route checked (:mod:`~specivo.conversations.services.ingest_access`)
and takes the events one by one, each in a savepoint of its own, so a bad
event leaves nothing behind and does not stop the others. Reactions are taken
after the rest of the batch, so one sent before its message still finds it;
a notice is taken first.

A ``message`` event is the whole state of one message
(:mod:`~specivo.conversations.services.ingest_messages`):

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
- What an account sends that is not recorded is ``dropped``: ``do_not_record``
  or ``erased_person`` (:mod:`~specivo.conversations.services.erasure_blocks`).
  Its deletions still count.
- A message with a redaction takes no edit (``dropped``, ``redacted``): it
  could bring the hidden words back. One whose passage is gone is
  ``expired``, one older than the conversation keeps is
  ``too_old_for_retention``, a deleted one is ``deleted``.

While the source or the chat is paused, the deletions of a batch are applied
and its other events answer ``paused``, with the code of the pause as the
reason: nothing of them is stored, so the bot keeps them and sends them again
later. A batch with no deletion is refused as a whole (409 with that code).
The same while the chat waits for its recording notice (422
``notice_required``), unless the batch reports one
(:mod:`~specivo.conversations.services.chat_notice`).

Deletions, reactions and people who join or leave:
:mod:`~specivo.conversations.services.ingest_changes`.

Then, for the whole batch: answers and the messages they answer find each
other, whichever came first; the conversation's last message time and totals
move by plain SQL, so nobody's open edit of the chat goes stale; the batch
row (who sent it) gets its counts; deletions and edits not taken are audited;
the hooks run (:mod:`~specivo.conversations.services.ingest_hooks`), and the
chat's requests follow (:mod:`~specivo.conversations.services.request_tracking`).

:func:`store_history` takes the messages of an export file the same way
(:mod:`~specivo.conversations.services.history_import`), with every rule
above. A file is not the chat, though: anybody can have changed it, and it can
be old. So it only adds messages. One that is stored already is ``duplicate``
whatever the file says, an account that is known keeps its names, and
nothing newer than now is taken.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from pydantic import TypeAdapter
from pydantic import ValidationError as EventInvalidError
from sqlalchemy import func, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import access, ports
from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.source import (
    MODE_BACKFILL,
    ORIGIN_IMPORT,
    ORIGIN_SOURCE,
    IngestBatch,
    Source,
)
from specivo.conversations.policy import EVENT_EDIT_SUPPRESSED, EVENT_INGESTED, policy_for
from specivo.conversations.schemas.ingest import (
    DeleteEvent,
    Event,
    EventOut,
    EventsOut,
    FieldProblem,
    MemberEvent,
    MessageEvent,
    NoticeEvent,
    ReactionEvent,
)
from specivo.conversations.services import (
    chat_identities,
    chat_notice,
    chat_text,
    erasure_blocks,
    ingest_access,
    ingest_batch,
    ingest_changes,
    ingest_hooks,
    ingest_messages,
    message_deletion,
    request_tracking,
    retention,
    transcript_redaction,
)
from specivo.conversations.services.ingest_batch import INVALID, PAUSED, RESULTS, AnyEvent, Batch
from specivo.conversations.services.source_service import settings_of

if TYPE_CHECKING:
    from specivo.models.user import User

#: How far ahead of this server's clock an event may be.
CLOCK_AHEAD = timedelta(hours=1)
#: How old an event may be. Each month with a message costs a set of partitions for good, so a bot
#: with a broken clock must not reach far back.
OLDEST = timedelta(days=3653)
_EVENT: TypeAdapter[AnyEvent] = TypeAdapter(Event)
#: The types as they come first in the place of a problem.
_TYPES = frozenset({"message", "delete", "reaction", "member", "notice"})


@dataclass(frozen=True, slots=True)
class _Call:
    """Who brings a batch to which chat. Both rows are locked, and *actor* was checked for them."""

    session: AsyncSession
    source: Source
    chat: Conversation
    actor: User
    mode: str
    origin: str = ORIGIN_SOURCE
    #: Why only its deletions count.
    held: str | None = None


async def open_for_events(session: AsyncSession, source: Source, external_chat_id: str, actor: User) -> Conversation:
    """Check, before the body is read, that *actor* may send events to the chat, which may be paused."""
    chat = await ingest_access.open_chat(session, source, external_chat_id, actor)
    await ingest_access.paused_code(session, source, chat, actor)
    return chat


async def ingest(
    session: AsyncSession, source_id: int, external_chat_id: str, events: Sequence[Any], mode: str, actor: User
) -> EventsOut:
    """Store *events* (parsed JSON, each checked here); one result per event, in the order given."""
    source = await ingest_access.open_source(session, source_id, actor, lock_for="send", active=False)
    chat = await ingest_access.open_chat(session, source, external_chat_id, actor, locked=True)
    parsed = [_parse(event) for event in events]
    # A report with a wrong field counts too, so that the bot reads what is wrong; it opens nothing.
    reports = any(isinstance(event, dict) and event.get("type") == "notice" for event in events)
    waits = chat_notice.is_missing(chat, required=settings_of(source).require_notice) and not reports
    held = await _held(session, source, chat, actor, parsed, waits=waits)
    projects = await ports.facts().facts(session, {chat.project_id})
    ref = access.format_ref(chat.kind, projects[chat.project_id].key, chat.number)
    if not events:
        return EventsOut(ref=ref, results=[])
    return EventsOut(ref=ref, results=await _store(_Call(session, source, chat, actor, mode, held=held), parsed))


async def store_history(
    session: AsyncSession, source: Source, chat: Conversation, events: Sequence[dict[str, Any]], actor: User
) -> list[EventOut]:
    """Store ``message`` events of an export file for *actor*, with *source* and *chat* locked and checked."""
    call = _Call(session, source, chat, actor, MODE_BACKFILL, ORIGIN_IMPORT)
    return await _store(call, [_parse(event) for event in events])


async def _store(call: _Call, parsed: Sequence[AnyEvent | list[FieldProblem]]) -> list[EventOut]:
    session, source, chat, actor, mode = call.session, call.source, call.chat, call.actor, call.mode
    row = await _open_batch(call, len(parsed))
    good = [event for event in parsed if not isinstance(event, list)]
    if call.held is not None:
        good = [event for event in good if isinstance(event, DeleteEvent)]
    imported = call.origin == ORIGIN_IMPORT
    now = datetime.now(UTC)
    speakers, retired, periods = await ingest_batch.known_speakers(session, chat, good)
    batch = Batch(
        session=session,
        conversation=chat,
        source=source,
        actor=actor,
        batch_id=row.id,
        floor=await (retention.floor_without_hold if imported else retention.floor_of)(session, chat),
        latest=now if imported else now + CLOCK_AHEAD,
        oldest=now - OLDEST,
        keys=await ingest_batch.known_keys(session, chat.id, good),
        speakers=speakers,
        retired=retired,
        periods=periods,
        paused=call.held,
        notice_required=settings_of(source).require_notice,
        unrecorded=await erasure_blocks.unrecorded(session, source.id, ingest_batch.senders(good)),
        threads=await ingest_batch.known_threads(session, chat.id, good),
        imported=imported,
    )
    if imported:
        batch.recorded_since = await erasure_blocks.recorded_since(session, source.id, ingest_batch.senders(good))
    known_numbers = {key.number for key in batch.keys.values() if key.number is not None}
    batch.redacted = await transcript_redaction.redacted_among(session, chat, known_numbers)
    in_order = sorted(enumerate(parsed), key=lambda item: _turn(item[1]))
    results = sorted([await _take(batch, index, event) for index, event in in_order], key=lambda r: r.index)
    await _finish(batch, row, results)
    await chat_identities.settle(batch)
    if not imported:  # an import is audited once, when it ends
        await _audit(batch, mode, _counts(results))
    await chat_notice.report(batch, actor)
    await ingest_hooks.after_ingest(session, chat, batch.stored, mode)
    gone = {m.passage_id for m in batch.removed}
    changed = {m.passage_id: m for m in batch.changed if m.passage_id not in gone}
    await ingest_hooks.after_change(session, chat, list(changed.values()), batch.removed)
    # An open page must not go on showing words that are gone.
    announced = ["transcript"] if changed or batch.removed else []
    if not imported and await request_tracking.follow_batch(batch, mode):
        announced.append("requests")
    if announced:
        policy = policy_for(chat.kind)
        await policy.announce(session, await policy.owner(session, chat), actor, announced)
    return results


async def _held(
    session: AsyncSession,
    source: Source,
    chat: Conversation,
    actor: User,
    events: Sequence[AnyEvent | list[FieldProblem]],
    *,
    waits: bool,
) -> str | None:
    """Why only the deletions of the batch count, None when all of it may; refuses a batch that has none.

    *waits*: the chat has no notice, and the batch reports none.
    """
    deletes = any(isinstance(event, DeleteEvent) for event in events)
    paused = await ingest_access.paused_code(session, source, chat, actor)
    if paused is not None:
        if not deletes:
            raise await ingest_access.paused(session, source, chat, actor, paused)
        return paused
    if not waits:
        return None
    if not deletes:
        raise await ingest_access.notice_required(session, source, chat, actor)
    return ingest_access.CODE_NOTICE_REQUIRED


def _turn(event: AnyEvent | list[FieldProblem]) -> int:
    """Notices first: they decide about the rest. Reactions last: they need their messages."""
    return 0 if isinstance(event, NoticeEvent) else 2 if isinstance(event, ReactionEvent) else 1


def _counts(results: Sequence[EventOut]) -> dict[str, int]:
    found = Counter(r.result for r in results)
    return {name: found[name] for name in RESULTS}


async def _open_batch(call: _Call, events: int) -> IngestBatch:
    """The row that says who sends this batch; the messages it stores name it."""
    principal = ports.access().principal(call.actor)
    row = IngestBatch(
        received_at=datetime.now(UTC),
        conversation_id=call.chat.id,
        mode=call.mode,
        origin=call.origin,
        imported_by_id=call.actor.id if call.origin == ORIGIN_IMPORT else None,
        events=events,
        api_key_id=principal.api_key_id if principal else None,
        agent_session_id=principal.agent_session_id if principal else None,
        on_behalf_of_id=access.acts_for_person(call.actor),
        autonomous=bool(principal and principal.autonomous),
    )
    call.session.add(row)
    await call.session.flush()
    return row


async def _finish(batch: Batch, row: IngestBatch, results: Sequence[EventOut]) -> None:
    """The batch's counts, the answers, and the conversation's times and totals."""
    session, chat = batch.session, batch.conversation
    counts = _counts(results)
    for name, count in counts.items():
        setattr(row, name, count)
    await session.flush()
    await ingest_messages.connect_replies(batch)
    values: dict[str, Any] = {"updated_at": Conversation.updated_at}
    if not batch.imported:  # the totals of what the source sent
        values["ingest_totals"] = {n: int(chat.ingest_totals.get(n, 0)) + count for n, count in counts.items()}
    # A file does not say when somebody last wrote; the source does, also about a message the file had.
    confirmed = [] if batch.imported else [*batch.stored, *(m for m in batch.updated if m.number in batch.claimed)]
    if confirmed:
        latest = max(m.occurred_at for m in confirmed)
        values["last_message_at"] = func.greatest(Conversation.last_message_at, latest)
    if batch.stored:
        times = [m.occurred_at for m in batch.stored]
        values["history_starts_at"] = func.least(Conversation.history_starts_at, min(times))
    await session.execute(
        update(Conversation)
        .where(Conversation.id == chat.id)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    await session.refresh(chat)


async def _audit(batch: Batch, mode: str, counts: dict[str, int]) -> None:
    """The call (throttled), the messages it deleted, and those whose edits were not taken (throttled)."""
    session, chat, source_id = batch.session, batch.conversation, batch.source.id
    journal = ports.journal()
    if deleted := [number for number in batch.deleted if number not in batch.replaced]:
        await message_deletion.audit(
            session,
            chat,
            batch.actor,
            deleted,
            mode=message_deletion.at_source(chat, settings_of(batch.source).on_source_delete),
            origin=message_deletion.BY_SOURCE,
            source_id=source_id,
        )
    if batch.replaced:  # somebody hid or deleted them, and another message has their id now
        old = sorted(batch.replaced)
        await message_deletion.audit(
            session,
            chat,
            batch.actor,
            old,
            origin=message_deletion.BY_SOURCE,
            source_id=source_id,
            replaced_by=[batch.replaced[number] for number in old],
        )
    if batch.suppressed or batch.kept_deleted:
        kept_out: dict[str, Any] = {"numbers": sorted(batch.suppressed | batch.kept_deleted)}
        if batch.kept_deleted:
            kept_out["deleted"] = sorted(batch.kept_deleted)
        await journal.audit_ingest(session, source_id, chat, batch.actor, EVENT_EDIT_SUPPRESSED, kept_out)
    await journal.audit_ingest(
        session, source_id, chat, batch.actor, EVENT_INGESTED, {"mode": mode, **counts, "totals": chat.ingest_totals}
    )


# ---------------------------------------------------------------------------
# One event
# ---------------------------------------------------------------------------


def _parse(event: Any) -> AnyEvent | list[FieldProblem]:
    """The event, or what is wrong with it by field; the values sent are never repeated."""
    try:
        return _EVENT.validate_python(event)
    except EventInvalidError as exc:
        found = exc.errors(include_input=False, include_url=False, include_context=False)
        return [_problem(e["type"], e["loc"], e["msg"]) for e in found[:20]]


def _problem(kind: str, loc: tuple[int | str, ...], message: str) -> FieldProblem:
    if kind.startswith("union_tag"):  # pydantic's own message repeats the value
        return FieldProblem(field="type", message="The type is message, delete, reaction, member or notice")
    if loc and loc[0] in _TYPES:
        loc = loc[1:]
    return FieldProblem(field=".".join(map(str, loc)) or "event", message=message)


async def _take(batch: Batch, index: int, event: AnyEvent | list[FieldProblem]) -> EventOut:
    out = EventOut(index=index, external_id=getattr(event, "external_id", None), result=INVALID)
    if isinstance(event, list):
        out.errors = event
        return out
    held = _held_back(batch, event)
    if held is not None:
        out.result, out.reason = PAUSED, held
        return out
    problem = _content_problem(batch, event)
    if problem is not None:
        out.errors = [problem]
        return out
    known = batch.known()
    try:
        async with batch.session.begin_nested():
            return await _apply(batch, out, event)
    except DBAPIError as exc:
        if not _is_bad_value(exc):
            raise  # a fault here, not in the event: the bot gets a 5xx and sends the batch again
        batch.restore(known)
        problem = FieldProblem(field="event", message="The event could not be stored")
        return EventOut(index=index, external_id=out.external_id, result=INVALID, errors=[problem])


def _held_back(batch: Batch, event: AnyEvent) -> str | None:
    """Why *event* has to wait; a notice the batch brought may have been wrong, so the chat is asked again."""
    if isinstance(event, DeleteEvent):
        return None
    if batch.paused is not None or isinstance(event, NoticeEvent):
        return batch.paused
    missing = chat_notice.is_missing(batch.conversation, required=batch.notice_required)
    return ingest_access.CODE_NOTICE_REQUIRED if missing else None


async def _apply(batch: Batch, out: EventOut, event: AnyEvent) -> EventOut:
    sender = ingest_batch.sender_of(event) or ""
    unrecorded = batch.unrecorded.get(sender)
    if unrecorded is not None:
        return ingest_batch.dropped(out, unrecorded)
    since = batch.recorded_since.get(sender)
    if since is not None and not isinstance(event, DeleteEvent) and event.occurred_at < since:
        return ingest_batch.dropped(out, erasure_blocks.REASON_DO_NOT_RECORD)
    if chat_notice.came_before(batch, event):
        return ingest_batch.dropped(out, chat_notice.REASON_BEFORE_NOTICE)
    match event:
        case NoticeEvent():
            return await chat_notice.take(batch, out, event)
        case MessageEvent():
            return await ingest_messages.store(batch, out, event)
        case DeleteEvent():
            return await ingest_changes.delete(batch, out, event)
        case ReactionEvent():
            return await ingest_changes.react(batch, out, event)
        case MemberEvent():
            return await ingest_changes.member(batch, out, event)


def _content_problem(batch: Batch, event: AnyEvent) -> FieldProblem | None:
    if isinstance(event, DeleteEvent):
        return None
    if event.occurred_at > batch.latest:
        return FieldProblem(field="occurred_at", message="The time is in the future")
    if event.occurred_at < batch.oldest:
        return FieldProblem(field="occurred_at", message="The time is more than ten years ago")
    if isinstance(event, MessageEvent) and not event.attachments and not chat_text.clean(event.text):
        return FieldProblem(field="text", message="The text is empty")
    return None


def _is_bad_value(exc: DBAPIError) -> bool:
    """Whether the database refused a value (SQLSTATE class 22) that the checks let through."""
    return str(getattr(exc.orig, "sqlstate", None) or "").startswith("22")
