"""The agenda of a meeting before it is held: computed from its series, never stored.

For a meeting of a series, or for an occurrence of the series not
materialised yet, the agenda is:

- **standing topics**: the series' topics (issues) that are open;
- **action items**: the open action items of earlier meetings of the series,
  from the registered sources (:func:`register_action_item_source`; the
  meeting outcomes register theirs, ``meeting_action_item_reads``, imported
  before the first agenda through :data:`ACTION_ITEM_SOURCE_MODULES`). A
  source gets the ids of the earlier meetings of the series the reader may
  open, and the reader;
- **the previous meeting's issues**: the open issues attached to the latest
  earlier meeting of the series that is not cancelled and that the reader
  may open;
- **the meeting's own agenda text**, once it is materialised.

"Open" is an issue whose status is not in the ``closed`` category, as the
issue list's ``open`` filter. Every part holds only what the reader may see:
issues each viewer (the reader, and the person an agent acts for) may see,
meetings the reader may open (``meeting_visibility``). A meeting outside
any series has its agenda text and nothing else.
"""

from __future__ import annotations

import importlib
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.lookups import IssueStatus
from specivo.models.meeting import STATUS_CANCELLED, Meeting, MeetingLink
from specivo.models.meeting_series import MeetingSeries, MeetingSeriesTopic
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.meeting_series import AgendaActionItemOut, AgendaIssueOut, AgendaOut
from specivo.services.entity_link_types import ISSUE, meeting_ref
from specivo.services.meeting_link_service import describe_items, visible_items
from specivo.services.meeting_visibility import visible_meetings_clause
from specivo.services.nameable_users import viewers

#: A source of open action items: (session, ids of earlier meetings the reader may open, reader) -> items.
ActionItemSource = Callable[[AsyncSession, Sequence[int], User], Awaitable[list[AgendaActionItemOut]]]
_action_item_sources: list[ActionItemSource] = []
#: Modules that register an action item source when imported.
ACTION_ITEM_SOURCE_MODULES: tuple[str, ...] = ("specivo.services.meeting_action_item_reads",)


def _load_sources() -> None:
    for module in ACTION_ITEM_SOURCE_MODULES:
        importlib.import_module(module)


def register_action_item_source(source: ActionItemSource) -> None:
    """Add a source of open action items to every agenda (the meeting outcomes register theirs)."""
    if source not in _action_item_sources:
        _action_item_sources.append(source)


def unregister_action_item_source(source: ActionItemSource) -> None:
    """Remove a source added with :func:`register_action_item_source` (tests)."""
    if source in _action_item_sources:
        _action_item_sources.remove(source)


@dataclass(frozen=True, slots=True)
class IssueCard:
    """An issue as a reader may see it, and whether it is closed."""

    issue_id: int
    out: AgendaIssueOut
    closed: bool


async def _seen_by_all(session: AsyncSession, reader: User, items: list[tuple[str, int]]) -> set[tuple[str, int]]:
    """The items every viewer (the reader, and the person an agent acts for) may see."""
    visible = set(items)
    for viewer in await viewers(session, reader):
        visible &= await visible_items(session, viewer, items)
    return visible


async def issue_cards(session: AsyncSession, reader: User, issue_ids: Sequence[int]) -> list[IssueCard]:
    """The issues among *issue_ids* every viewer may see, in the given order; a constant number of queries."""
    items = [(ISSUE, issue_id) for issue_id in dict.fromkeys(issue_ids)]
    visible = await _seen_by_all(session, reader, items) if items else set()
    if not visible:
        return []
    statuses = await _statuses(session, [item[1] for item in visible])
    nodes = await describe_items(session, visible)
    return [
        IssueCard(
            item[1],
            AgendaIssueOut(issue_ref=node.ref, subject=node.title, url=node.url or "", status=statuses[item[1]][0]),
            statuses[item[1]][1],
        )
        for item in items
        if item in visible and item[1] in statuses and (node := nodes.get(item)) is not None
    ]


