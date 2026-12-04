"""Shared set-up of the tests of issues an agent creates for a person who sees only their own issues.

One private project with issue tracking, statuses ``Open`` and ``Done`` of one
tracker. Roles, each allowed to move ``Open`` to ``Done``:

- ``Own``: view, add and edit issues, comment, make issues private; sees only the issues that are
  the holder's own (``issues_visibility="own"``);
- ``Writer``: the same permissions, sees every issue (``"default"``).

People: ``omar`` and ``nina`` (``Own``), ``alex`` (``Writer``). Service
accounts, each ``Writer``: ``for_omar``, ``for_nina`` and ``for_alex`` work
for that person, ``loner`` for nobody. Each account and each person has an API key.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.lookups import IssueStatus, Tracker
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.models.workflow import WorkflowTransition
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from tests.factories.lookups import DoneStatusFactory, PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory, UserFactory

REFUSED = "on_behalf_of_not_permitted"

_PERMISSIONS = ["view_issues", "add_issues", "edit_issues", "add_issue_notes", "set_issues_private"]
_ROLES = {"Own": "own", "Writer": "default"}
_PEOPLE = {"omar": "Own", "nina": "Own", "alex": "Writer"}
_AGENTS: dict[str, str | None] = {"for_omar": "omar", "for_nina": "nina", "for_alex": "alex", "loner": None}


@dataclass
class World:
    project: Project
    tracker: Tracker
    open: IssueStatus
    done: IssueStatus
    users: dict[str, User] = field(default_factory=dict)
    keys: dict[str, str] = field(default_factory=dict)
    roles: dict[str, Role] = field(default_factory=dict)

    def user(self, name: str) -> User:
        return self.users[name]


async def join(db: AsyncSession, user: User, project: Project, role: Role) -> None:
    member = Member(user_id=user.id, project_id=project.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.flush()


async def add_key(db: AsyncSession, w: World, name: str) -> None:
    _row, raw = await ApiKeyService().create_key(
        db, w.user(name).id, f"{w.project.key.lower()}-{name}", check_scope_access=False
    )
    w.keys[name] = raw


async def build_world(db: AsyncSession, prefix: str) -> World:
    """The world of the module docstring; *prefix* keeps keys, logins and names unique per module."""
    open_status = StatusFactory.build(name=f"{prefix} Open", position=1, category="backlog")
    done_status = DoneStatusFactory.build(name=f"{prefix} Done", position=2)
    db.add_all([open_status, done_status])
    await db.flush()
    tracker = TrackerFactory.build(name=f"{prefix} Task", default_status_id=open_status.id)
    db.add_all([tracker, PriorityFactory.build(name=f"{prefix} Normal", position=1, is_default=True)])
    project = ProjectFactory.build(key=f"{prefix}P", identifier=f"{prefix.lower()}-own", is_public=False)
    db.add(project)
    await db.flush()
    db.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    w = World(project=project, tracker=tracker, open=open_status, done=done_status)

    roles = w.roles
    for name, visibility in _ROLES.items():
        roles[name] = Role(name=f"{prefix} {name}", permissions=_PERMISSIONS, builtin=0, issues_visibility=visibility)
        db.add(roles[name])
    await db.flush()
    db.add_all(
        WorkflowTransition(
            tracker_id=tracker.id, role_id=role.id, old_status_id=open_status.id, new_status_id=done_status.id
        )
        for role in roles.values()
    )

    for name, role_name in _PEOPLE.items():
        person = UserFactory.build(login=f"{prefix.lower()}_{name}", status="active")
        db.add(person)
        await db.flush()
        await join(db, person, project, roles[role_name])
        w.users[name] = person
    for name, works_for in _AGENTS.items():
        account = ServiceAccountFactory.build(
            login=f"{prefix.lower()}_{name}",
            status="active",
            works_for_id=w.user(works_for).id if works_for else None,
        )
        db.add(account)
        await db.flush()
        await join(db, account, project, roles["Writer"])
        w.users[name] = account
    for name in w.users:
        await add_key(db, w, name)
    await db.commit()
    clear_role_cache(db)
    return w


async def stored_issue(db: AsyncSession, issue_id: int) -> Issue:
    """The issue as the database holds it now."""
    stmt = select(Issue).where(Issue.id == issue_id).execution_options(populate_existing=True)
    issue = await db.scalar(stmt)
    assert issue is not None
    return issue
