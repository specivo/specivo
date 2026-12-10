"""Reading meeting action items: a meeting's, a series', a project's, and the open ones on a series agenda.

Who may read an item is the meeting's read rule (``meeting_visibility``,
which for an agent means its person may open the meeting too): a meeting's
list needs the meeting found for the reader; the project and series lists
filter by the same rule in SQL, in the same statement as their count, so no
total tells of an item of a meeting the reader may not open.

What a reader is shown of an item:

- its **issue** only when every viewer (the reader, and the person an agent
  acts for) may see it (``meeting_series_agenda.issue_cards``); ``has_issue``
  says an item has one, which every reader of the item may know;
- its **assignee** by name only when every viewer may list the user
  ("Someone" otherwise, ``meeting_participants.people_out``); an external
  assignee is a participant of the meeting, which the reader may open;
- its **passage** number while the passage is still in the meeting;
- its **state**: an open item whose issue is closed reads as done, for a
  reader who may see the issue (anyone else reads the stored status).

The open items of the earlier meetings of a series are the ``action_items``
part of the series agenda (:func:`agenda_items`, registered with
``meeting_series_agenda.register_action_item_source`` on import).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from sqlalchemy import case, func, select

from specivo.models.meeting import ExternalParticipant, Meeting
from specivo.models.meeting_action_item import STATUS_OPEN, MeetingActionItem
from specivo.models.project import Project
from specivo.schemas.excerpt import parts_out
from specivo.schemas.meeting_action_item import ActionItemAssigneeOut, ActionItemIssueOut, ActionItemOut
from specivo.schemas.meeting_series import AgendaActionItemOut
from specivo.services import link_provenance
from specivo.services.entity_link_types import meeting_ref
from specivo.services.meeting_action_item_service import seen_issues, state_clause, state_of
from specivo.services.meeting_participants import people_out
from specivo.services.meeting_passages import excerpts_in_meetings
from specivo.services.meeting_series_agenda import IssueCard, issue_cards, register_action_item_source
from specivo.services.meeting_visibility import visible_meetings_clause

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.conversations.api import ExcerptRef
    from specivo.models.user import User

#: The most items one agenda lists.
AGENDA_MAX = 200


async def _meetings(session: AsyncSession, ids: set[int]) -> dict[int, tuple[str, str, int]]:
    """``meeting id -> (ref, title, conversation id)``."""
    rows = await session.execute(
        select(Meeting.id, Project.key, Meeting.number, Meeting.title, Meeting.conversation_id)
        .join(Project, Project.id == Meeting.project_id)
        .where(Meeting.id.in_(ids))
    )
    return {mid: (meeting_ref(key, number), title, int(cid)) for mid, key, number, title, cid in rows.all()}


async def _excerpts(session: AsyncSession, items: Sequence[MeetingActionItem]) -> dict[int, ExcerptRef]:
    """Each item's excerpt still in the item's meeting."""
    return await excerpts_in_meetings(session, ((i.meeting_id, i.excerpt_id) for i in items))


async def _externals(session: AsyncSession, ids: set[int]) -> dict[int, str]:
    if not ids:
        return {}
    rows = await session.execute(
        select(ExternalParticipant.id, ExternalParticipant.name).where(ExternalParticipant.id.in_(ids))
    )
    return dict(rows.all())


def _closed(card: IssueCard | None) -> bool:
    """Whether the item's issue is closed, as far as the reader may know (a hidden issue never is)."""
    return card is not None and card.closed


def _issue_out(card: IssueCard | None) -> ActionItemIssueOut | None:
    if card is None:
        return None
    return ActionItemIssueOut(
        ref=card.out.issue_ref, subject=card.out.subject, url=card.out.url, status=card.out.status, closed=card.closed
    )


class _Parts:
    """What :func:`items_out` reads once for a batch of items."""

    def __init__(self) -> None:
        self.meetings: dict[int, tuple[str, str, int]] = {}
        self.excerpts: dict[int, ExcerptRef] = {}
        self.cards: dict[int, IssueCard] = {}
        self.users: dict[int, Any] = {}
        self.externals: dict[int, str] = {}

    def assignee(self, item: MeetingActionItem) -> ActionItemAssigneeOut | None:
        if item.assignee_user_id is not None:
            return ActionItemAssigneeOut(user=self.users.get(item.assignee_user_id))
        if item.assignee_external_id is not None:
            name = self.externals.get(item.assignee_external_id)
            return ActionItemAssigneeOut(external_id=item.assignee_external_id, external_name=name)
        return None


