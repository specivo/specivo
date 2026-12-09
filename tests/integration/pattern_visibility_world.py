"""Shared set-up of the recurring pattern read rule tests (``pattern_visibility``).

One private project with issue tracking on and two roles that may do
everything with issues and recurring tasks: ``Wide`` at the ``default`` issue
visibility and ``Narrow`` at ``own``.

People: ``owner`` (``Wide``, the author of both patterns), ``member``
(``Wide``, owns neither), ``narrow`` (``Narrow``, owns neither) and ``admin``
(an administrator without a membership).

Everyone has an API key (REST and MCP calls use it). Agents, each ``Wide``: ``for_member`` works for
``member``, ``for_narrow`` for ``narrow`` (by its own roles it would see the
shared pattern; its person sees nothing), ``for_owner`` for ``owner``.

Patterns of the project, all daily from yesterday:

- ``secret``: private, authored by ``owner``;
- ``shared``: not private, authored by ``owner``;
- ``mine``: private, authored by ``admin``, assigned to ``narrow`` (hers under ``own``);
- ``agents``: private, saved by ``for_member`` for ``member`` (``author_person_id``),
  so both the agent and its person own it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.lookups import IssueStatus, Tracker
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.role import Role
from specivo.models.user import User
from specivo.services.api_key_service import ApiKeyService
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from specivo.testing.factories.recurring_pattern import RecurringPatternFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory, UserFactory

_PERMISSIONS = ["view_issues", "add_issues", "edit_issues", "delete_issues", "manage_recurring_tasks", "manage_project"]
_PEOPLE = {"owner": "Wide", "member": "Wide", "narrow": "Narrow"}
_AGENTS = {"for_member": "member", "for_narrow": "narrow", "for_owner": "owner"}


@dataclass
class World:
    project: Project
    tracker: Tracker
    priority_id: int = 0
    users: dict[str, User] = field(default_factory=dict)
    keys: dict[str, str] = field(default_factory=dict)
    patterns: dict[str, RecurringPattern] = field(default_factory=dict)
    #: An occurrence of both patterns (yesterday 09:00 UTC), as ISO text.
    occurrence: str = ""

    def auth(self, who: str) -> dict[str, str]:
        token = self.keys.get(who) or _make_access_token(self.users[who], get_settings())
        return {"Authorization": f"Bearer {token}"}

    def cookie(self, who: str) -> dict[str, str]:
        return {"access_token": _make_access_token(self.users[who], get_settings())}

    def pid(self, name: str) -> int:
        return self.patterns[name].id

    @property
    def base(self) -> str:
        return f"/api/v1/projects/{self.project.key}/recurring-patterns"


async def _join(db: AsyncSession, user: User, project: Project, role: Role) -> None:
    member = Member(user_id=user.id, project_id=project.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))


async def build_world(db: AsyncSession, prefix: str) -> World:
    """The world of the module docstring; *prefix* keeps keys, logins and names unique per module."""
    status: IssueStatus = StatusFactory.build(name=f"{prefix} New", position=1, category="backlog")
    db.add(status)
    await db.flush()
    tracker: Tracker = TrackerFactory.build(name=f"{prefix} Task", default_status_id=status.id)
    priority = PriorityFactory.build(name=f"{prefix} Normal", position=1, is_default=True)
    db.add(priority)
    project: Project = ProjectFactory.build(key=prefix, identifier=f"{prefix.lower()}-home", is_public=False)
    db.add_all([tracker, project])
    await db.flush()
    db.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    roles = {
        "Wide": Role(name=f"{prefix} Wide", permissions=_PERMISSIONS, builtin=0, issues_visibility="default"),
        "Narrow": Role(name=f"{prefix} Narrow", permissions=_PERMISSIONS, builtin=0, issues_visibility="own"),
    }
    db.add_all(roles.values())
    await db.flush()
    w = World(project=project, tracker=tracker, priority_id=priority.id)
    for name, role in _PEOPLE.items():
        person = UserFactory.build(login=f"{prefix.lower()}_{name}", status="active")
        db.add(person)
        await db.flush()
        await _join(db, person, project, roles[role])
        w.users[name] = person
    admin = UserFactory.build(login=f"{prefix.lower()}_admin", status="active", is_admin=True)
    db.add(admin)
    w.users["admin"] = admin
    for name, person_name in _AGENTS.items():
        account = ServiceAccountFactory.build(
            login=f"{prefix.lower()}_{name}", status="active", works_for_id=w.users[person_name].id
        )
        db.add(account)
        await db.flush()
        await _join(db, account, project, roles["Wide"])
        w.users[name] = account
    await db.flush()
    for name, user in w.users.items():
        _key, raw = await ApiKeyService().create_key(db, user.id, f"{prefix.lower()}-{name}", check_scope_access=False)
        w.keys[name] = raw
    start = datetime.now(UTC).replace(hour=9, minute=0, second=0, microsecond=0) - timedelta(days=1)
    w.occurrence = start.isoformat()
    specs = {
        "secret": {"is_private": True},
        "shared": {"is_private": False},
        "mine": {"is_private": True, "author_id": admin.id, "template_assigned_to_id": w.users["narrow"].id},
        "agents": {
            "is_private": True,
            "author_id": w.users["for_member"].id,
            "author_person_id": w.users["member"].id,
        },
    }
    for name, spec in specs.items():
        fields = {"author_id": w.users["owner"].id, **spec}
        pattern = RecurringPatternFactory.build(
            project_id=project.id,
            template_tracker_id=tracker.id,
            template_status_id=status.id,
            name=f"{prefix} {name} pattern",
            template_subject=f"{prefix} {name} subject",
            dtstart=start,
            creation_lead_time_days=3,
            **fields,
        )
        db.add(pattern)
        w.patterns[name] = pattern
    await db.commit()
    clear_role_cache(db)
    return w
