"""The rule that turns the messages of a chat into requests: plain Python, no database.

A **burst** is what clients wrote in one thread up to the next staff message.
Its first message anchors the request, later ones extend it. The caller
(:mod:`~specivo.conversations.services.request_tracking`) hands over the new
messages of a batch in the order they were sent.

- A client message extends the open request of its thread. One that comes
  late belongs to the burst it was sent in, also when that is answered by
  now. Else it opens a request, which is answered at once when the answer
  was here first.
- An **answer** is a staff message sent after the burst in its thread, or a
  staff reply to one of its messages from anywhere in the chat. A staff
  message that comes late and was sent in the middle of a burst answers
  nothing: the client wrote again after it.
- A new message after a request was answered, linked or dismissed opens a
  new one.
- An answer counts from ``waiting_since`` on, so an old one that comes late
  does not close what a person reopened. A linked request remembers its
  answer too: it needs none when the link goes.

Messages of bots, system messages and deleted ones never get here.

Reminders (``remind_at``): one when a request is due and one after twice the
gap, both counted in the project's working hours. A wait that ends, or that
begins again, starts over at none. Where many could come due at once the
next one is put off by a whole gap from now, so nobody gets them in a burst:

- the second, when the first came late (a server that was down);
- the first, when new settings, or an issue that is unlinked, make a request
  overdue that was not (:func:`apply_rules`, :func:`unlink`).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, or_

from specivo.conversations.models.request import (
    ANSWERED,
    DISMISSED,
    ESCALATED,
    LINKED,
    NOT_REMINDED,
    OPEN,
    ORIGIN_RULE,
    REMINDED,
    Request,
)
from specivo.conversations.ports import RequestRules

#: Where a message stands in its chat: by time, and by number where two were sent at once.
type Place = tuple[datetime, int]
#: A reminder this long after its time came late.
LATE = timedelta(minutes=15)


@dataclass(frozen=True, slots=True)
class Message:
    """What the rule needs of a message."""

    number: int
    occurred_at: datetime
    thread_id: int | None = None
    speaker_id: int | None = None
    reply_to: int | None = None

    @property
    def place(self) -> Place:
        return self.occurred_at, self.number


def first_place(request: Request) -> Place:
    return request.opened_at, request.first_number


def last_place(request: Request) -> Place:
    return request.last_at, request.last_number


def covers(request: Request, message: Message) -> bool:
    """Whether *message* was sent in the thread of *request*, between its first and its last message."""
    return request.thread_id == message.thread_id and first_place(request) <= message.place <= last_place(request)


# ---------------------------------------------------------------------------
# States
# ---------------------------------------------------------------------------


def _gap(request: Request, rules: RequestRules) -> timedelta:
    return rules.gap if request.answered_at is None else rules.issue_gap


def waits(request: Request, rules: RequestRules) -> bool:
    """Whether *request* still needs something: an answer or, where the project wants one, an issue."""
    return request.status == OPEN or (request.status == ANSWERED and rules.requires_issue)


def still_needs(status: str, remind_at: datetime | None, reminder_level: int) -> bool:
    """:func:`waits` as the row itself says it, but not of one answered so long ago that nobody is reminded."""
    return status == OPEN or (status == ANSWERED and (remind_at is not None or reminder_level > NOT_REMINDED))


def pending_reminder_clause() -> ColumnElement[bool]:
    """The reminder fields checked by still_needs for an answered request."""
    return or_(Request.remind_at.is_not(None), Request.reminder_level > NOT_REMINDED)


def set_due(request: Request, rules: RequestRules) -> None:
    """When *request* is due, and when somebody is told next, given its level."""
    gap = _gap(request, rules)
    request.due_at = rules.after(request.waiting_since, gap)
    level = request.reminder_level or NOT_REMINDED  # a new row has none yet
    if not waits(request, rules) or level >= ESCALATED:
        request.remind_at = None
    elif level == NOT_REMINDED:
        request.remind_at = request.due_at
    else:
        request.remind_at = rules.after(request.waiting_since, 2 * gap)


def _rest(request: Request) -> None:
    """The wait is over: nobody is told any more."""
    request.reminder_level, request.remind_at = NOT_REMINDED, None


def _put_off(request: Request, now: datetime, rules: RequestRules) -> None:
    if request.remind_at is not None and request.remind_at <= now:
        request.remind_at = rules.after(now, _gap(request, rules))


def after_reminder(request: Request, now: datetime, rules: RequestRules) -> tuple[int, datetime | None]:
    """The level once somebody is told *now*, and when the next reminder is; changes nothing."""
    if request.reminder_level:
        return ESCALATED, None
    gap = _gap(request, rules)
    late = now - request.due_at >= LATE
    return REMINDED, rules.after(now, gap) if late else rules.after(request.waiting_since, 2 * gap)


def _wait_from(request: Request, since: datetime, rules: RequestRules) -> None:
    """Another first message: the times follow it, but a reminder that was put off comes no sooner for it."""
    planned = request.remind_at
    set_due(request, rules)
    put_off = planned is not None and request.remind_at is not None and planned > request.remind_at
    request.waiting_since = since
    set_due(request, rules)
    if planned is None:  # nobody was to be told of it, and still is not
        request.remind_at = None
    elif put_off and request.remind_at is not None:
        request.remind_at = max(request.remind_at, planned)


def _start_over(request: Request, now: datetime, rules: RequestRules) -> None:
    """Due in the future after all: what people were told no longer holds, and they are told again then."""
    if request.reminder_level and request.due_at > now:
        request.reminder_level = NOT_REMINDED
        set_due(request, rules)


def apply_rules(request: Request, now: datetime, rules: RequestRules) -> None:
    """The project's settings changed: *request* is due by the new ones.

    One that was answered long ago does not begin to need an issue now: nobody is told of it.
    """
    if not waits(request, rules):
        _rest(request)
        return
    due, planned = request.due_at, request.remind_at
    set_due(request, rules)
    _start_over(request, now, rules)
    if request.remind_at is None:
        return
    if request.reminder_level:
        told = request.reminded_at
        if told is not None and told - due >= LATE:
            request.remind_at = max(request.remind_at, rules.after(told, _gap(request, rules)))
    elif request.due_at == due and planned is not None:
        request.remind_at = planned
        return
    elif request.status == ANSWERED and planned is None and request.remind_at <= now:
        request.remind_at = None
        return
    _put_off(request, now, rules)


def open_from(message: Message, rules: RequestRules, *, waiting_since: datetime | None = None) -> Request:
    """A new open request of *message* alone."""
    request = Request(
        thread_id=message.thread_id,
        first_number=message.number,
        last_number=message.number,
        requester_speaker_id=message.speaker_id,
        status=OPEN,
        opened_at=message.occurred_at,
        last_at=message.occurred_at,
        waiting_since=waiting_since or message.occurred_at,
        origin=ORIGIN_RULE,
    )
    set_due(request, rules)
    return request


def answer(request: Request, at: datetime, number: int | None, rules: RequestRules) -> None:
    """*number*: the answering message, None for a reaction. A linked request stays linked."""
    if request.status == OPEN:
        request.status = ANSWERED
        request.reminder_level = NOT_REMINDED
    request.answered_at, request.answered_number = at, number
    set_due(request, rules)


def link(request: Request, issue_id: int) -> None:
    request.status, request.issue_id = LINKED, issue_id
    _rest(request)


def unlink(request: Request, now: datetime, rules: RequestRules) -> None:
    """No issue any more: answered if it was, else open again."""
    request.status = OPEN if request.answered_at is None else ANSWERED
    request.issue_id = None
    set_due(request, rules)
    _put_off(request, now, rules)


def dismiss(request: Request, reason: str | None, by: int | None) -> None:
    request.status, request.dismiss_reason, request.dismissed_by_id = DISMISSED, reason, by
    _rest(request)


def reopen(request: Request, now: datetime, rules: RequestRules) -> None:
    """Open again, waiting from *now* on."""
    request.status, request.waiting_since = OPEN, now
    request.answered_at = request.answered_number = None
    request.dismiss_reason = request.dismissed_by_id = None
    request.reminder_level = NOT_REMINDED
    set_due(request, rules)


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------


def take_client(
    requests: list[Request], message: Message, staff: Sequence[Message], rules: RequestRules, *, may_open: bool
) -> Request | None:
    """Put a client's *message* into its burst, or open a request, which joins *requests*; the one that changed.

    *staff*: the staff messages of the threads and the staff replies, by :attr:`Message.place`.
    """
    answered_by = _answer_to(message, staff)
    burst = _burst_of(requests, message, answered_by)
    if burst is not None:
        return burst if _stretch(burst, message, rules) else None
    if not may_open:
        return None
    opened = open_from(message, rules)
    if answered_by is not None:
        answer(opened, answered_by.occurred_at, answered_by.number, rules)
    requests.append(opened)
    return opened


def take_staff(
    requests: Iterable[Request], message: Message, target: Message | None, rules: RequestRules
) -> list[Request]:
    """The waiting requests a staff *message*, a reply to *target*, answers."""
    answered = [
        request
        for request in requests
        if _waits(request, message.occurred_at)
        and message.place > last_place(request)
        and (request.thread_id == message.thread_id or (target is not None and covers(request, target)))
    ]
    for request in answered:
        answer(request, message.occurred_at, message.number, rules)
    return answered


def take_reaction(request: Request, message: Message, at: datetime, rules: RequestRules) -> bool:
    """Whether a staff reaction to *message* answers *request*."""
    if not _waits(request, at) or at < request.last_at or not covers(request, message):
        return False
    answer(request, at, None, rules)
    return True


def shrink(request: Request, left: Sequence[Message], rules: RequestRules, now: datetime) -> bool:
    """Make *request* the messages *left* (by place) after some were deleted; whether that changed it."""
    first, last = left[0], left[-1]
    changed = (request.first_number, request.last_number) != (first.number, last.number)
    _begin_with(request, first, rules)
    _start_over(request, now, rules)
    request.last_number, request.last_at = last.number, last.occurred_at
    return changed


def _begin_with(request: Request, message: Message, rules: RequestRules) -> None:
    if request.opened_at == request.waiting_since != message.occurred_at:
        _wait_from(request, message.occurred_at, rules)
    request.first_number, request.opened_at = message.number, message.occurred_at
    request.requester_speaker_id = message.speaker_id


def _waits(request: Request, at: datetime) -> bool:
    """Whether an answer given *at* that time is the first *request* gets."""
    return request.status in (OPEN, LINKED) and request.answered_at is None and at >= request.waiting_since


def _answer_to(message: Message, staff: Sequence[Message]) -> Message | None:
    """The first staff message after *message* in its thread, or reply to it."""
    for one in staff:
        if one.place > message.place and (one.thread_id == message.thread_id or one.reply_to == message.number):
            return one
    return None


def _burst_of(requests: Sequence[Request], message: Message, answered_by: Message | None) -> Request | None:
    """The request whose burst *message* was sent in, if that is there."""
    mine = sorted((r for r in requests if r.thread_id == message.thread_id), key=first_place)
    within = next((r for r in mine if covers(r, message)), None)
    if within is not None:
        return within
    # Only the last one before it: a request that waits again must not grow over a later one.
    before = max((r for r in mine if last_place(r) < message.place), key=last_place, default=None)
    if before is not None and _answered_after(before, message):
        return before
    # It came late: the burst that begins after it, unless staff wrote in between.
    after = next((r for r in mine if first_place(r) > message.place), None)
    if after is not None and (answered_by is None or first_place(after) < answered_by.place):
        return after
    return before if before is not None and before.status == OPEN else None


def _answered_after(request: Request, message: Message) -> bool:
    """Whether *request* got its answer, of whatever kind, only after *message* was sent."""
    if request.answered_at is None:
        return False
    number = request.answered_number
    return request.answered_at > message.occurred_at or (
        request.answered_at == message.occurred_at and number is not None and number > message.number
    )


def _stretch(request: Request, message: Message, rules: RequestRules) -> bool:
    """Make *request* reach *message*; whether that changed it."""
    if message.place > last_place(request):
        request.last_number, request.last_at = message.number, message.occurred_at
        return True
    if message.place >= first_place(request):
        return False
    _begin_with(request, message, rules)
    return True
