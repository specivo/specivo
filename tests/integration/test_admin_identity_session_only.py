"""An API key cannot change who an agent works for, nor grant rights to its own account or its siblings.

World: ``boss``, an administrator person; ``agent_a`` and ``agent_b``,
administrator service accounts that work for ``boss``, each with a key;
``boss`` has a key too; ``pat``, a plain person; ``helper``, a plain service
account working for ``pat``; ``root``, an autonomous administrator service
account. A project with a ``Manager`` role, the group ``crew`` that holds
``agent_a`` and the empty group ``spare``.

An administrator agent holds its admin rights only while its person is an
administrator. So with a key, whoever it belongs to:

- clearing or changing ``works_for_id`` (its own or another agent's) is
  refused with 403 ``api_key_not_allowed``, nothing changes and the refusal
  is audited (an ``api_request`` row with status 403);
- putting its own account into a group, or giving its own account a project
  membership or new roles (directly or through a group it is in), is refused
  the same way;
- so is the same for the agent's own person (``boss`` for ``agent_a``), an
  agent of the same person (``agent_b`` for ``agent_a``, either agent for
  ``boss``'s key) and for any administrator
  agent (``root``), so two agents cannot grant each other rights that outlive
  their person's demotion.

Provisioning an agent of another person (``helper``) still works with a key.

The same changes for other accounts, and taking access away, still work with
a key, and ``boss`` signed in can make all of them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import api_audit
from specivo.core.config import get_settings
from specivo.models.member import Member, MemberRole
from specivo.models.project import Project
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.models.user_group import UserGroup, UserGroupMember
from specivo.services.api_key_service import ApiKeyService
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from specivo.services.security_audit_service import AuditEvent
from specivo.testing.conftest_base import only_own_audit_rows
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, ServiceAccountFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

PREFIX = "AIS"
REFUSED = "api_key_not_allowed"
WORKS_FOR_ROUTE = "/api/v1/admin/users/{user_id}/works-for/"
GROUP_USERS_ROUTE = "/api/v1/admin/groups/{group_id}/users/"
MEMBERS_ROUTE = "/api/v1/projects/{key}/members/"
MEMBER_ROUTE = "/api/v1/projects/{key}/members/{principal_type}/{principal_id}/"


@dataclass
class World:
    project: Project
    role_id: int
    crew_id: int
    spare_id: int
    users: dict[str, User] = field(default_factory=dict)
    keys: dict[str, str] = field(default_factory=dict)

    def id(self, name: str) -> int:
        return self.users[name].id


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    db = db_session
    low = PREFIX.lower()
    boss = AdminUserFactory.build(login=f"{low}_boss", status="active")
    pat = UserFactory.build(login=f"{low}_pat", status="active")
    db.add_all([boss, pat])
    await db.flush()
    users: dict[str, User] = {"boss": boss, "pat": pat}
    for name in ("agent_a", "agent_b"):
        users[name] = ServiceAccountFactory.build(
            login=f"{low}_{name}", status="active", is_admin=True, works_for_id=boss.id
        )
        db.add(users[name])
    users["helper"] = ServiceAccountFactory.build(login=f"{low}_helper", status="active", works_for_id=pat.id)
    users["root"] = ServiceAccountFactory.build(login=f"{low}_root", status="active", is_admin=True)
    db.add_all([users["helper"], users["root"]])
    await db.flush()
    keys = {}
    for name in ("boss", "agent_a", "agent_b"):
        _key, keys[name] = await ApiKeyService().create_key(
            db, users[name].id, f"{low}-{name}", check_scope_access=False
        )
    project = ProjectFactory.build(key=PREFIX, identifier=low, is_public=False)
    role = Role(name=f"{PREFIX} Manager", permissions=["*"], builtin=0, issues_visibility="all")
    crew, spare = UserGroup(name=f"{PREFIX} Crew"), UserGroup(name=f"{PREFIX} Spare")
    db.add_all([project, role, crew, spare])
    await db.flush()
    db.add(UserGroupMember(group_id=crew.id, user_id=users["agent_a"].id))
    await db.commit()
    clear_role_cache(db)
    api_audit._reset_for_tests()
    return World(project, role.id, crew.id, spare.id, users, keys)


async def _as(client: AsyncClient, w: World, who: str, method: str, url: str, **kwargs: Any) -> Response:
    """*method* on ``/api/v1{url}`` with *who*'s key, or ``boss`` signed in when *who* is ``session``."""
    token = _make_access_token(w.users["boss"], get_settings()) if who == "session" else w.keys[who]
    return await client.request(method, f"/api/v1{url}", headers={"Authorization": f"Bearer {token}"}, **kwargs)


