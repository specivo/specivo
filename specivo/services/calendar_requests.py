"""Timed reply deadlines on the calendar, the agenda and calendar feeds.

Every surface uses the chat read rule and the first-reminder audience. The
request's own assignee can also see it when they retain access to the chat.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import ClassVar

from sqlalchemy import Integer, Select, String, and_, bindparam, cast, func, or_, select, tuple_
from sqlalchemy.dialects.postgresql import ARRAY

from specivo.conversations import api as conversations
from specivo.core.i18n import gettext as _
from specivo.core.sql_ids import id_in
from specivo.models.client import Client, ClientProject
from specivo.models.project import PROJECT_STATUS_ACTIVE, EnabledModule, Project
from specivo.services import acting_principal
from specivo.services.calendar_model import OVERDUE, REQUEST, SCOPE_USER, CalendarItem, CalendarQuery, Marker
from specivo.services.conversation_request_settings import ON_CALENDAR_SETTING, REQUIRES_ISSUE_SETTING

Request = conversations.ChatRequest
Conversation = conversations.Conversation

# The audience is evaluated a page at a time; the result cap counts only items the reader receives.
_PAGE_SIZE = 200
_Row = tuple[Request, Conversation]
_REF_TAIL = (cast(Conversation.number, String) + "#p" + cast(Request.first_number, String)).collate("C")


@dataclass(frozen=True, slots=True)
class _Project:
    key: str
    requires_issue: bool
    order: int


async def _projects(query: CalendarQuery) -> dict[int, _Project]:
    """The live projects with request deadlines enabled, ordered by key as in CalendarService."""
    stmt = (
        select(Project.id, Project.key, Project.settings[REQUIRES_ISSUE_SETTING].as_boolean())
        .join(EnabledModule, EnabledModule.project_id == Project.id)
        .where(
            EnabledModule.name == conversations.MODULE,
            Project.status == PROJECT_STATUS_ACTIVE,
            Project.deleting_at.is_(None),
            Project.settings[ON_CALENDAR_SETTING].as_boolean().is_not(False),
        )
        .order_by(Project.key.collate("C"))
    )
    if query.scope.project is not None:
        stmt = stmt.where(Project.id == query.scope.project.id)
    rows = (await query.session.execute(stmt)).all()
    return {
        project_id: _Project(key, requires_issue is True, n)
        for n, (project_id, key, requires_issue) in enumerate(rows, 1)
    }


async def _candidates(
    query: CalendarQuery, recipients: frozenset[int], projects: dict[int, _Project]
) -> Select[Request, Conversation]:
    readable = await conversations.visible_conversations_clause(
        query.session, query.reader, kinds=(conversations.KIND_CHAT,)
    )
    answered = and_(
        Request.status == conversations.REQUEST_ANSWERED,
        Request.issue_id.is_(None),
        id_in(Request.project_id, [project_id for project_id, project in projects.items() if project.requires_issue]),
    )
    stmt = (
        select(Request, Conversation)
        .join(
            Conversation,
            and_(Conversation.id == Request.conversation_id, Conversation.project_id == Request.project_id),
        )
        .outerjoin(conversations.ChatSource, conversations.ChatSource.id == Conversation.source_id)
        .where(
            readable,
            id_in(Request.project_id, projects),
            conversations.chat_reminders.possible_level_one_recipients(recipients),
            *conversations.chat_reminders.recording_clauses(),
            or_(Request.status == conversations.REQUEST_OPEN, answered),
            Request.due_at >= query.window.since,
            Request.due_at < query.window.until,
        )
    )
    return stmt.where(Request.assignee_id == query.assignee_id) if query.assignee_id is not None else stmt


async def _received(
    query: CalendarQuery,
    rows: Sequence[_Row],
    recipients: frozenset[int],
    projects: dict[tuple[int, str], conversations.Audience],
) -> list[_Row]:
    chats = {chat.id: chat for request, chat in rows if request.assignee_id not in recipients}
    audiences = (
        await conversations.chat_reminders.level_one_audiences(query.session, list(chats.values()), projects)
        if chats
        else {}
    )
    return [
        (request, chat)
        for request, chat in rows
        if request.assignee_id in recipients or recipients & audiences[chat.id].responsible_for(request)
    ]


async def _rows(query: CalendarQuery, recipients: frozenset[int], projects: dict[int, _Project]) -> list[_Row]:
    # The array preserves the project key order without joining the core projects table.
    # Within one project and chat ref the client and title are identical.
    project_order = func.array_position(bindparam(None, list(projects), type_=ARRAY(Integer)), Request.project_id)
    order = (Request.due_at, project_order, _REF_TAIL, Request.id)
    stmt = (await _candidates(query, recipients, projects)).order_by(*order).limit(_PAGE_SIZE)
    audiences: dict[tuple[int, str], conversations.Audience] = {}
    found: list[_Row] = []
    page = stmt
    while len(found) <= query.limit:
        rows = (await query.session.execute(page)).tuples().all()
        if not rows:
            break
        found.extend(await _received(query, rows, recipients, audiences))
        if len(rows) < _PAGE_SIZE:
            break
        last, chat = rows[-1]
        after = (last.due_at, projects[chat.project_id].order, f"{chat.number}#p{last.first_number}", last.id)
        page = stmt.where(tuple_(*order) > after)
    return found[: query.limit + 1]


async def _clients(query: CalendarQuery, rows: Sequence[_Row]) -> dict[tuple[int, int | None], str]:
    """The names of clients of the given projects, only for chats the reader will see."""
    clients = {chat.client_id for _, chat in rows if chat.client_id is not None}
    if not clients:
        return {}
    result = await query.session.execute(
        select(ClientProject.project_id, Client.id, Client.name)
        .join(Client, Client.id == ClientProject.client_id)
        .where(id_in(ClientProject.project_id, {chat.project_id for _, chat in rows}), id_in(Client.id, clients))
    )
    return {(project_id, client_id): name for project_id, client_id, name in result}


def _item(row: _Row, key: str, name: str | None, query: CalendarQuery) -> CalendarItem:
    request, chat = row
    title = _("Reply due: %(client)s") % {"client": name} if name else _("Reply due")
    return CalendarItem(
        kind=REQUEST,
        title=title,
        ref=f"{conversations.format_ref(chat.kind, key, chat.number)}#p{request.first_number}",
        url=(
            f"/api/v1/projects/{key}/conversations/chat/{chat.number}/passages/"
            f"?from_number={request.first_number}&order=number"
        ),
        project_key=key,
        start=request.due_at,
        all_day=False,
        status=request.status,
        markers=(Marker(OVERDUE),) if request.due_at < query.window.now else (),
        source_id=request.id,
        updated_at=request.updated_at,
        lock_version=request.lock_version,
    )


class RequestItems:
    """The request deadlines in the reader's personal or project agenda."""

    kinds: ClassVar[frozenset[str]] = frozenset({REQUEST})

    async def items(self, query: CalendarQuery) -> list[CalendarItem]:
        if query.window.empty or query.scope.scope.kind == SCOPE_USER or query.reader.is_anonymous:
            return []
        projects = await _projects(query)
        if not projects:
            return []
        principal = acting_principal.principal_for(query.reader.id)
        person = principal.on_behalf_of_id if principal else None
        recipients = frozenset({query.reader.id} if person is None else {query.reader.id, person})
        rows = await _rows(query, recipients, projects)
        clients = await _clients(query, rows)
        return [
            _item((request, chat), projects[chat.project_id].key, clients.get((chat.project_id, chat.client_id)), query)
            for request, chat in rows
        ]
