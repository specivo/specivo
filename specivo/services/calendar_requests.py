"""Timed reply deadlines on the calendar, the agenda and calendar feeds.

Every surface uses the chat read rule and the first-reminder audience. The
request's own assignee can also see it when they retain access to the chat. An
item links to the chat at the request's first message.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from sqlalchemy import select

from specivo.conversations import api as conversations
from specivo.core.i18n import gettext as _
from specivo.core.sql_ids import id_in
from specivo.core.time_window import TimeWindow
from specivo.models.client import Client, ClientProject
from specivo.models.project import PROJECT_STATUS_ACTIVE, EnabledModule, Project
from specivo.services import acting_principal
from specivo.services.calendar_model import OVERDUE, REQUEST, SCOPE_USER, CalendarItem, CalendarQuery, Marker
from specivo.services.conversation_request_settings import ON_CALENDAR_SETTING, REQUIRES_ISSUE_SETTING
from specivo.services.conversation_urls import chat_url


@dataclass(frozen=True, slots=True)
class _Project:
    key: str
    requires_issue: bool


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
    return {project_id: _Project(key, requires_issue is True) for project_id, key, requires_issue in rows}


async def _clients(
    query: CalendarQuery, rows: list[conversations.request_calendar.Deadline]
) -> dict[tuple[int, int | None], str]:
    """The names of clients of the given projects, only for chats the reader will see."""
    clients = {row.client_id for row in rows if row.client_id is not None}
    if not clients:
        return {}
    result = await query.session.execute(
        select(ClientProject.project_id, Client.id, Client.name)
        .join(Client, Client.id == ClientProject.client_id)
        .where(id_in(ClientProject.project_id, {row.project_id for row in rows}), id_in(Client.id, clients))
    )
    return {(project_id, client_id): name for project_id, client_id, name in result}


def _title(waiting_for_issue: bool, name: str | None) -> str:
    if waiting_for_issue:
        return _("Issue due: %(client)s") % {"client": name} if name else _("Issue due")
    return _("Reply due: %(client)s") % {"client": name} if name else _("Reply due")


def _item(
    row: conversations.request_calendar.Deadline, key: str, name: str | None, query: CalendarQuery
) -> CalendarItem:
    return CalendarItem(
        kind=REQUEST,
        title=_title(row.waiting_for_issue, name),
        ref=f"{conversations.format_ref(conversations.KIND_CHAT, key, row.chat_number)}#p{row.first_number}",
        url=chat_url(key, row.chat_number, row.first_number),
        project_key=key,
        start=row.due_at,
        all_day=False,
        status=row.status,
        markers=(Marker(OVERDUE),) if row.due_at < query.window.now else (),
        source_id=row.id,
        updated_at=row.updated_at,
        lock_version=row.lock_version,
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
        deadlines = conversations.request_calendar.DeadlineQuery(
            reader=query.reader,
            recipients=recipients,
            window=TimeWindow(since=query.window.since, until=query.window.until),
            project_ids=list(projects),
            requires_issue={project_id for project_id, project in projects.items() if project.requires_issue},
            assignee_id=query.assignee_id,
            limit=query.limit,
        )
        rows = await conversations.request_calendar.deadlines(query.session, deadlines)
        clients = await _clients(query, rows)
        return [
            _item(row, projects[row.project_id].key, clients.get((row.project_id, row.client_id)), query)
            for row in rows
        ]
