"""A project with meetings and every kind of reader, shared by the meetings tests.

``build_world`` makes, under a key prefix unique to the calling module:

- project ``<P>`` (meetings, issues, wiki) and project ``<P>B``;
- roles: Viewer (view issues and meetings), Editor (view and edit issues,
  wiki, view and manage meetings), Deleter (Editor plus delete meetings),
  Manager (``*``), Issues only (``view_issues``);
- people: ``author`` (Editor), ``participant`` and ``member`` (Viewer),
  ``manager`` (Manager), ``admin`` (no membership), ``issues_only``,
  ``outsider`` (no membership), ``scoped`` (Editor in both projects, with a
  key limited to ``<P>B``), ``deleter``;
- ``agent``: a service account with Editor in ``<P>``, working for
  ``member``; ``agent_for_author``: one working for ``author``;
  ``agent_for_deleter``: one with Deleter working for ``deleter``;
  ``meeting_only`` (views issues and the wiki, manages meetings, edits
  neither) and ``agent_for_meeting_only`` (Editor) working for them;
- an API key per person (``world.keys[login]``).

Meetings are created by the tests through REST, so numbering, participants
and events run as in production.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, ServiceAccountFactory, UserFactory

MODULES = ("issue_tracking", "wiki", "meetings")
VIEWER = ["view_issues", "view_meetings"]
EDITOR = ["view_issues", "edit_issues", "view_wiki", "manage_wiki", "view_meetings", "manage_meetings"]


@dataclass
class World:
    prefix: str
    project: Project
    other: Project
    users: dict[str, User]
    keys: dict[str, str]
    tracker_id: int
    status_id: int
    priority_id: int
    issues: dict[str, Issue] = field(default_factory=dict)

    def user(self, name: str) -> User:
        return self.users[name]

    @property
    def base(self) -> str:
        return f"/api/v1/projects/{self.project.key}/meetings/"


async def _role(db: AsyncSession, name: str, permissions: list[str]) -> Role:
    role = Role(name=name, permissions=permissions, builtin=0, issues_visibility="default")
    db.add(role)
    await db.flush()
    return role


async def join(db: AsyncSession, user: User, project: Project, role: Role) -> Member:
    member = Member(user_id=user.id, project_id=project.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.flush()
    return member


async def build_world(db: AsyncSession, prefix: str) -> World:
    project = ProjectFactory.build(key=prefix, identifier=prefix.lower(), name=f"{prefix} project")
    other = ProjectFactory.build(key=f"{prefix}B", identifier=f"{prefix.lower()}-b", name=f"{prefix} other")
    db.add_all([project, other])
    await db.flush()
    db.add_all([EnabledModule(project_id=p.id, name=m) for p in (project, other) for m in MODULES])
    status = StatusFactory.build(name=f"{prefix} New", position=1, category="backlog")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name=f"{prefix} Task", default_status_id=status.id)
    priority = PriorityFactory.build(name=f"{prefix} Normal", position=1, is_default=True)
    db.add_all([tracker, priority])
    await db.flush()

    roles = {
        "viewer": await _role(db, f"{prefix} Viewer", VIEWER),
        "editor": await _role(db, f"{prefix} Editor", EDITOR),
        "deleter": await _role(db, f"{prefix} Deleter", [*EDITOR, "delete_meetings"]),
        "manager": await _role(db, f"{prefix} Manager", ["*"]),
        "issues_only": await _role(db, f"{prefix} Issues only", ["view_issues"]),
        "meeting_only": await _role(
            db, f"{prefix} Meeting only", ["view_issues", "view_wiki", "view_meetings", "manage_meetings"]
        ),
    }
    low = prefix.lower()
    users: dict[str, User] = {}
    for name in (
        "author",
        "participant",
        "member",
        "manager",
        "issues_only",
        "outsider",
        "scoped",
        "deleter",
        "meeting_only",
    ):
        users[name] = UserFactory.build(login=f"{low}_{name}", display_name=f"{prefix} {name}", status="active")
    users["admin"] = AdminUserFactory.build(login=f"{low}_admin", display_name=f"{prefix} admin", status="active")
    db.add_all(users.values())
    await db.flush()
    users["agent"] = ServiceAccountFactory.build(
        login=f"{low}_agent", display_name=f"{prefix} agent", status="active", works_for_id=users["member"].id
    )
    users["agent_for_author"] = ServiceAccountFactory.build(
        login=f"{low}_agent_author",
        display_name=f"{prefix} agent for author",
        status="active",
        works_for_id=users["author"].id,
    )
    users["agent_for_deleter"] = ServiceAccountFactory.build(
        login=f"{low}_agent_deleter",
        display_name=f"{prefix} agent for deleter",
        status="active",
        works_for_id=users["deleter"].id,
    )
    users["agent_for_meeting_only"] = ServiceAccountFactory.build(
        login=f"{low}_agent_meeting_only",
        display_name=f"{prefix} agent for meeting only",
        status="active",
        works_for_id=users["meeting_only"].id,
    )
    db.add_all([users["agent"], users["agent_for_author"], users["agent_for_deleter"], users["agent_for_meeting_only"]])
    await db.flush()

    for name, role in (
        ("author", "editor"),
        ("participant", "viewer"),
        ("member", "viewer"),
        ("manager", "manager"),
        ("issues_only", "issues_only"),
        ("scoped", "editor"),
        ("deleter", "deleter"),
        ("agent", "editor"),
        ("agent_for_author", "editor"),
        ("agent_for_deleter", "deleter"),
        ("meeting_only", "meeting_only"),
        ("agent_for_meeting_only", "editor"),
    ):
        await join(db, users[name], project, roles[role])
    await join(db, users["scoped"], other, roles["editor"])

    service = ApiKeyService()
    keys: dict[str, str] = {}
    for name, user in users.items():
        scopes = {"projects": [other.id]} if name == "scoped" else None
        _key, raw = await service.create_key(db, user.id, f"{low}-{name}", scopes=scopes, check_scope_access=False)
        keys[name] = raw
    await db.commit()
    clear_role_cache(db)
    return World(prefix, project, other, users, keys, tracker.id, status.id, priority.id)


async def add_issue(db: AsyncSession, world: World, name: str, *, private_by: str | None = None) -> Issue:
    seq = len(world.issues) + 1
    issue = IssueFactory.build(
        project_id=world.project.id,
        project_key=world.project.key,
        sequence_number=seq,
        tracker_id=world.tracker_id,
        status_id=world.status_id,
        priority_id=world.priority_id,
        author_id=world.users[private_by or "manager"].id,
        subject=f"{name} subject",
        is_private=private_by is not None,
    )
    db.add(issue)
    await db.flush()
    issue.root_id = issue.id
    world.project.issue_sequence = seq
    await db.commit()
    world.issues[name] = issue
    return issue


async def call(
    client: AsyncClient, world: World, who: str | None, method: str, path: str, **kwargs: object
) -> Response:
    """One request as *who* (an API key), or without credentials when *who* is None."""
    headers = {} if who is None else {"Authorization": f"Bearer {world.keys[who]}"}
    return await client.request(method, path, headers=headers, **kwargs)  # type: ignore[arg-type]


async def create_meeting(client: AsyncClient, world: World, who: str = "author", **fields: object) -> dict:
    body = {"title": "Weekly planning", "starts_at": "2026-12-03T10:00:00", "timezone": "Asia/Bangkok", **fields}
    resp = await call(client, world, who, "POST", world.base, json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def forget_audit_throttle() -> None:
    """Start every throttled audit key's window afresh, as if the minute had passed.

    Refusals on behalf of a person write one row a minute per actor, key and
    reason (``specivo.services.audit_throttle``); a test that wants a row for
    each of several refusals calls this between them. The test's Valkey
    database is its worker's own.
    """
    from specivo.core.redis import get_redis
    from specivo.services.audit_throttle import KEY_PREFIX, is_window_key

    redis = await get_redis()
    windows = [key async for key in redis.scan_iter(f"{KEY_PREFIX}*") if is_window_key(key)]
    if windows:
        await redis.delete(*windows)


def set_conversion(monkeypatch: Any, mode: str) -> None:
    """Make the instance's meeting media conversion *mode* (``audio`` or ``off``) for this test.

    Read through ``meeting_media_settings`` as if stored, without writing the
    ``settings`` row: tests on other xdist workers share the table, and two
    open transactions upserting the same key wait on each other.
    """
    from specivo.core.constants import MEETING_MEDIA_CONVERSION_SETTING
    from specivo.services import meeting_media_settings

    real = getattr(meeting_media_settings._settings, "real", meeting_media_settings._settings)

    class _Forced:
        def __init__(self) -> None:
            self.real = real

        async def get_all(self, session: AsyncSession) -> dict[str, str | None]:
            return {**(await real.get_all(session)), MEETING_MEDIA_CONVERSION_SETTING: mode}

        async def get(self, session: AsyncSession, name: str, default: str | None = None) -> str | None:
            return mode if name == MEETING_MEDIA_CONVERSION_SETTING else await real.get(session, name, default)

        async def set_many(self, session: AsyncSession, updates: dict[str, str | None]) -> dict[str, str | None]:
            return await real.set_many(session, updates)

    monkeypatch.setattr(meeting_media_settings, "_settings", _Forced())
