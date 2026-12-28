"""An administrator agent holds its admin rights only while its person is an administrator.

World: ``on_behalf_writes_world`` plus ``boss``, an administrator person with
no membership, and three administrator service accounts:

- ``admin_for_dana`` works for ``dana`` (a ``Reader`` of ``home``) and is a
  ``Reader`` there itself, so it reaches ``home`` by its own rights;
- ``admin_for_boss`` works for ``boss``;
- ``admin_loner`` works for nobody (autonomous).

``admin_for_dana`` acts with no admin rights at all: the administrators-only
API, project creation and the concepts manage path refuse it with 403
``on_behalf_of_not_permitted`` (audited, nothing stored), and another user's
private saved filter is not found for it (audited). ``admin_for_boss``,
``admin_loner`` and ``boss`` signed in keep full admin rights. Binding an
administrator agent to a non-admin person, and promoting a service account
that works for one, are refused.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.cli.admin import _create_admin
from specivo.models.project import Project
from specivo.models.role import Role
from specivo.models.saved_filter import SavedFilter
from specivo.models.user import User
from specivo.models.user_group import UserGroup, UserGroupMember
from specivo.models.workflow import WorkflowTransition
from specivo.services.anonymous_access_service import is_anonymous_access_enabled
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from tests.factories.user import AdminUserFactory, ServiceAccountFactory
from tests.integration.on_behalf_rest import refused, send, send_in_browser
from tests.integration.on_behalf_writes_world import World, build_world, grant, refusals

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

PREFIX = "AAP"
HELD = "admin_for_dana"
#: Administrator rights kept: an agent for an administrator, an autonomous one, an administrator signed in.
KEPT = ("admin_for_boss", "admin_loner", "boss")


@dataclass
class AdminWorld:
    w: World
    reader_role_id: int
    group_id: int
    filter_id: int


async def _admin_agent(db: AsyncSession, w: World, name: str, person: str | None) -> None:
    account = ServiceAccountFactory.build(
        login=f"{PREFIX.lower()}_{name}",
        status="active",
        is_admin=True,
        works_for_id=w.user(person).id if person else None,
    )
    db.add(account)
    await db.flush()
    w.users[name] = account
    _key, w.keys[name] = await ApiKeyService().create_key(
        db, account.id, f"{PREFIX.lower()}-{name}", check_scope_access=False
    )


@pytest.fixture
async def world(db_session: AsyncSession) -> AdminWorld:
    db = db_session
    w = await build_world(db, PREFIX)
    boss = AdminUserFactory.build(login=f"{PREFIX.lower()}_boss", status="active")
    db.add(boss)
    await db.flush()
    w.users["boss"] = boss
    await _admin_agent(db, w, HELD, "dana")
    await _admin_agent(db, w, "admin_for_boss", "boss")
    await _admin_agent(db, w, "admin_loner", None)
    await grant(db, w, HELD, "home", ["view_issues", "view_wiki"])
    group = UserGroup(name=f"{PREFIX} Crew")
    private = SavedFilter(
        name="Mine", user_id=w.user("alex").id, project_id=w.home.id, filter_definition={}, is_public=False
    )
    db.add_all([group, private])
    await db.commit()
    clear_role_cache(db)
    role_id = await db.scalar(select(Role.id).where(Role.name == f"{PREFIX} Reader"))
    assert role_id is not None
    return AdminWorld(w, role_id, group.id, private.id)


async def _role(db: AsyncSession, role_id: int) -> Role:
    role = await db.scalar(select(Role).where(Role.id == role_id).execution_options(populate_existing=True))
    assert role is not None
    return role


async def _project(db: AsyncSession, key: str) -> Project | None:
    stmt = select(Project).where(Project.key == key).execution_options(populate_existing=True)
    return await db.scalar(stmt)


async def _count(db: AsyncSession, model: type, *where: object) -> int:
    return int(await db.scalar(select(func.count()).select_from(model).where(*where)) or 0)


async def _admin_refusals(db: AsyncSession, w: World) -> list[str | None]:
    rows = await refusals(db, w.user(HELD))
    assert rows, "the refusal left no audit row"
    assert {r.details["reason"] for r in rows} == {"on_behalf_of_not_permitted"}
    assert {r.details["on_behalf_of"] for r in rows} == {w.user("dana").id}
    return [r.permission for r in rows]


def _ok(resp: Response, *codes: int) -> None:
    assert resp.status_code in (codes or (200,)), resp.text


# ---------------------------------------------------------------------------
# Refused: an administrator agent working for a reader
# ---------------------------------------------------------------------------


async def test_role_edit_is_refused(client: AsyncClient, db_session: AsyncSession, world: AdminWorld) -> None:
    """The escalation the fix closes: the agent may not give its person's role more permissions."""
    w = world.w
    before = await _role(db_session, world.reader_role_id)
    perms, version = list(before.permissions), before.lock_version
    body = {"lock_version": version, "permissions": ["*"]}
    refused(await send(client, w, HELD, "PATCH", f"/admin/roles/{world.reader_role_id}/", json=body))
    refused(await send(client, w, HELD, "POST", "/admin/roles/", json={"name": "Escalated", "permissions": ["*"]}))
    after = await _role(db_session, world.reader_role_id)
    assert list(after.permissions) == perms and after.lock_version == version
    assert await _count(db_session, Role, Role.name == "Escalated") == 0
    assert await _admin_refusals(db_session, w) == ["admin"]


