"""A project's setup and wiki page tags over REST, written by an agent acting for a person.

World: ``on_behalf_setup_world``. Versions (``manage_versions``), sprints
(``manage_sprints``, completing one included: it moves the open issues out
of the sprint), the tag vocabulary, metadata schemas and the project's
settings, modules and members (``manage_project``) and the tags of a wiki
page (``manage_wiki`` and the page in sight) are refused with 403
``on_behalf_of_not_permitted`` (audited, nothing stored) when the person the
agent works for could not make the change, though the agent itself could. A
person who cannot reach the project at all (``priya``) makes it a 404 for the
agent, audited the same way: an agent reaches only what its person reaches.
An agent for a member and an autonomous agent work as before; people signed
in keep their own rules.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.member import Member
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.services.api_key_service import ApiKeyService
from tests.integration.on_behalf_rest import (
    audited_permissions,
    denied_by_own_rules,
    refused,
    refused_for,
    send,
)
from tests.integration.on_behalf_setup_world import (
    ADMIN_ALLOWED,
    ADMIN_BARRED,
    ALLOWED,
    BARRED,
    SCHEMA,
    SETUP,
    Setup,
    build_setup_world,
    counts,
    issue_sprint,
    page_tag_names,
    stored_schema,
    stored_sprint,
    stored_tag,
    stored_version,
)
from tests.integration.on_behalf_writes_world import REFUSED, grant, refusals

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def setup(db_session: AsyncSession) -> Setup:
    return await build_setup_world(db_session, "OPS")


async def _modules(db: AsyncSession, project_id: int) -> list[str]:
    stmt = select(EnabledModule.name).where(EnabledModule.project_id == project_id)
    return sorted(await db.scalars(stmt.execution_options(populate_existing=True)))


async def _is_member(db: AsyncSession, project_id: int, user_id: int) -> bool:
    stmt = select(Member.id).where(Member.project_id == project_id, Member.user_id == user_id)
    return await db.scalar(stmt) is not None


async def _reader_role_id(db: AsyncSession) -> int:
    role_id = await db.scalar(select(Role.id).where(Role.name == "OPS Reader"))
    assert role_id is not None
    return role_id


# ---------------------------------------------------------------------------
# Versions
# ---------------------------------------------------------------------------


async def test_system_sharing_requires_instance_administration(
    client: AsyncClient, db_session: AsyncSession, setup: Setup
) -> None:
    w = setup.w
    base = f"/projects/{w.home.key}/versions/"
    path = f"{base}{setup.version_id}/"
    await grant(db_session, w, ADMIN_BARRED, "home", SETUP)
    await grant(db_session, w, "dana", "home", SETUP)
    _, w.keys["scoped_admin"] = await ApiKeyService().create_key(
        db_session, w.user(ADMIN_ALLOWED).id, "scoped version manager", scopes={"projects": [w.home.key]}
    )
    await db_session.commit()

    for who in ("alex", ADMIN_BARRED, "scoped_admin"):
        create = await send(client, w, who, "POST", base, json={"name": "Shared", "sharing": "system"})
        update = await send(client, w, who, "PATCH", path, json={"sharing": "system"})
        for response in (create, update):
            if who == ADMIN_BARRED:
                refused(response)
                continue
            assert response.status_code == 403, response.text
            error = response.json()["errors"][0]
            assert (error["code"], error["field"]) == ("permission_denied", "sharing"), response.text
    rows = await refusals(db_session, w.user(ADMIN_BARRED))
    assert rows and {(row.permission, row.details["reason"]) for row in rows} == {("admin", REFUSED)}

    response = await send(client, w, ADMIN_ALLOWED, "POST", base, json={"name": "Shared", "sharing": "system"})
    assert response.status_code == 201 and response.json()["sharing"] == "system", response.text
    response = await send(client, w, ADMIN_ALLOWED, "PATCH", path, json={"sharing": "system"})
    assert response.status_code == 200 and response.json()["sharing"] == "system", response.text
    response = await send(client, w, "alex", "PATCH", path, json={"name": "Retain the scope"})
    assert response.status_code == 200 and response.json()["sharing"] == "system", response.text
    assert response.json()["name"] == "Retain the scope"
    response = await send(client, w, "alex", "PATCH", path, json={"status": "closed", "sharing": "system"})
    assert response.status_code == 200 and response.json()["sharing"] == "system", response.text
    assert response.json()["status"] == "closed"
    response = await send(client, w, "scoped_admin", "PATCH", path, json={"sharing": "none"})
    assert response.status_code == 200 and response.json()["sharing"] == "none", response.text


@pytest.mark.parametrize("who", BARRED)
async def test_version_writes_are_refused_when_the_person_may_not(
    client: AsyncClient, db_session: AsyncSession, setup: Setup, who: str
) -> None:
    s, w = setup, setup.w
    before = await counts(db_session, s)
    base = f"/projects/{w.home.key}/versions/"
    refused_for(who, await send(client, w, who, "POST", base, json={"name": "v2"}))
    refused_for(who, await send(client, w, who, "PATCH", f"{base}{s.version_id}/", json={"name": "renamed"}))
    refused_for(who, await send(client, w, who, "DELETE", f"{base}{s.version_id}/"))
    assert await counts(db_session, s) == before
    version = await stored_version(db_session, s.version_id)
    assert version is not None and version.name == "v1"
    rows = await refusals(db_session, w.user(who))
    assert rows and {r.permission for r in rows} == audited_permissions(who, "manage_versions")


@pytest.mark.parametrize("who", ALLOWED)
async def test_version_writes_work_for_an_agent_of_a_member_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, setup: Setup, who: str
) -> None:
    s, w = setup, setup.w
    base = f"/projects/{w.home.key}/versions/"
    resp = await send(client, w, who, "POST", base, json={"name": "v2"})
    assert resp.status_code == 201, resp.text
    resp = await send(client, w, who, "PATCH", f"{base}{s.version_id}/", json={"name": "renamed"})
    assert resp.status_code == 200, resp.text
    version = await stored_version(db_session, s.version_id)
    assert version is not None and version.name == "renamed"
    assert (await send(client, w, who, "DELETE", f"{base}{s.version_id}/")).status_code == 204
    assert await stored_version(db_session, s.version_id) is None


# ---------------------------------------------------------------------------
# Sprints
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", BARRED)
async def test_sprint_writes_are_refused_when_the_person_may_not(
    client: AsyncClient, db_session: AsyncSession, setup: Setup, who: str
) -> None:
    s, w = setup, setup.w
    before = await counts(db_session, s)
    base = f"/projects/{w.home.key}/sprints/"
    refused_for(who, await send(client, w, who, "POST", base, json={"name": "Later"}))
    refused_for(who, await send(client, w, who, "PATCH", f"{base}{s.planned_sprint_id}/", json={"name": "renamed"}))
    refused_for(who, await send(client, w, who, "POST", f"{base}{s.planned_sprint_id}/start/"))
    refused_for(who, await send(client, w, who, "POST", f"{base}{s.active_sprint_id}/complete/"))
    refused_for(who, await send(client, w, who, "DELETE", f"{base}{s.planned_sprint_id}/"))
    assert await counts(db_session, s) == before
    planned = await stored_sprint(db_session, s.planned_sprint_id)
    active = await stored_sprint(db_session, s.active_sprint_id)
    assert planned is not None and (planned.name, planned.status) == ("Next", "planned")
    assert active is not None and active.status == "active"
    assert await issue_sprint(db_session, w.seed_id) == s.active_sprint_id
    rows = await refusals(db_session, w.user(who))
    assert rows and {r.permission for r in rows} == audited_permissions(who, "manage_sprints")


@pytest.mark.parametrize("who", ALLOWED)
async def test_sprint_writes_work_for_an_agent_of_a_member_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, setup: Setup, who: str
) -> None:
    s, w = setup, setup.w
    base = f"/projects/{w.home.key}/sprints/"
    resp = await send(client, w, who, "POST", base, json={"name": "Later"})
    assert resp.status_code == 201, resp.text
    later_id = resp.json()["id"]
    resp = await send(client, w, who, "PATCH", f"{base}{s.planned_sprint_id}/", json={"name": "renamed"})
    assert resp.status_code == 200, resp.text
    resp = await send(client, w, who, "POST", f"{base}{s.active_sprint_id}/complete/")
    assert resp.status_code == 200, resp.text
    assert await issue_sprint(db_session, w.seed_id) is None  # the open issue went to the backlog
    resp = await send(client, w, who, "POST", f"{base}{s.planned_sprint_id}/start/")
    assert resp.status_code == 200, resp.text
    assert (await send(client, w, who, "DELETE", f"{base}{later_id}/")).status_code == 204
    planned = await stored_sprint(db_session, s.planned_sprint_id)
    active = await stored_sprint(db_session, s.active_sprint_id)
    assert planned is not None and (planned.name, planned.status) == ("renamed", "active")
    assert active is not None and active.status == "completed"
    assert await stored_sprint(db_session, later_id) is None


# ---------------------------------------------------------------------------
# The tag vocabulary
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", BARRED)
async def test_tag_vocabulary_writes_are_refused_when_the_person_may_not(
    client: AsyncClient, db_session: AsyncSession, setup: Setup, who: str
) -> None:
    s, w = setup, setup.w
    before = await counts(db_session, s)
    base = f"/projects/{w.home.key}/tags/"
    refused_for(who, await send(client, w, who, "POST", base, json={"name": "fresh"}))
    refused_for(who, await send(client, w, who, "PATCH", f"{base}{s.tag_id}/", json={"name": "renamed"}))
    refused_for(who, await send(client, w, who, "DELETE", f"{base}{s.tag_id}/"))
    assert await counts(db_session, s) == before
    tag = await stored_tag(db_session, s.tag_id)
    assert tag is not None and tag.name == "kept"
    rows = await refusals(db_session, w.user(who))
    assert rows and {r.permission for r in rows} == audited_permissions(who, "manage_project")


@pytest.mark.parametrize("who", ALLOWED)
async def test_tag_vocabulary_writes_work_for_an_agent_of_a_member_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, setup: Setup, who: str
) -> None:
    s, w = setup, setup.w
    base = f"/projects/{w.home.key}/tags/"
    resp = await send(client, w, who, "POST", base, json={"name": "fresh"})
    assert resp.status_code == 201, resp.text
    resp = await send(client, w, who, "PATCH", f"{base}{s.tag_id}/", json={"name": "renamed"})
    assert resp.status_code == 200, resp.text
    tag = await stored_tag(db_session, s.tag_id)
    assert tag is not None and tag.name == "renamed"
    assert (await send(client, w, who, "DELETE", f"{base}{s.tag_id}/")).status_code == 204
    assert await stored_tag(db_session, s.tag_id) is None


# ---------------------------------------------------------------------------
# Metadata schemas
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", BARRED)
async def test_metadata_schema_writes_are_refused_when_the_person_may_not(
    client: AsyncClient, db_session: AsyncSession, setup: Setup, who: str
) -> None:
    s, w = setup, setup.w
    before = await counts(db_session, s)
    base = f"/admin/projects/{w.home.key}/metadata-schemas/"
    refused_for(who, await send(client, w, who, "POST", base, json={"name": "More", "schema_definition": SCHEMA}))
    refused_for(who, await send(client, w, who, "PATCH", f"{base}{s.schema_id}/", json={"name": "renamed"}))
    refused_for(who, await send(client, w, who, "DELETE", f"{base}{s.schema_id}/"))
    presets = f"/admin/projects/{w.home.key}/metadata-presets/"
    refused_for(who, await send(client, w, who, "POST", f"{presets}{s.preset_off}/enable/"))
    refused_for(who, await send(client, w, who, "DELETE", f"{presets}{s.preset_on}/disable/"))
    assert await counts(db_session, s) == before
    schema = await stored_schema(db_session, s.schema_id)
    assert schema is not None and schema.name == "Fields"
    rows = await refusals(db_session, w.user(who))
    assert rows and {r.permission for r in rows} == audited_permissions(who, "manage_project")


@pytest.mark.parametrize("who", ALLOWED)
async def test_metadata_schema_writes_work_for_an_agent_of_a_member_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, setup: Setup, who: str
) -> None:
    s, w = setup, setup.w
    base = f"/admin/projects/{w.home.key}/metadata-schemas/"
    resp = await send(client, w, who, "POST", base, json={"name": "More", "schema_definition": SCHEMA})
    assert resp.status_code == 201, resp.text
    resp = await send(client, w, who, "PATCH", f"{base}{s.schema_id}/", json={"name": "renamed"})
    assert resp.status_code == 200, resp.text
    schema = await stored_schema(db_session, s.schema_id)
    assert schema is not None and schema.name == "renamed"
    assert (await send(client, w, who, "DELETE", f"{base}{s.schema_id}/")).status_code == 204
    assert await stored_schema(db_session, s.schema_id) is None
    presets = f"/admin/projects/{w.home.key}/metadata-presets/"
    before = await counts(db_session, s)
    resp = await send(client, w, who, "POST", f"{presets}{s.preset_off}/enable/")
    assert resp.status_code == 201, resp.text
    assert (await send(client, w, who, "DELETE", f"{presets}{s.preset_on}/disable/")).status_code == 204
    assert await counts(db_session, s) == before  # one schema made, one removed


# ---------------------------------------------------------------------------
# Project settings, modules and members
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", BARRED)
async def test_project_settings_modules_and_members_are_refused_when_the_person_may_not(
    client: AsyncClient, db_session: AsyncSession, setup: Setup, who: str
) -> None:
    w = setup.w
    base = f"/projects/{w.home.key}/"
    refused_for(who, await send(client, w, who, "PATCH", base, json={"name": "Renamed"}))
    refused_for(who, await send(client, w, who, "PATCH", f"{base}modules/", json={"modules": {"wiki": False}}))
    body = {"user_id": w.user("priya").id, "role_ids": [await _reader_role_id(db_session)]}
    refused_for(who, await send(client, w, who, "POST", f"{base}members/", json=body))
    dana = f"{base}members/user/{w.user('dana').id}/"
    refused_for(who, await send(client, w, who, "PATCH", dana, json={"role_ids": [await _reader_role_id(db_session)]}))
    refused_for(who, await send(client, w, who, "DELETE", dana))
    assert await _is_member(db_session, w.home.id, w.user("dana").id)
    project = await db_session.scalar(
        select(Project).where(Project.id == w.home.id).execution_options(populate_existing=True)
    )
    assert project is not None and project.name != "Renamed"
    assert await _modules(db_session, w.home.id) == ["issue_tracking", "wiki"]
    assert not await _is_member(db_session, w.home.id, w.user("priya").id)
    rows = await refusals(db_session, w.user(who))
    assert rows and {r.permission for r in rows} == audited_permissions(who, "manage_project")


@pytest.mark.parametrize("who", ALLOWED)
async def test_project_settings_modules_and_members_work_for_an_agent_of_a_member_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, setup: Setup, who: str
) -> None:
    w = setup.w
    base = f"/projects/{w.home.key}/"
    resp = await send(client, w, who, "PATCH", base, json={"name": "Renamed"})
    assert resp.status_code == 200, resp.text
    resp = await send(client, w, who, "PATCH", f"{base}modules/", json={"modules": {"time_tracking": True}})
    assert resp.status_code == 200, resp.text
    body = {"user_id": w.user("priya").id, "role_ids": [await _reader_role_id(db_session)]}
    resp = await send(client, w, who, "POST", f"{base}members/", json=body)
    assert resp.status_code == 201, resp.text
    assert "time_tracking" in await _modules(db_session, w.home.id)
    assert await _is_member(db_session, w.home.id, w.user("priya").id)


async def test_a_new_parent_project_needs_the_person_to_manage_it(
    client: AsyncClient, db_session: AsyncSession, setup: Setup
) -> None:
    """``for_alex`` manages ``away`` itself, ``alex`` does not: putting ``home`` under ``away`` is refused."""
    w = setup.w
    await grant(db_session, w, "for_alex", "away", ["manage_project"])
    refused(await send(client, w, "for_alex", "PATCH", f"/projects/{w.home.key}/", json={"parent_id": w.away.id}))
    stmt = select(Project.parent_id).where(Project.id == w.home.id).execution_options(populate_existing=True)
    assert await db_session.scalar(stmt) is None
    rows = await refusals(db_session, w.user("for_alex"))
    assert rows and {r.project_id for r in rows} == {w.away.id}
    await grant(db_session, w, "alex", "away", ["manage_project"])
    resp = await send(client, w, "for_alex", "PATCH", f"/projects/{w.home.key}/", json={"parent_id": w.away.id})
    assert resp.status_code == 200, resp.text
    assert await db_session.scalar(stmt) == w.away.id


# ---------------------------------------------------------------------------
# Administrator agents
# ---------------------------------------------------------------------------


async def test_an_administrator_agent_is_held_to_its_person(
    client: AsyncClient, db_session: AsyncSession, setup: Setup
) -> None:
    """An administrator agent for ``dana`` (not an administrator) holds no admin rights; one for ``chief`` does."""
    s, w, home = setup, setup.w, setup.w.home.key
    before = await counts(db_session, s)
    who = ADMIN_BARRED
    for method, url, body in (
        ("POST", f"/projects/{home}/versions/", {"name": "v2"}),
        ("POST", f"/projects/{home}/sprints/", {"name": "Later"}),
        ("POST", f"/projects/{home}/tags/", {"name": "fresh"}),
        ("PATCH", f"/projects/{home}/", {"name": "Renamed"}),
        ("PATCH", f"/projects/{home}/modules/", {"modules": {"wiki": False}}),
        ("POST", f"/admin/projects/{home}/metadata-schemas/", {"name": "More", "schema_definition": SCHEMA}),
    ):
        resp = await send(client, w, who, method, url, json=body)
        assert resp.status_code == 404, (url, resp.text)  # no membership, no admin rights: home is private
    assert await counts(db_session, s) == before
    assert await _modules(db_session, w.home.id) == ["issue_tracking", "wiki"]
    # With roles of its own it reaches home, and its person still decides: refused, audited.
    await grant(db_session, w, who, "home", ["view_issues", *SETUP])
    refused_for(who, await send(client, w, who, "POST", f"/projects/{home}/versions/", json={"name": "v2"}))
    refused_for(who, await send(client, w, who, "PATCH", f"/projects/{home}/", json={"name": "Renamed"}))
    assert await counts(db_session, s) == before
    rows = await refusals(db_session, w.user(who))
    # "admin": the metadata schema route audits the 404 of an agent whose admin rights are held back.
    assert {r.permission for r in rows} == {"admin", "manage_versions", "manage_project"}
    resp = await send(client, w, ADMIN_ALLOWED, "POST", f"/projects/{home}/versions/", json={"name": "v2"})
    assert resp.status_code == 201, resp.text
    resp = await send(client, w, ADMIN_ALLOWED, "PATCH", f"/projects/{home}/", json={"name": "Renamed"})
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


async def test_reads_are_not_writes(client: AsyncClient, db_session: AsyncSession, setup: Setup) -> None:
    """``dana`` may read ``home``: her agent lists its setup.

    The admin list of metadata schemas needs ``manage_project``, which ``dana`` lacks: a read gated on
    a write permission binds the agent to its person (``agent_read_guard``), refused and audited.
    """
    w, home = setup.w, setup.w.home.key
    for url in (
        f"/projects/{home}/versions/",
        f"/projects/{home}/sprints/",
        f"/projects/{home}/tags/",
        f"/projects/{home}/members/",
        f"/projects/{home}/wiki/{w.page_slug}/tags/",
    ):
        resp = await send(client, w, "for_dana", "GET", url)
        assert resp.status_code == 200, (url, resp.text)
    assert await refusals(db_session, w.user("for_dana")) == []
    refused(await send(client, w, "for_dana", "GET", f"/admin/projects/{home}/metadata-schemas/"))
    rows = await refusals(db_session, w.user("for_dana"))
    assert rows and {r.permission for r in rows} == {"manage_project"}


# ---------------------------------------------------------------------------
# Wiki page tags
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", BARRED)
async def test_wiki_page_tag_writes_are_refused_when_the_person_may_not(
    client: AsyncClient, db_session: AsyncSession, setup: Setup, who: str
) -> None:
    s, w = setup, setup.w
    before = await counts(db_session, s)
    base = f"/projects/{w.home.key}/wiki/{w.page_slug}/tags/"
    refused_for(who, await send(client, w, who, "PUT", base, json={"names": ["other"]}))
    refused_for(who, await send(client, w, who, "POST", base, json={"name": "fresh"}))
    refused_for(who, await send(client, w, who, "DELETE", f"{base}{s.tag_id}/"))
    assert await page_tag_names(db_session, w.page_id) == ["kept"]
    assert await counts(db_session, s) == before  # no tag name made on the fly either
    rows = await refusals(db_session, w.user(who))
    assert rows and {r.permission for r in rows} == audited_permissions(who, "manage_wiki")


@pytest.mark.parametrize("who", ALLOWED)
async def test_wiki_page_tag_writes_work_for_an_agent_of_a_member_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, setup: Setup, who: str
) -> None:
    s, w = setup, setup.w
    base = f"/projects/{w.home.key}/wiki/{w.page_slug}/tags/"
    assert (await send(client, w, who, "POST", base, json={"name": "fresh"})).status_code == 201
    assert (await send(client, w, who, "DELETE", f"{base}{s.tag_id}/")).status_code == 204
    assert await page_tag_names(db_session, w.page_id) == ["fresh"]
    resp = await send(client, w, who, "PUT", base, json={"names": ["set", "more"]})
    assert resp.status_code == 200, resp.text
    assert await page_tag_names(db_session, w.page_id) == ["more", "set"]


# ---------------------------------------------------------------------------
# People
# ---------------------------------------------------------------------------


async def test_people_signed_in_keep_their_own_rules(
    client: AsyncClient, db_session: AsyncSession, setup: Setup
) -> None:
    """Alex may change ``home``'s setup; Dana, a reader, gets the ordinary refusal, not the agents' one."""
    s, w = setup, setup.w
    home = w.home.key
    resp = await send(client, w, "alex", "POST", f"/projects/{home}/versions/", json={"name": "v2"})
    assert resp.status_code == 201, resp.text
    resp = await send(client, w, "alex", "POST", f"/projects/{home}/sprints/{s.active_sprint_id}/complete/")
    assert resp.status_code == 200, resp.text
    resp = await send(client, w, "alex", "POST", f"/projects/{home}/tags/", json={"name": "fresh"})
    assert resp.status_code == 201, resp.text
    resp = await send(client, w, "alex", "POST", f"/projects/{home}/wiki/{w.page_slug}/tags/", json={"name": "a"})
    assert resp.status_code == 201, resp.text
    denied_by_own_rules(await send(client, w, "dana", "POST", f"/projects/{home}/versions/", json={"name": "v3"}))
    denied_by_own_rules(await send(client, w, "dana", "POST", f"/projects/{home}/tags/", json={"name": "b"}))
    denied_by_own_rules(
        await send(client, w, "dana", "POST", f"/projects/{home}/wiki/{w.page_slug}/tags/", json={"name": "c"})
    )
    assert await refusals(db_session, w.user("alex")) == []
    assert await refusals(db_session, w.user("dana")) == []
