"""Who may open a meeting: the one rule every read of a meeting goes through.

A reader may open a meeting when all of these hold:

1. the project has the ``meetings`` module enabled (binds administrators too);
2. the project is within the authenticating API key's project limit;
3. the reader holds ``view_meetings`` there (``projects_granting(...,
   module=True)``: membership roles; the Non member role cannot hold it and
   the anonymous ceiling excludes it). Administrators hold every permission;
4. the meeting's ``visibility`` is ``project``, or it is ``participants`` and
   the reader is one of its user participants or its author. Administrators
   open every meeting; a project manager who is neither does not.

5. **an agent acting for a person** (a service account whose key works for
   someone, ``acting_principal``): the person may open the meeting too, by
   rules 1 to 4, and is active. A meeting is readable only when both may
   open it. With no acting principal (a browser session), a person's own
   key, or an autonomous service account (no ``works_for_id``), the reader's
   own rights alone decide. (An agent whose person is not active never gets
   this far: its calls are refused, ``acting_principal.require_active_person``.)

For anyone else the meeting does not exist: reads answer 404 and lists and
counts leave it out. :func:`visible_meetings_clause` is the SQL form, a
predicate over ``meetings`` like ``IssueService.visible_issues_clause``;
:func:`is_visible`, :func:`visible_ids` and :func:`reader_ids` are built on
the same rule, so a later reader (search, the link graph, the calendar)
reuses it instead of writing its own.

Refs (``meeting:<PROJECT KEY>/<number>``, with a passage ``#p<number>``) are
parsed and written by the item-type registry
(``entity_link_types.parse_item_ref``, ``entity_link_types.meeting_ref``).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, exists, false, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.sql_ids import id_in
from specivo.models.meeting import MODULE_MEETINGS, VISIBILITY_PARTICIPANTS, Meeting, MeetingParticipant
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.models.user_group import UserGroupMember
from specivo.services import acting_principal
from specivo.services.api_key_scope import acts_as_admin, scope_clause
from specivo.services.permission_service import Permission, projects_granting, role_grants, user_memberships


async def meeting_project_ids(session: AsyncSession, user: User) -> set[int]:
    """The projects in which *user* holds ``view_meetings`` with the module on, within the key's limit.

    Not for administrators, whose reach is the module and the key limit alone
    (see :func:`visible_meetings_clause`).
    """
    if user.is_anonymous:
        return set()
    member_ids = set(await user_memberships(session, user))
    candidates = select(Project).where(or_(id_in(Project.id, member_ids), Project.is_public.is_(True)))
    projects = list((await session.execute(candidates)).scalars())
    return await projects_granting(session, user, projects, Permission.VIEW_MEETINGS, module=True)


def _participant_clause(user_id: int) -> ColumnElement[bool]:
    # An alias, so the clause stays correlated to ``meetings`` inside queries over participants.
    mine = aliased(MeetingParticipant)
    return exists(select(mine.id).where(mine.meeting_id == Meeting.id, mine.user_id == user_id))


@dataclass(frozen=True, slots=True)
class ReadShape:
    """The columns rules 1 to 4 read on a table shaped like ``meetings`` (a meeting series is one too).

    ``participant(user_id)`` is a predicate correlated to the table: true
    where the user is one of the row's user participants.
    """

    project_id: Any
    visibility: Any
    author_id: Any
    participant: Callable[[int], ColumnElement[bool]]


MEETINGS = ReadShape(Meeting.project_id, Meeting.visibility, Meeting.author_id, _participant_clause)


async def visible_meetings_clause(session: AsyncSession, user: User) -> ColumnElement[bool]:
    """A predicate over ``meetings`` selecting every meeting *user* may open; see the module docstring.

    The one read rule of meetings. When *user* is an agent acting for a person
    (rule 5), the predicate also requires that the person may open the
    meeting, so the agent never reads a meeting, its participants, links or
    transcript that its person could not (a confused deputy). A missing or
    inactive person opens nothing.

    Every reader of meeting content goes through this predicate (or
    :func:`is_visible` / :func:`visible_ids`, built on it) with the
    authenticated user, never with a user it resolved itself: the meetings
    list with its counts and pages, a meeting's detail, participants and
    links, passages and their search, transcript preview and import, the
    external-participant directory, and notifications naming a meeting (their rows and counts,
    ``notification_store.reader_inbox_clause``). Readers still to be
    built are to reuse it the same way: the MCP meetings tools, quotes on issue
    and wiki pages, passage search, the context pack, graph edges through
    meetings, and the calendar, agenda and ICS feeds.
    """
    return await visible_clause_for(session, user, MEETINGS)


async def visible_clause_for(session: AsyncSession, user: User, shape: ReadShape) -> ColumnElement[bool]:
    """Rules 1 to 5 over the table of *shape*: the one read rule, for meetings and meeting series alike."""
    return (await visible_clauses_for(session, user, (shape,)))[0]


async def visible_clauses_for(
    session: AsyncSession, user: User, shapes: Sequence[ReadShape]
) -> list[ColumnElement[bool]]:
    """Rules 1 to 5 over each of *shapes*, in order, looking up the reader's rights once.

    A read that lists several tables of the same reader (the calendar reads meetings and series) gets
    every clause from one lookup of the reader's projects and of the person an agent acts for, instead of
    one per table. The clauses belong to *user* alone: never hand them to another reader.
    """
    clauses = await _reader_clauses(session, user, shapes)
    principal = acting_principal.principal_for(user.id)
    if principal is None or not principal.acts_for_someone_else:
        return clauses
    # Read afresh: a check repeated within one request (the import's recheck) must see a changed status.
    person = await session.get(User, principal.on_behalf_of_id, populate_existing=True)
    if person is None or person.status != "active" or person.is_system_principal:
        return [false() for _shape in shapes]
    return [
        and_(own, theirs) for own, theirs in zip(clauses, await _reader_clauses(session, person, shapes), strict=True)
    ]


async def _reader_clause(
    session: AsyncSession, user: User, shape: ReadShape = MEETINGS, *, granted: set[int] | None = None
) -> ColumnElement[bool]:
    """Rules 1 to 4 for *user* alone; *granted* are the reader's projects when the caller looked them up already."""
    if acts_as_admin(user):
        enabled = select(EnabledModule.project_id).where(EnabledModule.name == MODULE_MEETINGS)
        clause: ColumnElement[bool] = shape.project_id.in_(enabled)
        limit = scope_clause(shape.project_id)
        return clause if limit is None else and_(clause, limit)
    if granted is None:
        granted = await meeting_project_ids(session, user)
    if not granted:
        return false()
    return and_(
        id_in(shape.project_id, sorted(granted)),
        or_(
            shape.visibility != VISIBILITY_PARTICIPANTS,
            # Never NULL for a row whose author was deleted, so ``~clause`` stays two-valued.
            shape.author_id.is_not_distinct_from(user.id),
            shape.participant(user.id),
        ),
    )