async def test_project_create_delete_and_archive_are_refused(
    client: AsyncClient, db_session: AsyncSession, world: AdminWorld
) -> None:
    w, home = world.w, world.w.home.key
    body = {"name": "Fresh", "identifier": "aap-fresh", "key": "AAPF"}
    refused(await send(client, w, HELD, "POST", "/projects/", json=body))
    refused(await send(client, w, HELD, "DELETE", f"/projects/{home}/"))
    refused(await send(client, w, HELD, "POST", f"/admin/projects/{home}/archive/"))
    assert await _project(db_session, "AAPF") is None
    stored = await _project(db_session, home)
    assert stored is not None and stored.status == 1
    assert await _admin_refusals(db_session, w)


async def test_anonymous_access_settings_are_refused(
    client: AsyncClient, db_session: AsyncSession, world: AdminWorld
) -> None:
    w, home = world.w, world.w.home.key
    was_on = await is_anonymous_access_enabled(db_session)
    body = {"enabled": True, "confirmed_projects": []}
    refused(await send(client, w, HELD, "PATCH", "/admin/settings/anonymous-access/", json=body))
    perms = {"anonymous_permissions": ["view_issues"]}
    refused(await send(client, w, HELD, "PATCH", f"/admin/projects/{home}/anonymous-permissions/", json=perms))
    assert await is_anonymous_access_enabled(db_session) == was_on
    stored = await _project(db_session, home)
    assert stored is not None and stored.anonymous_permissions == []
    assert await _admin_refusals(db_session, w)


async def test_workflow_edit_is_refused(client: AsyncClient, db_session: AsyncSession, world: AdminWorld) -> None:
    w = world.w
    body = {"tracker_id": w.tracker.id, "role_id": world.reader_role_id, "old_status_id": w.status.id}
    body["new_status_id"] = w.status.id
    refused(await send(client, w, HELD, "POST", "/admin/workflows/transitions/", json=body))
    assert await _count(db_session, WorkflowTransition, WorkflowTransition.tracker_id == w.tracker.id) == 0
    assert await _admin_refusals(db_session, w)


async def test_group_edit_is_refused(client: AsyncClient, db_session: AsyncSession, world: AdminWorld) -> None:
    w = world.w
    add = {"user_id": w.user("dana").id}
    refused(await send(client, w, HELD, "POST", f"/admin/groups/{world.group_id}/users/", json=add))
    refused(await send(client, w, HELD, "PATCH", f"/admin/groups/{world.group_id}/", json={"name": "Renamed"}))
    refused(await send(client, w, HELD, "POST", "/admin/groups/", json={"name": f"{PREFIX} Other"}))
    assert await _count(db_session, UserGroupMember, UserGroupMember.group_id == world.group_id) == 0
    names = set(await db_session.scalars(select(UserGroup.name).where(UserGroup.name.startswith(PREFIX))))
    assert names == {f"{PREFIX} Crew"}
    assert await _admin_refusals(db_session, w)


