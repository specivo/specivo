"""Clients in the link graph: the hub ``client:acme-retail``, its chats and its issues.

- ``with_client``: from a chat to the client it is held with, while the client
  is linked to the chat's project;
- ``client_of``: from an issue to the client it is worked on for, as the client
  reports count it (``client_issues``): the project is dedicated to the client,
  or a message of one of the client's chats is linked to the issue. Its time is
  the issue's creation, or when the first such link was made.

Both are read live: no id, no provenance.

A client is shown to whoever may see it (``client_access``: the issues of one
of its projects), and to an agent only when the person it acts for may too.
Its members and its ``degree`` count the chats the reader may open and the
issues they may see. An issue known as the client's only through a hidden
chat is not shown as the client's.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable
from typing import TYPE_CHECKING, Any

from sqlalchemy import BigInteger, and_, bindparam, case, column, distinct, func, select
from sqlalchemy.dialects.postgresql import ARRAY

from specivo.conversations import api as conversations
from specivo.core.sql_ids import id_in
from specivo.models.client import Client, ClientProject
from specivo.models.issue import Issue
from specivo.models.passage_link import PassageLink
from specivo.models.project import Project
from specivo.services import client_issues
from specivo.services.entity_link_conversation_type import CONVERSATION
from specivo.services.entity_link_model import LinkNode, NodeKey, _RawEdge, ids_of
from specivo.services.nameable_users import viewers

if TYPE_CHECKING:
    from datetime import datetime

    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User
    from specivo.services.entity_link_nodes import HubReader

NODE_CLIENT = "client"
KIND_WITH_CLIENT = "with_client"
KIND_CLIENT_OF = "client_of"
CLIENT_KINDS = frozenset({KIND_WITH_CLIENT, KIND_CLIENT_OF})
ARCHIVED = "archived"
_ISSUE = "issue"

#: The projects of a client, and whether each is dedicated to it.
type ClientProjects = dict[int, bool]


def _edge(item: NodeKey, client_id: int, kind: str, at: datetime | None) -> _RawEdge:
    client: NodeKey = (NODE_CLIENT, client_id)
    return _RawEdge(item, client, kind, identity=(kind, item, client), at=at)


class ClientReader:
    """The clients one reader may see and their members; part of a ``HubReader`` (which owns the window)."""

    def __init__(self, hubs: HubReader) -> None:
        self.hubs = hubs
        self.session: AsyncSession = hubs.session
        self.user: User = hubs.user
        self._projects: dict[int, ClientProjects] = {}

    async def visible(self, client_ids: Collection[int]) -> set[int]:
        """Those of *client_ids* that the reader, and the person an agent acts for, may see."""
        if not client_ids or self.user.is_anonymous:
            return set()
        # Imported here: the project settings import the graph's nodes, and client access imports the projects.
        from specivo.services import client_access

        readers = await viewers(self.session, self.user)
        if all(client_access.sees_every_client(reader) for reader in readers):
            return set(client_ids)
        links = await self._projects_of(client_ids)
        wanted = {project_id for of_client in links.values() for project_id in of_client}
        projects = list(await self.session.scalars(select(Project).where(id_in(Project.id, wanted))))
        for reader in readers:
            wanted &= await client_access.viewable(self.session, reader, projects)
        return {client_id for client_id, of_client in links.items() if wanted & of_client.keys()}

    async def _projects_of(self, client_ids: Collection[int]) -> dict[int, ClientProjects]:
        missing = set(client_ids) - self._projects.keys()
        if missing:
            self._projects.update({client_id: {} for client_id in missing})
            rows = await self.session.execute(
                select(ClientProject.client_id, ClientProject.project_id, ClientProject.dedicated).where(
                    id_in(ClientProject.client_id, missing)
                )
            )
            for client_id, project_id, dedicated in rows:
                self._projects[client_id][project_id] = dedicated
        return {client_id: self._projects[client_id] for client_id in client_ids}

    async def describe(self, client_ids: Collection[int]) -> dict[NodeKey, LinkNode]:
        if not client_ids:
            return {}
        rows = await self.session.execute(
            select(Client.id, Client.key, Client.name, Client.archived_at).where(id_in(Client.id, client_ids))
        )
        return {
            (NODE_CLIENT, client_id): LinkNode(
                f"{NODE_CLIENT}:{key}", NODE_CLIENT, name, ARCHIVED if archived_at is not None else None, None
            )
            for client_id, key, name, archived_at in rows
        }

    # -- from an item to its client --------------------------------------------------

    async def item_edges(
        self, issues: set[int], chats: set[int], kinds: Iterable[str], limit: int
    ) -> tuple[list[_RawEdge], bool]:
        """The client edges of the issues and chats (the reader filters both ends); whether a read reached *limit*."""
        edges: list[_RawEdge] = []
        hit = False
        if KIND_WITH_CLIENT in kinds and chats:
            edges = await self._clients_of_chats(chats)
        if KIND_CLIENT_OF in kinds and issues:
            found, hit = await self._clients_of_issues(issues, limit)
            edges.extend(found)
        return edges, hit

    async def _clients_of_chats(self, chat_ids: set[int]) -> list[_RawEdge]:
        chats = await conversations.chat_graph.visible_chats(self.session, self.user, chat_ids)
        return [
            _edge((CONVERSATION, chat.id), chat.client_id, KIND_WITH_CLIENT, chat.created_at)
            for chat in await self._held_with_clients(chats.values())
            if chat.client_id is not None
        ]

    async def _held_with_clients(
        self, chats: Iterable[conversations.chat_graph.ChatFacts]
    ) -> list[conversations.chat_graph.ChatFacts]:
        """Those of *chats* whose client is linked to the chat's project."""
        chats = [chat for chat in chats if chat.client_id is not None]
        projects = await self._projects_of({chat.client_id for chat in chats if chat.client_id is not None})
        return [chat for chat in chats if chat.project_id in projects[chat.client_id or 0]]

    async def _clients_of_issues(self, issue_ids: set[int], limit: int) -> tuple[list[_RawEdge], bool]:
        rows = (
            await self.session.execute(
                select(Issue.id, Issue.created_at, ClientProject.client_id, ClientProject.dedicated)
                .join(ClientProject, ClientProject.project_id == Issue.project_id)
                .where(id_in(Issue.id, issue_ids))
                .order_by(Issue.id, ClientProject.client_id)
            )
        ).all()
        edges = [
            _edge((_ISSUE, row.id), row.client_id, KIND_CLIENT_OF, row.created_at) for row in rows if row.dedicated
        ]
        possible = {(row.id, row.client_id) for row in rows if not row.dedicated}
        linked, hit = await self._first_links(possible, limit)
        edges.extend(_edge((_ISSUE, issue), client, KIND_CLIENT_OF, at) for (issue, client), at in linked.items())
        return edges, hit

    async def _first_links(
        self, possible: set[tuple[int, int]], limit: int
    ) -> tuple[dict[tuple[int, int], datetime], bool]:
        """Which ``(issue id, client id)`` of *possible* a chat of the client links, and since when."""
        issues = {issue_id for issue_id, _client in possible}
        if not issues:
            return {}, False
        targets = id_in(PassageLink.target_issue_id, issues), PassageLink.rejected_at.is_(None)
        ids = await self.session.scalars(select(PassageLink.conversation_id).where(*targets).distinct())
        opened = await conversations.chat_graph.visible_chats(self.session, self.user, ids)
        chats = {chat.id: chat.client_id for chat in await self._held_with_clients(opened.values())}
        if not chats:
            return {}, False
        rows = (
            await self.session.execute(
                select(PassageLink.target_issue_id, PassageLink.conversation_id, func.min(PassageLink.created_at))
                .where(*targets, id_in(PassageLink.conversation_id, chats))
                .group_by(PassageLink.target_issue_id, PassageLink.conversation_id)
                .order_by(PassageLink.target_issue_id, PassageLink.conversation_id)
                .limit(limit)
            )
        ).all()
        found: dict[tuple[int, int], datetime] = {}
        for issue_id, conversation_id, at in rows:
            pair = (issue_id, chats[conversation_id] or 0)
            if pair in possible:
                found[pair] = min(at, found.get(pair, at))
        return found, len(rows) >= limit

    # -- from a client to its members ----------------------------------------------------

    async def member_edges(self, client_id: int, kinds: Collection[str], cap: int) -> list[_RawEdge]:
        """The client's chats and issues inside the window, the newest first, at most *cap* of each."""
        projects = (await self._projects_of({client_id}))[client_id]
        chats = await self._chats({client_id: projects})
        edges: list[_RawEdge] = []
        if KIND_WITH_CLIENT in kinds:
            inside = [chat for chat in chats if self.hubs.window.contains(chat.created_at)]
            edges = [
                _edge((CONVERSATION, chat.id), client_id, KIND_WITH_CLIENT, chat.created_at)
                for chat in self.hubs.count_cap(inside[:cap], cap)
            ]
        if KIND_CLIENT_OF in kinds:
            issues, at = await self._issues(projects, {chat.id for chat in chats})
            rows = await self.session.execute(
                issues.add_columns(at).where(self.hubs.window.clause(at)).order_by(Issue.id.desc()).limit(cap)
            )
            edges.extend(
                _edge((_ISSUE, issue_id), client_id, KIND_CLIENT_OF, since)
                for issue_id, since in self.hubs.count_cap(rows.all(), cap)
            )
        return edges

    async def degrees(self, client_ids: Iterable[int], kinds: Collection[str]) -> dict[int, int]:
        """How many chats and issues the reader may see point at each client, over *kinds*."""
        ids = set(client_ids)
        chats = await self._chats(await self._projects_of(ids))
        counts: Counter[int] = Counter()
        if KIND_WITH_CLIENT in kinds:
            counts.update(chat.client_id or 0 for chat in chats if self.hubs.window.existed(chat.created_at))
        if KIND_CLIENT_OF in kinds:
            counts.update(await self._dedicated_counts(ids))
            counts.update(await self._linked_counts(chats))
        return {client_id: counts[client_id] for client_id in ids}

    async def _dedicated_counts(self, client_ids: set[int]) -> dict[int, int]:
        """How many issues the reader may see in the projects dedicated to each client."""
        return await self._count_issues(
            select(ClientProject.client_id, func.count(Issue.id))
            .join(Issue, Issue.project_id == ClientProject.project_id)
            .where(id_in(ClientProject.client_id, client_ids), ClientProject.dedicated.is_(True))
            .group_by(ClientProject.client_id)
        )

    async def _linked_counts(self, chats: list[conversations.chat_graph.ChatFacts]) -> dict[int, int]:
        """How many issues of a client's other projects its *chats* link, as :meth:`_issues` lists them."""
        if not chats:
            return {}
        held = (
            func.unnest(
                bindparam(None, [chat.id for chat in chats], type_=ARRAY(BigInteger)),
                bindparam(None, [chat.client_id for chat in chats], type_=ARRAY(BigInteger)),
            )
            .table_valued(column("conversation_id", BigInteger), column("client_id", BigInteger))
            .render_derived(name="held")
        )
        return await self._count_issues(
            select(held.c.client_id, func.count(distinct(Issue.id)))
            .select_from(held)
            .join(PassageLink, PassageLink.conversation_id == held.c.conversation_id)
            .join(Issue, Issue.id == PassageLink.target_issue_id)
            .join(
                ClientProject,
                and_(ClientProject.client_id == held.c.client_id, ClientProject.project_id == Issue.project_id),
            )
            .where(
                ClientProject.dedicated.is_(False),
                PassageLink.rejected_at.is_(None),
                self.hubs.window.created_clause(PassageLink.created_at),
            )
            .group_by(held.c.client_id)
        )

    async def _count_issues(self, counted: Any) -> dict[int, int]:
        """*counted* (client id, count) over the issues the reader may see that existed at ``as_of``."""
        seen = await self.hubs.issue_clause()
        counted = counted.where(self.hubs.window.created_clause(Issue.created_at))
        rows = await self.session.execute(counted if seen is None else counted.where(seen))
        return dict(rows.tuples().all())

    async def _chats(self, clients: dict[int, ClientProjects]) -> list[conversations.chat_graph.ChatFacts]:
        """The chats of *clients* the reader may open, each in a project its client is linked to."""
        projects = {project_id for of_client in clients.values() for project_id in of_client}
        chats = await conversations.chat_graph.visible_chats_of_clients(
            self.session, self.user, clients.keys(), projects
        )
        return [chat for chat in chats if chat.project_id in clients.get(chat.client_id or 0, {})]

    async def _issues(self, projects: ClientProjects, chat_ids: set[int]) -> tuple[Any, Any]:
        """The client's issues the reader may see, and since when each is the client's."""
        first_link = (
            select(func.min(PassageLink.created_at))
            .where(PassageLink.target_issue_id == Issue.id, client_issues.links_of(chat_ids))
            .correlate(Issue)
            .scalar_subquery()
        )
        dedicated = client_issues.in_dedicated(projects)
        stmt = select(Issue.id).where(
            client_issues.theirs(projects, chat_ids), self.hubs.window.created_clause(Issue.created_at)
        )
        seen = await self.hubs.issue_clause()
        return stmt if seen is None else stmt.where(seen), case((dedicated, Issue.created_at), else_=first_link)


async def frontier_client_edges(
    hubs: HubReader, nodes: Iterable[NodeKey], direction: str, kinds: frozenset[str], cap: int
) -> list[_RawEdge]:
    """The client edges of the issues and chats among *nodes*; they point out of an item, so ``in`` has none."""
    if direction == "in" or not kinds & CLIENT_KINDS:
        return []
    nodes = list(nodes)
    edges, hit = await hubs.clients.item_edges(ids_of(nodes, _ISSUE), ids_of(nodes, CONVERSATION), kinds, cap)
    hubs.capped = hubs.capped or hit
    return edges
