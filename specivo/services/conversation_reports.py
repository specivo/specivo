"""Reports about conversations with clients: how requests are handled, and clients who are worked for in silence.

Both are counted for one reader: only chats they may open, only issues and
comments they may see. For an agent acting for a person that is what both may
open.

**Client activity** sets the changes of a client's issues in the project (new
issues, status changes, comments) against the messages in the client's chats.
Which issues are a client's: ``services/client_issues.py``. Its chats are those
of every project it is linked to: what was said in another project was said.
A client is ``silent`` when its issues changed and nobody wrote: perhaps the
conversation happened somewhere else. Of a client all of whose chats are
hidden from the reader the report says nothing, as "nobody wrote" would be a
statement about them; one without any chat is ``no_recorded_chat`` too.

The chats are in schema ``conv``, which core does not join: each side is asked
once for all clients, and they meet here by client id.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from sqlalchemy import and_, exists, func, or_, select

from specivo.conversations import api as conversations
from specivo.conversations.schemas.people import ClientRefOut
from specivo.core.exceptions import ValidationError
from specivo.core.i18n import gettext as _
from specivo.core.sql_ids import id_in
from specivo.models.client import Client, ClientProject
from specivo.models.issue import Issue
from specivo.models.journal import Journal, JournalDetail
from specivo.models.project import Project
from specivo.schemas.conversation_report import ClientActivity, ClientActivityReport, ConversationRequestReport
from specivo.services import client_access, client_issues
from specivo.services.conversation_lookup import find_project
from specivo.services.conversation_request_settings import calendar_of, instance_timezone, working_hours
from specivo.services.journal_service import JournalService, comment_clause

if TYPE_CHECKING:
    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User

DEFAULT_PERIOD_DAYS = 30
MAX_PERIOD_DAYS = 366
DEFAULT_ACTIVITY_DAYS = 14
MAX_ACTIVITY_DAYS = 180

_DAY = timedelta(days=1)


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------


async def find_project_for(
    session: AsyncSession, project_key: str, reader: User, request: Request | None = None
) -> Project:
    """The project whose reports *reader* may read: they view its issues and its conversations (404)."""
    await client_access.project_for_reader(session, reader, project_key)
    return await find_project(session, project_key, reader, request=request)


async def request_report(
    session: AsyncSession,
    project: Project,
    reader: User,
    first: date | None = None,
    last: date | None = None,
    now: datetime | None = None,
    *,
    days: int = DEFAULT_PERIOD_DAYS,
) -> ConversationRequestReport:
    """The project's requests from day *first* to day *last*, by default the last *days*; 422 for more than a year."""
    now = now or datetime.now(UTC)
    zone = ZoneInfo(calendar_of(working_hours(project.settings), await instance_timezone(session)).timezone)
    if last is None:
        last = max(now.astimezone(zone).date(), first or date.min)
    first = first or last - (days - 1) * _DAY
    if first > last:
        raise ValidationError(_("The period ends before it begins"), field="to")
    if (last - first).days >= MAX_PERIOD_DAYS:
        message = _("The period may not be longer than %(days)s days") % {"days": MAX_PERIOD_DAYS}
        raise ValidationError(message, field="from")
    since, until = (datetime.combine(day, time.min, zone) for day in (first, last + _DAY))
    found = await conversations.chat_request_report.report(session, reader, project.id, since, until, now)
    return ConversationRequestReport(from_=first, to=last, timezone=zone.key, **dict(found))


# ---------------------------------------------------------------------------
# Clients
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _Changes:
    new_issues: int = 0
    status_changes: int = 0
    comments: int = 0

    def __bool__(self) -> bool:
        return bool(self.new_issues or self.status_changes or self.comments)

    @classmethod
    def total(cls, parts: Iterable[_Changes]) -> _Changes:
        total = cls()
        for part in parts:
            total.new_issues += part.new_issues
            total.status_changes += part.status_changes
            total.comments += part.comments
        return total


