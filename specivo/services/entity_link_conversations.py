"""Chats in the link graph: the issues and pages they discussed, and the issues requested in them.

A chat is a node of type ``conversation`` (``entity_link_conversation_type``).
Two edge kinds point at it from an issue or a page, both read from
``passage_links``:

- ``discussed_in``: messages linked to the item (link types ``discussed`` and
  ``action_for``, the edge's label);
- ``requested_in``: the issue was made from messages (``created_from``), or a
  request in the chat was linked to it. The label is the request's state, or
  ``created_from`` where no request is behind it. An issue that was linked to
  a request afterwards has both edges.

An edge read from a link has its row's id (``passage_link:5``) and provenance,
and cites its messages as a meeting's edge does: ``anchor``
(``chat:ACME/7#p34``), ``excerpt`` (``p34, p36``) and ``quote``. Its time is
when the link was made. A meeting keeps ``discussed_in`` for every link type
(``entity_link_meetings``).

Both kinds are read whatever the direction, as a meeting's are.

Core does not join the schema ``conv``: the chats the reader may open are asked
first, among those linked to the items, and only their links are read, with
the reader's issues and pages in the same statement. So a hidden chat takes no
place under the limit and gives no node, no edge and no quote.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, func, not_, or_, select, true

from specivo.conversations import api as conversations
from specivo.core.sql_ids import id_in
from specivo.models.passage_link import LINK_CREATED_FROM, PassageLink
from specivo.models.project import Project
from specivo.services.entity_link_conversation_type import CONVERSATION, chat_ref
from specivo.services.entity_link_meetings import (
    GRAPH_QUOTE_MAX_CHARS,
    IDENTITY_PASSAGE_LINK,
    KIND_DISCUSSED_IN,
    cite,
    item_node,
)
from specivo.services.entity_link_model import NodeKey, _RawEdge, ids_of
from specivo.services.entity_link_types import ISSUE, WIKI_PAGE

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.services.entity_link_decisions import DecisionEdges

KIND_REQUESTED_IN = "requested_in"
#: The edges between an item and a chat; ``discussed_in`` is a meeting's kind too.
CONVERSATION_ITEM_KINDS = frozenset({KIND_REQUESTED_IN})
#: The kinds a chat's edges to issues and pages have.
CHAT_KINDS = CONVERSATION_ITEM_KINDS | {KIND_DISCUSSED_IN}


class ConversationEdges:
    """The chat edges one reader may see, read in batches; part of ``GraphReader``."""

    def __init__(self, decisions: DecisionEdges) -> None:
        self.decisions = decisions
        self.hubs = decisions.hubs
        self.session: AsyncSession = decisions.hubs.session

    async def edges(self, nodes: Iterable[NodeKey], kinds: frozenset[str], limit: int) -> tuple[list[_RawEdge], bool]:
        """The chat edges of the issues, pages and chats among *nodes*; whether there were more than *limit* links."""
        nodes = list(nodes)
        issues, pages, roots = ids_of(nodes, ISSUE), ids_of(nodes, WIKI_PAGE), ids_of(nodes, CONVERSATION)
        if not kinds & CHAT_KINDS or not (issues or pages or roots):
            return [], False
        ends = _ends_of(issues, pages, roots)
        chats = await self._open_chats(ends)
        if not chats:
            return [], False
        link = PassageLink
        seen = await self.decisions.item_clause(link.target_issue_id, link.target_wiki_page_id)
        mine = and_(ends, id_in(link.conversation_id, chats), link.rejected_at.is_(None), seen)
        rows = (
            await self.session.execute(
                select(
                    link.id,
                    link.conversation_id,
                    link.target_issue_id,
                    link.target_wiki_page_id,
                    link.link_type,
                    link.excerpt_id,
                    link.created_at,
                )
                .where(mine, _of_kinds(kinds), self.hubs.window.clause(link.created_at))
                .order_by(link.id)
                .limit(limit)
            )
        ).all()
        requests: dict[tuple[int, int], str] = {}
        if KIND_REQUESTED_IN in kinds:
            requests = await conversations.chat_graph.issue_requests(self.session, chats.keys())
        by_hand = await self._linked_by_hand(mine, requests)
        edges = [_edge_of(row, requests) for row in rows] + by_hand[:limit]
        return await cite_messages(self.session, edges, chats), max(len(rows), len(by_hand)) >= limit

    async def _open_chats(self, ends: ColumnElement[bool]) -> dict[int, conversations.chat_graph.ChatFacts]:
        """The chats with a link among *ends* that the reader may open."""
        linked = await self.session.scalars(
            select(PassageLink.conversation_id).where(ends, PassageLink.rejected_at.is_(None)).distinct()
        )
        return await conversations.chat_graph.visible_chats(self.session, self.hubs.user, linked)

    async def _linked_by_hand(self, mine: ColumnElement[bool], requests: dict[tuple[int, int], str]) -> list[_RawEdge]:
        """``requested_in`` where a request was linked to an issue that was not made from it, at the first link.

        The first link and the ``created_from`` ones are looked for in all of the pair's links, not only
        those inside the window; the window then bounds the edge's own time.
        """
        if not requests:
            return []
        link = PassageLink
        first = func.min(link.created_at)
        rows = await self.session.execute(
            select(link.conversation_id, link.target_issue_id, first)
            .where(
                mine,
                id_in(link.conversation_id, {chat for chat, _issue in requests}),
                id_in(link.target_issue_id, {issue for _chat, issue in requests}),
            )
            .group_by(link.conversation_id, link.target_issue_id)
            .having(and_(not_(func.bool_or(link.link_type == LINK_CREATED_FROM)), self.hubs.window.clause(first)))
            .order_by(first, link.conversation_id, link.target_issue_id)
        )
        return [
            _RawEdge(
                (ISSUE, issue),
                (CONVERSATION, chat),
                KIND_REQUESTED_IN,
                label=requests[chat, issue],
                identity=(KIND_REQUESTED_IN, chat, issue),
                at=at,
            )
            for chat, issue, at in rows.tuples()
            if issue is not None and (chat, issue) in requests
        ]


def _of_kinds(kinds: frozenset[str]) -> ColumnElement[bool]:
    """The links whose edge is of one of *kinds*, so the others take no place under the limit."""
    if kinds >= CHAT_KINDS:
        return true()
    if KIND_REQUESTED_IN in kinds:
        return PassageLink.link_type == LINK_CREATED_FROM
    return PassageLink.link_type != LINK_CREATED_FROM


def _edge_of(row: Any, requests: dict[tuple[int, int], str]) -> _RawEdge:
    """The edge of one link."""
    from_messages = row.link_type == LINK_CREATED_FROM
    pair = (row.conversation_id, row.target_issue_id)
    return _RawEdge(
        item_node(row.target_issue_id, row.target_wiki_page_id),
        (CONVERSATION, row.conversation_id),
        KIND_REQUESTED_IN if from_messages else KIND_DISCUSSED_IN,
        label=requests.get(pair, row.link_type) if from_messages else row.link_type,
        identity=(IDENTITY_PASSAGE_LINK, row.id),
        at=row.created_at,
        excerpt_id=row.excerpt_id,
    )


def _ends_of(issues: set[int], pages: set[int], chats: set[int]) -> ColumnElement[bool]:
    """The links with an end among the items or the chats asked for."""
    link = PassageLink
    columns = ((link.target_issue_id, issues), (link.target_wiki_page_id, pages), (link.conversation_id, chats))
    return or_(*(id_in(column, ids) for column, ids in columns if ids))


async def frontier_conversation_edges(
    chats: ConversationEdges, nodes: Iterable[NodeKey], kinds: frozenset[str], cap: int
) -> list[_RawEdge]:
    """The chat edges of a walk's frontier; a capped read marks the walk truncated (``HubReader.capped``)."""
    edges, hit = await chats.edges(nodes, kinds, cap)
    chats.hubs.capped = chats.hubs.capped or hit
    return edges


async def cite_messages(
    session: AsyncSession, edges: list[_RawEdge], chats: dict[int, conversations.chat_graph.ChatFacts]
) -> list[_RawEdge]:
    """*edges* with the citation of each one that names an excerpt filled in; one whose words are gone is dropped."""
    excerpts = {edge.excerpt_id for edge in edges if edge.excerpt_id is not None}
    if not excerpts:
        return edges
    quotes = await conversations.chat_graph.message_quotes(session, excerpts, GRAPH_QUOTE_MAX_CHARS)
    rows = await session.execute(
        select(Project.id, Project.key).where(id_in(Project.id, {chat.project_id for chat in chats.values()}))
    )
    keys = dict(rows.tuples().all())

    def cited(edge: _RawEdge) -> bool:
        chat = chats[edge.target[1]] if edge.target is not None else None
        key = keys.get(chat.project_id) if chat is not None else None
        if chat is None or key is None:
            return False
        return cite(
            edge, quotes.get((chat.id, edge.excerpt_id or 0)), lambda number: chat_ref(key, chat.number, number)
        )

    return [edge for edge in edges if edge.excerpt_id is None or cited(edge)]
