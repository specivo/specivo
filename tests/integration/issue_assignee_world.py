"""Shared set-up of the assignee-check tests: who may be assigned issues of a project, and by whom.

Three private projects. ``main`` is where issues are created; ``side`` is
shared by the creator and a colleague; ``far`` the creator cannot reach.
Every person is a non-admin with the ``Dev`` role (view, add and edit issues; lists only the
members of the projects they reach):

- ``creator``: member of ``main`` and ``side``;
- ``mate``: member of ``main``, active: may be assigned;
- ``bot``: a service account, member of ``main``: may be assigned;
- ``idle``: member of ``main``, deactivated;
- ``colleague``: member of ``side`` only: the creator may list them, but they are no member of ``main``;
- ``stranger``: member of ``far`` only: the creator may not even list them;
- ``grouped``: reaches ``main`` only through a user group with the Dev role:
  not assignable there, as the pickers do not offer them either;
- ``person``: member of ``side`` only, and ``agent``, a service account member
  of ``main`` working for ``person``, who cannot list the people of ``main``;
- ``helper``: a service account member of ``main`` working for ``creator``.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.lookups import IssuePriority, IssueStatus, Tracker
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import USERS_VISIBILITY_MEMBERS, Role
from specivo.models.user import User
from specivo.models.user_group import UserGroup, UserGroupMember
from specivo.models.watcher import Watcher
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory, UserFactory

#: The one refusal code, whatever the reason.
REFUSED = "invalid_assignee"
#: An id no user has.
MISSING_USER_ID = 2**31 - 1


@dataclass
class World:
    tracker: Tracker
    status: IssueStatus
    priority: IssuePriority
    projects: dict[str, Project] = field(default_factory=dict)
    users: dict[str, User] = field(default_factory=dict)
    keys: dict[str, str] = field(default_factory=dict)

    def user(self, name: str) -> User:
        return self.users[name]

    @property
    def main(self) -> Project:
        return self.projects["main"]


async def _join(db: AsyncSession, user: User, project: Project, role: Role) -> None:
    member = Member(user_id=user.id, project_id=project.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.flush()


async def build_world(db: AsyncSession, prefix: str, *, keys: bool = False) -> World:
    """The world of the module docstring; *prefix* keeps keys, logins and names unique per module."""
    status = StatusFactory.build(name=f"{prefix} New", position=1, category="backlog")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name=f"{prefix} Task", default_status_id=status.id)
    priority = PriorityFactory.build(name=f"{prefix} Normal", position=1, is_default=True)
    db.add_all([tracker, priority])
    await db.flush()
    w = World(tracker=tracker, status=status, priority=priority)

    for name in ("main", "side", "far"):
        project = ProjectFactory.build(
            key=f"{prefix}{name[0].upper()}", identifier=f"{prefix.lower()}-{name}", is_public=False
        )
        db.add(project)
        await db.flush()
        db.add(EnabledModule(project_id=project.id, name="issue_tracking"))
        w.projects[name] = project
    role = Role(
        name=f"{prefix} Dev",
        permissions=["view_issues", "add_issues", "edit_issues"],
        builtin=0,
        issues_visibility="default",
        # People see the members of the projects they reach, not every user.
        users_visibility=USERS_VISIBILITY_MEMBERS,
    )
    db.add(role)
    await db.flush()

    plain = {
        "creator": ("active", ("main", "side")),
        "mate": ("active", ("main",)),
        "idle": ("deactivated", ("main",)),
        "colleague": ("active", ("side",)),
        "stranger": ("active", ("far",)),
        "person": ("active", ("side",)),
    }
    for name, (state, projects) in plain.items():
        user = UserFactory.build(login=f"{prefix.lower()}_{name}", status=state)
        db.add(user)
        await db.flush()
        for project_name in projects:
            await _join(db, user, w.projects[project_name], role)
        w.users[name] = user

    grouped = UserFactory.build(login=f"{prefix.lower()}_grouped", status="active")
    group = UserGroup(name=f"{prefix} Group")
    db.add_all([grouped, group])
    await db.flush()
    db.add(UserGroupMember(group_id=group.id, user_id=grouped.id))
    group_member = Member(group_id=group.id, project_id=w.main.id)
    db.add(group_member)
    await db.flush()
    db.add(MemberRole(member_id=group_member.id, role_id=role.id))
    await db.flush()
    w.users["grouped"] = grouped

    accounts = {"bot": None, "agent": "person", "helper": "creator"}
    for name, works_for in accounts.items():
        account = ServiceAccountFactory.build(
            login=f"{prefix.lower()}_{name}",
            status="active",
            works_for_id=w.user(works_for).id if works_for else None,
        )
        db.add(account)
        await db.flush()
        await _join(db, account, w.main, role)
        w.users[name] = account

    if keys:
        for name in ("creator", "agent", "helper"):
            _key, raw = await ApiKeyService().create_key(
                db, w.user(name).id, f"{prefix.lower()}-{name}", check_scope_access=False
            )
            w.keys[name] = raw
    await db.commit()
    clear_role_cache(db)
    return w


async def issue_count(db: AsyncSession, project: Project) -> int:
    return int(await db.scalar(select(func.count(Issue.id)).where(Issue.project_id == project.id)) or 0)


async def stored(db: AsyncSession, issue_id: int) -> Issue:
    """The issue as the database holds it now."""
    issue = await db.scalar(select(Issue).where(Issue.id == issue_id).execution_options(populate_existing=True))
    assert issue is not None
    return issue


async def watcher_ids(db: AsyncSession, issue_id: int) -> set[int]:
    return set(await db.scalars(select(Watcher.user_id).where(Watcher.issue_id == issue_id)))


async def deactivate(db: AsyncSession, user: User) -> None:
    user.status = "deactivated"
    await db.commit()
    clear_role_cache(db)
