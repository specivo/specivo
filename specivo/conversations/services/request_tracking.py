"""Requests follow what is written in a chat: new messages, answers, reactions and deletions.

Called in the transaction of the change, under the conversation's row lock,
which every writer of its requests holds: two client messages at once in one
thread make one request. The rule itself is
:mod:`~specivo.conversations.services.request_bursts`; who is staff is
:mod:`~specivo.conversations.services.speaker_roles`, asked now: a speaker
mapped later changes no request there is.

- Messages of bots, system messages and deleted ones are left out.
- ``backfill`` brings old history: a message that would be overdue by now
  neither opens nor extends a request. An export file opens and answers
  none, whatever its times say: whoever brings it can have written it. A
  message counts once its source has sent it too.
- A project that wants requests marked by hand gets none here; those marked
  are still extended and answered.
- A deleted message leaves its request. When it was the last one, the request
  is dismissed (``message_removed``), unless it was dismissed before. One with
  an issue keeps its messages, and its issue, until the link goes: the link
  outlives the words. An edit and a redaction change no request.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import ColumnElement, Select, and_, exists, literal, or_, select, tuple_, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import ports
from specivo.conversations.ids import id_lower_bound
from specivo.conversations.models.conversation import KIND_CHAT, Conversation, MessageKey
from specivo.conversations.models.passage import STATE_DELETED, STATE_LIVE, Passage, Speaker
from specivo.conversations.models.request import DISMISSED, LINKED, MESSAGE_REMOVED, OPEN, Request
from specivo.conversations.models.source import MODE_BACKFILL
from specivo.conversations.ports import RequestRules
from specivo.conversations.services import request_bursts, request_reminders
from specivo.conversations.services.file_messages import only_in_file
from specivo.conversations.services.ingest_batch import Batch, Reaction
from specivo.conversations.services.request_bursts import Message
from specivo.conversations.services.speaker_roles import speaker_roles

ORIGIN_SYSTEM = "system"
#: The first and the last of some messages of one thread, by time.
type Span = tuple[Message, Message]


async def rules_of(session: AsyncSession, project_id: int) -> RequestRules:
    return (await ports.facts().request_rules(session, {project_id}))[project_id]


# ---------------------------------------------------------------------------
# After a batch, after a deletion
# ---------------------------------------------------------------------------


async def follow_batch(batch: Batch, mode: str) -> bool:
    """Requests after a batch; whether any changed."""
    session, chat = batch.session, batch.conversation
    if not (batch.stored or batch.claimed or batch.reactions or batch.deleted):
        return False
    said_now = [*(m.number for m in batch.stored), *batch.claimed]
    rules = await rules_of(session, chat.project_id)
    # An edit can confirm a message of long ago, as a backfill can bring one.
    late = set(said_now) if mode == MODE_BACKFILL else batch.claimed_by_edit
    changed = await _follow_messages(session, chat, said_now, rules, late)
    if rules.reaction_answers and batch.reactions:
        changed = await _follow_reactions(session, chat, batch.reactions, rules) or changed
    return await follow_deleted(session, chat, batch.deleted) or changed


async def follow_deleted(session: AsyncSession, chat: Conversation, numbers: Collection[int]) -> bool:
    """Requests after messages *numbers* were deleted; whether any changed."""
    if not numbers:
        return False
    rows = await session.execute(
        select(Passage.number, Passage.occurred_at, Passage.thread_id).where(
            Passage.kind == chat.kind, Passage.conversation_id == chat.id, Passage.number.in_(numbers)
        )
    )
    gone = [Message(number, at, thread_id) for number, at, thread_id in rows.tuples()]
    requests = await covering(session, chat, gone)
    if not requests:
        return False
    rules = await rules_of(session, chat.project_id)
    changed = [await drop_deleted(session, chat, r, rules) for r in requests if r.status != LINKED]
    await request_reminders.settle(session, requests)
    return any(changed)


async def drop_deleted(session: AsyncSession, chat: Conversation, request: Request, rules: RequestRules) -> bool:
    """Take deleted messages out of a request without an issue; whether that changed it."""
    left = await messages_of(session, chat, request)
    if left:
        return request_bursts.shrink(request, left, rules, datetime.now(UTC))
    if request.status == DISMISSED:
        return False
    request_bursts.dismiss(request, MESSAGE_REMOVED, None)
    return True


async def _follow_messages(
    session: AsyncSession, chat: Conversation, numbers: Sequence[int], rules: RequestRules, late: Collection[int]
) -> bool:
    """*late*: those that open or join a request only while it would not be overdue already."""
    clients, staff = await said(session, chat, Passage.number.in_(numbers)) if numbers else ([], [])
    now = datetime.now(UTC)
    clients = [m for m in clients if m.number not in late or rules.after(m.occurred_at, rules.gap) >= now]
    if not clients and not staff:
        return False
    answers = await _answers_since(session, chat, clients) if clients else []
    targets = await _targets(session, chat, staff)
    known = await _around(session, chat, min((m.occurred_at for m in clients), default=None))
    requests = list(known)
    by_staff = {m.number for m in staff}
    changed = False
    for message in sorted((*clients, *staff), key=lambda m: m.place):
        if message.number in by_staff:
            target = targets.get(message.reply_to or 0)
            changed = bool(request_bursts.take_staff(requests, message, target, rules)) or changed
        else:
            took = request_bursts.take_client(requests, message, answers, rules, may_open=rules.every_client_message)
            changed = took is not None or changed
    for request in requests[len(known) :]:
        request.conversation_id, request.project_id = chat.id, chat.project_id
        session.add(request)
    await request_reminders.settle(session, requests)
    return changed


async def _follow_reactions(
    session: AsyncSession, chat: Conversation, reactions: Sequence[Reaction], rules: RequestRules
) -> bool:
    speakers = await session.scalars(select(Speaker).where(Speaker.id.in_({r.speaker_id for r in reactions})))
    roles = await speaker_roles(session, chat, list(speakers))
    by_staff = sorted((r for r in reactions if roles[r.speaker_id] == "staff"), key=lambda r: r.at)
    if not by_staff:
        return False
    clients, _staff = await said(session, chat, Passage.number.in_({r.number for r in by_staff}))
    messages = {m.number: m for m in clients}
    requests = await covering(session, chat, clients)
    answered = [
        request_bursts.take_reaction(request, messages[reaction.number], reaction.at, rules)
        for reaction in by_staff
        if reaction.number in messages
        for request in requests
    ]
    await request_reminders.settle(session, requests)
    return any(answered)


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


def still_said() -> tuple[ColumnElement[bool], ...]:
    """Conditions over passages: messages people wrote, none of them deleted."""
    deleted = exists(
        select(MessageKey.external_id).where(
            MessageKey.conversation_id == Passage.conversation_id,
            MessageKey.external_id == Passage.external_id,
            MessageKey.state == STATE_DELETED,
        )
    )
    return Passage.text_origin != ORIGIN_SYSTEM, Passage.state == STATE_LIVE, ~deleted


def _counts() -> ColumnElement[bool]:
    """Over passages: the source has sent it, or a person marked it as a request."""
    return ~only_in_file(~MessageKey.marked)


def is_confirmed() -> ColumnElement[bool]:
    """Over requests: the source has sent at least one of its messages.

    Without one it is there only because somebody marked a message that an export file brought. As in
    :func:`_theirs`, but a client who is a user counts only as who asked.
    """
    marked = exists(
        select(MessageKey.external_id).where(
            MessageKey.conversation_id == Request.conversation_id, MessageKey.marked, MessageKey.imported
        )
    )
    place = tuple_(Passage.occurred_at, Passage.number)
    sent = exists(
        select(Passage.id)
        .join(Speaker, Speaker.id == Passage.speaker_id)
        .where(
            Passage.kind == KIND_CHAT,
            Passage.conversation_id == Request.conversation_id,
            Passage.thread_id.is_not_distinct_from(Request.thread_id),
            Passage.occurred_at.between(Request.opened_at, Request.last_at),
            place.between(
                tuple_(Request.opened_at, Request.first_number), tuple_(Request.last_at, Request.last_number)
            ),
            Speaker.is_bot.is_(False),
            or_(Speaker.user_id.is_(None), Speaker.id == Request.requester_speaker_id),
            *still_said(),
            ~only_in_file(),
        )
    )
    return or_(~marked, sent)


async def said(
    session: AsyncSession, chat: Conversation, *where: Any, with_deleted: bool = False, of_files: bool = False
) -> tuple[list[Message], list[Message]]:
    """The messages people wrote that are still there, those of clients and those of staff, by time.

    What only an export file says decides nothing about a request, so it is left out until its source has sent
    it too, but for a message that somebody marked as a request. *of_files*: all of it.
    """
    rows = (
        (
            await session.execute(
                select(Passage.number, Passage.occurred_at, Passage.thread_id, Passage.reply_to_number, Speaker)
                .join(Speaker, Speaker.id == Passage.speaker_id)
                .where(
                    Passage.kind == chat.kind,
                    Passage.conversation_id == chat.id,
                    *((Passage.text_origin != ORIGIN_SYSTEM,) if with_deleted else still_said()),
                    Speaker.is_bot.is_(False),
                    *(() if of_files else (_counts(),)),
                    *where,
                )
                .order_by(Passage.occurred_at, Passage.number)
            )
        )
        .tuples()
        .all()
    )
    roles = await speaker_roles(session, chat, list({speaker.id: speaker for *_rest, speaker in rows}.values()))
    clients: list[Message] = []
    staff: list[Message] = []
    for number, at, thread_id, reply_to, speaker in rows:
        side = staff if roles[speaker.id] == "staff" else clients
        side.append(Message(number, at, thread_id, speaker.id, reply_to))
    return clients, staff


async def messages_of(session: AsyncSession, chat: Conversation, request: Request) -> list[Message]:
    """The messages of *request* that are still there, by time: what clients wrote, and who asked, whoever that is."""
    return (await messages_by_request(session, chat, [request]))[request.id]


async def messages_by_request(
    session: AsyncSession, chat: Conversation, requests: Sequence[Request], *, most: int | None = None
) -> dict[int, list[Message]]:
    """:func:`messages_of` for several requests at once, by their ids; of the first *most* messages in each."""
    if not requests:
        return {}
    within = [
        and_(
            Passage.id >= id_lower_bound(r.opened_at),
            Passage.thread_id == r.thread_id,
            Passage.occurred_at.between(r.opened_at, r.last_at),
        )
        for r in requests
    ]
    if most is None:
        clients, staff = await said(session, chat, or_(*within))
    else:
        first = [_by_people(chat, span).order_by(Passage.occurred_at, Passage.number).limit(most) for span in within]
        numbers = await session.scalars(union_all(*(select(part.subquery().c.number) for part in first)))
        clients, staff = await said(session, chat, Passage.number.in_(set(numbers)))
    return {r.id: _theirs(r, clients, staff) for r in requests}


def _by_people(chat: Conversation, *where: ColumnElement[bool]) -> Select[int]:
    """The numbers of the messages people wrote that are still there; of a file as in :func:`said`."""
    return (
        select(Passage.number)
        .join(Speaker, Speaker.id == Passage.speaker_id)
        .where(
            Passage.kind == chat.kind,
            Passage.conversation_id == chat.id,
            *still_said(),
            Speaker.is_bot.is_(False),
            _counts(),
            *where,
        )
    )


async def interrupted(session: AsyncSession, chat: Conversation, runs: Sequence[Sequence[Message]]) -> set[int]:
    """The positions of those *runs* (messages of one thread, by time) with somebody else's word between them."""
    parts = []
    for position, run in enumerate(runs):
        first, last = run[0], run[-1]
        between = _by_people(
            chat,
            Passage.id >= id_lower_bound(first.occurred_at),
            Passage.thread_id == first.thread_id,
            Passage.occurred_at.between(first.occurred_at, last.occurred_at),
            tuple_(Passage.occurred_at, Passage.number) > tuple_(literal(first.occurred_at), literal(first.number)),
            tuple_(Passage.occurred_at, Passage.number) < tuple_(literal(last.occurred_at), literal(last.number)),
            Passage.number.not_in([m.number for m in run]),
        )
        if len(run) > 1:
            parts.append(select(literal(position)).where(between.exists()))
    return set(await session.scalars(union_all(*parts))) if parts else set()