async def _refused(db: AsyncSession, w: World, resp: Response, who: str, route: str) -> None:
    """*resp* is the key refusal, and an ``api_request`` row records it for *who*'s account."""
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == REFUSED, resp.text
    stmt = only_own_audit_rows(select(SecurityAuditLog)).where(
        SecurityAuditLog.event_type == AuditEvent.API_REQUEST.value,
        SecurityAuditLog.user_id == w.id(who),
    )
    rows = [r for r in (await db.execute(stmt)).scalars() if r.details.get("route") == route]
    assert rows, f"no audit row for the refused {route}"
    assert rows[-1].details["status"] == 403
    assert rows[-1].details["auth"] == "api_key"


async def _works_for(db: AsyncSession, user_id: int) -> int | None:
    stmt = select(User.works_for_id).where(User.id == user_id).execution_options(populate_existing=True)
    return await db.scalar(stmt)


async def _in_group(db: AsyncSession, group_id: int, user_id: int) -> bool:
    stmt = select(UserGroupMember.id).where(UserGroupMember.group_id == group_id, UserGroupMember.user_id == user_id)
    return (await db.scalar(stmt)) is not None


async def _member_roles(
    db: AsyncSession, w: World, *, user_id: int | None = None, group_id: int | None = None
) -> set[int]:
    stmt = (
        select(MemberRole.role_id)
        .join(Member, Member.id == MemberRole.member_id)
        .where(Member.project_id == w.project.id)
        .where(Member.user_id == user_id if user_id is not None else Member.group_id == group_id)
    )
    return set((await db.execute(stmt)).scalars())


# ---------------------------------------------------------------------------
# Who an agent works for
# ---------------------------------------------------------------------------


