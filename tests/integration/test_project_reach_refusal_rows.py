"""One audit row per project-reach refusal, none for reads nobody asked for (world: ``on_behalf_writes_world``).

``priya`` cannot reach the private project ``home``; her agent ``for_priya`` is a
member there. Made an administrator, ``for_priya`` is held back to priya's
rights: its refusal in ``home`` is one ``on_behalf_of_refused`` row, not two.
A calendar client polling ``for_priya``'s feed of ``home`` writes none. A key
limited to ``away`` does not find ``home`` and leaves no row. The anonymous
visitor gets one answer for a private and a missing project. The similar
issues lookup of the new issue form (``add_issues``) needs the person to hold
that permission too.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.security_audit import SecurityAuditLog
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from tests.integration.feed_helpers import fetch, make_feed
from tests.integration.on_behalf_rest import hidden, refused, send
from tests.integration.on_behalf_writes_world import World, build_world, refusals

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "PRR")


async def _make_admin(db: AsyncSession, w: World, *names: str) -> None:
    for name in names:
        w.user(name).is_admin = True
    await db.commit()
    clear_role_cache(db)


async def test_a_held_back_admin_agent_s_reach_refusal_is_one_row(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await _make_admin(db_session, w, "for_priya")
    hidden(await send(client, w, "for_priya", "POST", f"/projects/{w.home.key}/links/rebuild/"), w.home.name)
    rows = await refusals(db_session, w.user("for_priya"))
    assert [(r.project_id, r.permission) for r in rows] == [(w.home.id, None)]


async def test_an_admin_agent_for_an_admin_reaches_the_private_project(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await _make_admin(db_session, w, "for_priya")
    hidden(await send(client, w, "for_priya", "GET", f"/projects/{w.home.key}/versions/"), w.home.name)
    await _make_admin(db_session, w, "priya")
    resp = await send(client, w, "for_priya", "GET", f"/projects/{w.home.key}/versions/")
    assert resp.status_code == 200, resp.text


async def test_a_feed_poll_leaves_no_refusal_row(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    w = world
    _feed, token = await make_feed(db_session, w.user("for_priya"), project=w.home.key, name="Home")
    resp = await fetch(client, token)
    assert resp.status_code in (200, 404), resp.text
    assert w.home.name not in resp.text
    assert await refusals(db_session, w.user("for_priya")) == []


async def test_a_project_limited_key_does_not_find_a_project_outside_its_limit_and_leaves_no_row(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    _key, raw = await ApiKeyService().create_key(
        db_session, w.user("loner").id, "prr-limited", {"projects": [w.away.key]}, check_scope_access=False
    )
    await db_session.commit()
    headers = {"Authorization": f"Bearer {raw}"}
    outside = await client.get(f"/api/v1/projects/{w.home.key}/versions/", headers=headers)
    missing = await client.get("/api/v1/projects/PRRNONE/versions/", headers=headers)
    assert outside.status_code == missing.status_code == 404
    assert outside.json()["errors"][0]["message"] == f"Project '{w.home.key}' not found"
    inside = await client.get(f"/api/v1/projects/{w.away.key}/versions/", headers=headers)
    assert inside.status_code == 200, inside.text
    rows = await db_session.scalars(
        select(SecurityAuditLog).where(
            SecurityAuditLog.user_id == w.user("loner").id, SecurityAuditLog.project_id == w.home.id
        )
    )
    assert list(rows) == []


async def test_the_anonymous_visitor_gets_one_answer_for_a_private_and_a_missing_project(
    client: AsyncClient, world: World
) -> None:
    w = world
    listed = await client.get("/api/v1/projects/?limit=100")
    assert w.home.key not in listed.text
    for path in ("/", "/versions/"):
        private = await client.get(f"/api/v1/projects/{w.home.key}{path}")
        missing = await client.get(f"/api/v1/projects/PRRNONE{path}")
        assert private.status_code == missing.status_code, path
        assert private.status_code in (401, 403, 404), path
        assert private.json() == missing.json(), path


async def test_similar_issues_need_the_person_to_add_issues_too(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """``dana`` only reads in ``home``: her agent may not use the new issue form's lookup there."""
    w = world
    url = f"/projects/{w.home.key}/issues/similar/?q=Seed"
    refused(await send(client, w, "for_dana", "GET", url))
    rows = await refusals(db_session, w.user("for_dana"))
    assert [(r.project_id, r.permission) for r in rows] == [(w.home.id, "add_issues")]
    for who in ("for_alex", "loner"):
        resp = await send(client, w, who, "GET", url)
        assert resp.status_code == 200, resp.text