async def test_another_users_private_saved_filter_is_not_found(
    client: AsyncClient, db_session: AsyncSession, world: AdminWorld
) -> None:
    w, url = world.w, f"/projects/{world.w.home.key}/saved-filters/{world.filter_id}/"
    for method, body in (("GET", None), ("PATCH", {"name": "Taken"}), ("DELETE", None)):
        resp = await send(client, w, HELD, method, url, json=body)
        assert resp.status_code == 404, (method, resp.text)
    stored = await db_session.scalar(
        select(SavedFilter).where(SavedFilter.id == world.filter_id).execution_options(populate_existing=True)
    )
    assert stored is not None and stored.name == "Mine" and not stored.is_public
    assert await _admin_refusals(db_session, w)


async def test_concepts_manage_path_is_refused(
    client: AsyncClient, db_session: AsyncSession, world: AdminWorld
) -> None:
    w, home = world.w, world.w.home.key
    refused(await send(client, w, HELD, "GET", f"/projects/{home}/concept-extraction/"))
    refused(await send(client, w, HELD, "POST", f"/projects/{home}/concept-extraction/run/"))
    assert await _admin_refusals(db_session, w)


async def test_a_reader_agent_without_admin_rights_is_refused_by_its_own_rules(
    client: AsyncClient, db_session: AsyncSession, world: AdminWorld
) -> None:
    """A plain agent of a reader gets the plain 403: the audited refusal is for held-back admin rights only."""
    w = world.w
    resp = await send(client, w, "for_dana", "PATCH", f"/admin/roles/{world.reader_role_id}/", json={})
    assert resp.status_code in (403, 422) and "on_behalf_of_not_permitted" not in resp.text, resp.text
    assert await refusals(db_session, w.user("for_dana")) == []


# ---------------------------------------------------------------------------
# Kept: an agent for an administrator, an autonomous agent, an administrator signed in
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", KEPT)
async def test_admin_rights_are_kept(
    client: AsyncClient, db_session: AsyncSession, world: AdminWorld, who: str
) -> None:
    w, home = world.w, world.w.home.key
    role = await _role(db_session, world.reader_role_id)
    body = {"lock_version": role.lock_version, "name": f"{PREFIX} Reader {who}"}
    _ok(await send(client, w, who, "PATCH", f"/admin/roles/{world.reader_role_id}/", json=body))
    key = "AAP" + "XYZ"[KEPT.index(who)]
    project = {"name": f"Fresh {who}", "identifier": f"aap-fresh-{key.lower()}", "key": key}
    _ok(await send(client, w, who, "POST", "/projects/", json=project), 201)
    assert await _project(db_session, key) is not None
    _ok(await send(client, w, who, "GET", "/admin/settings/anonymous-access/"))
    _ok(await send(client, w, who, "GET", "/admin/workflows/transitions/"))
    add = {"user_id": w.user("dana").id}
    _ok(await send(client, w, who, "POST", f"/admin/groups/{world.group_id}/users/", json=add), 201)
    _ok(await send(client, w, who, "GET", f"/projects/{home}/saved-filters/{world.filter_id}/"))
    _ok(await send(client, w, who, "GET", f"/projects/{home}/concept-extraction/"))
    assert (await _role(db_session, world.reader_role_id)).name == f"{PREFIX} Reader {who}"
    if who in w.keys:
        assert await refusals(db_session, w.user(who)) == []


async def test_an_admin_agent_follows_its_persons_demotion_on_the_next_call(
    client: AsyncClient, db_session: AsyncSession, world: AdminWorld
) -> None:
    """The person's admin flag is read on every call: a demoted person's agent loses its rights at once."""
    w = world.w
    _ok(await send(client, w, "admin_for_boss", "GET", "/admin/workflows/transitions/"))
    boss = await db_session.get(User, w.user("boss").id)
    assert boss is not None
    boss.is_admin = False
    await db_session.commit()
    refused(await send(client, w, "admin_for_boss", "GET", "/admin/workflows/transitions/"))


# ---------------------------------------------------------------------------
# Binding and promotion
# ---------------------------------------------------------------------------


async def _works_for(db: AsyncSession, user_id: int) -> int | None:
    stmt = select(User.works_for_id).where(User.id == user_id).execution_options(populate_existing=True)
    return await db.scalar(stmt)


