"""The ``spoke_in`` people edge: from a meeting to a person who spoke in its transcript.

A project switches it on with ``meeting_speaker`` in ``graph_people_edges``
(``entity_link_people``). The edge points from the meeting to the ``user``
hub, labelled with the number of live passages the person's speakers say
(``speakers.user_id``, schema ``conv``); its time is the meeting's start.

Who may see what
----------------
- Only meetings the reader may open (``meeting_visibility``, which binds an
  agent by its person too), in projects that switched the edge on, inside
  the read's window (the meeting's start), in SQL before any cap.
- Only people the reader, and the person an agent acts for, may both list
  (``meeting_participants.listable_by_viewers``, the rule every meeting read
  names people by): anyone else is left out, never shown as "someone".
- The anonymous reader is never shown people.

The speakers live in schema ``conv``: each read is a core query (the
meetings, with their conversations) and a ``conv`` query by those
conversation ids (or the reverse for a person root), never a join of both.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from specivo.conversations import api as conversations
from specivo.models.meeting import Meeting
from specivo.services.entity_link_model import _RawEdge

if TYPE_CHECKING:
    from specivo.services.entity_link_people import PeopleReader

KIND_SPOKE_IN = "spoke_in"
_MEETING = "meeting"


class SpeakerReader:
    """The ``spoke_in`` edges one reader may see; part of its ``PeopleReader``."""

    def __init__(self, people: PeopleReader) -> None:
        self.people = people
        self.session = people.session
        self.user = people.user
        self._clause: Any = None

    async def _meetings(
        self, *, ids: Iterable[int] = (), conversation_ids: Iterable[int] = (), limit: int | None = None
    ) -> list[Any]:
        """``(meeting id, conversation id, starts_at)`` of the visible meetings among *ids* or *conversation_ids*.

        Only meetings of projects that switched the edge on, inside the window, newest first; at most *limit*.
        """
        projects = await self.people.enabled_projects(KIND_SPOKE_IN)
        wanted_ids, wanted_conversations = sorted(set(ids)), sorted(set(conversation_ids))
        if not projects or not (wanted_ids or wanted_conversations):
            return []
        stmt = select(Meeting.id, Meeting.conversation_id, Meeting.starts_at).where(
            Meeting.project_id.in_(projects),
            await self._visible(),
            self.people.hubs.window.clause(Meeting.starts_at),
        )
        if wanted_ids:
            stmt = stmt.where(Meeting.id.in_(wanted_ids))
        if wanted_conversations:
            stmt = stmt.where(Meeting.conversation_id.in_(wanted_conversations))
        stmt = stmt.order_by(Meeting.starts_at.desc(), Meeting.id.desc())
        return list((await self.session.execute(stmt if limit is None else stmt.limit(limit))).all())

    async def _visible(self) -> Any:
        """The meetings' read rule for this reader, built once per read."""
        from specivo.services.meeting_visibility import visible_meetings_clause

        if self._clause is None:
            self._clause = await visible_meetings_clause(self.session, self.user)
        return self._clause

    async def _named(self, user_ids: set[int]) -> set[int]:
        """The real people among *user_ids* that every viewer may list (no anonymous user)."""
        from specivo.services.meeting_participants import listable_by_viewers

        listed = await listable_by_viewers(self.session, self.user, user_ids)
        return {uid for uid, person in listed.items() if not person.is_anonymous}

    async def item_edges(self, meeting_ids: set[int], limit: int) -> tuple[list[_RawEdge], bool]:
        """The speakers of each visible meeting, most passages first; whether a meeting had more than *limit*."""
        from specivo.services.entity_link_people import people_edge

        meetings = {mid: (cid, at) for mid, cid, at in await self._meetings(ids=meeting_ids)}
        by_conversation = {cid: mid for mid, (cid, _at) in meetings.items()}
        counts = await conversations.user_speaker_counts(
            self.session, conversations.KIND_MEETING, by_conversation.keys()
        )
        named = await self._named({uid for _cid, uid, _n in counts})
        ranked: dict[int, list[tuple[int, int]]] = {}
        for cid, uid, n in counts:
            if uid in named:
                ranked.setdefault(by_conversation[cid], []).append((n, uid))
        edges: list[_RawEdge] = []
        hit = False
        for meeting_id, speakers in sorted(ranked.items()):
            speakers.sort(key=lambda pair: (-pair[0], pair[1]))
            hit = hit or len(speakers) > limit
            at = meetings[meeting_id][1]
            edges.extend(people_edge(KIND_SPOKE_IN, (_MEETING, meeting_id), uid, n, at) for n, uid in speakers[:limit])
        return edges, hit

    async def _spoken(
        self, person_ids: Iterable[int], limit: int | None = None
    ) -> tuple[dict[int, set[int]], list[Any]]:
        """Each person's conversations, and the visible meetings among all of them (newest first, at most *limit*)."""
        named = await self._named(set(person_ids))
        spoken = await conversations.conversations_spoken_in(self.session, conversations.KIND_MEETING, named)
        everything = {cid for cids in spoken.values() for cid in cids}
        return spoken, await self._meetings(conversation_ids=everything, limit=limit) if everything else []

    async def member_edges(self, person_id: int, cap: int) -> list[_RawEdge]:
        """The visible meetings *person_id* spoke in, newest first, at most *cap*."""
        from specivo.services.entity_link_people import people_edge

        _spoken, meetings = await self._spoken([person_id], limit=cap)
        if not meetings:
            return []
        self.people.hubs.count_cap(meetings, cap)
        counts = {
            cid: n
            for cid, uid, n in await conversations.user_speaker_counts(
                self.session, conversations.KIND_MEETING, {cid for _mid, cid, _at in meetings}
            )
            if uid == person_id
        }
        return [
            people_edge(KIND_SPOKE_IN, (_MEETING, mid), person_id, counts.get(cid, 0), at) for mid, cid, at in meetings
        ]

    async def degrees(self, person_ids: Iterable[int]) -> dict[int, int]:
        """How many visible meetings each person spoke in."""
        spoken, meetings = await self._spoken(person_ids)
        visible = {cid for _mid, cid, _at in meetings}
        return {uid: len(cids & visible) for uid, cids in spoken.items()}