def _theirs(request: Request, clients: Sequence[Message], staff: Sequence[Message]) -> list[Message]:
    asked = [m for m in staff if m.speaker_id == request.requester_speaker_id]
    return sorted((m for m in (*clients, *asked) if request_bursts.covers(request, m)), key=lambda m: m.place)


async def covering(session: AsyncSession, chat: Conversation, messages: Sequence[Message]) -> list[Request]:
    """The requests one of *messages* is in."""
    if not messages:
        return []
    since, until = min(m.occurred_at for m in messages), max(m.occurred_at for m in messages)
    requests = await _requests(session, chat, Request.last_at >= since, Request.opened_at <= until)
    return [r for r in requests if any(request_bursts.covers(r, m) for m in messages)]


async def overlapping(session: AsyncSession, chat: Conversation, spans: Sequence[Span]) -> list[Request]:
    """The requests that share time with one of *spans*, in its thread."""
    if not spans:
        return []
    near = [
        and_(
            Request.thread_id == first.thread_id,
            Request.last_at >= first.occurred_at,
            Request.opened_at <= last.occurred_at,
        )
        for first, last in spans
    ]
    return await _requests(session, chat, or_(*near))


async def _around(session: AsyncSession, chat: Conversation, since: datetime | None) -> list[Request]:
    """Those new messages can concern: the ones that wait and, for clients' messages from *since* on, later ones."""
    waits = or_(Request.status == OPEN, and_(Request.status == LINKED, Request.answered_at.is_(None)))
    if since is None:
        return await _requests(session, chat, waits)
    return await _requests(session, chat, or_(waits, Request.last_at >= since, Request.answered_at >= since))


