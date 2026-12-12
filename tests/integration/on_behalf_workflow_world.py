"""Shared set-up of the workflow tests of agents acting for a person.

One private project with issue tracking, two statuses (``Open``, ``Closed``)
of one tracker, and two target versions. Both roles may view, add and edit
issues; the workflow tells them apart:

- ``Manager`` may move ``Open`` to ``Closed`` and has no field rule;
- ``Reporter`` has no transition, and in ``Open`` the target version is
  read-only and the estimated time required.

People: ``rita`` (``Reporter``), ``mona`` (``Manager``) and ``ada`` (an
administrator with no membership).

Service accounts, each ``Manager`` (so the agent itself may do everything):
``for_rita``, ``for_mona`` and ``for_ada`` work for that person, ``loner``
for nobody. ``admin_for_rita`` is an administrator account with no
membership working for ``rita``, who is no administrator: so it holds no
admin rights at all (no workflow bypass, no sight of the project), and
``low_for_mona`` and ``low_for_rita`` are ``Reporter`` agents (their own
workflow refuses first).

``seed`` is an ``Open`` issue in the first version with 3 hours estimated.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.audit_hold import drain
from specivo.models.issue import Issue
from specivo.models.lookups import IssueStatus, Tracker
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.models.version import Version
from specivo.models.workflow import WorkflowFieldRule, WorkflowTransition
from specivo.schemas.issue import IssueCreate
from specivo.services.api_key_service import ApiKeyService
from specivo.services.issue_service import IssueService
from specivo.services.permission_service import clear_role_cache
from tests.factories.lookups import ClosedStatusFactory, PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, ServiceAccountFactory, UserFactory
from tests.factories.version import VersionFactory

REFUSED = "on_behalf_of_not_permitted"

_PERMISSIONS = ["view_issues", "add_issues", "edit_issues"]
_PEOPLE = {"rita": "Reporter", "mona": "Manager", "ada": None}
#: Agent: (the person it works for, its role; None for an administrator account without membership).
_AGENTS: dict[str, tuple[str | None, str | None]] = {
    "for_rita": ("rita", "Manager"),
    "for_mona": ("mona", "Manager"),
    "for_ada": ("ada", "Manager"),
    "loner": (None, "Manager"),
    "admin_for_rita": ("rita", None),
    "low_for_mona": ("mona", "Reporter"),
    "low_for_rita": ("rita", "Reporter"),
}


@dataclass
class WorkflowWorld:
    project: Project
    tracker: Tracker
    open: IssueStatus
    closed: IssueStatus
    first: Version
    second: Version
    users: dict[str, User] = field(default_factory=dict)
    keys: dict[str, str] = field(default_factory=dict)
    seed_id: int = 0
    seed_key: str = ""

    def user(self, name: str) -> User:
        return self.users[name]


async def _join(db: AsyncSession, user: User, project: Project, role: Role) -> None:
    member = Member(user_id=user.id, project_id=project.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.flush()


async def _rules(db: AsyncSession, w: WorkflowWorld, roles: dict[str, Role]) -> None:
    db.add(
        WorkflowTransition(
            tracker_id=w.tracker.id, role_id=roles["Manager"].id, old_status_id=w.open.id, new_status_id=w.closed.id
        )
    )
    for field_name, rule in (("fixed_version_id", "readonly"), ("estimated_hours", "required")):
        db.add(
            WorkflowFieldRule(
                tracker_id=w.tracker.id,
                role_id=roles["Reporter"].id,
                status_id=w.open.id,
                field_name=field_name,
                rule=rule,
            )
        )
    await db.flush()


async def _base(db: AsyncSession, prefix: str) -> WorkflowWorld:
    open_status = StatusFactory.build(name=f"{prefix} Open", position=1, category="backlog")
    closed_status = ClosedStatusFactory.build(name=f"{prefix} Closed", position=2)
    db.add_all([open_status, closed_status])
    await db.flush()
    tracker = TrackerFactory.build(name=f"{prefix} Task", default_status_id=open_status.id)
    db.add_all([tracker, PriorityFactory.build(name=f"{prefix} Normal", position=1, is_default=True)])
    project = ProjectFactory.build(key=f"{prefix}P", identifier=f"{prefix.lower()}-wf", is_public=False)
    db.add(project)
    await db.flush()
    db.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    first = VersionFactory.build(project_id=project.id, name=f"{prefix} 1.0")
    second = VersionFactory.build(project_id=project.id, name=f"{prefix} 2.0")
    db.add_all([first, second])
    await db.flush()
    return WorkflowWorld(project, tracker, open_status, closed_status, first, second)


async def build_workflow_world(db: AsyncSession, prefix: str) -> WorkflowWorld:
    """The world of the module docstring; *prefix* keeps keys, logins and names unique per module."""
    w = await _base(db, prefix)
    roles = {
        name: Role(name=f"{prefix} {name}", permissions=_PERMISSIONS, builtin=0) for name in ("Manager", "Reporter")
    }
    db.add_all(roles.values())
    await db.flush()
    await _rules(db, w, roles)

    for name, role_name in _PEOPLE.items():
        factory = AdminUserFactory if role_name is None else UserFactory
        person = factory.build(login=f"{prefix.lower()}_{name}", status="active")
        db.add(person)
        await db.flush()
        if role_name is not None:
            await _join(db, person, w.project, roles[role_name])
        w.users[name] = person
    for name, (works_for, role_name) in _AGENTS.items():
        account = ServiceAccountFactory.build(
            login=f"{prefix.lower()}_{name}",
            status="active",
            is_admin=role_name is None,
            works_for_id=w.user(works_for).id if works_for else None,
        )
        db.add(account)
        await db.flush()
        if role_name is not None:
            await _join(db, account, w.project, roles[role_name])
        w.users[name] = account
        _key, raw = await ApiKeyService().create_key(
            db, account.id, f"{prefix.lower()}-{name}", check_scope_access=False
        )
        w.keys[name] = raw
    await db.commit()
    clear_role_cache(db)

    seed = await IssueService().create(
        db,
        w.project,
        IssueCreate(
            project_key=w.project.key,
            tracker_id=w.tracker.id,
            subject="Seed",
            fixed_version_id=w.first.id,
            estimated_hours=3,
        ),
        w.user("ada"),
    )
    await db.commit()
    w.seed_id, w.seed_key = seed.id, seed.display_key
    return w


async def stored_seed(db: AsyncSession, w: WorkflowWorld) -> Issue:
    """The seed issue as the database holds it now."""
    stmt = select(Issue).where(Issue.id == w.seed_id).execution_options(populate_existing=True)
    issue = await db.scalar(stmt)
    assert issue is not None
    return issue


async def refusals(db: AsyncSession, actor_id: int) -> list[SecurityAuditLog]:
    """The ``on_behalf_of_refused`` audit rows of *actor_id* (a user the test made, so pinned to the test)."""
    await drain()  # rows an MCP tool call held back are written after it answered
    stmt = select(SecurityAuditLog).where(
        SecurityAuditLog.user_id == actor_id, SecurityAuditLog.event_type == "on_behalf_of_refused"
    )
    return list(await db.scalars(stmt))
