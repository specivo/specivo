"""Meeting action items: create (from passages or for the meeting), change, drop, delete, and make an issue of one.

The router finds the meeting as every meetings route does
(``meeting_lookup.find_meeting``: 404 for a meeting the caller may not open,
which for an agent acting for a person means both may, rule 5 of
``meeting_visibility``), with ``manage_meetings`` for every write here (403).

- **Writes** run the "on behalf of" guard for the meeting (an agent's person
  must hold ``manage_meetings`` and open the meeting), then take the
  meeting's row lock and check again under it that the caller may still
  open it (``meeting_access.recheck_under_lock``); an item made from a
  selection of passages also takes the transcript's lock, so it queues with
  edits that move or remove its excerpt's passages; the selection is an
  ``excerpt_id`` of the meeting or ``parts`` (an excerpt is made on the spot,
  ``excerpt_service.resolve_selection``).
- **Assignee**: a user the caller, and an agent's person, may name
  (``nameable_users``: active, a real account, listable; 422 ``assignee_id``
  otherwise), or an external participant **of this meeting** (422
  ``assignee_external_id`` otherwise), at most one.
- **Status**: ``open``, ``done`` (by hand) or ``dropped``. An item with an
  issue reads as done while the issue is closed, for a reader who may see
  the issue (:func:`state_clause`; anyone else reads the stored status).
- **Create issue** (:meth:`MeetingActionItemService.create_issue`): also
  needs ``add_issues`` in the meeting's project (403), and the guard for it.
  The subject is the item's text unless given, the assignee (when they may be
  assigned issues in the project; unassigned otherwise) and due day are the
  item's; the issue is linked as the item's ``issue_id``. An item with an
  issue already answers 422 ``action_item_has_issue``. Nothing of the
  transcript is copied into the issue, but the item's text may be the
  transcript's words: the issue is recorded as an ``unknown`` quote copy
  (``quote_copies.record_unknown``, with the item's excerpt when it has
  one) when the item has an excerpt or the meeting has a transcript, so a
  redaction of the meeting lists it. The write takes the transcript's lock
  (after the meeting's, before the item's row), so a redaction lists the
  issue or comes before it.

Every write stamps provenance (``provenance.stamp``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, exists, or_, select, true

from specivo.core.exceptions import AppError, NotFoundError, PermissionDeniedError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.issue import Issue
from specivo.models.lookups import IssueStatus
from specivo.models.meeting import TRANSCRIPT_NONE, Meeting, MeetingParticipant
from specivo.models.meeting_action_item import STATUS_DONE, STATUS_DROPPED, STATUS_OPEN, MeetingActionItem
from specivo.models.project import Project
from specivo.schemas.issue import IssueCreate
from specivo.services import quote_copies
from specivo.services.entity_link_types import ISSUE
from specivo.services.excerpt_service import lock_transcript, resolve_selection
from specivo.services.issue_assignees import assignable_or_none
from specivo.services.meeting_access import guard, recheck_under_lock
from specivo.services.nameable_users import usable_by_viewers
from specivo.services.permission_service import Permission, check_permission
from specivo.services.provenance import stamp

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.models.user import User
    from specivo.schemas.meeting_action_item import ActionItemCreate, ActionItemIssueCreate, ActionItemUpdate

CODE_HAS_ISSUE = "action_item_has_issue"
#: How an item reads: these, from its stored status and its issue.
STATES: tuple[str, ...] = (STATUS_OPEN, STATUS_DONE, STATUS_DROPPED)


async def seen_issues(session: AsyncSession, reader: User) -> ColumnElement[bool]:
    """The issues (``Issue``) every viewer may see: the reader, and the person an agent acts for."""
    from specivo.services.issue_service import IssueService
    from specivo.services.nameable_users import viewers

    parts = []
    for viewer in await viewers(session, reader):
        clause = await IssueService().visible_issues_clause(session, viewer)
        if clause is not None:
            parts.append(clause)
    return and_(true(), *parts)


def issue_closed_clause(seen: ColumnElement[bool]) -> ColumnElement[bool]:
    """Items (``MeetingActionItem``) whose issue is closed and among the issues *seen* (:func:`seen_issues`).

    An issue the reader may not see never makes an item read as done: its
    status is not the reader's to learn.
    """
    return exists(
        select(Issue.id)
        .join(IssueStatus, IssueStatus.id == Issue.status_id)
        .where(Issue.id == MeetingActionItem.issue_id, IssueStatus.category == "closed", seen)
    )


def state_clause(state: str, seen: ColumnElement[bool]) -> ColumnElement[bool]:
    """Items that read as *state* for a reader who sees the issues *seen*: ``done`` by hand or by a closed issue."""
    closed = issue_closed_clause(seen)
    if state == STATUS_DROPPED:
        return MeetingActionItem.status == STATUS_DROPPED
    if state == STATUS_DONE:
        return or_(MeetingActionItem.status == STATUS_DONE, and_(MeetingActionItem.status == STATUS_OPEN, closed))
    return and_(MeetingActionItem.status == STATUS_OPEN, ~closed)


def state_of(status: str, issue_closed: bool) -> str:
    """How an item reads (the Python form of :func:`state_clause`)."""
    if status == STATUS_OPEN and issue_closed:
        return STATUS_DONE
    return status


def _item_not_found() -> NotFoundError:
    return NotFoundError(_("Action item not found"))


class MeetingActionItemService:
    """See the module docstring."""

    async def get(self, session: AsyncSession, meeting: Meeting, item_id: int) -> MeetingActionItem:
        """Item *item_id* of *meeting*; 404 for a missing one and one of another meeting alike."""
        item = await session.scalar(
            select(MeetingActionItem)
            .where(MeetingActionItem.id == item_id, MeetingActionItem.meeting_id == meeting.id)
            .execution_options(populate_existing=True)
        )
        if item is None:
            raise _item_not_found()
        return item

    async def _begin_write(self, session: AsyncSession, meeting: Meeting, actor: User) -> None:
        await guard(session, actor, Permission.MANAGE_MEETINGS, meeting.project_id, meeting=meeting)
        await recheck_under_lock(session, actor, Permission.MANAGE_MEETINGS, meeting)

    async def _assignee(
        self, session: AsyncSession, meeting: Meeting, actor: User, user_id: int | None, external_id: int | None
    ) -> tuple[int | None, int | None]:
        if user_id is not None and user_id not in await usable_by_viewers(session, actor, [user_id]):
            raise ValidationError(_("Unknown user"), field="assignee_id")
        if external_id is not None:
            found = await session.scalar(
                select(MeetingParticipant.id).where(
                    MeetingParticipant.meeting_id == meeting.id,
                    MeetingParticipant.external_participant_id == external_id,
                )
            )
            if found is None:
                raise ValidationError(_("Not an external participant of this meeting"), field="assignee_external_id")
        return user_id, external_id

    async def create(
        self, session: AsyncSession, meeting: Meeting, data: ActionItemCreate, actor: User
    ) -> MeetingActionItem:
        """An action item of *meeting*, from the selection of ``data`` when given; see the module docstring."""
        await self._begin_write(session, meeting, actor)
        excerpt_id = None
        if data.has_selection:
            await lock_transcript(session, meeting)
            excerpt_id = (await resolve_selection(session, meeting, data, actor)).id
        user_id, external_id = await self._assignee(
            session, meeting, actor, data.assignee_id, data.assignee_external_id
        )
        item = MeetingActionItem(
            meeting_id=meeting.id,
            project_id=meeting.project_id,
            text=data.text,
            assignee_user_id=user_id,
            assignee_external_id=external_id,
            due_date=data.due_date,
            excerpt_id=excerpt_id,
            status=STATUS_OPEN,
            **stamp(actor).columns(),
        )
        session.add(item)
        await session.flush()
        await session.refresh(item)
        return item

    async def update(
        self, session: AsyncSession, meeting: Meeting, item_id: int, data: ActionItemUpdate, actor: User
    ) -> MeetingActionItem:
        """Change what ``data`` sets (text, assignee, due day, status) of item *item_id*."""
        await self._begin_write(session, meeting, actor)
        item = await self.get(session, meeting, item_id)
        sent = data.model_fields_set
        values: dict[str, Any] = {}
        if "text" in sent:
            values["text"] = data.text
        if "status" in sent:
            values["status"] = data.status
        if "due_date" in sent:
            values["due_date"] = data.due_date
        if sent & {"assignee_id", "assignee_external_id"}:
            user_id, external_id = await self._assignee(
                session, meeting, actor, data.assignee_id, data.assignee_external_id
            )
            values["assignee_user_id"], values["assignee_external_id"] = user_id, external_id
        changed = {name: value for name, value in values.items() if getattr(item, name) != value}
        if changed:
            for name, value in changed.items():
                setattr(item, name, value)
            await session.flush()
            await session.refresh(item)
        return item

    async def delete(self, session: AsyncSession, meeting: Meeting, item_id: int, actor: User) -> None:
        """Delete item *item_id*; an issue made from it stays."""
        await self._begin_write(session, meeting, actor)
        item = await self.get(session, meeting, item_id)
        await session.delete(item)
        await session.flush()

    async def create_issue(
        self, session: AsyncSession, meeting: Meeting, item_id: int, data: ActionItemIssueCreate, actor: User
    ) -> tuple[Issue, MeetingActionItem]:
        """An issue in the meeting's project made from item *item_id*, set as its issue; see the module docstring."""
        from specivo.services.issue_service import IssueService

        project = await session.get(Project, meeting.project_id)
        if project is None:  # pragma: no cover - the meeting's project is there
            raise _item_not_found()
        if not await check_permission(actor, project.id, Permission.ADD_ISSUES, session):
            raise PermissionDeniedError(_("You do not have permission to create issues in this project"))
        await guard(session, actor, Permission.ADD_ISSUES, project.id)
        await self._begin_write(session, meeting, actor)
        # Before the item's row lock: excerpt hooks take the transcript's lock, then update items.
        await lock_transcript(session, meeting)
        item = await session.scalar(
            select(MeetingActionItem)
            .where(MeetingActionItem.id == item_id, MeetingActionItem.meeting_id == meeting.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if item is None:
            raise _item_not_found()
        if item.issue_id is not None:
            raise AppError(
                code=CODE_HAS_ISSUE,
                message=_("An issue was made from this action item already."),
                status_code=422,
            )
        issue = await IssueService().create(
            session,
            project,
            IssueCreate(
                project_key=project.key,
                tracker_id=data.tracker_id,
                subject=data.subject or item.text,
                assigned_to_id=await assignable_or_none(session, project, item.assignee_user_id, actor),
                due_date=item.due_date,
                priority_id=data.priority_id,
            ),
            actor,
        )
        item.issue_id = issue.id
        if item.excerpt_id is not None or meeting.transcript_status != TRANSCRIPT_NONE:
            await quote_copies.record_unknown(session, meeting.conversation_id, (ISSUE, issue.id), item.excerpt_id)
        await session.flush()
        await session.refresh(item)
        return issue, item
