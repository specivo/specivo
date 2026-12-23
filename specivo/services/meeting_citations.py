"""What cites a meeting's passages, as one reader may see it: passage links, decisions and action items.

The transcript view marks each passage an excerpt takes in and lists, on the
first passage of each part, what points at that excerpt; the Summary and
outcomes tab lists the meeting's decisions and action items. The caller has
found the meeting for *reader* (``meeting_lookup.find_meeting``), so the
meeting's own rule is already met. On top of it:

- **Passage links** come from ``passage_link_reads.links_for_reader``: a
  link to an issue or page the reader may not see is never read.
- **Decisions** are those whose source is this meeting, in projects whose
  decisions the reader may read (``decision_access.readable_among``).
- **Action items** belong to the meeting: whoever may open it sees them
  (``meeting_action_item_reads.for_meeting``).

Where an excerpt lies is read as reading positions
(``conversations.excerpt_part_positions``), so a range is marked on every
passage between its ends, also after splits renumbered nothing in order.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sqlalchemy import select

from specivo.conversations import api as conversations
from specivo.models.decision import Decision
from specivo.models.project import Project
from specivo.schemas.excerpt import parts_text
from specivo.services import decision_access, meeting_action_item_reads, passage_link_reads

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting import Meeting
    from specivo.models.user import User
    from specivo.schemas.meeting_action_item import ActionItemOut
    from specivo.schemas.passage_link import PassageLinkOut

#: Links read for one transcript view, at most (a page of the API is 200; a meeting rarely has more).
LINKS_LIMIT = 1000
#: Decisions listed for one meeting, at most.
DECISIONS_LIMIT = 500

KIND_LINK = "link"
KIND_DECISION = "decision"
KIND_ACTION_ITEM = "action_item"


@dataclass(frozen=True, slots=True)
class DecisionCite:
    """A decision taken from the meeting, as the transcript and the outcomes tab show it."""

    id: int
    number: int
    title: str
    status: str
    url: str
    excerpt_id: int | None
    parts: str
    #: The first passage of its source, for a link to it; None for a decision of the whole meeting.
    passage_number: int | None


@dataclass(frozen=True, slots=True)
class Citation:
    """One thing that cites an excerpt of the meeting: a link, a decision or an action item."""

    kind: str
    excerpt_id: int
    parts: str
    link: PassageLinkOut | None = None
    decision: DecisionCite | None = None
    item: ActionItemOut | None = None


@dataclass(frozen=True, slots=True)
class PassageCitations:
    """What one passage shows: the citations whose part starts on it, and whether any part takes it in."""

    markers: tuple[Citation, ...] = ()
    cited: bool = False


_NONE = PassageCitations()


@dataclass(slots=True)
class MeetingCitations:
    """The citations of one meeting for one reader, and where their excerpts lie."""

    citations: list[Citation] = field(default_factory=list)
    decisions: list[DecisionCite] = field(default_factory=list)
    items: list[ActionItemOut] = field(default_factory=list)
    #: Reading positions of each excerpt's parts, ``(first, last)``.
    extents: dict[int, list[tuple[int, int]]] = field(default_factory=dict)
    _starts: dict[int, list[Citation]] | None = None
    _spans: list[tuple[int, int]] | None = None

    def _index(self) -> tuple[dict[int, list[Citation]], list[tuple[int, int]]]:
        if self._starts is None or self._spans is None:
            starts: dict[int, list[Citation]] = {}
            spans: set[tuple[int, int]] = set()
            for citation in self.citations:
                for first, last in self.extents.get(citation.excerpt_id, ()):
                    starts.setdefault(first, []).append(citation)
                    spans.add((first, last))
            self._starts, self._spans = starts, sorted(spans)
        return self._starts, self._spans

    def at(self, position: int | None) -> PassageCitations:
        """What the passage at reading *position* shows."""
        if position is None or not self.citations:
            return _NONE
        starts, spans = self._index()
        cited = any(first <= position <= last for first, last in spans if first <= position)
        markers = tuple(starts.get(position, ()))
        return PassageCitations(markers=markers, cited=cited or bool(markers)) if cited or markers else _NONE


async def meeting_decisions(session: AsyncSession, meeting: Meeting, reader: User) -> list[DecisionCite]:
    """The decisions taken from *meeting* in projects whose decisions *reader* may read, in number order."""
    rows = list(
        (
            await session.execute(
                select(Decision, Project.key)
                .join(Project, Project.id == Decision.project_id)
                .where(Decision.source_meeting_id == meeting.id)
                .order_by(Decision.project_id, Decision.number)
                .limit(DECISIONS_LIMIT)
            )
        ).all()
    )
    if not rows:
        return []
    readable = await decision_access.readable_among(session, reader, {d.project_id for d, _key in rows})
    shown = [(d, key) for d, key in rows if d.project_id in readable]
    excerpts = await conversations.excerpts_by_ids(
        session, {d.source_excerpt_id for d, _key in shown if d.source_excerpt_id is not None}
    )
    return [_decision_cite(d, key, excerpts.get(d.source_excerpt_id or 0)) for d, key in shown]


def _decision_cite(decision: Decision, key: str, ref: conversations.ExcerptRef | None) -> DecisionCite:
    first = ref.parts[0].number if ref is not None and ref.parts else None
    return DecisionCite(
        id=decision.id,
        number=decision.number,
        title=decision.title,
        status=decision.status,
        url=f"/projects/{key}/decisions/{decision.number}/",
        excerpt_id=ref.id if ref is not None else None,
        parts=_parts_of_ref(ref),
        passage_number=first,
    )


def _parts_of_ref(ref: conversations.ExcerptRef | None) -> str:
    if ref is None:
        return ""
    return ", ".join(f"p{p.number}" + (f"-p{p.end_number}" if p.end_number is not None else "") for p in ref.parts)


async def _links(session: AsyncSession, meeting: Meeting, reader: User) -> list[PassageLinkOut]:
    found: list[PassageLinkOut] = []
    offset = 0
    while offset < LINKS_LIMIT:
        page, total = await passage_link_reads.links_for_reader(session, meeting, reader, offset=offset, limit=200)
        found.extend(page)
        offset += 200
        if offset >= total or not page:
            break
    return found


async def meeting_citations(session: AsyncSession, meeting: Meeting, reader: User) -> MeetingCitations:
    """Everything that cites *meeting*'s passages and *reader* may see; see the module docstring."""
    links = await _links(session, meeting, reader)
    decisions = await meeting_decisions(session, meeting, reader)
    items = await meeting_action_item_reads.for_meeting(session, meeting, reader)
    # A rejected link stays stored (the rule does not make it again) but cites nothing.
    citations = [
        Citation(KIND_LINK, link.excerpt_id, parts_text(link.parts), link=link)
        for link in links
        if link.provenance.confirmation != "rejected"
    ]
    citations += [
        Citation(KIND_DECISION, d.excerpt_id, d.parts, decision=d) for d in decisions if d.excerpt_id is not None
    ]
    citations += [
        Citation(KIND_ACTION_ITEM, item.excerpt_id, parts_text(item.parts or []), item=item)
        for item in items
        if item.excerpt_id is not None
    ]
    extents = await conversations.excerpt_part_positions(session, {c.excerpt_id for c in citations})
    return MeetingCitations(citations=citations, decisions=decisions, items=items, extents=extents)