async def _reader_clauses(session: AsyncSession, user: User, shapes: Sequence[ReadShape]) -> list[ColumnElement[bool]]:
    """Rules 1 to 4 for *user* alone over each of *shapes*: :func:`_reader_clause` with one lookup of the projects."""
    granted = None if acts_as_admin(user) else await meeting_project_ids(session, user)
    return [await _reader_clause(session, user, shape, granted=granted) for shape in shapes]


async def own_rights_clause(session: AsyncSession, user: User, shape: ReadShape) -> ColumnElement[bool]:
    """Rules 1 to 4 for *user* alone over the table of *shape*, ignoring rule 5.

    Not a read check: only for telling, after a 404, whether an agent was
    stopped by the person it acts for.
    """
    return await _reader_clause(session, user, shape)


async def opens_alone(session: AsyncSession, user: User, project_id: int, number: int) -> bool:
    """Whether *user* may open meeting *number* of *project_id* by its own rights (rules 1 to 4), ignoring rule 5.

    Not a read check: only for telling, after a 404, whether an agent was
    stopped by the person it acts for (``meeting_access.audit_hidden_write``).
    """
    clause = await _reader_clause(session, user)
    found = await session.scalar(
        select(Meeting.id).where(Meeting.project_id == project_id, Meeting.number == number, clause)
    )
    return found is not None