async def test_an_admin_agent_cannot_be_bound_to_a_non_admin_person(
    client: AsyncClient, db_session: AsyncSession, world: AdminWorld
) -> None:
    w = world.w
    loner, dana = w.user("admin_loner").id, w.user("dana").id
    resp = await send_in_browser(
        client, w, "boss", "PUT", f"/admin/users/{loner}/works-for/", json={"works_for_id": dana}
    )
    assert resp.status_code == 422 and resp.json()["errors"][0]["code"] == "works_for_admin_agent", resp.text
    assert await _works_for(db_session, loner) is None
    boss = w.user("boss").id
    resp = await send_in_browser(
        client, w, "boss", "PUT", f"/admin/users/{loner}/works-for/", json={"works_for_id": boss}
    )
    _ok(resp)
    assert await _works_for(db_session, loner) == boss
    plain = w.user("loner").id
    resp = await send_in_browser(
        client, w, "boss", "PUT", f"/admin/users/{plain}/works-for/", json={"works_for_id": dana}
    )
    _ok(resp)
    assert await _works_for(db_session, plain) == dana


async def _is_admin(db: AsyncSession, user_id: int) -> bool:
    stmt = select(User.is_admin).where(User.id == user_id).execution_options(populate_existing=True)
    return bool(await db.scalar(stmt))


async def test_promoting_an_agent_of_a_non_admin_person_is_refused(db_session: AsyncSession, world: AdminWorld) -> None:
    w = world.w
    agent_id, login = w.user("for_dana").id, w.user("for_dana").login
    with pytest.raises(SystemExit):
        await _create_admin(db_session, login, "unused@example.com", "password-long-enough")
    await db_session.rollback()
    assert not await _is_admin(db_session, agent_id)


async def test_promoting_an_agent_of_an_admin_or_of_nobody_works(db_session: AsyncSession, world: AdminWorld) -> None:
    w = world.w
    for_boss = ServiceAccountFactory.build(
        login=f"{PREFIX.lower()}_plain_for_boss", status="active", works_for_id=w.user("boss").id
    )
    db_session.add(for_boss)
    await db_session.commit()
    for name in (for_boss.login, w.user("loner").login):
        await _create_admin(db_session, name, "unused@example.com", "password-long-enough")
    assert await _is_admin(db_session, for_boss.id)
    assert await _is_admin(db_session, w.user("loner").id)


async def test_stored_accounts_follow_the_same_rule_outside_a_request(
    db_session: AsyncSession, world: AdminWorld
) -> None:
    """Work done as a stored user with no principal (a repository push, a queued run) reads the person's flag."""
    from specivo.services.acting_principal import account_holds_admin

    w = world.w
    assert not await account_holds_admin(db_session, w.user(HELD))
    assert await account_holds_admin(db_session, w.user("admin_for_boss"))
    assert await account_holds_admin(db_session, w.user("admin_loner"))
    assert await account_holds_admin(db_session, w.user("boss"))
    assert not await account_holds_admin(db_session, w.user("alex"))


@pytest.mark.parametrize("who", (HELD, "admin_for_boss", "admin_loner", "boss"))
async def test_project_purge_keeps_the_admin_gate_and_audits_the_actor(
    client: AsyncClient,
    db_session: AsyncSession,
    world: AdminWorld,
    who: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from specivo.models.security_audit import SecurityAuditLog
    from specivo.services import project_purge

    w = world.w
    monkeypatch.setattr(project_purge, "publish", lambda _: None)
    if who == "boss":
        _key, w.keys[who] = await ApiKeyService().create_key(db_session, w.user(who).id, "purge-personal")
        await db_session.commit()
    response = await send(client, w, who, "DELETE", f"/projects/{w.home.key}/")
    project = await db_session.get_one(Project, w.home.id, populate_existing=True)
    if who == HELD:
        refused(response)
        assert project.deleting_at is None
        return
    assert response.status_code == 204
    assert project.deleting_at is not None
    log = (
        await db_session.scalars(
            select(SecurityAuditLog).where(
                SecurityAuditLog.project_id == project.id,
                SecurityAuditLog.event_type == "project_delete_started",
                SecurityAuditLog.user_id == w.user(who).id,
            )
        )
    ).one()
    if who == "admin_loner":
        assert log.details["autonomous"] is True
    else:
        assert log.details["on_behalf_of"] == w.user("boss").id
