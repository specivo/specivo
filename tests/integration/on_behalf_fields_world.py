"""Shared set-up of the "on behalf of" tests of two issue fields: the privacy flag and the assignee.

Two private projects, ``home`` and ``away``, with issue tracking on. Two
trackers: ``task`` (public by default) and ``secret`` (private by default).
Roles, both with view, add and edit issues and manage recurring tasks:
``Lead`` also holds ``set_issues_private``, ``Member`` does not.

People:

- ``alex``: ``Lead`` in ``home``;
- ``dana``: ``Member`` in ``home``: may not set issue privacy;
- ``mate``: ``Member`` in ``home``: an assignee everybody in ``home`` may name;
- ``priya``: ``Lead`` in ``away`` only: cannot reach ``home``.

Service accounts, each ``Lead`` in ``home`` (so each holds ``set_issues_private``
itself), with an API key:

- ``for_alex``, ``for_dana``, ``for_priya``: each works for that person;
- ``loner``: works for nobody (autonomous).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.audit_hold import drain
from specivo.models.issue import Issue
from specivo.models.lookups import IssuePriority, IssueStatus, Tracker
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.schemas.issue import IssueCreate
from specivo.schemas.recurring_pattern import RecurringPatternCreate
from specivo.services.api_key_service import ApiKeyService
from specivo.services.issue_service import IssueService
from specivo.services.permission_service import clear_role_cache
from specivo.services.recurring_pattern_service import RecurringPatternService
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory, UserFactory

REFUSED = "on_behalf_of_not_permitted"
#: The first occurrence of every pattern the tests make (09:00 UTC daily).
DTSTART = datetime(2026, 1, 1, 9, 0, tzinfo=UTC)

_BASE = ["view_issues", "add_issues", "edit_issues", "manage_recurring_tasks"]
_ROLES: dict[str, list[str]] = {"Lead": [*_BASE, "set_issues_private"], "Member": _BASE}
_PEOPLE: dict[str, tuple[str, str]] = {
    "alex": ("home", "Lead"),
    "dana": ("home", "Member"),
    "mate": ("home", "Member"),
    "priya": ("away", "Lead"),
}
_AGENTS: dict[str, str | None] = {"for_alex": "alex", "for_dana": "dana", "for_priya": "priya", "loner": None}


@dataclass
class World:
    status: IssueStatus
    priority: IssuePriority
    trackers: dict[str, Tracker] = field(default_factory=dict)
    projects: dict[str, Project] = field(default_factory=dict)
    users: dict[str, User] = field(default_factory=dict)
    keys: dict[str, str] = field(default_factory=dict)

    @property
    def home(self) -> Project:
        return self.projects["home"]

    @property
    def task(self) -> Tracker:
        return self.trackers["task"]

    @property
    def secret(self) -> Tracker:
        return self.trackers["secret"]

    def user(self, name: str) -> User:
        return self.users[name]


async def _join(db: AsyncSession, user: User, project: Project, role: Role) -> None:
    member = Member(user_id=user.id, project_id=project.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.flush()


async def build_world(db: AsyncSession, prefix: str) -> World:
    """The world of the module docstring; *prefix* keeps keys, logins and names unique per module."""
    status = StatusFactory.build(name=f"{prefix} New", position=1, category="backlog")
    db.add(status)
    await db.flush()
    priority = PriorityFactory.build(name=f"{prefix} Normal", position=1, is_default=True)
    w = World(status=status, priority=priority)
    w.trackers["task"] = TrackerFactory.build(name=f"{prefix} Task", default_status_id=status.id)
    w.trackers["secret"] = TrackerFactory.build(
        name=f"{prefix} Secret", default_status_id=status.id, private_by_default=True
    )
    db.add_all([priority, *w.trackers.values()])
    await db.flush()
    for name in ("home", "away"):
        project = ProjectFactory.build(
            key=f"{prefix}{name[0].upper()}", identifier=f"{prefix.lower()}-{name}", is_public=False
        )
        db.add(project)
        await db.flush()
        db.add(EnabledModule(project_id=project.id, name="issue_tracking"))
        w.projects[name] = project
    roles = {name: Role(name=f"{prefix} {name}", permissions=perms, builtin=0) for name, perms in _ROLES.items()}
    db.add_all(roles.values())
    await db.flush()

    for name, (project_name, role_name) in _PEOPLE.items():
        person = UserFactory.build(login=f"{prefix.lower()}_{name}", status="active")
        db.add(person)
        await db.flush()
        await _join(db, person, w.projects[project_name], roles[role_name])
        w.users[name] = person
    for name, works_for in _AGENTS.items():
        account = ServiceAccountFactory.build(
            login=f"{prefix.lower()}_{name}",
            status="active",
            works_for_id=w.user(works_for).id if works_for else None,
        )
        db.add(account)
        await db.flush()
        await _join(db, account, w.home, roles["Lead"])
        w.users[name] = account
        _key, raw = await ApiKeyService().create_key(
            db, account.id, f"{prefix.lower()}-{name}", check_scope_access=False
        )
        w.keys[name] = raw
    await db.commit()
    clear_role_cache(db)
    return w


def issue_body(w: World, subject: str, **overrides: Any) -> dict[str, Any]:
    """A new issue of ``home`` with the ``task`` tracker."""
    return {"project_key": w.home.key, "tracker_id": w.task.id, "subject": subject, **overrides}


def pattern_body(w: World, name: str, **overrides: Any) -> dict[str, Any]:
    """A daily pattern of ``home`` with the ``task`` tracker, from :data:`DTSTART`, one day of lead time."""
    body: dict[str, Any] = {
        "name": name,
        "template_tracker_id": w.task.id,
        "template_subject": name,
        "freq": "daily",
        "dtstart": DTSTART.isoformat(),
        "timezone": "UTC",
        "creation_lead_time_days": 1,
    }
    body.update(overrides)
    return body


async def new_issue(db: AsyncSession, w: World, **overrides: Any) -> Issue:
    """An issue of ``home`` saved by ``alex`` through the service (no principal), committed."""
    data = IssueCreate(**issue_body(w, "Existing", **overrides))
    issue = await IssueService().create(db, w.home, data, w.user("alex"))
    await db.commit()
    return issue


async def new_pattern(db: AsyncSession, w: World, author: str, name: str, **overrides: Any) -> RecurringPattern:
    """A pattern of ``home`` saved by *author* through the service (no principal, so no guard), committed."""
    data = RecurringPatternCreate(**pattern_body(w, name, **overrides))
    pattern = await RecurringPatternService().create(db, w.home, data, w.user(author))
    await db.commit()
    return pattern


async def stored_issue(db: AsyncSession, issue_id: int) -> Issue:
    stmt = select(Issue).where(Issue.id == issue_id).execution_options(populate_existing=True)
    issue = await db.scalar(stmt)
    assert issue is not None
    return issue


async def stored_pattern(db: AsyncSession, pattern_id: int) -> RecurringPattern:
    stmt = select(RecurringPattern).where(RecurringPattern.id == pattern_id).execution_options(populate_existing=True)
    pattern = await db.scalar(stmt)
    assert pattern is not None
    return pattern


async def issues_titled(db: AsyncSession, w: World, subject: str) -> list[Issue]:
    stmt = select(Issue).where(Issue.project_id == w.home.id, Issue.subject == subject)
    return list(await db.scalars(stmt.execution_options(populate_existing=True)))


async def pattern_count(db: AsyncSession, w: World) -> int:
    stmt = select(func.count(RecurringPattern.id)).where(RecurringPattern.project_id == w.home.id)
    return int(await db.scalar(stmt) or 0)


async def refusals(db: AsyncSession, actor: User) -> list[SecurityAuditLog]:
    """The ``on_behalf_of_refused`` audit rows of *actor*."""
    await drain()  # rows an MCP tool call held back are written after it answered
    stmt = select(SecurityAuditLog).where(
        SecurityAuditLog.user_id == actor.id, SecurityAuditLog.event_type == "on_behalf_of_refused"
    )
    return list(await db.scalars(stmt))


async def assert_privacy_refusal_audited(db: AsyncSession, w: World, who: str) -> None:
    """One ``on_behalf_of_refused`` row of agent *who*: ``set_issues_private`` in ``home``, naming its person."""
    [row] = await refusals(db, w.user(who))
    assert row.details["reason"] == REFUSED
    assert row.details["on_behalf_of"] == w.user(who.removeprefix("for_")).id
    assert row.permission == "set_issues_private" and row.project_id == w.home.id
