"""The ``wrote_in`` people edge: from a chat to a user who wrote in it.

A project switches it on with ``conversation_speaker`` in
``graph_people_edges`` (``entity_link_people``). The label is the number of
the person's messages that are still there, inside the read's window; the time
is that of the latest. Senders not known to be users have no edge: a client's
people are external participants, never nodes.

As for ``spoke_in`` (``entity_link_speakers``): only chats the reader may
open, only people the reader, and the person an agent acts for, may both
list, and none for the anonymous reader.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable
from typing import TYPE_CHECKING

from specivo.conversations import api as conversations
from specivo.services.entity_link_conversation_type import CONVERSATION

if TYPE_CHECKING:
    from specivo.services.entity_link_model import _RawEdge
    from specivo.services.entity_link_people import PeopleReader

KIND_WROTE_IN = "wrote_in"


class WriterReader:
    """The ``wrote_in`` edges one reader may see; part of its ``PeopleReader``."""

    def __init__(self, people: PeopleReader) -> None:
        self.people = people
        self.session = people.session

    async def _shown(self, chat_ids: Iterable[int]) -> set[int]:
        """Those of *chat_ids* the reader may open, in projects that switched the edge on."""
        projects = await self.people.enabled_projects(KIND_WROTE_IN)
        if not projects:
            return set()
        chats = await conversations.chat_graph.visible_chats(self.session, self.people.user, chat_ids)
        return {chat.id for chat in chats.values() if chat.project_id in projects}

    async def _wrote(self, person_ids: Collection[int]) -> list[conversations.chat_graph.Writer]:
        """Where the people wrote, only chats shown to the reader, the latest message first."""
        if not await self.people.enabled_projects(KIND_WROTE_IN):
            return []
        named = await self.people.named(person_ids)
        rows = await conversations.chat_graph.writers(self.session, self.people.hubs.window, user_ids=named)
        shown = await self._shown({row.conversation_id for row in rows})
        rows = [row for row in rows if row.conversation_id in shown]
        return sorted(rows, key=lambda row: (row.last_at, row.conversation_id), reverse=True)

    async def item_edges(self, chat_ids: Iterable[int], limit: int) -> tuple[list[_RawEdge], bool]:
        """Who wrote in each chat, most messages first; whether a chat had more than *limit*."""
        shown = await self._shown(chat_ids)
        rows = await conversations.chat_graph.writers(self.session, self.people.hubs.window, conversation_ids=shown)
        named = await self.people.named({row.user_id for row in rows})
        rows = sorted(
            (r for r in rows if r.user_id in named), key=lambda r: (r.conversation_id, -r.messages, r.user_id)
        )
        taken: Counter[int] = Counter()
        edges: list[_RawEdge] = []
        for row in rows:
            taken[row.conversation_id] += 1
            if taken[row.conversation_id] <= limit:
                edges.append(_edge(row))
        return edges, any(count > limit for count in taken.values())

    async def member_edges(self, person_id: int, cap: int) -> list[_RawEdge]:
        """The chats *person_id* wrote in, the latest message first, at most *cap*."""
        rows = (await self._wrote([person_id]))[:cap]
        return [_edge(row) for row in self.people.hubs.count_cap(rows, cap)]

    async def degrees(self, person_ids: Collection[int]) -> dict[int, int]:
        """How many chats the reader may open each person wrote in."""
        return Counter(row.user_id for row in await self._wrote(person_ids))


def _edge(row: conversations.chat_graph.Writer) -> _RawEdge:
    from specivo.services.entity_link_people import people_edge

    return people_edge(KIND_WROTE_IN, (CONVERSATION, row.conversation_id), row.user_id, row.messages, row.last_at)