async def _parts(session: AsyncSession, reader: User, items: Sequence[MeetingActionItem]) -> _Parts:
    parts = _Parts()
    parts.meetings = await _meetings(session, {i.meeting_id for i in items})
    parts.excerpts = await _excerpts(session, items)
    issue_ids = {i.issue_id for i in items if i.issue_id is not None}
    parts.cards = {card.issue_id: card for card in await issue_cards(session, reader, sorted(issue_ids))}
    parts.users = await people_out(session, reader, {i.assignee_user_id for i in items if i.assignee_user_id})
    parts.externals = await _externals(session, {i.assignee_external_id for i in items if i.assignee_external_id})
    return parts


async def items_out(session: AsyncSession, reader: User, items: Sequence[MeetingActionItem]) -> list[ActionItemOut]:
    """The read shape of *items* (of meetings *reader* may open) for *reader*, in their order."""
    items = list(items)
    if not items:
        return []
    parts = await _parts(session, reader, items)
    shapes = await link_provenance.shapes_for(session, reader, items)
    out: list[ActionItemOut] = []
    for item, shape in zip(items, shapes, strict=True):
        ref, title, _cid = parts.meetings[item.meeting_id]
        excerpt = parts.excerpts.get(item.excerpt_id) if item.excerpt_id is not None else None
        out.append(
            ActionItemOut(
                id=item.id,
                meeting_ref=ref,
                meeting_title=title,
                text=item.text,
                status=item.status,
                state=state_of(item.status, _closed(parts.cards.get(item.issue_id) if item.issue_id else None)),
                assignee=parts.assignee(item),
                due_date=item.due_date,
                passage_number=excerpt.parts[0].number if excerpt is not None and excerpt.parts else None,
                excerpt_id=excerpt.id if excerpt is not None else None,
                parts=parts_out(excerpt) if excerpt is not None else None,
                has_issue=item.issue_id is not None,
                issue=_issue_out(parts.cards.get(item.issue_id)) if item.issue_id is not None else None,
                provenance=shape,
                created_at=item.created_at,
                updated_at=item.updated_at,
            )
        )
    return out


async def for_meeting(
    session: AsyncSession, meeting: Meeting, reader: User, state: str | None = None
) -> list[ActionItemOut]:
    """The items of *meeting* (the caller found it for *reader*), oldest first; of one *state* when given."""
    stmt = select(MeetingActionItem).where(MeetingActionItem.meeting_id == meeting.id)
    if state is not None:
        stmt = stmt.where(state_clause(state, await seen_issues(session, reader)))
    rows = await session.execute(stmt.order_by(MeetingActionItem.id))
    return await items_out(session, reader, list(rows.scalars()))


async def for_project(
    session: AsyncSession,
    project: Project,
    reader: User,
    *,
    state: str | None = None,
    series_id: int | None = None,
    offset: int = 0,
    limit: int = 25,
) -> tuple[list[ActionItemOut], int]:
    """A page of the items of *project*'s meetings *reader* may open (of one series, of one *state*), and the total."""
    stmt = (
        select(MeetingActionItem)
        .join(Meeting, Meeting.id == MeetingActionItem.meeting_id)
        .where(MeetingActionItem.project_id == project.id, await visible_meetings_clause(session, reader))
    )
    if series_id is not None:
        stmt = stmt.where(Meeting.series_id == series_id)
    if state is not None:
        stmt = stmt.where(state_clause(state, await seen_issues(session, reader)))
    total = int(await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    rows = await session.execute(
        stmt.order_by(Meeting.starts_at.desc(), MeetingActionItem.id).offset(offset).limit(limit)
    )
    return await items_out(session, reader, list(rows.scalars())), total


async def agenda_items(session: AsyncSession, meeting_ids: Sequence[int], reader: User) -> list[AgendaActionItemOut]:
    """The open items of *meeting_ids* (earlier meetings the reader may open, latest first), for a series agenda."""
    if not meeting_ids:
        return []
    position = case(
        {meeting_id: index for index, meeting_id in enumerate(meeting_ids)}, value=MeetingActionItem.meeting_id
    )
    rows = await session.execute(
        select(MeetingActionItem)
        .where(
            MeetingActionItem.meeting_id.in_(list(meeting_ids)),
            state_clause(STATUS_OPEN, await seen_issues(session, reader)),
        )
        .order_by(position, MeetingActionItem.id)
        .limit(AGENDA_MAX)
    )
    items = list(rows.scalars())
    if not items:
        return []
    meetings = await _meetings(session, {i.meeting_id for i in items})
    cards = {
        card.issue_id: card
        for card in await issue_cards(session, reader, sorted({i.issue_id for i in items if i.issue_id}))
    }
    return [
        AgendaActionItemOut(
            id=item.id,
            meeting_ref=meetings[item.meeting_id][0],
            text=item.text,
            issue_ref=cards[item.issue_id].out.issue_ref if item.issue_id in cards else None,
        )
        for item in items
    ]


register_action_item_source(agenda_items)