async def _requests(session: AsyncSession, chat: Conversation, *where: Any) -> list[Request]:
    """Requests of the chat but those whose messages are all gone."""
    gone = and_(Request.dismiss_reason == MESSAGE_REMOVED, Request.dismissed_by_id.is_(None))
    rows = await session.scalars(
        select(Request)
        .where(Request.conversation_id == chat.id, gone.is_not(True), *where)
        .order_by(Request.opened_at, Request.first_number)
        .execution_options(populate_existing=True)
    )
    return list(rows)


async def _answers_since(session: AsyncSession, chat: Conversation, clients: Sequence[Message]) -> list[Message]:
    """The staff messages that may answer *clients*, by time."""
    since = min(m.occurred_at for m in clients)
    threads = {m.thread_id for m in clients}
    named = threads - {None}
    here = [Passage.reply_to_number.in_({m.number for m in clients})]
    if None in threads:
        here.append(Passage.thread_id.is_(None))
    if named:
        here.append(Passage.thread_id.in_(named))
    _clients, staff = await said(
        session,
        chat,
        Passage.id >= id_lower_bound(since),
        Passage.occurred_at >= since,
        Speaker.user_id.is_not(None),
        ~only_in_file(),
        or_(*here),
    )
    return staff


async def _targets(session: AsyncSession, chat: Conversation, staff: Sequence[Message]) -> dict[int, Message]:
    """The clients' messages that messages of *staff* reply to, by number."""
    numbers = {m.reply_to for m in staff if m.reply_to is not None}
    if not numbers:
        return {}
    clients, _staff = await said(session, chat, Passage.number.in_(numbers))
    return {m.number: m for m in clients}
