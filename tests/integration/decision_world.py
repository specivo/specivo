"""A project with decisions' sources and every kind of reader, shared by the decision log tests.

``build_world`` makes, under a key prefix unique to the calling module:

- project ``<P>`` (issues and wiki), project ``<P>B`` and project ``<P>H``
  (hidden: no member of the world belongs to it but ``manager``);
- roles: Recorder (view issues and wiki, manage decisions), Reader (view
  issues), Wiki reader (view wiki), Manager (``*``);
- people: ``recorder``, ``reader``, ``wiki_reader``, ``manager`` (also in
  ``<P>H``), ``outsider`` (no membership), ``admin``, ``scoped`` (Recorder in
  ``<P>`` and ``<P>B``, with a key limited to ``<P>B``);
- agents (service accounts with Recorder in ``<P>``): ``agent_for_recorder``
  works for ``recorder``, ``agent_for_reader`` for ``reader`` (who may not
  manage decisions), ``loner`` for nobody;
- an API key per person (``world.keys[name]``);
- in ``<P>``: issue ``open`` (public), issue ``secret`` (private, by
  ``manager``), page ``wiki:<P>/design-notes``; on ``open`` a public comment
  (``#1``, by ``recorder``) and a private one (``#2``, by ``manager``).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.project import EnabledModule, Project
from specivo.models.user import User
from specivo.models.wiki import Wiki, WikiContent, WikiPage
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, ServiceAccountFactory, UserFactory
from tests.integration.meeting_world import _role, join

MODULES = ("issue_tracking", "wiki")
RECORDER = ["view_issues", "view_wiki", "manage_decisions"]
PAGE_SLUG = "design-notes"


@dataclass
class World:
    prefix: str
    project: Project
    other: Project
    hidden: Project
    users: dict[str, User]
    keys: dict[str, str]
    issues: dict[str, Issue] = field(default_factory=dict)
    page: WikiPage | None = None
    refs: dict[str, str] = field(default_factory=dict)

    def user(self, name: str) -> User:
        return self.users[name]

    @property
    def base(self) -> str:
        return f"/api/v1/projects/{self.project.key}/decisions/"

    def ref(self, issue: str) -> str:
        """The display key of a world issue (read from what was built, so it needs no database)."""
        return self.refs[issue]

    @property
    def page_ref(self) -> str:
        return f"wiki:{self.prefix}/{PAGE_SLUG}"


async def _issue(db: AsyncSession, project: Project, seq: int, author: User, ids: tuple[int, int, int], **kw) -> Issue:
    tracker_id, status_id, priority_id = ids
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        sequence_number=seq,
        tracker_id=tracker_id,
        status_id=status_id,
        priority_id=priority_id,
        author_id=author.id,
        **kw,
    )
    db.add(issue)
    await db.flush()
    issue.root_id = issue.id
    return issue


async def build_world(db: AsyncSession, prefix: str) -> World:
    low = prefix.lower()
    project = ProjectFactory.build(key=prefix, identifier=low, name=f"{prefix} project")
    other = ProjectFactory.build(key=f"{prefix}B", identifier=f"{low}-b", name=f"{prefix} other")
    hidden = ProjectFactory.build(key=f"{prefix}H", identifier=f"{low}-h", name=f"{prefix} hidden")
    db.add_all([project, other, hidden])
    await db.flush()
    db.add_all([EnabledModule(project_id=p.id, name=m) for p in (project, other, hidden) for m in MODULES])
    status = StatusFactory.build(name=f"{prefix} New", position=1, category="backlog")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name=f"{prefix} Task", default_status_id=status.id)
    priority = PriorityFactory.build(name=f"{prefix} Normal", position=1, is_default=True)
    db.add_all([tracker, priority])
    await db.flush()

    roles = {
        "recorder": await _role(db, f"{prefix} Recorder", RECORDER),
        "reader": await _role(db, f"{prefix} Reader", ["view_issues"]),
        "wiki_reader": await _role(db, f"{prefix} Wiki reader", ["view_wiki"]),
        "manager": await _role(db, f"{prefix} Manager", ["*"]),
    }
    users: dict[str, User] = {}
    for name in ("recorder", "reader", "wiki_reader", "manager", "outsider", "scoped"):
        users[name] = UserFactory.build(login=f"{low}_{name}", display_name=f"{prefix} {name}", status="active")
    users["admin"] = AdminUserFactory.build(login=f"{low}_admin", display_name=f"{prefix} admin", status="active")
    db.add_all(users.values())
    await db.flush()
    for name, works_for in (("agent_for_recorder", "recorder"), ("agent_for_reader", "reader"), ("loner", None)):
        users[name] = ServiceAccountFactory.build(
            login=f"{low}_{name}",
            display_name=f"{prefix} {name}",
            status="active",
            works_for_id=users[works_for].id if works_for else None,
        )
        db.add(users[name])
    await db.flush()
    for name, role in (
        ("recorder", "recorder"),
        ("reader", "reader"),
        ("wiki_reader", "wiki_reader"),
        ("manager", "manager"),
        ("scoped", "recorder"),
        ("agent_for_recorder", "recorder"),
        ("agent_for_reader", "recorder"),
        ("loner", "recorder"),
    ):
        await join(db, users[name], project, roles[role])
    await join(db, users["scoped"], other, roles["recorder"])
    await join(db, users["manager"], hidden, roles["manager"])

    ids = (tracker.id, status.id, priority.id)
    world = World(prefix, project, other, hidden, users, {})
    world.issues["open"] = await _issue(db, project, 1, users["manager"], ids, subject="Pick the database")
    world.issues["secret"] = await _issue(
        db, project, 2, users["manager"], ids, subject="Secret vendor terms", is_private=True
    )
    world.issues["other"] = await _issue(db, other, 1, users["scoped"], ids, subject="Other project issue")
    world.issues["hidden"] = await _issue(db, hidden, 1, users["manager"], ids, subject="Hidden project issue")
    world.refs = {"open": f"{prefix}-1", "secret": f"{prefix}-2", "other": f"{prefix}B-1", "hidden": f"{prefix}H-1"}
    project.issue_sequence = 2
    other.issue_sequence = 1
    hidden.issue_sequence = 1
    wiki = Wiki(project_id=project.id)
    db.add(wiki)
    await db.flush()
    world.page = WikiPage(wiki_id=wiki.id, title="Design notes", slug=PAGE_SLUG)
    db.add(world.page)
    await db.flush()
    db.add(WikiContent(page_id=world.page.id, author_id=users["manager"].id, text="Notes on the design.", version=1))
    open_id = world.issues["open"].id
    db.add_all(
        [
            Journal(
                issue_id=open_id, project_id=project.id, user_id=users["recorder"].id, notes="We agree", sequence=1
            ),
            Journal(
                issue_id=open_id,
                project_id=project.id,
                user_id=users["manager"].id,
                notes="Vendor price is confidential",
                is_private=True,
                sequence=2,
            ),
        ]
    )
    await db.flush()

    service = ApiKeyService()
    for name, user in users.items():
        scopes = {"projects": [other.id]} if name == "scoped" else None
        _key, raw = await service.create_key(db, user.id, f"{low}-{name}", scopes=scopes, check_scope_access=False)
        world.keys[name] = raw
    await db.commit()
    clear_role_cache(db)
    return world


async def call(
    client: AsyncClient, world: World, who: str | None, method: str, path: str, **kwargs: object
) -> Response:
    """One request as *who* (an API key), or without credentials when *who* is None."""
    headers = {} if who is None else {"Authorization": f"Bearer {world.keys[who]}"}
    return await client.request(method, path, headers=headers, **kwargs)  # type: ignore[arg-type]


async def record(client: AsyncClient, world: World, who: str = "recorder", **fields: object) -> dict:
    """Record a decision through REST as *who*; its JSON."""
    body = {"title": "Use PostgreSQL", "statement": "We keep one shared database server.", **fields}
    resp = await call(client, world, who, "POST", world.base, json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()
