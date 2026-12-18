"""Shared set-up of the "on behalf of" tests for issue, comment and wiki writes.

Two private projects, ``home`` and ``away``, with issue tracking and wiki on.
Roles: ``Writer`` (view, add, edit and delete issues, comment, read, edit and
delete wiki pages), ``Reader`` (view issues and wiki only) and ``Own``
(``Writer`` that sees only its own issues).

People:

- ``alex``: ``Writer`` in ``home`` and ``away``;
- ``priya``: ``Writer`` in ``away`` only: cannot reach ``home``;
- ``dana``: ``Reader`` in ``home``: sees, may not write;
- ``omar``: ``Own`` in ``home``: may write, sees only his own issues.

Service accounts, each ``Writer`` in the projects named:

- ``for_alex`` (``home``, ``away``), ``for_priya`` (``home``, ``away``),
  ``for_dana`` (``home``), ``for_omar`` (``home``): each works for that person;
- ``loner`` (``home``, ``away``): works for nobody (autonomous).

``seed`` is an issue of ``home`` and ``abroad`` one of ``away``, both by
``alex``; ``notes`` a wiki page of ``home``.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.audit_hold import drain
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.lookups import IssuePriority, IssueStatus, Tracker
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.models.wiki import WikiPage
from specivo.schemas.issue import IssueCreate
from specivo.services.api_key_service import ApiKeyService
from specivo.services.issue_service import IssueService
from specivo.services.permission_service import clear_role_cache
from specivo.services.wiki_service import WikiService
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory, UserFactory

REFUSED = "on_behalf_of_not_permitted"

_WRITER = [
    "view_issues",
    "add_issues",
    "edit_issues",
    "delete_issues",
    "add_issue_notes",
    "view_wiki",
    "manage_wiki",
    "delete_wiki_pages",
]
_ROLES: dict[str, tuple[list[str], str]] = {
    "Writer": (_WRITER, "default"),
    "Reader": (["view_issues", "view_wiki"], "default"),
    "Own": (_WRITER, "own"),
}
_PEOPLE: dict[str, list[tuple[str, str]]] = {
    "alex": [("home", "Writer"), ("away", "Writer")],
    "priya": [("away", "Writer")],
    "dana": [("home", "Reader")],
    "omar": [("home", "Own")],
}
_AGENTS: dict[str, tuple[str | None, tuple[str, ...]]] = {
    "for_alex": ("alex", ("home", "away")),
    "for_priya": ("priya", ("home", "away")),
    "for_dana": ("dana", ("home",)),
    "for_omar": ("omar", ("home",)),
    "loner": (None, ("home", "away")),
}


@dataclass
class World:
    tracker: Tracker
    status: IssueStatus
    priority: IssuePriority
    projects: dict[str, Project] = field(default_factory=dict)
    users: dict[str, User] = field(default_factory=dict)
    keys: dict[str, str] = field(default_factory=dict)
    seed_id: int = 0
    seed_key: str = ""
    abroad_id: int = 0
    abroad_key: str = ""
    page_id: int = 0
    page_slug: str = ""

    @property
    def home(self) -> Project:
        return self.projects["home"]

    @property
    def away(self) -> Project:
        return self.projects["away"]

    def user(self, name: str) -> User:
        return self.users[name]


async def _join(db: AsyncSession, user: User, project: Project, role: Role) -> None:
    member = Member(user_id=user.id, project_id=project.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.flush()


async def _lookups(db: AsyncSession, prefix: str) -> World:
    status = StatusFactory.build(name=f"{prefix} New", position=1, category="backlog")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name=f"{prefix} Task", default_status_id=status.id)
    priority = PriorityFactory.build(name=f"{prefix} Normal", position=1, is_default=True)
    db.add_all([tracker, priority])
    await db.flush()
    return World(tracker=tracker, status=status, priority=priority)


async def build_world(db: AsyncSession, prefix: str) -> World:
    """The world of the module docstring; *prefix* keeps keys, logins and names unique per module."""
    w = await _lookups(db, prefix)
    for name in ("home", "away"):
        project = ProjectFactory.build(
            key=f"{prefix}{name[0].upper()}", identifier=f"{prefix.lower()}-{name}", is_public=False
        )
        db.add(project)
        await db.flush()
        db.add_all([EnabledModule(project_id=project.id, name=m) for m in ("issue_tracking", "wiki")])
        w.projects[name] = project
    roles: dict[str, Role] = {}
    for role_name, (permissions, visibility) in _ROLES.items():
        roles[role_name] = Role(
            name=f"{prefix} {role_name}", permissions=permissions, builtin=0, issues_visibility=visibility
        )
        db.add(roles[role_name])
    await db.flush()

    for name, memberships in _PEOPLE.items():
        person = UserFactory.build(login=f"{prefix.lower()}_{name}", status="active")
        db.add(person)
        await db.flush()
        for project_name, role_name in memberships:
            await _join(db, person, w.projects[project_name], roles[role_name])
        w.users[name] = person
    for name, (works_for, projects) in _AGENTS.items():
        account = ServiceAccountFactory.build(
            login=f"{prefix.lower()}_{name}",
            status="active",
            works_for_id=w.user(works_for).id if works_for else None,
        )
        db.add(account)
        await db.flush()
        for project_name in projects:
            await _join(db, account, w.projects[project_name], roles["Writer"])
        w.users[name] = account
        _key, raw = await ApiKeyService().create_key(
            db, account.id, f"{prefix.lower()}-{name}", check_scope_access=False
        )
        w.keys[name] = raw
    await db.commit()
    clear_role_cache(db)

    w.seed_id, w.seed_key = await new_issue(db, w, "home", "Seed")
    w.abroad_id, w.abroad_key = await new_issue(db, w, "away", "Abroad")
    page, _content = await WikiService().create_page(db, w.home.id, f"{prefix} Notes", "First text", w.user("alex"))
    w.page_id, w.page_slug = page.id, page.slug
    await db.commit()
    return w


async def new_issue(db: AsyncSession, w: World, project: str, subject: str) -> tuple[int, str]:
    """A new issue of *project* by ``alex``: its id and display key (plain values survive a rollback)."""
    issue = await IssueService().create(
        db,
        w.projects[project],
        IssueCreate(project_key=w.projects[project].key, tracker_id=w.tracker.id, subject=subject),
        w.user("alex"),
    )
    await db.commit()
    return issue.id, issue.display_key


async def stored_issue(db: AsyncSession, issue_id: int) -> Issue | None:
    """The issue as the database holds it now, or None when it is gone."""
    stmt = select(Issue).where(Issue.id == issue_id).execution_options(populate_existing=True)
    return await db.scalar(stmt)


async def stored_page(db: AsyncSession, page_id: int) -> WikiPage:
    stmt = select(WikiPage).where(WikiPage.id == page_id).execution_options(populate_existing=True)
    page = await db.scalar(stmt)
    assert page is not None
    return page


async def issue_count(db: AsyncSession, project: Project) -> int:
    return int(await db.scalar(select(func.count(Issue.id)).where(Issue.project_id == project.id)) or 0)


async def page_count(db: AsyncSession, project: Project) -> int:
    from specivo.models.wiki import Wiki

    stmt = select(func.count(WikiPage.id)).join(Wiki, Wiki.id == WikiPage.wiki_id).where(Wiki.project_id == project.id)
    return int(await db.scalar(stmt) or 0)


async def comment_count(db: AsyncSession, issue_id: int) -> int:
    stmt = select(func.count(Journal.id)).where(Journal.issue_id == issue_id, Journal.notes.is_not(None))
    return int(await db.scalar(stmt) or 0)


async def refusals(db: AsyncSession, actor: User) -> list[SecurityAuditLog]:
    """The ``on_behalf_of_refused`` audit rows of *actor* (a user the test made, so pinned to the test)."""
    await drain()  # rows an MCP tool call held back are written after it answered
    stmt = select(SecurityAuditLog).where(
        SecurityAuditLog.user_id == actor.id, SecurityAuditLog.event_type == "on_behalf_of_refused"
    )
    return list(await db.scalars(stmt))


async def grant(db: AsyncSession, w: World, who: str, project: str, permissions: list[str]) -> None:
    """Give *who* one more role in *project* holding *permissions* (a test's own addition to the world)."""
    name = f"{w.projects[project].key} {who} + {' '.join(sorted(permissions))}"
    role = Role(name=name, permissions=permissions, builtin=0, issues_visibility="default")
    db.add(role)
    await db.flush()
    member = await db.scalar(
        select(Member).where(Member.user_id == w.user(who).id, Member.project_id == w.projects[project].id)
    )
    if member is None:
        member = Member(user_id=w.user(who).id, project_id=w.projects[project].id)
        db.add(member)
        await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.commit()
    clear_role_cache(db)
