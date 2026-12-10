"""A project for the knowledge health tests: readers of every kind, and helpers that set times explicitly.

``build_world`` makes, under a key prefix unique to the calling module:

- project ``<P>`` (issues and wiki), ``<P>B`` (another readable project) and
  ``<P>H`` (hidden: only ``manager`` belongs to it);
- statuses ``<P> New`` (backlog), ``<P> Resolved`` (done), ``<P> Closed``
  (closed); trackers ``Feature`` and ``Bug`` (as the default setting names
  them) and ``<P> Task``;
- roles and people: ``editor`` (view issues and wiki, edit issues, manage
  wiki, manage decisions), ``viewer`` (view issues and wiki only),
  ``wiki_reader`` (view wiki only), ``manager`` (``*``, also in ``<P>H``),
  ``scoped`` (editor in ``<P>`` and ``<P>B`` with a key limited to ``<P>B``),
  ``admin``; an API key each (``world.keys``);
- the wiki's home page.

Nothing here relies on the clock: every helper takes the time it records, and
the tests run the report at :data:`NOW`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.lookups import IssueStatus, Tracker
from specivo.models.project import EnabledModule, Project
from specivo.models.user import User
from specivo.models.wiki import Wiki, WikiContent, WikiPage
from specivo.schemas.issue import IssueUpdate
from specivo.services.api_key_service import ApiKeyService
from specivo.services.entity_link_service import EntityLinkService
from specivo.services.issue_service import IssueService
from specivo.services.permission_service import clear_role_cache
from specivo.services.typed_link_service import add_typed_link
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, UserFactory
from tests.integration.meeting_world import _role, join

#: When the tests run the report.
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
MODULES = ("issue_tracking", "wiki")
EDITOR = ["view_issues", "view_wiki", "edit_issues", "manage_wiki", "manage_decisions", "view_private_notes"]


def at(text: str) -> datetime:
    """``2026-11-10`` or ``2026-11-10T09:30:00``, in UTC."""
    value = datetime.fromisoformat(text)
    return value if value.tzinfo else value.replace(tzinfo=UTC)


@dataclass
class World:
    prefix: str
    project: Project
    other: Project
    hidden: Project
    users: dict[str, User]
    keys: dict[str, str]
    statuses: dict[str, IssueStatus]
    trackers: dict[str, Tracker]
    priority_id: int
    wikis: dict[int, Wiki] = field(default_factory=dict)
    home: WikiPage | None = None
    issues: dict[str, Issue] = field(default_factory=dict)

    def user(self, name: str) -> User:
        return self.users[name]

    @property
    def base(self) -> str:
        return f"/api/v1/projects/{self.project.key}/knowledge-report/"

    def ref(self, issue: Issue) -> str:
        return f"{issue.project_key}-{issue.sequence_number}"

    def page_ref(self, page: WikiPage, project: Project | None = None) -> str:
        return f"wiki:{(project or self.project).key}/{page.slug}"


async def build_world(db: AsyncSession, prefix: str) -> World:
    low = prefix.lower()
    project = ProjectFactory.build(key=prefix, identifier=low, name=f"{prefix} project")
    other = ProjectFactory.build(key=f"{prefix}B", identifier=f"{low}-b", name=f"{prefix} other")
    hidden = ProjectFactory.build(key=f"{prefix}H", identifier=f"{low}-h", name=f"{prefix} hidden")
    db.add_all([project, other, hidden])
    await db.flush()
    db.add_all([EnabledModule(project_id=p.id, name=m) for p in (project, other, hidden) for m in MODULES])
    statuses = {
        "new": StatusFactory.build(name=f"{prefix} New", position=1, category="backlog"),
        "resolved": StatusFactory.build(name=f"{prefix} Resolved", position=2, category="done"),
        "closed": StatusFactory.build(name=f"{prefix} Closed", position=3, category="closed"),
    }
    db.add_all(statuses.values())
    await db.flush()
    trackers = {
        name: TrackerFactory.build(name=label, default_status_id=statuses["new"].id)
        for name, label in (("feature", "Feature"), ("bug", "Bug"), ("task", f"{prefix} Task"))
    }
    priority = PriorityFactory.build(name=f"{prefix} Normal", position=1, is_default=True)
    db.add_all([*trackers.values(), priority])
    await db.flush()

    roles = {
        "editor": await _role(db, f"{prefix} Editor", EDITOR),
        "viewer": await _role(db, f"{prefix} Viewer", ["view_issues", "view_wiki"]),
        "wiki_reader": await _role(db, f"{prefix} Wiki reader", ["view_wiki"]),
        "manager": await _role(db, f"{prefix} Manager", ["*"]),
    }
    users: dict[str, User] = {
        name: UserFactory.build(login=f"{low}_{name}", display_name=f"{prefix} {name}", status="active")
        for name in ("editor", "viewer", "wiki_reader", "manager", "scoped")
    }
    users["admin"] = AdminUserFactory.build(login=f"{low}_admin", display_name=f"{prefix} admin", status="active")
    db.add_all(users.values())
    await db.flush()
    for name in ("editor", "viewer", "wiki_reader", "manager"):
        await join(db, users[name], project, roles[name])
    await join(db, users["scoped"], project, roles["editor"])
    await join(db, users["scoped"], other, roles["editor"])
    await join(db, users["viewer"], other, roles["viewer"])
    await join(db, users["manager"], other, roles["manager"])
    await join(db, users["manager"], hidden, roles["manager"])

    world = World(prefix, project, other, hidden, users, {}, statuses, trackers, priority.id)
    for p in (project, other, hidden):
        wiki = Wiki(project_id=p.id)
        db.add(wiki)
        await db.flush()
        world.wikis[p.id] = wiki
    world.home = await add_page(db, world, "Home", "Welcome.", edited=at("2026-01-05"), slug="home")

    service = ApiKeyService()
    for name, user in users.items():
        scopes = {"projects": [other.id]} if name == "scoped" else None
        _key, raw = await service.create_key(db, user.id, f"{low}-{name}", scopes=scopes, check_scope_access=False)
        world.keys[name] = raw
    await db.commit()
    clear_role_cache(db)
    return world


async def add_issue(
    db: AsyncSession,
    world: World,
    subject: str,
    *,
    tracker: str = "feature",
    status: str = "new",
    project: Project | None = None,
    created: datetime | None = None,
    **fields: object,
) -> Issue:
    """An issue numbered next in its project (the world's project by default)."""
    target = project or world.project
    target.issue_sequence = (target.issue_sequence or 0) + 1
    issue = IssueFactory.build(
        project_id=target.id,
        project_key=target.key,
        sequence_number=target.issue_sequence,
        tracker_id=world.trackers[tracker].id,
        status_id=world.statuses[status].id,
        priority_id=world.priority_id,
        author_id=world.user("manager").id,
        subject=subject,
        **fields,
    )
    db.add(issue)
    await db.flush()
    issue.root_id = issue.id
    if created is not None:
        await db.execute(update(Issue).where(Issue.id == issue.id).values(created_at=created))
    await db.flush()
    return issue


async def add_page(
    db: AsyncSession,
    world: World,
    title: str,
    text: str = "Notes.",
    *,
    edited: datetime,
    project: Project | None = None,
    parent: WikiPage | None = None,
    slug: str | None = None,
) -> WikiPage:
    """A page with one version written at *edited*, its text links stored."""
    wiki = world.wikis[(project or world.project).id]
    page = WikiPage(
        wiki_id=wiki.id,
        title=title,
        slug=slug or title.lower().replace(" ", "-"),
        parent_id=parent.id if parent else None,
        created_at=edited,
    )
    db.add(page)
    await db.flush()
    db.add(WikiContent(page_id=page.id, author_id=world.user("manager").id, text=text, version=1, created_at=edited))
    await db.flush()
    await EntityLinkService().rebuild_source(db, "wiki_page", page.id)
    return page


async def edit_page(db: AsyncSession, world: World, page: WikiPage, text: str, *, edited: datetime) -> None:
    """A new version of *page* written at *edited*, through ``WikiService.update_page``, its links stored."""
    from specivo.services.wiki_service import WikiService

    await db.refresh(page)
    _page, content = await WikiService().update_page(db, page.id, text, world.user("admin"), page.lock_version)
    await db.execute(update(WikiContent).where(WikiContent.id == content.id).values(created_at=edited))
    await db.flush()
    await EntityLinkService().rebuild_source(db, "wiki_page", page.id)


async def change_issue(db: AsyncSession, world: World, issue: Issue, *, when: datetime, **fields: object) -> None:
    """Change *issue* through ``IssueService`` (as the admin) and date the history entry *when*."""
    await db.refresh(issue)
    data = IssueUpdate(lock_version=issue.lock_version, **fields)  # type: ignore[arg-type]
    _issue, journal = await IssueService().update_with_journal(db, issue, data, world.user("admin"))
    assert journal is not None, "the change made no history entry"
    await db.execute(update(Journal).where(Journal.id == journal.id).values(created_at=when))
    await db.flush()
    if "description" in fields:
        await EntityLinkService().rebuild_source(db, "issue", issue.id)


async def finish(db: AsyncSession, world: World, issue: Issue, *, when: datetime, status: str = "closed") -> None:
    """Move *issue* to a done or closed status at *when*."""
    await change_issue(db, world, issue, when=when, status_id=world.statuses[status].id)


async def link(
    db: AsyncSession, world: World, source: Issue | WikiPage, target: Issue | WikiPage, link_type: str
) -> None:
    """A typed link from *source* to *target*, added by the admin."""

    def item(node: Issue | WikiPage) -> tuple[str, int]:
        return ("issue", node.id) if isinstance(node, Issue) else ("wiki_page", node.id)

    await add_typed_link(db, world.user("admin"), item(source), item(target), link_type)
    await db.flush()


def days_before(days: float) -> datetime:
    return NOW - timedelta(days=days)