async def test_an_admin_agent_cannot_clear_its_own_works_for_with_its_key(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    resp = await _as(
        client, w, "agent_a", "PUT", f"/admin/users/{w.id('agent_a')}/works-for/", json={"works_for_id": None}
    )
    await _refused(db_session, w, resp, "agent_a", WORKS_FOR_ROUTE)
    assert await _works_for(db_session, w.id("agent_a")) == w.id("boss")


async def test_an_admin_agent_cannot_change_another_agents_works_for(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    url = f"/admin/users/{w.id('agent_b')}/works-for/"
    await _refused(
        db_session,
        w,
        await _as(client, w, "agent_a", "PUT", url, json={"works_for_id": None}),
        "agent_a",
        WORKS_FOR_ROUTE,
    )
    resp = await _as(client, w, "agent_a", "PUT", url, json={"works_for_id": w.id("agent_a")})
    await _refused(db_session, w, resp, "agent_a", WORKS_FOR_ROUTE)
    assert await _works_for(db_session, w.id("agent_b")) == w.id("boss")


async def test_an_administrators_own_key_cannot_change_works_for(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    resp = await _as(
        client, w, "boss", "PUT", f"/admin/users/{w.id('agent_a')}/works-for/", json={"works_for_id": None}
    )
    await _refused(db_session, w, resp, "boss", WORKS_FOR_ROUTE)
    assert await _works_for(db_session, w.id("agent_a")) == w.id("boss")


async def test_an_administrator_signed_in_can_change_works_for(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    url = f"/admin/users/{w.id('agent_a')}/works-for/"
    resp = await _as(client, w, "session", "PUT", url, json={"works_for_id": None})
    assert resp.status_code == 200, resp.text
    assert await _works_for(db_session, w.id("agent_a")) is None
    resp = await _as(client, w, "session", "PUT", url, json={"works_for_id": w.id("boss")})
    assert resp.status_code == 200, resp.text
    assert await _works_for(db_session, w.id("agent_a")) == w.id("boss")


# ---------------------------------------------------------------------------
# User groups
# ---------------------------------------------------------------------------


async def test_a_key_cannot_put_its_own_account_into_a_group(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    url = f"/admin/groups/{w.spare_id}/users/"
    resp = await _as(client, w, "agent_a", "POST", url, json={"user_id": w.id("agent_a")})
    await _refused(db_session, w, resp, "agent_a", GROUP_USERS_ROUTE)
    assert not await _in_group(db_session, w.spare_id, w.id("agent_a"))


async def test_a_key_still_manages_other_accounts_groups(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    resp = await _as(client, w, "agent_a", "POST", f"/admin/groups/{w.spare_id}/users/", json={"user_id": w.id("pat")})
    assert resp.status_code == 201, resp.text
    assert await _in_group(db_session, w.spare_id, w.id("pat"))
    # Leaving a group takes access away: a key may do that for its own account.
    resp = await _as(client, w, "agent_a", "DELETE", f"/admin/groups/{w.crew_id}/users/{w.id('agent_a')}/")
    assert resp.status_code == 204, resp.text
    assert not await _in_group(db_session, w.crew_id, w.id("agent_a"))


async def test_an_administrator_signed_in_can_put_an_agent_into_a_group(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    resp = await _as(
        client, w, "session", "POST", f"/admin/groups/{w.spare_id}/users/", json={"user_id": w.id("agent_a")}
    )
    assert resp.status_code == 201, resp.text
    assert await _in_group(db_session, w.spare_id, w.id("agent_a"))


# ---------------------------------------------------------------------------
# Project memberships
# ---------------------------------------------------------------------------


async def test_a_key_cannot_give_its_own_account_a_membership(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    body = {"user_id": w.id("agent_a"), "role_ids": [w.role_id]}
    resp = await _as(client, w, "agent_a", "POST", f"/projects/{PREFIX}/members/", json=body)
    await _refused(db_session, w, resp, "agent_a", MEMBERS_ROUTE)
    assert await _member_roles(db_session, w, user_id=w.id("agent_a")) == set()


async def test_a_key_cannot_add_a_group_its_account_is_in(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    body = {"group_id": w.crew_id, "role_ids": [w.role_id]}
    resp = await _as(client, w, "agent_a", "POST", f"/projects/{PREFIX}/members/", json=body)
    await _refused(db_session, w, resp, "agent_a", MEMBERS_ROUTE)
    assert await _member_roles(db_session, w, group_id=w.crew_id) == set()
    # agent_b is not in the group, but agent_a, an agent of the same person, is: refused too.
    resp = await _as(client, w, "agent_b", "POST", f"/projects/{PREFIX}/members/", json=body)
    await _refused(db_session, w, resp, "agent_b", MEMBERS_ROUTE)
    assert await _member_roles(db_session, w, group_id=w.crew_id) == set()
    resp = await _as(client, w, "session", "POST", f"/projects/{PREFIX}/members/", json=body)
    assert resp.status_code == 201, resp.text


async def test_a_key_cannot_change_the_roles_of_its_own_membership(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    resp = await _as(
        client,
        w,
        "session",
        "POST",
        f"/projects/{PREFIX}/members/",
        json={"user_id": w.id("agent_a"), "role_ids": [w.role_id]},
    )
    assert resp.status_code == 201, resp.text
    spare_role = Role(name=f"{PREFIX} Spare", permissions=["view_issues"], builtin=0, issues_visibility="default")
    db_session.add(spare_role)
    await db_session.commit()

    url = f"/projects/{PREFIX}/members/user/{w.id('agent_a')}/"
    resp = await _as(client, w, "agent_a", "PATCH", url, json={"role_ids": [w.role_id, spare_role.id]})
    await _refused(db_session, w, resp, "agent_a", MEMBER_ROUTE)
    assert await _member_roles(db_session, w, user_id=w.id("agent_a")) == {w.role_id}
    # Removing its own membership takes access away: a key may.
    resp = await _as(client, w, "agent_a", "DELETE", url)
    assert resp.status_code == 204, resp.text
    assert await _member_roles(db_session, w, user_id=w.id("agent_a")) == set()


async def test_a_key_still_manages_other_accounts_memberships(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    body = {"user_id": w.id("pat"), "role_ids": [w.role_id]}
    resp = await _as(client, w, "agent_a", "POST", f"/projects/{PREFIX}/members/", json=body)
    assert resp.status_code == 201, resp.text
    assert await _member_roles(db_session, w, user_id=w.id("pat")) == {w.role_id}


async def test_a_key_cannot_change_the_roles_of_a_group_its_account_is_in(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    body = {"group_id": w.crew_id, "role_ids": [w.role_id]}
    resp = await _as(client, w, "session", "POST", f"/projects/{PREFIX}/members/", json=body)
    assert resp.status_code == 201, resp.text
    spare_role = Role(name=f"{PREFIX} Extra", permissions=["view_issues"], builtin=0, issues_visibility="default")
    db_session.add(spare_role)
    await db_session.commit()

    url = f"/projects/{PREFIX}/members/group/{w.crew_id}/"
    resp = await _as(client, w, "agent_a", "PATCH", url, json={"role_ids": [w.role_id, spare_role.id]})
    await _refused(db_session, w, resp, "agent_a", MEMBER_ROUTE)
    assert await _member_roles(db_session, w, group_id=w.crew_id) == {w.role_id}
    # Removing the group's membership takes access away: a key may.
    resp = await _as(client, w, "agent_a", "DELETE", url)
    assert resp.status_code == 204, resp.text
    assert await _member_roles(db_session, w, group_id=w.crew_id) == set()


async def test_an_administrators_own_key_cannot_grant_its_own_account_rights(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    resp = await _as(client, w, "boss", "POST", f"/admin/groups/{w.spare_id}/users/", json={"user_id": w.id("boss")})
    await _refused(db_session, w, resp, "boss", GROUP_USERS_ROUTE)
    assert not await _in_group(db_session, w.spare_id, w.id("boss"))
    body = {"user_id": w.id("boss"), "role_ids": [w.role_id]}
    resp = await _as(client, w, "boss", "POST", f"/projects/{PREFIX}/members/", json=body)
    await _refused(db_session, w, resp, "boss", MEMBERS_ROUTE)
    assert await _member_roles(db_session, w, user_id=w.id("boss")) == set()


# ---------------------------------------------------------------------------
# Agents of the same person, and administrator agents
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("who", "target"), [("agent_a", "agent_b"), ("boss", "agent_a"), ("agent_a", "root"), ("agent_a", "boss")]
)
async def test_a_key_cannot_grant_a_sibling_or_an_admin_agent(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str, target: str
) -> None:
    w = world
    resp = await _as(client, w, who, "POST", f"/admin/groups/{w.spare_id}/users/", json={"user_id": w.id(target)})
    await _refused(db_session, w, resp, who, GROUP_USERS_ROUTE)
    assert not await _in_group(db_session, w.spare_id, w.id(target))
    body = {"user_id": w.id(target), "role_ids": [w.role_id]}
    resp = await _as(client, w, who, "POST", f"/projects/{PREFIX}/members/", json=body)
    await _refused(db_session, w, resp, who, MEMBERS_ROUTE)
    assert await _member_roles(db_session, w, user_id=w.id(target)) == set()


async def test_a_key_cannot_change_the_roles_of_a_siblings_membership(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    body = {"user_id": w.id("agent_b"), "role_ids": [w.role_id]}
    resp = await _as(client, w, "session", "POST", f"/projects/{PREFIX}/members/", json=body)
    assert resp.status_code == 201, resp.text
    extra = await _reader_role(db_session, "Sibling extra")
    url = f"/projects/{PREFIX}/members/user/{w.id('agent_b')}/"
    resp = await _as(client, w, "agent_a", "PATCH", url, json={"role_ids": [w.role_id, extra]})
    await _refused(db_session, w, resp, "agent_a", MEMBER_ROUTE)
    assert await _member_roles(db_session, w, user_id=w.id("agent_b")) == {w.role_id}
    # Taking it away stays key-accessible.
    resp = await _as(client, w, "agent_a", "DELETE", url)
    assert resp.status_code == 204, resp.text


async def test_a_key_cannot_add_a_group_holding_an_agent_for_another_agent_to_join(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The two-step route: agent_b adds a group to a project, agent_a then joins the group."""
    w = world
    body = {"group_id": w.spare_id, "role_ids": [w.role_id]}
    resp = await _as(client, w, "agent_b", "POST", f"/projects/{PREFIX}/members/", json=body)
    assert resp.status_code == 201, resp.text  # the group holds nobody protected yet
    url = f"/admin/groups/{w.spare_id}/users/"
    resp = await _as(client, w, "agent_b", "POST", url, json={"user_id": w.id("agent_a")})
    await _refused(db_session, w, resp, "agent_b", GROUP_USERS_ROUTE)
    assert not await _in_group(db_session, w.spare_id, w.id("agent_a"))


async def test_a_key_still_provisions_an_agent_of_another_person(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    url = f"/admin/groups/{w.spare_id}/users/"
    resp = await _as(client, w, "agent_a", "POST", url, json={"user_id": w.id("helper")})
    assert resp.status_code == 201, resp.text
    body = {"user_id": w.id("helper"), "role_ids": [w.role_id]}
    resp = await _as(client, w, "agent_a", "POST", f"/projects/{PREFIX}/members/", json=body)
    assert resp.status_code == 201, resp.text
    assert await _member_roles(db_session, w, user_id=w.id("helper")) == {w.role_id}


# ---------------------------------------------------------------------------
# Roles the key's account holds
# ---------------------------------------------------------------------------

ROLE_ROUTE = "/api/v1/admin/roles/{role_id}/"


async def _stored_role(db: AsyncSession, role_id: int) -> Role:
    role = await db.scalar(select(Role).where(Role.id == role_id).execution_options(populate_existing=True))
    assert role is not None
    return role


async def _widen(client: AsyncClient, db: AsyncSession, w: World, who: str, role_id: int) -> Response:
    lock = (await _stored_role(db, role_id)).lock_version
    return await _as(
        client, w, who, "PATCH", f"/admin/roles/{role_id}/", json={"lock_version": lock, "permissions": ["*"]}
    )


async def _reader_role(db: AsyncSession, name: str) -> int:
    role = Role(name=f"{PREFIX} {name}", permissions=["view_issues"], builtin=0, issues_visibility="default")
    db.add(role)
    await db.commit()
    return role.id


@pytest.mark.parametrize("held_by", ["user", "group"])
async def test_a_key_cannot_widen_a_role_its_account_holds(
    client: AsyncClient, db_session: AsyncSession, world: World, held_by: str
) -> None:
    w = world
    role_id = await _reader_role(db_session, f"Held {held_by}")
    holder = {"user_id": w.id("agent_a")} if held_by == "user" else {"group_id": w.crew_id}
    resp = await _as(
        client, w, "session", "POST", f"/projects/{PREFIX}/members/", json={**holder, "role_ids": [role_id]}
    )
    assert resp.status_code == 201, resp.text

    await _refused(db_session, w, await _widen(client, db_session, w, "agent_a", role_id), "agent_a", ROLE_ROUTE)
    assert (await _stored_role(db_session, role_id)).permissions == ["view_issues"]
    # Renaming changes no rights: a key may.
    lock = (await _stored_role(db_session, role_id)).lock_version
    resp = await _as(
        client,
        w,
        "agent_a",
        "PATCH",
        f"/admin/roles/{role_id}/",
        json={"lock_version": lock, "name": f"{PREFIX} Renamed {held_by}"},
    )
    assert resp.status_code == 200, resp.text
    # agent_b holds nothing of it, but its sibling agent_a does: refused; boss signed in may widen it.
    resp = await _widen(client, db_session, w, "agent_b", role_id)
    await _refused(db_session, w, resp, "agent_b", ROLE_ROUTE)
    assert (await _stored_role(db_session, role_id)).permissions == ["view_issues"]
    assert (await _widen(client, db_session, w, "session", role_id)).status_code == 200


async def test_a_key_cannot_widen_the_non_member_role(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    from specivo.models.role import RoleBuiltin

    w = world
    role_id = await db_session.scalar(select(Role.id).where(Role.builtin == RoleBuiltin.NON_MEMBER))
    if role_id is None:
        role = Role(
            name="Non member",
            permissions=[],
            builtin=RoleBuiltin.NON_MEMBER,
            issues_visibility="default",
            assignable=False,
        )
        db_session.add(role)
        await db_session.commit()
        role_id = role.id
    before = list((await _stored_role(db_session, role_id)).permissions or [])
    lock = (await _stored_role(db_session, role_id)).lock_version
    resp = await _as(
        client,
        w,
        "agent_a",
        "PATCH",
        f"/admin/roles/{role_id}/",
        json={"lock_version": lock, "permissions": ["view_issues"]},
    )
    await _refused(db_session, w, resp, "agent_a", ROLE_ROUTE)
    assert list((await _stored_role(db_session, role_id)).permissions or []) == before


async def test_a_key_still_edits_roles_its_account_does_not_hold(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    role_id = await _reader_role(db_session, "Unheld")
    resp = await _widen(client, db_session, w, "agent_a", role_id)
    assert resp.status_code == 200, resp.text
    assert (await _stored_role(db_session, role_id)).permissions == ["*"]


async def test_the_web_works_for_form_refuses_a_key(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    resp = await client.post(
        f"/admin/users/{w.id('agent_a')}/works-for/",
        data={"clear": "1"},
        headers={"Authorization": f"Bearer {w.keys['agent_a']}"},
        follow_redirects=False,
    )
    # Web pages do not accept a key: the request is sent to sign in.
    assert resp.status_code == 307, resp.text
    assert "/login/" in resp.headers["location"]
    assert await _works_for(db_session, w.id("agent_a")) == w.id("boss")


# ---------------------------------------------------------------------------
# Workflow of a held role: a key may narrow it, not widen it
# ---------------------------------------------------------------------------

TRANSITIONS_ROUTE = "/api/v1/admin/workflows/transitions/"
BULK_ROUTE = "/api/v1/admin/workflows/transitions/bulk/"
FIELD_RULE_ROUTE = "/api/v1/admin/workflows/field-rules/{rule_id}/"


@dataclass
class Flow:
    tracker_id: int
    old: int
    new: int
    other: int


async def _flow(db: AsyncSession) -> Flow:
    from tests.factories.lookups import StatusFactory, TrackerFactory

    statuses = [StatusFactory.build(name=f"{PREFIX} flow {n}") for n in range(3)]
    tracker = TrackerFactory.build(name=f"{PREFIX} flow tracker")
    db.add_all([*statuses, tracker])
    await db.commit()
    return Flow(tracker.id, statuses[0].id, statuses[1].id, statuses[2].id)


async def _held_role(client: AsyncClient, db: AsyncSession, w: World, name: str) -> int:
    """A reader role that ``agent_a`` holds in the project, given by ``boss`` signed in."""
    role_id = await _reader_role(db, name)
    resp = await _as(
        client,
        w,
        "session",
        "POST",
        f"/projects/{PREFIX}/members/",
        json={"user_id": w.id("agent_a"), "role_ids": [role_id]},
    )
    assert resp.status_code == 201, resp.text
    return role_id


async def _transitions(db: AsyncSession, f: Flow, role_id: int) -> set[tuple[int, int]]:
    from specivo.models.workflow import WorkflowTransition

    stmt = select(WorkflowTransition.old_status_id, WorkflowTransition.new_status_id).where(
        WorkflowTransition.tracker_id == f.tracker_id, WorkflowTransition.role_id == role_id
    )
    return {(a, b) for a, b in (await db.execute(stmt)).all()}


async def test_a_key_cannot_add_a_transition_to_a_role_its_person_s_agents_hold(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    f = await _flow(db_session)
    role_id = await _held_role(client, db_session, w, "Flow held")
    body = {"tracker_id": f.tracker_id, "role_id": role_id, "old_status_id": f.old, "new_status_id": f.new}

    # agent_a holds the role; agent_b is its sibling: both keys are refused, nothing is written.
    for who in ("agent_a", "agent_b"):
        resp = await _as(client, w, who, "POST", "/admin/workflows/transitions/", json=body)
        await _refused(db_session, w, resp, who, TRANSITIONS_ROUTE)
    assert await _transitions(db_session, f, role_id) == set()

    resp = await _as(client, w, "session", "POST", "/admin/workflows/transitions/", json=body)
    assert resp.status_code == 201, resp.text
    transition_id = resp.json()["id"]
    # Another transition stays, so the table never empties (an empty table allows every transition).
    kept = {**body, "old_status_id": f.new, "new_status_id": f.other}
    resp = await _as(client, w, "session", "POST", "/admin/workflows/transitions/", json=kept)
    assert resp.status_code == 201, resp.text
    # Taking the transition away narrows the role: a key may.
    resp = await _as(client, w, "agent_a", "DELETE", f"/admin/workflows/transitions/{transition_id}/")
    assert resp.status_code == 204, resp.text
    assert await _transitions(db_session, f, role_id) == {(f.new, f.other)}


async def test_a_key_may_only_shrink_the_transitions_of_a_held_role_in_bulk(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    f = await _flow(db_session)
    role_id = await _held_role(client, db_session, w, "Flow bulk")
    url = f"/admin/workflows/transitions/bulk/?tracker_id={f.tracker_id}&role_id={role_id}"
    both = [{"old_status_id": f.old, "new_status_id": f.new}, {"old_status_id": f.new, "new_status_id": f.other}]
    resp = await _as(client, w, "session", "PUT", url, json={"transitions": both})
    assert resp.status_code == 200, resp.text

    wider = [*both, {"old_status_id": f.old, "new_status_id": f.other}]
    resp = await _as(client, w, "agent_a", "PUT", url, json={"transitions": wider})
    await _refused(db_session, w, resp, "agent_a", BULK_ROUTE)
    assert await _transitions(db_session, f, role_id) == {(f.old, f.new), (f.new, f.other)}

    resp = await _as(client, w, "agent_a", "PUT", url, json={"transitions": both[:1]})
    assert resp.status_code == 200, resp.text
    assert await _transitions(db_session, f, role_id) == {(f.old, f.new)}


async def test_a_key_cannot_write_or_lift_a_field_rule_on_a_held_role(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """A ``required`` rule outranks another role's ``readonly``, so adding one can widen a role too."""
    from specivo.models.workflow import WorkflowFieldRule

    w = world
    f = await _flow(db_session)
    role_id = await _held_role(client, db_session, w, "Flow rule")
    rules_url = "/admin/workflows/field-rules/"
    for rule in ("required", "readonly"):
        body = {"tracker_id": f.tracker_id, "role_id": role_id, "status_id": f.old, "field_name": "subject"}
        resp = await _as(client, w, "agent_a", "POST", rules_url, json={**body, "rule": rule})
        await _refused(db_session, w, resp, "agent_a", "/api/v1/admin/workflows/field-rules/")
    assert await db_session.scalar(select(WorkflowFieldRule.id).where(WorkflowFieldRule.role_id == role_id)) is None

    body = {
        "tracker_id": f.tracker_id,
        "role_id": role_id,
        "status_id": f.old,
        "field_name": "subject",
        "rule": "readonly",
    }
    resp = await _as(client, w, "session", "POST", rules_url, json=body)
    assert resp.status_code == 201, resp.text
    rule_id = resp.json()["id"]

    resp = await _as(client, w, "agent_a", "DELETE", f"/admin/workflows/field-rules/{rule_id}/")
    await _refused(db_session, w, resp, "agent_a", FIELD_RULE_ROUTE)
    assert await db_session.scalar(select(WorkflowFieldRule.id).where(WorkflowFieldRule.id == rule_id)) == rule_id

    resp = await _as(client, w, "session", "DELETE", f"/admin/workflows/field-rules/{rule_id}/")
    assert resp.status_code == 204, resp.text


async def test_a_key_cannot_remove_the_last_transition_of_the_instance(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """With no transition left every status change is allowed to everyone: that widens every role."""
    from specivo.models.workflow import WorkflowTransition

    w = world
    f = await _flow(db_session)
    assert await db_session.scalar(select(WorkflowTransition.id).limit(1)) is None, "the test needs an empty workflow"
    role_id = await _reader_role(db_session, "Flow last")
    body = {"tracker_id": f.tracker_id, "role_id": role_id, "old_status_id": f.old, "new_status_id": f.new}
    resp = await _as(client, w, "session", "POST", "/admin/workflows/transitions/", json=body)
    assert resp.status_code == 201, resp.text
    transition_id = resp.json()["id"]

    resp = await _as(client, w, "agent_a", "DELETE", f"/admin/workflows/transitions/{transition_id}/")
    await _refused(db_session, w, resp, "agent_a", "/api/v1/admin/workflows/transitions/{transition_id}/")
    url = f"/admin/workflows/transitions/bulk/?tracker_id={f.tracker_id}&role_id={role_id}"
    resp = await _as(client, w, "agent_a", "PUT", url, json={"transitions": []})
    await _refused(db_session, w, resp, "agent_a", BULK_ROUTE)
    assert await _transitions(db_session, f, role_id) == {(f.old, f.new)}

    # With another role's transition left, emptying this role narrows it only: a key may.
    other = await _reader_role(db_session, "Flow other")
    resp = await _as(client, w, "session", "POST", "/admin/workflows/transitions/", json={**body, "role_id": other})
    assert resp.status_code == 201, resp.text
    resp = await _as(client, w, "agent_a", "PUT", url, json={"transitions": []})
    assert resp.status_code == 200, resp.text
    assert await _transitions(db_session, f, role_id) == set()


async def test_a_key_cannot_empty_the_workflow_by_deleting_a_role(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """A role nobody holds goes with its transitions: when they are the last ones, a key may not delete it."""
    from specivo.models.workflow import WorkflowTransition

    w = world
    f = await _flow(db_session)
    assert await db_session.scalar(select(WorkflowTransition.id).limit(1)) is None, "the test needs an empty workflow"
    role_id = await _reader_role(db_session, "Flow doomed")
    body = {"tracker_id": f.tracker_id, "role_id": role_id, "old_status_id": f.old, "new_status_id": f.new}
    resp = await _as(client, w, "agent_a", "POST", "/admin/workflows/transitions/", json=body)
    assert resp.status_code == 201, resp.text

    resp = await _as(client, w, "agent_a", "DELETE", f"/admin/roles/{role_id}/")
    await _refused(db_session, w, resp, "agent_a", "/api/v1/admin/roles/{role_id}/")
    assert await _transitions(db_session, f, role_id) == {(f.old, f.new)}

    # With another role's transition left, the delete narrows nothing: a key may.
    other = await _reader_role(db_session, "Flow survivor")
    resp = await _as(client, w, "session", "POST", "/admin/workflows/transitions/", json={**body, "role_id": other})
    assert resp.status_code == 201, resp.text
    resp = await _as(client, w, "agent_a", "DELETE", f"/admin/roles/{role_id}/")
    assert resp.status_code == 204, resp.text


async def test_a_key_still_edits_the_workflow_of_roles_no_protected_account_holds(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    f = await _flow(db_session)
    role_id = await _reader_role(db_session, "Flow unheld")
    body = {"tracker_id": f.tracker_id, "role_id": role_id, "old_status_id": f.old, "new_status_id": f.new}
    resp = await _as(client, w, "agent_a", "POST", "/admin/workflows/transitions/", json=body)
    assert resp.status_code == 201, resp.text
    assert await _transitions(db_session, f, role_id) == {(f.old, f.new)}
    rule = {
        "tracker_id": f.tracker_id,
        "role_id": role_id,
        "status_id": f.old,
        "field_name": "subject",
        "rule": "required",
    }
    resp = await _as(client, w, "agent_a", "POST", "/admin/workflows/field-rules/", json=rule)
    assert resp.status_code == 201, resp.text
