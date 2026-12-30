"""How the requests of a project are handled, for each client and each assignee: what waits now, and what was done.

Only requests of chats the reader may open, in SQL as in the lists
(:mod:`~specivo.conversations.services.request_list`), so two readers may get
different numbers. What waits is counted as it is now, however old; the rest
is about the requests that began in the period. Times are working hours of
the project.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from statistics import median
from typing import TYPE_CHECKING, Any

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import access, ports
from specivo.conversations.models.conversation import KIND_CHAT, Conversation
from specivo.conversations.models.request import ANSWERED, DISMISSED, LINKED, OPEN, Request
from specivo.conversations.schemas.request import AssigneeRequests, ClientRequests, RequestNumbers, RequestReport

if TYPE_CHECKING:
    from specivo.models.user import User

_HOUR = timedelta(hours=1)


@dataclass(slots=True)
class _Group:
    """The numbers of some requests; :meth:`add` takes more in."""

    counts: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    oldest: datetime | None = None
    answers: list[float] = field(default_factory=list)

    def add(self, other: _Group) -> None:
        for name, count in other.counts.items():
            self.counts[name] += count
        if other.oldest is not None:
            self.oldest = other.oldest if self.oldest is None else min(self.oldest, other.oldest)
        self.answers += other.answers

    def numbers(self, rules: ports.RequestRules, now: datetime) -> RequestNumbers:
        return RequestNumbers(
            open=self.counts["open"],
            overdue=self.counts["overdue"],
            answered=self.counts["answered"],
            linked=self.counts["linked"],
            dismissed=self.counts["dismissed"],
            oldest_open_hours=None if self.oldest is None else round(_hours(rules.between(self.oldest, now)), 2),
            median_answer_hours=round(median(self.answers), 2) if self.answers else None,
        )


#: The client and the assignee of some requests.
type _Whose = tuple[int | None, int | None]


async def report(
    session: AsyncSession, reader: User, project_id: int, since: datetime, until: datetime, now: datetime
) -> RequestReport:
    """The report over the requests that began from *since* on and before *until*, and those that wait *now*."""
    rules = (await ports.facts().request_rules(session, {project_id}))[project_id]
    opens = await access.visible_conversations_clause(session, reader, kinds=(KIND_CHAT,))
    where = [Request.project_id == project_id, opens]
    period = and_(Request.opened_at >= since, Request.opened_at < until)
    groups = await _counted(session, where, period, rules, now)
    for whose, waited in await _answered(session, where, period, rules):
        groups[whose].answers.append(waited)

    clients = await ports.clients().refs(session, project_id, {c for c, _a in groups if c is not None})
    people = await ports.people().people_out(session, reader, {a for _c, a in groups if a is not None})
    total = _Group()
    for group in groups.values():
        total.add(group)
    # A client that left the project is none, and people the reader may not list are one "Someone".
    by_client = _merged(groups, lambda whose: whose[0] if whose[0] in clients else None)
    by_person = _merged(groups, lambda whose: None if whose[1] is None else (people[whose[1]].id or 0))
    named = {out.id or 0: out for out in people.values()}
    return RequestReport(
        total=total.numbers(rules, now),
        clients=_sorted(
            (
                ClientRequests(client=clients.get(key or 0), **dict(group.numbers(rules, now)))
                for key, group in by_client.items()
            ),
            lambda row: row.client.name if row.client else None,
        ),
        assignees=_sorted(
            (
                AssigneeRequests(assignee=None if key is None else named[key], **dict(group.numbers(rules, now)))
                for key, group in by_person.items()
            ),
            lambda row: row.assignee.name if row.assignee else None,
        ),
    )


async def _counted(
    session: AsyncSession,
    where: Sequence[ColumnElement[bool]],
    period: ColumnElement[bool],
    rules: ports.RequestRules,
    now: datetime,
) -> dict[_Whose, _Group]:
    waiting = Request.status.in_((OPEN, ANSWERED) if rules.requires_issue else (OPEN,))
    counted: dict[str, ColumnElement[bool]] = {
        "open": Request.status == OPEN,
        "overdue": and_(waiting, Request.due_at < now),
        "answered": and_(period, Request.status == ANSWERED),
        "linked": and_(period, Request.status == LINKED),
        "dismissed": and_(period, Request.status == DISMISSED),
    }
    rows = await session.execute(
        select(
            Conversation.client_id,
            Request.assignee_id,
            func.min(Request.waiting_since).filter(Request.status == OPEN),
            *(func.count().filter(what) for what in counted.values()),
        )
        .join(Conversation, Conversation.id == Request.conversation_id)
        .where(*where, or_(waiting, period))
        .group_by(Conversation.client_id, Request.assignee_id)
    )
    groups: dict[_Whose, _Group] = defaultdict(_Group)
    for client_id, assignee_id, oldest, *counts in rows:
        numbers = defaultdict(int, zip(counted, counts, strict=True))
        groups[client_id, assignee_id].add(_Group(numbers, oldest))
    return groups


async def _answered(
    session: AsyncSession, where: Sequence[ColumnElement[bool]], period: ColumnElement[bool], rules: ports.RequestRules
) -> list[tuple[_Whose, float]]:
    """Working hours to the first answer of each request of the period, whatever became of it later."""
    rows = await session.execute(
        select(Conversation.client_id, Request.assignee_id, Request.waiting_since, Request.answered_at)
        .join(Conversation, Conversation.id == Request.conversation_id)
        .where(*where, period, Request.answered_at.is_not(None))
    )
    return [((client_id, who), _hours(rules.between(since, at))) for client_id, who, since, at in rows if at]


def _merged[Key](groups: dict[_Whose, _Group], key_of: Callable[[_Whose], Key]) -> dict[Key, _Group]:
    merged: dict[Key, _Group] = defaultdict(_Group)
    for whose, group in groups.items():
        merged[key_of(whose)].add(group)
    return merged


def _sorted[Row: RequestNumbers](rows: Iterable[Row], name_of: Callable[[Row], str | None]) -> list[Row]:
    """Where most is overdue first, then where most is open; the row without a name last among equals."""

    def place(row: Row) -> tuple[Any, ...]:
        name = name_of(row)
        return -row.overdue, -row.open, name is None, (name or "").casefold()

    return sorted(rows, key=place)


def _hours(waited: timedelta) -> float:
    return waited / _HOUR
