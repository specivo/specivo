"""Shared set-up of the "on behalf of" tests for AI usage entry edits, exclusions and inclusions.

One private project, ``home``. Roles (every one with ``view_issues``):
``Manager`` (view everyone's AI usage, log it, manage everyone's entries),
``Logger`` (view and log one's own usage), ``Viewer`` (view everyone's usage,
no ``log_ai_usage``), ``Blind`` (``Manager`` that sees only its own issues)
and ``OwnUsage`` (``Manager`` whose AI usage visibility is ``own``).

People:

- ``mia``: ``Manager``: may change anybody's entry;
- ``leo``: ``Logger``: may change only his own;
- ``vic``: ``Viewer``: may not log or change usage;
- ``oli``: ``Blind``: holds every permission, cannot see ``seed``;
- ``pat``: no membership: cannot reach ``home``;
- ``ina``: ``Manager``, deactivated by the test that needs it;
- ``sue``: ``OwnUsage``: may change anybody's entry but reads only her own;
- ``ada``: an administrator with no membership.

Service accounts, each ``Manager`` in ``home`` (so the agent itself passes
``can_edit`` on any entry of the project): ``for_<person>`` works for that
person, ``for_leo2`` is Leo's second agent, ``root_for_vic`` an administrator
account working for Vic, ``root_for_ada`` an administrator account working
for Ada, ``loner`` works for nobody (autonomous). ``mia`` and ``leo`` have
keys of their own too (``person_keys``), for the MCP tests of people.

``seed`` is an issue of ``home`` by ``mia``. A second private project,
``away``, holds every agent as ``Manager`` and ``leo`` as ``Logger``: the
target of the move tests.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.schemas.issue import IssueCreate
from specivo.services.api_key_service import ApiKeyService
from specivo.services.issue_service import IssueService
from specivo.services.permission_service import clear_role_cache
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory, UserFactory

REFUSED = "on_behalf_of_not_permitted"
INACTIVE = "on_behalf_of_inactive"
COMMENT = "Original note"

_MANAGER = ["view_issues", "view_ai_usage", "log_ai_usage", "manage_ai_usage"]
#: Each role: its permissions, its issue visibility and its AI usage visibility.
_ROLES: dict[str, tuple[list[str], str, str]] = {
    "Manager": (_MANAGER, "default", "all"),
    "Logger": (["view_issues", "view_ai_usage", "log_ai_usage"], "default", "own"),
    "Viewer": (["view_issues", "view_ai_usage"], "default", "all"),
    "Blind": (_MANAGER, "own", "all"),
    "OwnUsage": (_MANAGER, "default", "own"),
}
_PEOPLE: dict[str, str | None] = {
    "mia": "Manager",
    "leo": "Logger",
    "vic": "Viewer",
    "oli": "Blind",
    "pat": None,
    "ina": "Manager",
    "sue": "OwnUsage",
    "ada": None,
}
_ADMINS = frozenset({"ada", "root_for_vic", "root_for_ada"})
#: Each agent and the person it works for (None: autonomous).
_AGENTS: dict[str, str | None] = {
    **{f"for_{name}": name for name in _PEOPLE},
    "for_leo2": "leo",
    "root_for_vic": "vic",
    "root_for_ada": "ada",
    "loner": None,
}


@dataclass
class World:
    project: Project
    away: Project
    users: dict[str, User] = field(default_factory=dict)
    keys: dict[str, str] = field(default_factory=dict)
    person_keys: dict[str, str] = field(default_factory=dict)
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


async def build_world(db: AsyncSession, prefix: str) -> World:
    """The world of the module docstring; *prefix* keeps keys, logins and names unique per module."""
    status = StatusFactory.build(name=f"{prefix} New", position=1, category="backlog")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name=f"{prefix} Task", default_status_id=status.id)
    priority = PriorityFactory.build(name=f"{prefix} Normal", position=1, is_default=True)
    project = ProjectFactory.build(key=f"{prefix}H", identifier=f"{prefix.lower()}-home", is_public=False)
    away = ProjectFactory.build(key=f"{prefix}A", identifier=f"{prefix.lower()}-away", is_public=False)
    db.add_all([tracker, priority, project, away])
    await db.flush()
    # Issue tracking on, as in every project ProjectService creates: the person's issue reads follow it.
    db.add_all([EnabledModule(project_id=p.id, name="issue_tracking") for p in (project, away)])
    roles = {
        name: Role(
            name=f"{prefix} {name}",
            permissions=perms,
            builtin=0,
            issues_visibility=issues,
            ai_usage_visibility=usage,
        )
        for name, (perms, issues, usage) in _ROLES.items()
    }
    db.add_all(roles.values())
    await db.flush()
    w = World(project=project, away=away)

    for name, role_name in _PEOPLE.items():
        person = UserFactory.build(login=f"{prefix.lower()}_{name}", status="active", is_admin=name in _ADMINS)
        db.add(person)
        await db.flush()
        if role_name is not None:
            await _join(db, person, project, roles[role_name])
        w.users[name] = person
    for name, works_for in _AGENTS.items():
        account = ServiceAccountFactory.build(
            login=f"{prefix.lower()}_{name}",
            status="active",
            is_admin=name in _ADMINS,
            works_for_id=w.user(works_for).id if works_for else None,
        )
        db.add(account)
        await db.flush()
        await _join(db, account, project, roles["Manager"])
        await _join(db, account, away, roles["Manager"])
        w.users[name] = account
        _key, raw = await ApiKeyService().create_key(
            db, account.id, f"{prefix.lower()}-{name}", check_scope_access=False
        )
        w.keys[name] = raw
    await _join(db, w.user("leo"), away, roles["Logger"])
    for name in ("mia", "leo"):
        _key, raw = await ApiKeyService().create_key(
            db, w.user(name).id, f"{prefix.lower()}-{name}", check_scope_access=False
        )
        w.person_keys[name] = raw
    await db.commit()
    clear_role_cache(db)

    issue = await IssueService().create(
        db, project, IssueCreate(project_key=project.key, tracker_id=tracker.id, subject="Seed"), w.user("mia")
    )
    await db.commit()
    w.seed_id, w.seed_key = issue.id, issue.display_key
    return w


async def new_entry(db: AsyncSession, w: World, owner: str, *, on_issue: bool = True, assigned: bool = True) -> int:
    """A new manual entry in *owner*'s name on ``seed`` (on the project only without *on_issue*,
    unassigned without *assigned*): its id."""
    entry = AiUsageEntry(
        project_id=w.project.id if assigned else None,
        issue_id=w.seed_id if assigned and on_issue else None,
        user_id=w.user(owner).id,
        reporter_user_id=w.user(owner).id,
        source="manual",
        tool_slug="claude-code",
        model="lab-model-1",
        usage_date=date(2026, 3, 10),
        priced_at=datetime(2026, 3, 10, tzinfo=UTC),
        input=1000,
        output=100,
        comments=COMMENT,
    )
    db.add(entry)
    await db.commit()
    return entry.id


async def stored_entry(db: AsyncSession, entry_id: int) -> AiUsageEntry | None:
    """The entry as the database holds it now, or None when it is gone."""
    stmt = select(AiUsageEntry).where(AiUsageEntry.id == entry_id).execution_options(populate_existing=True)
    return await db.scalar(stmt)


async def grant(db: AsyncSession, w: World, who: str, project: Project, permissions: list[str]) -> None:
    """Give *who* one more role in *project* holding *permissions* (a test's own addition to the world)."""
    role = Role(
        name=f"{project.key} {who} + {' '.join(sorted(permissions))}",
        permissions=permissions,
        builtin=0,
        issues_visibility="default",
    )
    db.add(role)
    await db.flush()
    member = await db.scalar(select(Member).where(Member.user_id == w.user(who).id, Member.project_id == project.id))
    if member is None:
        member = Member(user_id=w.user(who).id, project_id=project.id)
        db.add(member)
        await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.commit()
    clear_role_cache(db)
