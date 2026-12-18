"""Shared set-up of the "on behalf of" tests for recurring patterns.

Two private projects, ``home`` and ``away``, with issue tracking on. Roles:
``Planner`` (view, add, edit and delete issues, manage recurring tasks) and
``Reporter`` (view and add issues, no recurring tasks) and ``Scheduler`` (view and add
issues, manage recurring tasks, no deleting issues).

People:

- ``alex``: ``Planner`` in ``home`` and ``away``;
- ``priya``: ``Planner`` in ``away`` only: cannot reach ``home``;
- ``dana``: ``Reporter`` in ``home``: may add issues, not manage recurring tasks;
- ``sam``: ``Scheduler`` in ``home``: manages recurring tasks, may not delete issues.

Service accounts, each ``Planner`` in ``home`` and ``away``:

- ``for_alex``, ``for_priya``, ``for_dana``, ``for_sam``: each works for that person;
- ``loner``: works for nobody (autonomous).

``pattern_id`` is a daily pattern of ``home`` saved by ``alex``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.audit_hold import drain
from specivo.models.issue import Issue
from specivo.models.lookups import IssuePriority, IssueStatus, Tracker
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.recurrence_exception import RecurrenceException
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.schemas.recurring_pattern import RecurringPatternCreate
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from specivo.services.recurring_pattern_service import RecurringPatternService
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory, UserFactory

REFUSED = "on_behalf_of_not_permitted"
INACTIVE = "on_behalf_of_inactive"
#: The first occurrence of every pattern the tests make (09:00 UTC daily).
DTSTART = datetime(2026, 1, 1, 9, 0, tzinfo=UTC)

_ROLES: dict[str, list[str]] = {
    "Planner": ["view_issues", "add_issues", "edit_issues", "delete_issues", "manage_recurring_tasks"],
    "Reporter": ["view_issues", "add_issues"],
    "Scheduler": ["view_issues", "add_issues", "manage_recurring_tasks"],
}
_PEOPLE: dict[str, list[tuple[str, str]]] = {
    "alex": [("home", "Planner"), ("away", "Planner")],
    "priya": [("away", "Planner")],
    "dana": [("home", "Reporter")],
    "sam": [("home", "Scheduler")],
}
_AGENTS: dict[str, str | None] = {
    "for_alex": "alex",
    "for_priya": "priya",
    "for_dana": "dana",
    "for_sam": "sam",
    "loner": None,
}


@dataclass
class World:
    tracker: Tracker
    status: IssueStatus
    priority: IssuePriority
    projects: dict[str, Project] = field(default_factory=dict)
    roles: dict[str, Role] = field(default_factory=dict)
    users: dict[str, User] = field(default_factory=dict)
    keys: dict[str, str] = field(default_factory=dict)
    pattern_id: int = 0

    @property
    def home(self) -> Project:
        return self.projects["home"]

    @property
    def away(self) -> Project:
        return self.projects["away"]

    def user(self, name: str) -> User:
        return self.users[name]


async def join(db: AsyncSession, user: User, project: Project, role: Role) -> None:
    member = Member(user_id=user.id, project_id=project.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.flush()


async def leave(db: AsyncSession, user: User, project: Project) -> None:
    """Take *user* out of *project* and commit."""
    member_ids = select(Member.id).where(Member.user_id == user.id, Member.project_id == project.id)
    await db.execute(delete(MemberRole).where(MemberRole.member_id.in_(member_ids)))
    await db.execute(delete(Member).where(Member.user_id == user.id, Member.project_id == project.id))
    await db.commit()
    clear_role_cache(db)


async def build_world(db: AsyncSession, prefix: str) -> World:
    """The world of the module docstring; *prefix* keeps keys, logins and names unique per module."""
    status = StatusFactory.build(name=f"{prefix} New", position=1, category="backlog")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name=f"{prefix} Task", default_status_id=status.id)
    priority = PriorityFactory.build(name=f"{prefix} Normal", position=1, is_default=True)
    db.add_all([tracker, priority])
    await db.flush()
    w = World(tracker=tracker, status=status, priority=priority)
    for name in ("home", "away"):
        project = ProjectFactory.build(
            key=f"{prefix}{name[0].upper()}", identifier=f"{prefix.lower()}-{name}", is_public=False
        )
        db.add(project)
        await db.flush()
        db.add(EnabledModule(project_id=project.id, name="issue_tracking"))
        w.projects[name] = project
    for role_name, permissions in _ROLES.items():
        w.roles[role_name] = Role(name=f"{prefix} {role_name}", permissions=permissions, builtin=0)
        db.add(w.roles[role_name])
    await db.flush()

    for name, memberships in _PEOPLE.items():
        person = UserFactory.build(login=f"{prefix.lower()}_{name}", status="active")
        db.add(person)
        await db.flush()
        for project_name, role_name in memberships:
            await join(db, person, w.projects[project_name], w.roles[role_name])
        w.users[name] = person
    for name, works_for in _AGENTS.items():
        account = ServiceAccountFactory.build(
            login=f"{prefix.lower()}_{name}",
            status="active",
            works_for_id=w.user(works_for).id if works_for else None,
        )
        db.add(account)
        await db.flush()
        for project in w.projects.values():
            await join(db, account, project, w.roles["Planner"])
        w.users[name] = account
        _key, raw = await ApiKeyService().create_key(
            db, account.id, f"{prefix.lower()}-{name}", check_scope_access=False
        )
        w.keys[name] = raw
    await db.commit()
    clear_role_cache(db)

    pattern = await new_pattern(db, w, "alex", "Daily check")
    w.pattern_id = pattern.id
    return w


def pattern_body(w: World, name: str, **overrides: Any) -> dict[str, Any]:
    """A daily pattern of ``home`` from :data:`DTSTART`, one day of lead time."""
    body: dict[str, Any] = {
        "name": name,
        "template_tracker_id": w.tracker.id,
        "template_subject": name,
        "freq": "daily",
        "dtstart": DTSTART.isoformat(),
        "timezone": "UTC",
        "creation_lead_time_days": 1,
    }
    body.update(overrides)
    return body


async def new_pattern(db: AsyncSession, w: World, author: str, name: str, **overrides: Any) -> RecurringPattern:
    """A pattern of ``home`` saved by *author* through the service (no principal), committed."""
    data = RecurringPatternCreate(**pattern_body(w, name, **overrides))
    pattern = await RecurringPatternService().create(db, w.home, data, w.user(author))
    await db.commit()
    return pattern


async def stored_pattern(db: AsyncSession, pattern_id: int) -> RecurringPattern | None:
    stmt = select(RecurringPattern).where(RecurringPattern.id == pattern_id).execution_options(populate_existing=True)
    return await db.scalar(stmt)


async def pattern_count(db: AsyncSession, project: Project) -> int:
    stmt = select(func.count(RecurringPattern.id)).where(RecurringPattern.project_id == project.id)
    return int(await db.scalar(stmt) or 0)


async def exceptions_of(db: AsyncSession, pattern_id: int) -> list[RecurrenceException]:
    stmt = (
        select(RecurrenceException)
        .where(RecurrenceException.recurring_pattern_id == pattern_id)
        .order_by(RecurrenceException.occurrence_at)
        .execution_options(populate_existing=True)
    )
    return list(await db.scalars(stmt))


async def issues_of(db: AsyncSession, pattern_id: int) -> list[Issue]:
    stmt = (
        select(Issue)
        .where(Issue.recurring_pattern_id == pattern_id)
        .order_by(Issue.original_occurrence_at)
        .execution_options(populate_existing=True)
    )
    return list(await db.scalars(stmt))


async def refusals(db: AsyncSession, actor: User) -> list[SecurityAuditLog]:
    """The ``on_behalf_of_refused`` audit rows of *actor*."""
    await drain()  # rows an MCP tool call held back are written after it answered
    stmt = select(SecurityAuditLog).where(
        SecurityAuditLog.user_id == actor.id, SecurityAuditLog.event_type == "on_behalf_of_refused"
    )
    return list(await db.scalars(stmt))