async def _statuses(session: AsyncSession, issue_ids: list[int]) -> dict[int, tuple[str, bool]]:
    """The status name of each of *issue_ids*, and whether it is of the ``closed`` category."""
    rows = await session.execute(
        select(Issue.id, IssueStatus.name, IssueStatus.category == "closed")
        .join(IssueStatus, IssueStatus.id == Issue.status_id)
        .where(Issue.id.in_(issue_ids))
    )
    return {issue_id: (name, bool(is_closed)) for issue_id, name, is_closed in rows.all()}


async def _open_issues(session: AsyncSession, reader: User, issue_ids: Sequence[int]) -> list[AgendaIssueOut]:
    return [card.out for card in await issue_cards(session, reader, issue_ids) if not card.closed]


@dataclass(frozen=True, slots=True)
class _Earlier:
    id: int
    number: int
    status: str


@dataclass(frozen=True, slots=True)
class AgendaFor:
    """What an agenda is computed for: a series occurrence (maybe materialised), or a meeting outside a series."""

    series: MeetingSeries | None
    occurrence_at: datetime | None
    meeting: Meeting | None


class MeetingAgendaService:
    """See the module docstring."""

    async def build(self, session: AsyncSession, project: Project, target: AgendaFor, reader: User) -> AgendaOut:
        """The agenda of *target* as *reader* sees it; the caller checked that they may open it."""
        meeting = target.meeting
        agenda = AgendaOut(
            series_id=target.series.id if target.series is not None else None,
            occurrence_at=target.occurrence_at,
            meeting_ref=meeting_ref(project.key, meeting.number) if meeting is not None else None,
            agenda_text=meeting.agenda if meeting is not None else None,
            standing_topics=[],
            action_items=[],
            previous_meeting_ref=None,
            previous_meeting_issues=[],
        )
        if target.series is not None:
            before = meeting.starts_at if meeting is not None else target.occurrence_at
            await self._series_parts(session, project, target.series, before, meeting, reader, agenda)
        return agenda

    async def _series_parts(
        self,
        session: AsyncSession,
        project: Project,
        series: MeetingSeries,
        before: datetime | None,
        meeting: Meeting | None,
        reader: User,
        agenda: AgendaOut,
    ) -> None:
        """Fill the standing topics, action items and the previous meeting's issues into *agenda*."""
        topics = await session.scalars(
            select(MeetingSeriesTopic.issue_id)
            .where(MeetingSeriesTopic.series_id == series.id)
            .order_by(MeetingSeriesTopic.id)
        )
        agenda.standing_topics = await _open_issues(session, reader, list(topics))
        earlier = await self._earlier_meetings(session, series, reader, before, meeting)
        _load_sources()
        for source in _action_item_sources:
            agenda.action_items.extend(await source(session, [m.id for m in earlier], reader))
        previous = next((m for m in earlier if m.status != STATUS_CANCELLED), None)
        if previous is None:
            return
        agenda.previous_meeting_ref = meeting_ref(project.key, previous.number)
        linked = await session.scalars(
            select(MeetingLink.target_issue_id)
            .where(MeetingLink.meeting_id == previous.id, MeetingLink.target_issue_id.is_not(None))
            .order_by(MeetingLink.id)
        )
        agenda.previous_meeting_issues = await _open_issues(session, reader, [i for i in linked if i is not None])

    async def _earlier_meetings(
        self,
        session: AsyncSession,
        series: MeetingSeries,
        reader: User,
        before: datetime | None,
        meeting: Meeting | None,
    ) -> list[_Earlier]:
        """Id, number and status of the meetings of *series* before *before* that *reader* may open, latest first."""
        stmt = select(Meeting.id, Meeting.number, Meeting.status).where(
            Meeting.series_id == series.id, await visible_meetings_clause(session, reader)
        )
        if before is not None:
            stmt = stmt.where(Meeting.starts_at < before)
        if meeting is not None:
            stmt = stmt.where(Meeting.id != meeting.id)
        rows = await session.execute(stmt.order_by(Meeting.starts_at.desc(), Meeting.number.desc()))
        return [_Earlier(mid, number, status) for mid, number, status in rows.all()]
