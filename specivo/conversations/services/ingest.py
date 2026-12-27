"""Events from a bot service: a batch into a chat, stored once whatever comes twice, late or in any order.

:func:`ingest` locks the source (shared) and the conversation, checks again
what the route checked (:mod:`~specivo.conversations.services.ingest_access`)
and takes the events one by one, each in a savepoint of its own, so a bad
event leaves nothing behind and does not stop the others. Reactions are taken
after the rest of the batch, so one sent before its message still finds it.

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
- A message with a redaction takes no edit (``dropped``, ``redacted``): it
  could bring the hidden words back. One whose passage is gone is
  ``expired``, one older than the conversation keeps is
  ``too_old_for_retention``, a deleted one is ``deleted``.

While the source or the chat is paused, the deletions of a batch are applied
and its other events answer ``paused``, with the code of the pause as the
reason: nothing of them is stored, so the bot keeps them and sends them again
later. A batch with no deletion is refused as a whole (409 with that code).

Deletions, reactions and people who join or leave:
:mod:`~specivo.conversations.services.ingest_changes`.

Then, for the whole batch: answers and the messages they answer find each
other, whichever came first; the conversation's last message time and totals
move by plain SQL, so nobody's open edit of the chat goes stale; the batch
row (who sent it) gets its counts; deletions and edits not taken are audited;
the hooks run (:mod:`~specivo.conversations.services.ingest_hooks`).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from pydantic import TypeAdapter
from pydantic import ValidationError as EventInvalidError
from sqlalchemy import func, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import access, ports
from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.source import IngestBatch, Source
from specivo.conversations.policy import EVENT_EDIT_SUPPRESSED, EVENT_INGESTED, policy_for
from specivo.conversations.schemas.ingest import (
    DeleteEvent,
    Event,
    EventOut,
    EventsOut,
    FieldProblem,
    MemberEvent,
    MessageEvent,
    ReactionEvent,
)
from specivo.conversations.services import (
    chat_identities,
    chat_text,
    ingest_access,
    ingest_batch,
    ingest_changes,
    ingest_hooks,
    ingest_messages,
    message_deletion,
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
_TYPES = frozenset({"message", "delete", "reaction", "member"})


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
    paused = await ingest_access.paused_code(session, source, chat, actor)
    if paused is not None and not any(isinstance(event, DeleteEvent) for event in parsed):
        raise await ingest_access.paused(session, source, chat, actor, paused)
    projects = await ports.facts().facts(session, {chat.project_id})
    ref = access.format_ref(chat.kind, projects[chat.project_id].key, chat.number)
    if not events:
        return EventsOut(ref=ref, results=[])

    row = await _open_batch(session, chat, len(events), mode, actor)
    good = [event for event in parsed if not isinstance(event, list)]
    if paused is not None:
        good = [event for event in good if isinstance(event, DeleteEvent)]
    now = datetime.now(UTC)
    speakers, retired, periods = await ingest_batch.known_speakers(session, chat, good)
    batch = Batch(
        session=session,
        conversation=chat,
        source=source,
        actor=actor,
        batch_id=row.id,
        floor=await ingest_hooks.retention_floor(session, chat),
        latest=now + CLOCK_AHEAD,
        oldest=now - OLDEST,
        keys=await ingest_batch.known_keys(session, chat.id, good),
        speakers=speakers,
        retired=retired,
        periods=periods,
        paused=paused,
        threads=await ingest_batch.known_threads(session, chat.id, good),
    )
    known_numbers = {key.number for key in batch.keys.values() if key.number is not None}
    batch.redacted = await transcript_redaction.redacted_among(session, chat, known_numbers)
    reactions_last = sorted(enumerate(parsed), key=lambda item: isinstance(item[1], ReactionEvent))
    results = sorted([await _take(batch, index, event) for index, event in reactions_last], key=lambda r: r.index)
    await _finish(batch, row, results)
    await chat_identities.settle(batch)
    await _audit(batch, mode, _counts(results))
    await ingest_hooks.after_ingest(session, chat, batch.stored, mode)
    gone = {m.passage_id for m in batch.removed}
    changed = {m.passage_id: m for m in batch.changed if m.passage_id not in gone}
    await ingest_hooks.after_change(session, chat, list(changed.values()), batch.removed)
    if changed or batch.removed:  # an open page must not go on showing words that are gone
        policy = policy_for(chat.kind)
        await policy.announce(session, await policy.owner(session, chat), actor, ["transcript"])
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


async def _finish(batch: Batch, row: IngestBatch, results: Sequence[EventOut]) -> None:
    """The batch's counts, the answers, and the conversation's times and totals."""
    session, chat = batch.session, batch.conversation
    counts = _counts(results)
    for name, count in counts.items():
        setattr(row, name, count)
    await session.flush()
    await ingest_messages.connect_replies(batch)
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


async def _audit(batch: Batch, mode: str, counts: dict[str, int]) -> None:
    """The call (throttled), the messages it deleted, and those whose edits were not taken (throttled)."""
    session, chat, source_id = batch.session, batch.conversation, batch.source.id
    journal = ports.journal()
    if batch.deleted:
        await message_deletion.audit(
            session,
            chat,
            batch.actor,
            batch.deleted,
            mode=settings_of(batch.source).on_source_delete,
            origin=message_deletion.BY_SOURCE,
            source_id=source_id,
        )
    if batch.suppressed:
        numbers = sorted(batch.suppressed)
        await journal.audit_ingest(session, source_id, chat, batch.actor, EVENT_EDIT_SUPPRESSED, {"numbers": numbers})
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
        return FieldProblem(field="type", message="The type is message, delete, reaction or member")
    if loc and loc[0] in _TYPES:
        loc = loc[1:]
    return FieldProblem(field=".".join(map(str, loc)) or "event", message=message)


async def _take(batch: Batch, index: int, event: AnyEvent | list[FieldProblem]) -> EventOut:
    out = EventOut(index=index, external_id=getattr(event, "external_id", None), result=INVALID)
    if isinstance(event, list):
        out.errors = event
        return out
    if batch.paused is not None and not isinstance(event, DeleteEvent):
        out.result, out.reason = PAUSED, batch.paused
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


async def _apply(batch: Batch, out: EventOut, event: AnyEvent) -> EventOut:
    match event:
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
