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

from collections import defaultdict
from collections.abc import Collection, Mapping
from typing import TYPE_CHECKING

from sqlalchemy import and_, false, or_, select, true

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
    theirs = true() if links[project.id] else await _linked_from_conversations(session, client.id, set(links), reader)
    return and_(await seen_in(session, project, reader), theirs)


async def seen_in(session: AsyncSession, project: Project, reader: User) -> ColumnElement[bool]:
    """The issues of *project* that *reader* may see."""
    seen = await IssueService().visible_issues_clause(session, reader)
    return and_(Issue.project_id == project.id, *([seen] if seen is not None else []))


async def linked_issues(
    session: AsyncSession, project: Project, open_ids: Mapping[int, Collection[int]], reader: User
) -> dict[int, set[int]]:
    """:func:`issues_of` for many clients at once, but for a dedicated project: the issue ids, by client id.

    *open_ids*: of each client the conversations in its projects that *reader* may open.
    """
    client_of = {conversation_id: client_id for client_id, ids in open_ids.items() for conversation_id in ids}
    if not client_of:
        return {}
    rows = await session.execute(
        select(PassageLink.conversation_id, PassageLink.target_issue_id)
        .join(Issue, Issue.id == PassageLink.target_issue_id)
        .where(links_of(client_of), await seen_in(session, project, reader))
        .distinct()
    )
    found: dict[int, set[int]] = defaultdict(set)
    for conversation_id, issue_id in rows:
        if issue_id is not None:
            found[client_of[conversation_id]].add(issue_id)
    return found


async def _linked_from_conversations(
    session: AsyncSession, client_id: int, project_ids: set[int], reader: User
) -> ColumnElement[bool]:
    """The issues linked from a passage of the client's conversations in *project_ids* that *reader* may open."""
    # Two statements: the conversations are in schema ``conv``, which core does not join.
    open_ids = await conversations.visible_ids_of_client(session, reader, client_id, project_ids)
    return Issue.id.in_(select(PassageLink.target_issue_id).where(links_of(open_ids)))


def theirs(projects: Mapping[int, bool], open_ids: Collection[int]) -> ColumnElement[bool]:
    """The issues that are a client's, in all its projects at once; the caller adds what the reader may see.

    *projects*: whether each is dedicated to the client. *open_ids*: its conversations the reader may open.
    """
    linked = Issue.id.in_(select(PassageLink.target_issue_id).where(links_of(open_ids)))
    return and_(id_in(Issue.project_id, projects), or_(in_dedicated(projects), linked))


def in_dedicated(projects: Mapping[int, bool]) -> ColumnElement[bool]:
    """The issues of those of *projects* that are dedicated to the client."""
    return id_in(Issue.project_id, [project_id for project_id, dedicated in projects.items() if dedicated])


def links_of(conversation_ids: Collection[int]) -> ColumnElement[bool]:
    """The links from *conversation_ids* to an issue that were not rejected."""
    return and_(
        id_in(PassageLink.conversation_id, conversation_ids),
        PassageLink.target_issue_id.is_not(None),
        PassageLink.rejected_at.is_(None),
    )
