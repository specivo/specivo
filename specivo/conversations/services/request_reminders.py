"""Who is told that a request waits too long or is theirs, and when; core writes the notifications.

When a request is due and when the reminders come is
:mod:`~specivo.conversations.services.request_bursts`. This module runs the
reminders of one chat at a time (:func:`take`), in the transaction in which
core stores what people are told: each is given once, also when two sweeps
run at once or a client writes meanwhile.

Who is told:

1. when it is due: the assignee; without one the chat's owners; without any,
   its other members;
2. after twice the time: those who hold ``manage_conversations`` in the
   project. Being an administrator alone does not count.

Only who may open the chat now, and for an agent working for a person that
person too: nobody else ever learns that there is a chat. An assignee who may
not open it any more is passed over like none.

Nobody is told of a chat, or of a source, that is paused, of an archived
chat, with the module off, or in a project that is closed or archived:
answers are not recorded there. Its requests keep their times, and are told
of when it goes on.

An assignee is told at once (:func:`assigned`), whatever the reminders do.
That holds while the request is theirs and still needs something.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.conversations import access, ports
from specivo.conversations.models.conversation import (
    KIND_CHAT,
    ROLE_OWNER,
    STATUS_ACTIVE,
    Conversation,
    ConversationMember,
)
from specivo.conversations.models.request import ANSWERED, ESCALATED, NOT_REMINDED, OPEN, Request
from specivo.conversations.models.source import SOURCE_ACTIVE, Source
from specivo.conversations.services import conversation_service, request_bursts

#: New settings do not look at answered requests that began longer ago than this.
_ANSWERED_BEFORE = timedelta(days=366)


@dataclass(slots=True)
class Told:
    """What one person is told of a chat: the requests, and whether one of them waited twice the time."""

    request_ids: list[int] = field(default_factory=list)
    escalated: bool = False


@dataclass(frozen=True, slots=True)
class Held:
    """What people were told of requests that still holds."""

    #: The requests with a reminder.
    reminded: frozenset[int]
    #: The assignee of each that still needs something.
    assignees: dict[int, int]
    #: The first message of each that is there, by its number in the chat.
    firsts: dict[int, int]


@dataclass(frozen=True, slots=True)
class Reminders:
    conversation_id: int
    project_id: int
    #: By user id.
    told: dict[int, Told]
    #: The new level of each request, by its id.
    levels: dict[int, int]


async def settle(session: AsyncSession, requests: Iterable[Request]) -> None:
    """Write *requests* after a change, and close what people were told about a wait that is over.

    Every change of a request ends here, under its chat's row lock.
    """
    reminders: dict[int, list[int]] = defaultdict(list)
    assignments: dict[int, list[int]] = defaultdict(list)
    for request in requests:
        if request.reminded_at is not None and request.reminder_level == NOT_REMINDED:
            request.reminded_at = None
            reminders[request.conversation_id].append(request.id)
        if request.assignee_id is not None and not _needs(request):
            assignments[request.conversation_id].append(request.id)
    await session.flush()
    for chat_id in sorted({*reminders, *assignments}):
        await ports.journal().requests_over(session, chat_id, reminders[chat_id], assignments[chat_id])


async def assigned(session: AsyncSession, chat: Conversation, request: Request, actor_id: int) -> None:
    """*request* has another assignee, or none: whoever had it is told no more that it is theirs, the new one is."""
    await session.flush()
    await ports.journal().requests_over(session, chat.id, [], [request.id])
    await tell_assignee(session, chat, request, actor_id)


async def tell_assignee(session: AsyncSession, chat: Conversation, request: Request, actor_id: int) -> None:
    """Tell the assignee of *request*, whose account is locked, that it is theirs.

    Not when they did it themselves, and not of a request that needs nothing.
    """
    assignee = request.assignee_id
    if assignee is None or assignee == actor_id or not _needs(request):
        return
    if assignee in await readers(session, chat):
        await ports.journal().request_assigned(session, chat, request.id, assignee, actor_id)


def _needs(request: Request) -> bool:
    return request_bursts.still_needs(request.status, request.remind_at, request.reminder_level)


async def readers(session: AsyncSession, chat: Conversation) -> frozenset[int]:
    """The accounts that may open *chat* now; one that works for a person only when that person may too."""
    accounts = await access.reader_ids(session, chat)
    return _with_person(accounts, await ports.people().persons_of(session, accounts), accounts)


def _with_person(accounts: Collection[int], persons: dict[int, int], among: Collection[int]) -> frozenset[int]:
    return frozenset(user_id for user_id in accounts if persons.get(user_id, user_id) in among)


async def held(session: AsyncSession, request_ids: Collection[int]) -> Held:
    """What still holds of what people were told about *request_ids*."""
    if not request_ids:
        return Held(frozenset(), {}, {})
    rows = await session.execute(
        select(
            Request.id,
            Request.assignee_id,
            Request.status,
            Request.remind_at,
            Request.reminder_level,
            Request.first_number,
        ).where(Request.id.in_(sorted(request_ids)))
    )
    reminded: set[int] = set()
    assignees: dict[int, int] = {}
    firsts: dict[int, int] = {}
    for request_id, assignee_id, status, remind_at, level, first in rows.tuples():
        firsts[request_id] = first
        if level > NOT_REMINDED:
            reminded.add(request_id)
        if assignee_id is not None and request_bursts.still_needs(status, remind_at, level):
            assignees[request_id] = assignee_id
    return Held(frozenset(reminded), assignees, firsts)


# ---------------------------------------------------------------------------
# The sweep
# ---------------------------------------------------------------------------


async def chats_due(session: AsyncSession, now: datetime) -> list[int]:
    """The ids of the chats with a reminder to give, the longest awaited first."""
    rows = await session.execute(
        select(Request.conversation_id, Request.remind_at)
        .join(Conversation, Conversation.id == Request.conversation_id)
        .outerjoin(Source, Source.id == Conversation.source_id)
        .where(Request.remind_at <= now, *recording_clauses())
        .order_by(Request.remind_at, Request.id)
    )
    return list(dict.fromkeys(conversation_id for conversation_id, _at in rows))


async def take(session: AsyncSession, conversation_id: int, now: datetime) -> Reminders | None:
    """Raise the level of the chat's requests that are due a reminder, and say who is to be told of which.

    None when there is nothing to do, or somebody is writing to the chat right now: the next sweep comes soon.
    """
    chat = await session.scalar(
        select(Conversation)
        .outerjoin(Source, Source.id == Conversation.source_id)
        .where(Conversation.id == conversation_id, *recording_clauses())
        .with_for_update(of=Conversation, skip_locked=True)
        .execution_options(populate_existing=True)
    )
    if chat is None or not await _is_open(session, chat):
        return None
    requests = list(
        await session.scalars(
            select(Request)
            .where(Request.conversation_id == chat.id, Request.remind_at <= now)
            .order_by(Request.due_at, Request.id)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
    )
    if not requests:
        return None
    rules = (await ports.facts().request_rules(session, {chat.project_id}))[chat.project_id]
    people = await _people_of(session, chat)
    told: dict[int, Told] = defaultdict(Told)
    levels: dict[int, int] = {}
    for request in requests:
        level, following = request_bursts.after_reminder(request, now, rules)
        levels[request.id] = level
        for user_id in people.managers if level == ESCALATED else people.responsible.responsible_for(request):
            told[user_id].request_ids.append(request.id)
            told[user_id].escalated |= level == ESCALATED
        # Not through the row's version: a reminder must not refuse the change somebody is about to send.
        await session.execute(
            update(Request)
            .where(Request.id == request.id)
            .values(reminder_level=level, reminded_at=now, remind_at=following)
            .execution_options(synchronize_session=False)
        )
    return Reminders(chat.id, chat.project_id, dict(told), levels)


def recording_clauses() -> tuple[Any, ...]:
    """Messages are recorded there now: the chat is active, and so is what feeds it."""
    return Conversation.status == STATUS_ACTIVE, or_(Source.id.is_(None), Source.status == SOURCE_ACTIVE)


async def _is_open(session: AsyncSession, chat: Conversation) -> bool:
    project = (await ports.facts().facts(session, {chat.project_id})).get(chat.project_id)
    return (
        project is not None
        and project.active
        and await ports.access().module_enabled(session, chat.project_id, chat.kind)
    )


@dataclass(frozen=True, slots=True)
class Responsibility:
    """Who can receive a chat's first reminder, before choosing a request's assignee."""

    readers: frozenset[int]
    owners: frozenset[int]
    members: frozenset[int]

    def responsible_for(self, request: Request) -> frozenset[int]:
        if request.assignee_id is not None and request.assignee_id in self.readers:
            return frozenset({request.assignee_id})
        return self.owners or self.members


def _responsibility(readers: frozenset[int], roles: dict[int, str]) -> Responsibility:
    return Responsibility(
        readers=readers,
        owners=frozenset(user_id for user_id in readers if roles.get(user_id) == ROLE_OWNER),
        members=readers & roles.keys(),
    )


@dataclass(frozen=True, slots=True)
class _People:
    responsible: Responsibility
    managers: frozenset[int]


async def _people_of(session: AsyncSession, chat: Conversation) -> _People:
    rows = await session.execute(
        select(ConversationMember.user_id, ConversationMember.role).where(ConversationMember.conversation_id == chat.id)
    )
    roles = dict(rows.tuples().all())
    managing = await ports.access().audience(session, chat.project_id, chat.kind, access.MANAGE)
    accounts = await access.reader_ids(session, chat)
    persons = await ports.people().persons_of(session, accounts)
    opening = _with_person(accounts, persons, accounts)
    return _People(
        _responsibility(opening, roles),
        opening & managing.holders & _with_person(accounts, persons, managing.admins | managing.holders),
    )


def possible_level_one_recipients(user_ids: frozenset[int]) -> ColumnElement[bool]:
    """The assignee or a member who could receive the fallback, as a predicate over request rows."""
    return or_(
        Request.assignee_id.in_(sorted(user_ids)),
        exists(
            select(ConversationMember.id).where(
                ConversationMember.conversation_id == Request.conversation_id,
                ConversationMember.user_id.in_(sorted(user_ids)),
            )
        ),
    )


async def level_one_audiences(
    session: AsyncSession, chats: Sequence[Conversation], projects: dict[int, ports.Audience]
) -> dict[int, Responsibility]:
    """Load first-reminder audiences for a batch, reusing project grants within one calendar read."""
    rows = await session.execute(
        select(ConversationMember.conversation_id, ConversationMember.user_id, ConversationMember.role).where(
            ConversationMember.conversation_id.in_([chat.id for chat in chats])
        )
    )
    roles: dict[int, dict[int, str]] = defaultdict(dict)
    for chat_id, user_id, role in rows:
        roles[chat_id][user_id] = role
    missing = {chat.project_id for chat in chats} - projects.keys()
    if missing:
        loaded = await ports.access().audiences(session, missing, KIND_CHAT)
        empty = ports.Audience(frozenset(), frozenset())
        projects.update((project_id, loaded.get(project_id, empty)) for project_id in missing)
    accounts = {
        chat.id: access.audience_readers(chat, projects[chat.project_id], set(roles[chat.id])) for chat in chats
    }
    persons = await ports.people().persons_of(session, set().union(*accounts.values()))
    return {
        chat_id: _responsibility(_with_person(readers, persons, readers), roles[chat_id])
        for chat_id, readers in accounts.items()
    }


# ---------------------------------------------------------------------------
# New settings
# ---------------------------------------------------------------------------


async def projects_with_requests(session: AsyncSession) -> list[int]:
    """The projects in which a request may be due."""
    waiting = or_(Request.status.in_((OPEN, ANSWERED)), Request.remind_at.is_not(None))
    return list(
        await session.scalars(select(Request.project_id).where(waiting).distinct().order_by(Request.project_id))
    )


async def apply_rules(session: AsyncSession, project_id: int, now: datetime) -> None:
    """The settings of the project changed: its requests are due by the new ones.

    Locks the project's conversations: whoever writes to one reads the
    settings under that lock, so none is left with the old ones.
    """
    rules = (await ports.facts().request_rules(session, {project_id}))[project_id]
    await conversation_service.lock_project(session, project_id)
    concerned = [Request.status == OPEN, and_(Request.status == ANSWERED, Request.remind_at.is_not(None))]
    concerned.append(and_(Request.status == ANSWERED, Request.reminder_level > NOT_REMINDED))
    if rules.requires_issue:
        recent = Request.waiting_since > now - _ANSWERED_BEFORE
        concerned.append(and_(Request.status == ANSWERED, recent))
    requests = list(
        await session.scalars(
            select(Request)
            .where(Request.project_id == project_id, or_(*concerned))
            .order_by(Request.id)
            .execution_options(populate_existing=True)
        )
    )
    for request in requests:
        request_bursts.apply_rules(request, now, rules)
    await settle(session, requests)
