"""Which issues of a project are a client's, for reports and the link graph.

An issue is a client's when

- the project is ``dedicated`` to the client, or
- a passage of one of the client's conversations is linked to it.

Read for one reader: only issues they may see, and only through conversations
they may open, so two readers may get different issues. A conversation counts
while the client is linked to its project; it may be a chat of another project
of the same client. A rejected link does not count.

An issue made from a request of the client is among them: it is linked
``created_from`` the request's messages (``chat_request_issues``), and the
request loses it when that link goes, so requests need no branch of their own.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import and_, false, select, true

from specivo.conversations import api as conversations
from specivo.core.sql_ids import id_in
from specivo.models.client import ClientProject
from specivo.models.issue import Issue
from specivo.models.passage_link import PassageLink
from specivo.services.issue_service import IssueService

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.models.client import Client
    from specivo.models.project import Project
    from specivo.models.user import User


async def issues_of(session: AsyncSession, client: Client, project: Project, reader: User) -> ColumnElement[bool]:
    """A predicate over ``issues``: the issues of *project* that are *client*'s and that *reader* may see.

    False for a project the client is not linked to.
    """
    rows = await session.execute(
        select(ClientProject.project_id, ClientProject.dedicated).where(ClientProject.client_id == client.id)
    )
    links = dict(rows.tuples().all())
    if project.id not in links:
        return false()
    seen = await IssueService().visible_issues_clause(session, reader)
    theirs = true() if links[project.id] else await _linked_from_conversations(session, client.id, set(links), reader)
    return and_(Issue.project_id == project.id, theirs, *([seen] if seen is not None else []))


async def _linked_from_conversations(
    session: AsyncSession, client_id: int, project_ids: set[int], reader: User
) -> ColumnElement[bool]:
    """The issues linked from a passage of the client's conversations in *project_ids* that *reader* may open."""
    # Two statements: the conversations are in schema ``conv``, which core does not join.
    open_ids = await conversations.visible_ids_of_client(session, reader, client_id, project_ids)
    return Issue.id.in_(
        select(PassageLink.target_issue_id).where(
            id_in(PassageLink.conversation_id, open_ids),
            PassageLink.target_issue_id.is_not(None),
            PassageLink.rejected_at.is_(None),
        )
    )