async def is_visible(session: AsyncSession, meeting: Meeting, user: User) -> bool:
    """Whether *user* may open *meeting* (and, for an agent acting for a person, that person too)."""
    clause = await visible_meetings_clause(session, user)
    found = await session.scalar(select(Meeting.id).where(Meeting.id == meeting.id, clause))
    return found is not None


async def visible_ids(session: AsyncSession, user: User, ids: Iterable[int]) -> set[int]:
    """The ids among *ids* of the meetings *user* may open, in one query."""
    wanted = set(ids)
    if not wanted:
        return set()
    clause = await visible_meetings_clause(session, user)
    return set((await session.execute(select(Meeting.id).where(Meeting.id.in_(wanted), clause))).scalars())


async def reader_ids(session: AsyncSession, meeting: Meeting) -> set[int]:
    """Every active user who may open *meeting* now, regardless of any API key limit or acting principal.

    The audience of the meeting's live events: active administrators (the
    rule for stored accounts, ``acting_principal.account_holds_admin_clause``), plus the
    active members whose roles (held directly or through a group) grant
    ``view_meetings``, narrowed to its user participants and its author when
    it is visible to participants only. Nobody when the module is off.

    Recipients, not readers of content: a live event carries ids only and goes
    to browser sessions only (API keys get no realtime ticket), and a
    notification row is read through :func:`visible_meetings_clause`: a
    reader who lost the meeting since, or an agent reading its notifications
    for a person who may not open it, does not get the row at all, nor count
    it (``notification_store.reader_inbox_clause``).
    """
    enabled = await session.scalar(
        select(EnabledModule.id).where(
            EnabledModule.project_id == meeting.project_id, EnabledModule.name == MODULE_MEETINGS
        )
    )
    if enabled is None:
        return set()
    active = and_(User.status == "active", User.is_anonymous.is_(False))
    # Administrators by the rule for stored accounts: an administrator agent whose person is not
    # an active administrator is judged by its own roles.
    holds_admin = acting_principal.account_holds_admin_clause()
    admins = set((await session.execute(select(User.id).where(holds_admin, active))).scalars())
    direct = (
        select(Member.user_id.label("user_id"), Role.permissions)
        .join(MemberRole, MemberRole.member_id == Member.id)
        .join(Role, Role.id == MemberRole.role_id)
        .where(Member.project_id == meeting.project_id, Member.user_id.is_not(None))
    )
    via_group = (
        select(UserGroupMember.user_id.label("user_id"), Role.permissions)
        .join(Member, Member.group_id == UserGroupMember.group_id)
        .join(MemberRole, MemberRole.member_id == Member.id)
        .join(Role, Role.id == MemberRole.role_id)
        .where(Member.project_id == meeting.project_id)
    )
    granted: set[int] = set()
    for stmt in (direct, via_group):
        for user_id, permissions in await session.execute(stmt):
            if role_grants(permissions or (), Permission.VIEW_MEETINGS):
                granted.add(int(user_id))
    if granted:
        granted = set((await session.execute(select(User.id).where(id_in(User.id, sorted(granted)), active))).scalars())
    if meeting.visibility == VISIBILITY_PARTICIPANTS:
        people = set(
            (
                await session.execute(
                    select(MeetingParticipant.user_id).where(
                        MeetingParticipant.meeting_id == meeting.id, MeetingParticipant.user_id.is_not(None)
                    )
                )
            ).scalars()
        )
        if meeting.author_id is not None:
            people.add(meeting.author_id)
        granted &= people
    return granted | admins


__all__ = [
    "MEETINGS",
    "ReadShape",
    "is_visible",
    "meeting_project_ids",
    "opens_alone",
    "own_rights_clause",
    "reader_ids",
    "visible_clause_for",
    "visible_clauses_for",
    "visible_ids",
    "visible_meetings_clause",
]
