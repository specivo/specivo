"""Project reach is bound to an agent's person (world: ``on_behalf_writes_world``).

``priya`` cannot reach the private project ``home``; her agent ``for_priya``
is a member there. The agent must not open ``home`` either: the project
list leaves it out, and the project and every endpoint that gates on reach
alone (members, versions, sprints, tags, metadata schemas, saved filters,
the wiki's lists) answer 404 like a missing project, audited as ``on_behalf_of_refused``.
``away``, which both reach, works. An agent for a member and an autonomous
agent are unaffected, and so is a person's own sign-in. A person who is not
active reaches nothing.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.exceptions import NotFoundError
from specivo.services import acting_principal
from specivo.services.acting_principal import ActingPrincipal
from specivo.services.auth_service import _make_access_token
from specivo.services.project_service import ProjectService
from tests.integration.on_behalf_rest import hidden, send
from tests.integration.on_behalf_writes_world import REFUSED, World, build_world, grant, refusals

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Reads that gate on reach alone, relative to ``/projects/{key}``.
REACH_READS = (
    "/",
    "/members/",
    "/versions/",
    "/sprints/",
    "/tags/",
    "/metadata-schemas/",
    "/saved-filters/",
    "/wiki/",
    "/wiki/trash/",
    "/wiki/graph/",
)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "APR")


async def _listed_keys(client: AsyncClient, w: World, who: str) -> set[str]:
    resp = await send(client, w, who, "GET", "/projects/?limit=100")
    assert resp.status_code == 200, resp.text
    return {item["key"] for item in resp.json()["items"]}


async def test_project_list_leaves_out_a_project_the_person_cannot_reach(client: AsyncClient, world: World) -> None:
    w = world
    assert {w.home.key, w.away.key} <= await _listed_keys(client, w, "for_alex")
    assert {w.home.key, w.away.key} <= await _listed_keys(client, w, "loner")
    keys = await _listed_keys(client, w, "for_priya")
    assert w.away.key in keys
    assert w.home.key not in keys


@pytest.mark.parametrize("path", REACH_READS)
async def test_reach_reads_are_hidden_when_the_person_cannot_reach_the_project(
    client: AsyncClient, db_session: AsyncSession, world: World, path: str
) -> None:
    w = world
    hidden(await send(client, w, "for_priya", "GET", f"/projects/{w.home.key}{path}"), w.home.name)
    rows = await refusals(db_session, w.user("for_priya"))
    assert rows, "the hidden refusal is audited"
    assert {(r.project_id, r.permission, r.details["reason"]) for r in rows} == {(w.home.id, None, REFUSED)}
    assert {r.details["on_behalf_of"] for r in rows} == {w.user("priya").id}


@pytest.mark.parametrize("path", REACH_READS)
async def test_reach_reads_work_where_both_reach(
    client: AsyncClient, db_session: AsyncSession, world: World, path: str
) -> None:
    w = world
    resp = await send(client, w, "for_priya", "GET", f"/projects/{w.away.key}{path}")
    assert resp.status_code == 200, resp.text
    for who in ("for_alex", "loner"):
        resp = await send(client, w, who, "GET", f"/projects/{w.home.key}{path}")
        assert resp.status_code == 200, resp.text
    assert await refusals(db_session, w.user("for_priya")) == []


async def test_wiki_page_routes_are_hidden_when_the_person_cannot_reach_the_project(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    for path in ("versions/", "versions/1/", ""):
        url = f"/projects/{w.home.key}/wiki/{w.page_slug}/{path}"
        hidden(await send(client, w, "for_priya", "GET", url), w.home.name)
    rows = await refusals(db_session, w.user("for_priya"))
    assert rows and {(r.project_id, r.details["reason"]) for r in rows} == {(w.home.id, REFUSED)}
    resp = await send(client, w, "for_alex", "GET", f"/projects/{w.home.key}/wiki/{w.page_slug}/versions/")
    assert resp.status_code == 200, resp.text


async def test_a_lineage_the_person_cannot_reach_is_left_out_without_an_audit_row(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """``away`` under ``home``: its parent is not shown to ``for_priya``, and listing it is not a refusal."""
    w = world
    w.away.parent_id = w.home.id
    await db_session.commit()
    for path in ("/projects/?limit=100", f"/projects/{w.away.key}/"):
        resp = await send(client, w, "for_priya", "GET", path)
        assert resp.status_code == 200, resp.text
        assert w.home.key not in resp.text and w.home.name not in resp.text
    assert await refusals(db_session, w.user("for_priya")) == []
    resp = await send(client, w, "for_alex", "GET", f"/projects/{w.away.key}/")
    assert resp.json()["parent_key"] == w.home.key


async def test_a_hidden_project_answers_like_a_missing_one(client: AsyncClient, world: World) -> None:
    w = world
    hidden_resp = await send(client, w, "for_priya", "GET", f"/projects/{w.home.key}/versions/")
    missing_resp = await send(client, w, "for_priya", "GET", "/projects/APRNONE/versions/")
    assert hidden_resp.status_code == missing_resp.status_code == 404
    assert hidden_resp.json()["errors"][0]["code"] == missing_resp.json()["errors"][0]["code"]


async def test_writes_in_a_project_the_person_cannot_reach_are_hidden_and_audited(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    hidden(await send(client, w, "for_priya", "POST", f"/projects/{w.home.key}/versions/", json={"name": "v9"}))
    rows = await refusals(db_session, w.user("for_priya"))
    assert rows and {(r.project_id, r.details["reason"]) for r in rows} == {(w.home.id, REFUSED)}


async def test_an_inactive_person_stops_the_agent_before_any_project(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    w.user("priya").status = "locked"
    await db_session.commit()
    resp = await send(client, w, "for_priya", "GET", f"/projects/{w.away.key}/")
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == acting_principal.CODE_INACTIVE


async def test_an_inactive_person_reaches_nothing_for_the_service(db_session: AsyncSession, world: World) -> None:
    """Below the key check (a stored account's work): the service itself refuses every project."""
    w = world
    agent, person = w.user("for_priya"), w.user("priya")
    person.status = "locked"
    await db_session.commit()
    service = ProjectService()
    principal = ActingPrincipal(actor_id=agent.id, on_behalf_of_id=person.id)
    with acting_principal.bound(principal):
        with pytest.raises(NotFoundError):
            await service.require_project_access(db_session, w.away, agent)
        projects, total = await service.list_projects(db_session, agent)
    assert (projects, total) == ([], 0)
    rows = await refusals(db_session, agent)
    assert rows and {(r.project_id, r.details["reason"]) for r in rows} == {(w.away.id, acting_principal.CODE_INACTIVE)}


async def test_people_signed_in_keep_their_own_reach(client: AsyncClient, world: World) -> None:
    w = world
    for who, home_status in (("priya", 404), ("alex", 200)):
        assert (await send(client, w, who, "GET", f"/projects/{w.home.key}/")).status_code == home_status
        assert (await send(client, w, who, "GET", f"/projects/{w.away.key}/")).status_code == 200


async def test_web_project_page_follows_the_person_and_never_takes_an_agent_key(
    client: AsyncClient, world: World
) -> None:
    w = world
    client.cookies.set("access_token", _make_access_token(w.user("priya"), get_settings()))
    try:
        assert (await client.get(f"/projects/{w.home.key}/")).status_code == 404
        page = await client.get(f"/projects/{w.away.key}/")
        assert page.status_code == 200
    finally:
        client.cookies.clear()
    # An agent's key never opens a web page: no project renders, the page asks to sign in.
    page = await client.get(f"/projects/{w.home.key}/", headers={"Authorization": f"Bearer {w.keys['for_priya']}"})
    assert page.status_code in (302, 303, 307), page.text
    assert "/login/" in page.headers["location"]
    assert w.home.name not in page.text


async def test_wiki_trash_needs_the_person_to_read_the_wiki(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """``priya`` reaches ``home`` but may not read its wiki: her agent sees no trashed page titles there."""
    w = world
    await grant(db_session, w, "priya", "home", ["view_issues"])
    resp = await send(client, w, "for_priya", "GET", f"/projects/{w.home.key}/wiki/trash/")
    assert resp.status_code == 403, resp.text
    assert (await send(client, w, "for_alex", "GET", f"/projects/{w.home.key}/wiki/trash/")).status_code == 200
