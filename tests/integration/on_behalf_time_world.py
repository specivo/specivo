"""Shared set-up of the "on behalf of" tests for time entry and timer writes.

One private project, ``home``, with issue and time tracking on. Roles:
``Manager`` (view issues and time, log time, manage everyone's entries),
``Logger`` (log time, edit only one's own entries), ``Viewer`` (view issues
and time, no ``log_time``), ``Blind`` (``Manager`` that sees only its own
issues), ``OwnTime`` (``Manager`` that reads only its own time entries) and
``Unseen`` (``Manager`` without ``view_time_entries``).

People:

- ``mia``: ``Manager``: may edit anybody's entry;
- ``leo``: ``Logger``: may edit only his own;
- ``vic``: ``Viewer``: may not log or edit time;
- ``oli``: ``Blind``: holds every permission, cannot see ``seed``;
- ``pat``: no membership: cannot reach ``home``;
- ``ina``: ``Manager``, deactivated by the test that needs it;
- ``sue``: ``OwnTime``: may edit anybody's entry but reads only her own;
- ``nov``: ``Unseen``: may edit anybody's entry but reads none;
- ``ada``: an administrator with no membership.

Service accounts, each ``Manager`` in ``home`` (so the agent itself passes
``can_edit`` on any entry): ``for_<person>`` works for that person,
``for_leo2`` is Leo's second agent, ``root_for_vic`` an administrator account
working for Vic, ``loner`` works for nobody (autonomous).

``seed`` and ``other`` are issues of ``home`` by ``mia``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.time_entry import ActiveTimer, TimeEntry
from specivo.models.user import User
from specivo.schemas.issue import IssueCreate
from specivo.services.api_key_service import ApiKeyService
from specivo.services.issue_service import IssueService
from specivo.services.permission_service import clear_role_cache
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.time_entry import TimeEntryActivityFactory, TimeEntryFactory
from tests.factories.user import ServiceAccountFactory, UserFactory

REFUSED = "on_behalf_of_not_permitted"
INACTIVE = "on_behalf_of_inactive"

_VIEW = ["view_issues", "view_time_entries"]
_MANAGER = [*_VIEW, "log_time", "manage_time_entries"]
_ROLES: dict[str, tuple[list[str], str]] = {
    "Manager": (_MANAGER, "default"),
    "Logger": ([*_VIEW, "log_time"], "default"),
    "Viewer": (_VIEW, "default"),
    "Blind": (_MANAGER, "own"),
    "OwnTime": (_MANAGER, "default"),
    "Unseen": (["view_issues", "log_time", "manage_time_entries"], "default"),
}
_TIME_VISIBILITY = {"OwnTime": "own"}
_PEOPLE: dict[str, str | None] = {
    "mia": "Manager",
    "leo": "Logger",
    "vic": "Viewer",
    "oli": "Blind",
    "pat": None,
    "ina": "Manager",
    "sue": "OwnTime",
    "nov": "Unseen",
    "ada": None,
}
_ADMINS = frozenset({"ada", "root_for_vic"})
#: Each agent and the person it works for (None: autonomous).
_AGENTS: dict[str, str | None] = {
    **{f"for_{name}": name for name in _PEOPLE},
    "for_leo2": "leo",
    "root_for_vic": "vic",
    "loner": None,
}


@dataclass
class World:
    project: Project
    activity_id: int
    users: dict[str, User] = field(default_factory=dict)
    keys: dict[str, str] = field(default_factory=dict)
    seed_id: int = 0
    seed_key: str = ""
    other_id: int = 0
    other_key: str = ""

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
    activity = TimeEntryActivityFactory.build(name=f"{prefix} Work")
    project = ProjectFactory.build(key=f"{prefix}H", identifier=f"{prefix.lower()}-home", is_public=False)
    db.add_all([tracker, priority, activity, project])
    await db.flush()
    db.add_all([EnabledModule(project_id=project.id, name=m) for m in ("issue_tracking", "time_tracking")])
    roles = {
        name: Role(
            name=f"{prefix} {name}",
            permissions=perms,
            builtin=0,
            issues_visibility=visibility,
            time_entries_visibility=_TIME_VISIBILITY.get(name, "all"),
        )
        for name, (perms, visibility) in _ROLES.items()
    }
    db.add_all(roles.values())
    await db.flush()
    w = World(project=project, activity_id=activity.id)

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
        w.users[name] = account
        _key, raw = await ApiKeyService().create_key(
            db, account.id, f"{prefix.lower()}-{name}", check_scope_access=False
        )
        w.keys[name] = raw
    await db.commit()
    clear_role_cache(db)

    issues = IssueService()
    for attr, subject in (("seed", "Seed"), ("other", "Other")):
        issue = await issues.create(
            db, project, IssueCreate(project_key=project.key, tracker_id=tracker.id, subject=subject), w.user("mia")
        )
        await db.commit()
        setattr(w, f"{attr}_id", issue.id)
        setattr(w, f"{attr}_key", issue.display_key)
    return w


async def new_entry(db: AsyncSession, w: World, owner: str, hours: str = "1.00", *, on_issue: bool = True) -> int:
    """A new entry of *owner* on ``seed`` (on the project only without *on_issue*): its id.

    An agent's entry is stamped for the person it works for, as its key's writes are.
    """
    user = w.user(owner)
    entry = TimeEntryFactory.build(
        project_id=w.project.id,
        issue_id=w.seed_id if on_issue else None,
        user_id=user.id,
        activity_id=w.activity_id,
        hours=Decimal(hours),
        on_behalf_of_id=user.works_for_id if user.is_service_account else None,
    )
    db.add(entry)
    await db.commit()
    return entry.id


async def stored_entry(db: AsyncSession, entry_id: int) -> TimeEntry | None:
    """The entry as the database holds it now, or None when it is gone."""
    stmt = select(TimeEntry).where(TimeEntry.id == entry_id).execution_options(populate_existing=True)
    return await db.scalar(stmt)


async def entries_of(db: AsyncSession, user: User) -> list[TimeEntry]:
    return list(await db.scalars(select(TimeEntry).where(TimeEntry.user_id == user.id)))


async def timer_of(db: AsyncSession, user: User) -> ActiveTimer | None:
    return await db.scalar(select(ActiveTimer).where(ActiveTimer.user_id == user.id))