async def client_activity(
    session: AsyncSession,
    project: Project,
    reader: User,
    days: int = DEFAULT_ACTIVITY_DAYS,
    now: datetime | None = None,
) -> ClientActivityReport:
    """The project's clients that are not archived, the silent ones first."""
    until = now or datetime.now(UTC)
    since = until - days * _DAY
    dedicated = await _clients(session, project)
    chats = await conversations.chat_activity.chats_of_clients(session, reader, await _projects_of(session, dedicated))
    # One with chats none of which the reader may open is left out.
    shown = {client: own for client in dedicated if (own := chats.get(client.id)) is None or own.open_ids}
    open_ids = {client.id: own.open_ids for client, own in shown.items() if own is not None}
    said = await conversations.chat_activity.said_in(
        session, {i for ids in open_ids.values() for i in ids}, since, until
    )
    linked = await client_issues.linked_issues(session, project, open_ids, reader)
    whole = any(dedicated[client] for client in shown)
    changes = await _changes(
        session, project, reader, since, until, None if whole else {i for ids in linked.values() for i in ids}
    )
    items = []
    for client, own in shown.items():
        issues = changes.keys() if dedicated[client] else changes.keys() & linked.get(client.id, set())
        messages = [said[i] for i in open_ids.get(client.id, ()) if i in said]
        items.append(_item(client, own, _Changes.total(changes[i] for i in issues), messages))
    items.sort(key=lambda item: (not item.silent, item.client.name.casefold()))
    return ClientActivityReport(days=days, since=since, until=until, items=items)


def _item(
    client: Client,
    chats: conversations.chat_activity.ClientChats | None,
    changes: _Changes,
    messages: Collection[conversations.chat_activity.Said],
) -> ClientActivity:
    by_client, by_staff = sum(m.clients for m in messages), sum(m.staff for m in messages)
    return ClientActivity(
        client=ClientRefOut.model_validate(client),
        new_issues=changes.new_issues,
        status_changes=changes.status_changes,
        comments=changes.comments,
        client_messages=by_client,
        staff_messages=by_staff,
        last_message_at=chats.last_message_at if chats is not None else None,
        silent=bool(changes) and not by_client and not by_staff,
        no_recorded_chat=chats is None,
    )


async def _clients(session: AsyncSession, project: Project) -> dict[Client, bool]:
    """The project's clients that are not archived, and whether the project is dedicated to each."""
    rows = await session.execute(
        select(Client, ClientProject.dedicated)
        .join(ClientProject, ClientProject.client_id == Client.id)
        .where(ClientProject.project_id == project.id, Client.archived_at.is_(None))
    )
    return {client: dedicated for client, dedicated in rows}


async def _projects_of(session: AsyncSession, clients: Iterable[Client]) -> dict[int, set[int]]:
    """The projects each client is linked to, by its id."""
    projects: dict[int, set[int]] = {client.id: set() for client in clients}
    rows = await session.execute(
        select(ClientProject.client_id, ClientProject.project_id)
        .join(Project, Project.id == ClientProject.project_id)
        .where(id_in(ClientProject.client_id, projects), Project.deleting_at.is_(None))
    )
    for client_id, project_id in rows:
        projects[client_id].add(project_id)
    return projects


async def _changes(
    session: AsyncSession,
    project: Project,
    reader: User,
    since: datetime,
    until: datetime,
    issue_ids: Collection[int] | None,
) -> dict[int, _Changes]:
    """What happened to the project's issues *reader* may see, by issue id; *issue_ids* None: to all of them."""
    seen = await client_issues.seen_in(session, project, reader)
    if issue_ids is not None:
        seen = and_(seen, id_in(Issue.id, issue_ids))
    changes: dict[int, _Changes] = {}
    for issue_id in await session.scalars(select(Issue.id).where(seen, Issue.created_at.between(since, until))):
        changes[issue_id] = _Changes(new_issues=1)
    status = exists(
        select(JournalDetail.id).where(
            JournalDetail.journal_id == Journal.id,
            JournalDetail.property == "attr",
            JournalDetail.prop_key == "status_id",
        )
    )
    comment = comment_clause()
    rows = await session.execute(
        select(
            Issue.id,
            func.count().filter(status).label("status_changes"),
            func.count().filter(comment).label("comments"),
        )
        .select_from(Journal)
        .join(Issue, Issue.id == Journal.issue_id)
        .where(
            seen,
            Journal.project_id == project.id,  # for its index: a move of the issue keeps it right
            Journal.created_at.between(since, until),
            or_(status, comment),
            await JournalService().readable_clause(session, reader, project.id),
        )
        .group_by(Issue.id)
    )
    for row in rows:
        of_issue = changes.setdefault(row.id, _Changes())
        of_issue.status_changes, of_issue.comments = row.status_changes, row.comments
    return changes
