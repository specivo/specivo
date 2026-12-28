"""Clients over REST: who sees and changes them, and what a chat or a person shows of theirs."""

from __future__ import annotations

import re

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.client import Client, ClientProject
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import project_purge
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from specivo.testing.no_ai import AiGuard
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory
from tests.integration.chat_world import chat, chat_row, chats, create_chat
from tests.integration.client_world import (
    CLIENTS,
    NOTES,
    both,
    build_client_world,
    change,
    clients_of,
    make_client,
    names,
    of,
)
from tests.integration.meeting_world import World, call, forget_audit_throttle, join
from tests.integration.project_purge_helpers import request_and_purge

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    return await build_client_world(db_session, "CLA")


async def _links(db: AsyncSession, client_id: int) -> dict[int, bool]:
    rows = await db.execute(
        select(ClientProject.project_id, ClientProject.dedicated).where(ClientProject.client_id == client_id)
    )
    return dict(rows.tuples().all())


def _error(resp: object) -> tuple[int, str]:
    return resp.status_code, resp.json()["errors"][0]["code"]  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


async def test_a_client_is_listed_in_its_projects_and_in_no_other(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    third = ProjectFactory.build(key="CLATHIRD", identifier="cla-third", name="Third", is_public=False)
    db_session.add(third)
    await db_session.flush()
    db_session.add(EnabledModule(project_id=third.id, name="issue_tracking"))
    manager_role = await db_session.scalar(select(Role).where(Role.name == "CLA Manager"))
    assert manager_role is not None
    await join(db_session, world.user("manager"), third, manager_role)
    await db_session.commit()
    clear_role_cache(db_session)

    await make_client(client, world, "Harbour Lines", who="manager", projects=both(world))
    await make_client(client, world, "Orchard Foods")
    assert await names(client, world, "manager", clients_of(world.project.key)) == ["Harbour Lines", "Orchard Foods"]
    assert await names(client, world, "manager", clients_of(world.other.key)) == ["Harbour Lines"]
    assert await names(client, world, "manager", clients_of(third.key)) == []


async def test_a_reader_sees_the_clients_of_their_projects_only(client: AsyncClient, world: World) -> None:
    shared = await make_client(client, world, "Harbour Lines", who="manager", projects=both(world), notes=NOTES)
    hidden = await make_client(client, world, "Orchard Foods", notes=NOTES)

    assert await names(client, world, "member", CLIENTS) == ["Harbour Lines", "Orchard Foods"]
    # ``other_member`` is in the other project only, and so is the key of ``scoped``, a member of both.
    for who in ("other_member", "scoped"):
        assert await names(client, world, who, CLIENTS) == ["Harbour Lines"], who
        assert await names(client, world, who, CLIENTS, q="orchard") == [], who
        assert await names(client, world, who, clients_of(world.other.key)) == ["Harbour Lines"], who
        seen = await call(client, world, who, "GET", f"{CLIENTS}{shared['key']}/")
        assert [p["key"] for p in seen.json()["projects"]] == [world.other.key], who
        missing = await call(client, world, who, "GET", f"{CLIENTS}no-such-client/")
        there = await call(client, world, who, "GET", f"{CLIENTS}{hidden['key']}/")
        assert there.status_code == missing.status_code == 404, who
        assert there.json()["errors"] == missing.json()["errors"], who
        assert (await call(client, world, who, "GET", clients_of(world.project.key))).status_code == 404, who
    assert await names(client, world, "outsider", CLIENTS) == []
    assert await names(client, world, "admin", CLIENTS) == ["Harbour Lines", "Orchard Foods"]


async def test_a_limited_key_of_an_administrator_stays_in_its_projects(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await make_client(client, world, "Harbour Lines", who="manager", projects=both(world))
    hidden = await make_client(client, world, "Orchard Foods", notes=NOTES)
    _key, raw = await ApiKeyService().create_key(
        db_session, world.user("admin").id, "limited", scopes={"projects": [world.other.id]}, check_scope_access=False
    )
    world.keys["limited_admin"] = raw
    await db_session.commit()
    assert await names(client, world, "limited_admin", CLIENTS) == ["Harbour Lines"]
    path = f"{CLIENTS}{hidden['key']}/"
    assert (await call(client, world, "limited_admin", "GET", path)).status_code == 404
    body = {"archived": True, "lock_version": hidden["lock_version"]}
    assert (await call(client, world, "limited_admin", "PATCH", path, json=body)).status_code == 404


async def test_reading_needs_view_issues_and_a_sign_in(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await make_client(client, world, "Harbour Lines")
    assert await names(client, world, "issues_only", clients_of(world.project.key)) == ["Harbour Lines"]
    role = await db_session.scalar(select(Role).where(Role.name == "CLA Viewer"))
    assert role is not None
    role.permissions = ["view_meetings", "view_conversations"]
    world.project.is_public = True
    world.project.anonymous_permissions = ["view_issues"]
    await db_session.commit()
    clear_role_cache(db_session)
    assert (await call(client, world, "member", "GET", clients_of(world.project.key))).status_code == 404
    assert await names(client, world, "member", CLIENTS) == []
    for path in (CLIENTS, clients_of(world.project.key), f"{CLIENTS}harbour-lines/"):
        resp = await call(client, world, None, "GET", path)
        assert "Harbour" not in resp.text and resp.status_code in (401, 404), path


async def test_notes_are_for_those_who_manage_the_client(client: AsyncClient, world: World) -> None:
    made = await make_client(client, world, "Harbour Lines", notes=NOTES)
    path = f"{CLIENTS}{made['key']}/"
    for who in ("author", "agent_for_author", "autonomous", "admin"):
        got = (await call(client, world, who, "GET", path)).json()
        assert (got["notes"], got["can_manage"]) == (NOTES, True), who
    # The agent of ``member`` holds the permission, its person does not.
    for who in ("member", "issues_only", "agent"):
        got = (await call(client, world, who, "GET", path)).json()
        assert (got["name"], got["notes"], got["can_manage"]) == ("Harbour Lines", None, False), who
        assert NOTES not in (await call(client, world, who, "GET", CLIENTS)).text, who


# ---------------------------------------------------------------------------
# Making and changing
# ---------------------------------------------------------------------------


async def test_names_and_keys_are_unique(client: AsyncClient, world: World) -> None:
    first = await make_client(client, world, "  Harbour \n Lines ")
    assert (first["name"], first["key"]) == ("Harbour Lines", "harbour-lines")
    again = await call(client, world, "author", "POST", CLIENTS, json={"name": "HARBOUR lines", "projects": of(world)})
    assert _error(again) == (409, "client_name_exists")
    # The name is taken for somebody who cannot see that client too, and the answer names no project.
    await make_client(client, world, "Café")
    for same in ("Harbour\u200b \u202eLines", "Har\u00adbour Lines", "Cafe\u200b\u0301"):
        lookalike = {"name": same, "projects": of(world)}
        refused = await call(client, world, "author", "POST", CLIENTS, json=lookalike)
        assert _error(refused) == (409, "client_name_exists"), ascii(same)
    body = {"name": "harbour lines", "projects": [{"key": world.other.key}]}
    unseen = await call(client, world, "other_member", "POST", CLIENTS, json=body)
    assert _error(unseen) == (409, "client_name_exists") and world.project.key not in unseen.text.replace(
        world.other.key, ""
    )
    assert re.fullmatch(r"harbour-lines-[0-9a-f]{6}", (await make_client(client, world, "Harbour-Lines"))["key"])
    assert (await make_client(client, world, "บริษัท ท่าเรือ"))["key"] == "client"
    assert (await make_client(client, world, "Given", key="given-key"))["key"] == "given-key"
    taken = {"name": "Other", "key": "given-key", "projects": of(world)}
    assert _error(await call(client, world, "author", "POST", CLIENTS, json=taken)) == (409, "client_key_exists")
    assert len(await names(client, world, "author", CLIENTS)) == 5


@pytest.mark.parametrize(
    "fields",
    [
        {"name": " \n "},
        {"name": "x" * 201},
        {"name": "\u0958" * 200},  # 400 characters once composed
        {"key": "Not A Key"},
        {"projects": []},
        {"projects": [{"key": "NOSUCH"}]},
        {"color": "red"},
    ],
)
async def test_a_bad_client_is_refused(client: AsyncClient, world: World, fields: dict) -> None:
    body = {"name": "Harbour Lines", "projects": of(world), **fields}
    assert (await call(client, world, "author", "POST", CLIENTS, json=body)).status_code == 422
    assert await names(client, world, "admin", CLIENTS) == []


async def test_a_hidden_project_is_refused_like_a_missing_one(client: AsyncClient, world: World) -> None:
    answers = []
    for key in (world.other.key, "NOSUCH"):
        body = {"name": "Harbour Lines", "projects": [*of(world), {"key": key}]}
        resp = await call(client, world, "author", "POST", CLIENTS, json=body)
        answers.append((resp.status_code, resp.text.replace(key, "KEY").split('"meta"')[0]))
    assert answers[0][0] == 422 and answers[0] == answers[1]


async def test_changes_need_manage_clients(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    made = await make_client(client, world, "Harbour Lines")
    path, version = f"{CLIENTS}{made['key']}/", made["lock_version"]
    calls = [
        ("POST", CLIENTS, {"name": "New", "projects": of(world)}),
        ("PATCH", path, {"name": "New", "lock_version": version}),
        ("PATCH", path, {"archived": True, "lock_version": version}),
        ("PUT", f"{path}projects/", {"projects": of(world, dedicated=True), "lock_version": version}),
    ]
    for method, url, body in calls:
        for who in ("member", "issues_only"):
            assert (await call(client, world, who, method, url, json=body)).status_code == 403, (who, method)
        await forget_audit_throttle()
        refused = await call(client, world, "agent", method, url, json=body)
        assert _error(refused) == (403, "on_behalf_of_not_permitted"), method
        assert (await call(client, world, "other_member", method, url, json=body)).status_code in (404, 422), method
    rows = await db_session.scalars(
        select(SecurityAuditLog).where(SecurityAuditLog.event_type == "on_behalf_of_refused")
    )
    assert {row.permission for row in rows} == {"manage_clients"}
    now = (await call(client, world, "author", "GET", path)).json()
    assert now == made


async def test_agents_write_with_the_rights_of_their_person(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    for who, name in (("agent_for_author", "Harbour Lines"), ("autonomous", "Orchard Foods")):
        made = await make_client(client, world, name, who=who)
        done = await change(client, world, who, made, notes=NOTES)
        assert done["notes"] == NOTES
    rows = list(
        await db_session.scalars(
            select(SecurityAuditLog)
            .where(SecurityAuditLog.event_type == "client_created")
            .order_by(SecurityAuditLog.id)
        )
    )
    assert rows[0].details["on_behalf_of"] == world.user("author").id
    assert rows[1].details["autonomous"] is True


async def test_an_update_needs_the_current_version_and_is_audited_without_text(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    made = await make_client(client, world, "Harbour Lines")
    path = f"{CLIENTS}{made['key']}/"
    renamed = await change(client, world, "author", made, name="Harbour Group", notes=NOTES)
    assert (renamed["name"], renamed["key"]) == ("Harbour Group", "harbour-lines")
    assert renamed["lock_version"] > made["lock_version"]
    stale = {"name": "Old", "lock_version": made["lock_version"]}
    assert _error(await call(client, world, "author", "PATCH", path, json=stale)) == (409, "conflict_lock_version")
    same = await change(client, world, "author", made, name="Harbour Group")
    assert same["lock_version"] == renamed["lock_version"]
    await make_client(client, world, "Orchard Foods")
    taken = {"name": "orchard foods", "lock_version": same["lock_version"]}
    assert _error(await call(client, world, "author", "PATCH", path, json=taken)) == (409, "client_name_exists")
    for bad in ({"name": None}, {"archived": None}, {"home_project": None}, {"key": "new"}):
        body = {**bad, "lock_version": same["lock_version"]}
        assert (await call(client, world, "author", "PATCH", path, json=body)).status_code == 422, bad

    rows = list(
        await db_session.scalars(
            select(SecurityAuditLog)
            .where(SecurityAuditLog.event_type.like("client_%"), SecurityAuditLog.resource_id == made["id"])
            .order_by(SecurityAuditLog.id)
        )
    )
    assert [(row.event_type, row.details.get("changed")) for row in rows] == [
        ("client_created", None),
        ("client_updated", ["name", "notes"]),
    ]
    assert "Harbour" not in str([row.details for row in rows]) and NOTES not in str([row.details for row in rows])


async def test_an_archived_client_leaves_the_pickers_and_keeps_its_chats_and_key(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    made = await make_client(client, world, "Harbour Lines")
    first = await create_chat(client, world)
    await _set_client(client, world, first["number"], made["id"])
    gone = await change(client, world, "author", made, archived=True)
    assert gone["archived_at"] is not None
    for path in (CLIENTS, clients_of(world.project.key)):
        assert await names(client, world, "author", path) == []
        assert await names(client, world, "author", path, archived=True) == ["Harbour Lines"]
    shown = (await call(client, world, "author", "GET", chat(world, first["number"]))).json()["client"]
    assert shown["name"] == "Harbour Lines" and shown["archived_at"] is not None

    second = await create_chat(client, world)
    refused = await _try_client(client, world, second["number"], made["id"])
    assert refused.status_code == 422 and (await chat_row(db_session, world, second["number"])).client_id is None
    body = {"name": "Newcomer", "key": made["key"], "projects": of(world)}
    assert _error(await call(client, world, "author", "POST", CLIENTS, json=body)) == (409, "client_key_exists")
    back = await change(client, world, "author", made, archived=False)
    assert back["archived_at"] is None and await names(client, world, "author", CLIENTS) == ["Harbour Lines"]
    events = await db_session.scalars(
        select(SecurityAuditLog.event_type)
        .where(SecurityAuditLog.event_type.like("client_%"))
        .order_by(SecurityAuditLog.id)
    )
    assert list(events) == ["client_created", "client_archived", "client_updated"]


# ---------------------------------------------------------------------------
# Links to projects
# ---------------------------------------------------------------------------


async def test_replacing_links_keeps_those_the_caller_cannot_see(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    made = await make_client(client, world, "Harbour Lines", who="manager", projects=both(world))
    path = f"{CLIENTS}{made['key']}/projects/"
    body = {"projects": of(world, dedicated=True), "lock_version": made["lock_version"]}
    done = await call(client, world, "author", "PUT", path, json=body)
    assert done.status_code == 200, done.text
    assert done.json()["projects"] == [{"key": world.project.key, "name": world.project.name, "dedicated": True}]
    assert done.json()["lock_version"] > made["lock_version"]
    assert await _links(db_session, made["id"]) == {world.project.id: True, world.other.id: False}
    assert (await call(client, world, "author", "PUT", path, json=body)).status_code == 409

    body = {"projects": of(world), "lock_version": done.json()["lock_version"]}
    done = await call(client, world, "manager", "PUT", path, json=body)
    assert done.status_code == 200 and await _links(db_session, made["id"]) == {world.project.id: False}


async def test_nobody_gets_a_client_by_linking_it_to_their_own_project(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """``other_member`` manages clients in the other project and only reads this one."""
    viewer = await db_session.scalar(select(Role).where(Role.name == "CLA Issues only"))
    assert viewer is not None
    await join(db_session, world.user("other_member"), world.project, viewer)
    await db_session.commit()
    clear_role_cache(db_session)
    made = await make_client(client, world, "Harbour Lines")
    path, version = f"{CLIENTS}{made['key']}/", made["lock_version"]
    assert (await call(client, world, "other_member", "GET", path)).status_code == 200
    body = {"projects": both(world), "lock_version": version}
    assert (await call(client, world, "other_member", "PUT", f"{path}projects/", json=body)).status_code == 403
    assert await _links(db_session, made["id"]) == {world.project.id: False}

    # Linked to both by somebody who may, it is still changed in its home project only: not even their own link.
    linked = await call(client, world, "manager", "PUT", f"{path}projects/", json=body)
    version = linked.json()["lock_version"]
    for projects in ([{"key": world.other.key}], of(world), both(world)):
        body = {"projects": projects, "lock_version": version}
        assert (await call(client, world, "other_member", "PUT", f"{path}projects/", json=body)).status_code == 403
    assert await _links(db_session, made["id"]) == {world.project.id: False, world.other.id: False}


async def test_only_the_home_project_changes_a_client(client: AsyncClient, world: World) -> None:
    made = await make_client(client, world, "Harbour Lines", who="manager", projects=both(world), notes=NOTES)
    assert (made["home_project"], made["has_home"]) == (world.project.key, True)
    path, version = f"{CLIENTS}{made['key']}/", made["lock_version"]
    # ``other_member`` manages clients in the other project, and is not told the name of the home.
    seen = await call(client, world, "other_member", "GET", path)
    shown = seen.json()
    assert (shown["home_project"], shown["has_home"], shown["can_manage"], shown["notes"]) == (None, True, False, None)
    assert [p["key"] for p in shown["projects"]] == [world.other.key]
    refused = []
    for body in ({"name": "New"}, {"archived": True}, {"notes": "New"}, {"home_project": world.other.key}):
        resp = await call(client, world, "other_member", "PATCH", path, json={**body, "lock_version": version})
        assert resp.status_code == 403, body
        refused.append(resp)
    assert all(world.project.key not in resp.text.replace(world.other.key, "") for resp in refused)
    assert (await call(client, world, "author", "GET", path)).json()["can_manage"] is True
    number = (await create_chat(client, world))["number"]
    await _set_client(client, world, number, made["id"])  # to use it takes no more than the link


async def test_the_home_moves_only_between_linked_projects_of_one_manager(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    made = await make_client(client, world, "Harbour Lines")
    path = f"{CLIENTS}{made['key']}/"

    async def move(who: str, key: str) -> tuple[int, str | None]:
        now = (await call(client, world, "admin", "GET", path)).json()["lock_version"]
        resp = await call(client, world, who, "PATCH", path, json={"home_project": key, "lock_version": now})
        return resp.status_code, (resp.json().get("home_project") if resp.status_code == 200 else None)

    assert await move("manager", world.other.key) == (422, None)  # not linked
    body = {"projects": both(world), "lock_version": made["lock_version"]}
    assert (await call(client, world, "manager", "PUT", f"{path}projects/", json=body)).status_code == 200
    viewer = await db_session.scalar(select(Role).where(Role.name == "CLA Issues only"))
    assert viewer is not None
    assert await move("author", world.other.key) == (422, None)  # the same as a project that does not exist
    await join(db_session, world.user("author"), world.other, viewer)
    await db_session.commit()
    clear_role_cache(db_session)
    assert await move("author", world.other.key) == (403, None)  # sees it, but manages no clients there
    assert await move("manager", world.other.key) == (200, world.other.key)
    assert await move("author", world.project.key) == (403, None)
    log = select(SecurityAuditLog).where(SecurityAuditLog.event_type.like("client_%"))
    row = (await db_session.scalars(log.order_by(SecurityAuditLog.id.desc()).limit(1))).one()
    assert (row.event_type, row.details["changed"], row.details["home_project_id"]) == (
        "client_updated",
        ["home_project_id"],
        world.other.id,
    )

    version = (await call(client, world, "admin", "GET", path)).json()["lock_version"]
    body = {"projects": of(world), "lock_version": version}
    for who in ("manager", "admin"):  # the home cannot be unlinked
        assert (await call(client, world, who, "PUT", f"{path}projects/", json=body)).status_code == 422, who
    # The home project ends the link of a project where its manager only reads.
    reader = await db_session.scalar(select(Role).where(Role.name == "CLA Issues only"))
    assert reader is not None
    await join(db_session, world.user("other_member"), world.project, reader)
    await db_session.commit()
    clear_role_cache(db_session)
    body = {"projects": [{"key": world.other.key}], "lock_version": version}
    done = await call(client, world, "other_member", "PUT", f"{path}projects/", json=body)
    assert done.status_code == 200 and await _links(db_session, made["id"]) == {world.other.id: False}


async def test_a_home_without_issue_tracking_leaves_the_client_to_administrators(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    made = await make_client(client, world, "Harbour Lines")
    await db_session.execute(
        delete(EnabledModule).where(
            EnabledModule.project_id == world.project.id, EnabledModule.name == "issue_tracking"
        )
    )
    await db_session.commit()
    clear_role_cache(db_session)
    path = f"{CLIENTS}{made['key']}/"
    assert (await call(client, world, "author", "GET", path)).status_code == 404
    now = (await call(client, world, "admin", "GET", path)).json()
    assert (now["home_project"], now["can_manage"]) == (world.project.key, True)
    assert [p["key"] for p in now["projects"]] == [world.project.key]
    body = {"projects": [{"key": world.other.key}], "lock_version": now["lock_version"]}
    left_out = await call(client, world, "admin", "PUT", f"{path}projects/", json=body)
    assert left_out.status_code == 422 and "stays linked" in left_out.json()["errors"][0]["message"]
    same = await change(client, world, "admin", made, home_project=world.project.key, name="Harbour Group")
    body = {"projects": both(world), "lock_version": same["lock_version"]}
    assert (await call(client, world, "admin", "PUT", f"{path}projects/", json=body)).status_code == 200
    assert await _links(db_session, made["id"]) == {world.project.id: False, world.other.id: False}
    assert (await change(client, world, "admin", made, home_project=world.other.key))["home_project"] == world.other.key


async def test_agents_and_limited_keys_need_the_home_project(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The person of ``helper`` manages clients in the other project only, its account in both."""
    editor = await db_session.scalar(select(Role).where(Role.name == "CLA Editor"))
    viewer = await db_session.scalar(select(Role).where(Role.name == "CLA Issues only"))
    assert editor is not None and viewer is not None
    person = world.user("other_member")
    await join(db_session, person, world.project, viewer)
    helper = ServiceAccountFactory.build(login="cla_helper", status="active", works_for_id=person.id)
    db_session.add(helper)
    await db_session.flush()
    for project in (world.project, world.other):
        await join(db_session, helper, project, editor)
    world.users["helper"] = helper
    for who, owner, scopes in (
        ("helper", helper, None),
        ("limited", world.user("manager"), {"projects": [world.other.id]}),
    ):
        _key, world.keys[who] = await ApiKeyService().create_key(
            db_session, owner.id, who, scopes=scopes, check_scope_access=False
        )
    await db_session.commit()
    clear_role_cache(db_session)
    made = await make_client(client, world, "Harbour Lines", who="manager", projects=both(world), notes=NOTES)
    path = f"{CLIENTS}{made['key']}/"
    for who, home in (("helper", world.project.key), ("limited", None)):
        got = (await call(client, world, who, "GET", path)).json()
        assert (got["can_manage"], got["notes"], got["home_project"]) == (False, None, home), who
        body = {"name": "New", "lock_version": made["lock_version"]}
        assert (await call(client, world, who, "PATCH", path, json=body)).status_code == 403, who


async def test_a_new_client_names_its_home(client: AsyncClient, world: World) -> None:
    made = await make_client(
        client, world, "Harbour Lines", who="manager", projects=both(world), home_project=world.other.key
    )
    assert made["home_project"] == world.other.key
    body = {"name": "Orchard Foods", "projects": of(world), "home_project": world.other.key}
    refused = await call(client, world, "manager", "POST", CLIENTS, json=body)
    assert refused.status_code == 422 and refused.json()["errors"][0]["field"] == "home_project"


async def test_a_deleted_home_leaves_the_client_in_use_and_to_administrators(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    made = await make_client(
        client, world, "Harbour Lines", who="manager", projects=both(world), home_project=world.other.key
    )
    number = (await create_chat(client, world))["number"]
    await _set_client(client, world, number, made["id"])
    await make_client(client, world, "Orchard Foods")
    await request_and_purge(db_session, world.other, world.user("admin"))
    await db_session.commit()
    path = f"{CLIENTS}{made['key']}/"
    for who in ("author", "manager"):
        now = (await call(client, world, who, "GET", path)).json()
        assert (now["home_project"], now["has_home"], now["can_manage"]) == (None, False, False), who
        body = {"home_project": world.project.key, "lock_version": now["lock_version"]}
        assert (await call(client, world, who, "PATCH", path, json=body)).status_code == 403, who
    assert (await call(client, world, "author", "GET", chat(world, number))).json()["client"]["id"] == made["id"]
    assert await names(client, world, "admin", CLIENTS, without_home=True) == ["Harbour Lines"]
    given = await change(client, world, "admin", made, home_project=world.project.key)
    assert (given["home_project"], given["has_home"]) == (world.project.key, True)
    assert (await call(client, world, "author", "GET", path)).json()["can_manage"] is True


async def test_a_project_is_dedicated_to_one_client(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await make_client(client, world, "Harbour Lines", projects=of(world, dedicated=True))
    second = await make_client(client, world, "Orchard Foods")
    body = {"projects": of(world, dedicated=True), "lock_version": second["lock_version"]}
    resp = await call(client, world, "author", "PUT", f"{CLIENTS}{second['key']}/projects/", json=body)
    assert _error(resp) == (409, "project_dedicated")
    assert await _links(db_session, second["id"]) == {world.project.id: False}


# ---------------------------------------------------------------------------
# Chats and external participants
# ---------------------------------------------------------------------------


async def _try_client(client: AsyncClient, world: World, number: int, client_id: int | None, who: str = "author"):
    now = (await call(client, world, who, "GET", chat(world, number))).json()
    body = {"client_id": client_id, "lock_version": now["lock_version"]}
    return await call(client, world, who, "PATCH", chat(world, number), json=body)


async def _set_client(client: AsyncClient, world: World, number: int, client_id: int | None) -> dict:
    resp = await _try_client(client, world, number, client_id)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_a_chat_takes_only_a_client_of_its_project(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    ours = await make_client(client, world, "Harbour Lines")
    theirs = await make_client(client, world, "Orchard Foods", who="other_member", projects=[{"key": world.other.key}])
    number = (await create_chat(client, world))["number"]
    await create_chat(client, world)
    done = await _set_client(client, world, number, ours["id"])
    assert done["client"] == {"id": ours["id"], "key": "harbour-lines", "name": "Harbour Lines", "archived_at": None}

    answers = [await _try_client(client, world, number, wrong) for wrong in (theirs["id"], 2_000_000_000)]
    assert [resp.status_code for resp in answers] == [422, 422]
    assert answers[0].json()["errors"] == answers[1].json()["errors"] and "Orchard" not in answers[0].text
    row = await chat_row(db_session, world, number)
    assert (row.client_id, row.lock_version) == (ours["id"], done["lock_version"])

    listed = await call(client, world, "author", "GET", chats(world), params={"client": ours["id"]})
    assert [(i["number"], i["client"]["name"]) for i in listed.json()["items"]] == [(number, "Harbour Lines")]
    assert (await _set_client(client, world, number, None))["client"] is None


async def test_a_chat_shows_its_client_only_while_the_project_has_it(client: AsyncClient, world: World) -> None:
    made = await make_client(
        client, world, "Harbour Lines", who="manager", projects=both(world), home_project=world.other.key
    )
    number = (await create_chat(client, world))["number"]
    await _set_client(client, world, number, made["id"])
    body = {"projects": [{"key": world.other.key}], "lock_version": made["lock_version"]}
    gone = await call(client, world, "manager", "PUT", f"{CLIENTS}{made['key']}/projects/", json=body)
    assert gone.status_code == 200, gone.text
    seen = await call(client, world, "author", "GET", chat(world, number))
    assert seen.json()["client"] is None and "Harbour Lines" not in seen.text
    listed = await call(client, world, "author", "GET", chats(world), params={"client": made["id"]})
    assert (listed.json()["total_count"], listed.json()["items"]) == (0, [])
    # The id the chat still has is refused like any other that is not the project's.
    assert (await _try_client(client, world, number, made["id"])).status_code == 422
    assert (await _set_client(client, world, number, None))["client"] is None


async def test_who_opens_a_chat_sees_its_client_and_an_archived_one_can_stay(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    made = await make_client(client, world, "Harbour Lines")
    number = (await create_chat(client, world, access="project"))["number"]
    done = await _set_client(client, world, number, made["id"])
    await change(client, world, "author", made, archived=True)
    body = {"client_id": made["id"], "title": "Renamed", "lock_version": done["lock_version"]}
    kept = await call(client, world, "author", "PATCH", chat(world, number), json=body)
    assert kept.status_code == 200 and kept.json()["client"]["id"] == made["id"]

    role = await db_session.scalar(select(Role).where(Role.name == "CLA Viewer"))
    assert role is not None
    role.permissions = ["view_conversations"]
    await db_session.commit()
    clear_role_cache(db_session)
    seen = await call(client, world, "member", "GET", chat(world, number))
    assert seen.json()["client"]["name"] == "Harbour Lines"
    assert await names(client, world, "member", CLIENTS) == []


async def test_an_agent_gives_a_chat_only_clients_its_person_may_see(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    made = await make_client(client, world, "Harbour Lines")
    role = Role(name="CLA Chats", permissions=["view_conversations", "manage_conversations"], builtin=0)
    db_session.add(role)
    await db_session.flush()
    membership = await db_session.scalar(
        select(MemberRole)
        .join(Member, Member.id == MemberRole.member_id)
        .where(Member.user_id == world.user("member").id)
    )
    assert membership is not None
    membership.role_id = role.id
    await db_session.commit()
    clear_role_cache(db_session)
    number = (await create_chat(client, world, access="project"))["number"]
    assert (await _try_client(client, world, number, made["id"], who="agent")).status_code == 422
    assert (await chat_row(db_session, world, number)).client_id is None
    assert (await _try_client(client, world, number, made["id"], who="agent_for_author")).status_code == 200


async def test_the_client_list_tells_nothing_of_a_hidden_chat(client: AsyncClient, world: World) -> None:
    made = await make_client(client, world, "Harbour Lines")
    number = (await create_chat(client, world, title="Secret rollout", members=["participant"]))["number"]
    await _set_client(client, world, number, made["id"])
    answers = {}
    for who in ("participant", "member"):
        seen = [
            await call(client, world, who, "GET", path)
            for path in (CLIENTS, f"{CLIENTS}{made['key']}/", clients_of(world.project.key))
        ]
        answers[who] = [{k: v for k, v in resp.json().items() if k != "meta"} for resp in seen]
        assert all(resp.status_code == 200 and "Secret rollout" not in resp.text for resp in seen), who
        listed = await call(client, world, who, "GET", chats(world), params={"client": made["id"]})
        assert listed.json()["total_count"] == (1 if who == "participant" else 0)
    assert answers["participant"] == answers["member"]


async def test_an_external_participant_belongs_to_a_client_of_the_project(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    ours = await make_client(client, world, "Harbour Lines")
    theirs = await make_client(client, world, "Orchard Foods", who="other_member", projects=[{"key": world.other.key}])
    people = f"/api/v1/projects/{world.project.key}/external-participants/"
    refused = await call(client, world, "author", "POST", people, json={"name": "Dana", "client_id": theirs["id"]})
    assert refused.status_code == 422
    assert (await call(client, world, "author", "GET", people)).json()["total_count"] == 0
    made = await call(client, world, "author", "POST", people, json={"name": "Dana", "client_id": ours["id"]})
    assert made.status_code == 201 and made.json()["client"]["name"] == "Harbour Lines"
    path = f"{people}{made.json()['id']}/"
    assert (await call(client, world, "author", "PATCH", path, json={"client_id": theirs["id"]})).status_code == 422
    kept = await call(client, world, "author", "PATCH", path, json={"organisation": "Harbour"})
    assert kept.json()["client"]["id"] == ours["id"]

    role = await db_session.scalar(select(Role).where(Role.name == "CLA Viewer"))
    assert role is not None
    for permissions, shown in ((["view_issues", "view_meetings"], "Harbour Lines"), (["view_meetings"], None)):
        role.permissions = permissions
        await db_session.commit()
        clear_role_cache(db_session)
        seen = (await call(client, world, "member", "GET", path)).json()
        assert seen["name"] == "Dana" and (seen["client"] or {}).get("name") == shown
    await db_session.execute(delete(ClientProject).where(ClientProject.client_id == ours["id"]))
    await db_session.commit()
    assert (await call(client, world, "author", "GET", path)).json()["client"] is None
    assert (await call(client, world, "author", "PATCH", path, json={"client_id": ours["id"]})).status_code == 422
    cleared = await call(client, world, "author", "PATCH", path, json={"client_id": None})
    assert cleared.json()["client"] is None


@pytest.mark.parametrize("pending", [True, False])
async def test_a_deleted_project_leaves_the_client_to_administrators(
    client: AsyncClient, db_session: AsyncSession, world: World, pending: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = await make_client(client, world, "Harbour Lines", who="other_member", projects=[{"key": world.other.key}])
    monkeypatch.setattr(project_purge, "publish", lambda _: None)
    if pending:
        await project_purge.request_purge(db_session, world.other, world.user("admin"), None)
    else:
        await request_and_purge(db_session, world.other, world.user("admin"))
    await db_session.commit()
    assert await names(client, world, "other_member", CLIENTS) == []
    assert await names(client, world, "scoped", CLIENTS) == []
    assert await names(client, world, "admin", CLIENTS) == ["Harbour Lines"]
    body = {"projects": of(world), "lock_version": made["lock_version"]}
    done = await call(client, world, "admin", "PUT", f"{CLIENTS}{made['key']}/projects/", json=body)
    assert done.status_code == 200, done.text
    assert await names(client, world, "author", CLIENTS) == ["Harbour Lines"]
    assert await db_session.scalar(select(Client.id).where(Client.id == made["id"])) is not None
    given = await change(client, world, "admin", made, home_project=world.project.key)
    assert given["home_project"] == world.project.key
    assert (await _links(db_session, made["id"])) == {
        world.project.id: False,
        **({world.other.id: False} if pending else {}),
    }
