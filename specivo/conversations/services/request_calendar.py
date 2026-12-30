"""Visible request deadlines for the calendar, with the first reminder's audience.

A request that rests only on what an export file says is left out: a feed leaves Specivo without the mark.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import Integer, Select, String, and_, bindparam, cast, func, or_, select, tuple_
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import access, ports
from specivo.conversations.models.conversation import KIND_CHAT, Conversation
from specivo.conversations.models.request import ANSWERED, OPEN, Request
from specivo.conversations.models.source import Source
from specivo.conversations.services import request_bursts, request_reminders, request_tracking
from specivo.core.sql_ids import id_in
from specivo.core.time_window import TimeWindow

if TYPE_CHECKING:
    from specivo.models.user import User

_PAGE_SIZE = 200
_Row = tuple[Request, Conversation]
_REF_TAIL = (cast(Conversation.number, String) + "#p" + cast(Request.first_number, String)).collate("C")


@dataclass(frozen=True, slots=True)
class DeadlineQuery:
    reader: User
    recipients: frozenset[int]
    window: TimeWindow
    project_ids: list[int]  # ordered by project key
    requires_issue: set[int]
    assignee_id: int | None
    limit: int


@dataclass(frozen=True, slots=True)
class Deadline:
    id: int
    project_id: int
    client_id: int | None
    chat_number: int
    first_number: int
    due_at: datetime
    status: str
    updated_at: datetime
    lock_version: int

    @property
    def waiting_for_issue(self) -> bool:
        return self.status == ANSWERED


async def _candidates(session: AsyncSession, query: DeadlineQuery) -> Select[Request, Conversation]:
    readable = await access.visible_conversations_clause(session, query.reader, kinds=(KIND_CHAT,))
    answered = and_(
        Request.status == ANSWERED,
        Request.issue_id.is_(None),
        request_bursts.pending_reminder_clause(),
        id_in(Request.project_id, query.requires_issue),
    )
    stmt = (
        select(Request, Conversation)
        .join(
            Conversation,
            and_(Conversation.id == Request.conversation_id, Conversation.project_id == Request.project_id),
        )
        .outerjoin(Source, Source.id == Conversation.source_id)
        .where(
            readable,
            id_in(Request.project_id, query.project_ids),
            request_reminders.possible_level_one_recipients(query.recipients),
            *request_reminders.recording_clauses(),
            or_(Request.status == OPEN, answered),
            request_tracking.is_confirmed(),
            query.window.clause(Request.due_at),
        )
    )
    return stmt.where(Request.assignee_id == query.assignee_id) if query.assignee_id is not None else stmt


async def _received(
    session: AsyncSession,
    rows: Sequence[_Row],
    recipients: frozenset[int],
    projects: dict[int, ports.Audience],
) -> list[_Row]:
    chats = {chat.id: chat for request, chat in rows if request.assignee_id not in recipients}
    audiences = await request_reminders.level_one_audiences(session, list(chats.values()), projects) if chats else {}
    return [
        (request, chat)
        for request, chat in rows
        if request.assignee_id in recipients or recipients & audiences[chat.id].responsible_for(request)
    ]


async def _rows(session: AsyncSession, query: DeadlineQuery) -> list[_Row]:
    # The array preserves the project key order without joining the core projects table.
    # Within one project and chat ref the client and title are identical.
    project_order = func.array_position(bindparam(None, query.project_ids, type_=ARRAY(Integer)), Request.project_id)
    order = (Request.due_at, project_order, _REF_TAIL, Request.id)
    stmt = (await _candidates(session, query)).order_by(*order).limit(_PAGE_SIZE)
    project_order_by_id = {project_id: index for index, project_id in enumerate(query.project_ids, 1)}
    audiences: dict[int, ports.Audience] = {}
    found: list[_Row] = []
    page = stmt
    while len(found) <= query.limit:
        rows = (await session.execute(page)).tuples().all()
        if not rows:
            break
        found.extend(await _received(session, rows, query.recipients, audiences))
        if len(rows) < _PAGE_SIZE:
            break
        last, chat = rows[-1]
        after = (last.due_at, project_order_by_id[chat.project_id], f"{chat.number}#p{last.first_number}", last.id)
        page = stmt.where(tuple_(*order) > after)
    return found[: query.limit + 1]


async def deadlines(session: AsyncSession, query: DeadlineQuery) -> list[Deadline]:
    """The first visible deadlines, with one extra row to signal truncation."""
    return [
        Deadline(
            request.id,
            chat.project_id,
            chat.client_id,
            chat.number,
            request.first_number,
            request.due_at,
            request.status,
            request.updated_at,
            request.lock_version,
        )
        for request, chat in await _rows(session, query)
    ]
