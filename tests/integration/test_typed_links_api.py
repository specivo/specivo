"""``POST /api/v1/links/`` and ``DELETE /api/v1/links/{id}/``: typed links added and removed by hand.

Each answer is checked with the graph read again from the other end, never by
the status code alone; a refusal for a hidden target is checked for the key
and title not being in the body. Three non-admin users: Alex edits issues and
pages in ``home``, Priya may only read them, Omar is no member. No embedding
model is configured.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.entity_link import KIND_TYPED_LINK, EntityLink
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.testing.conftest_base import only_own_audit_rows
from tests.factories.user import UserFactory
from tests.integration.link_graph_helpers import World, build_world, grant, issue, page
from tests.integration.link_review_helpers import use_browser, use_key

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_EDITING = ["view_issues", "view_wiki", "edit_issues", "manage_wiki"]


class Cast:
    def __init__(self, world: World, alex: User, priya: User, omar: User) -> None:
        self.world, self.alex, self.priya, self.omar = world, alex, priya, omar


@pytest.fixture
async def cast(db_session: AsyncSession) -> Cast:
    world = await build_world(db_session, "TLA")
    alex = UserFactory.build(login="tla_alex", status="active")
    priya = UserFactory.build(login="tla_priya", status="active")
    omar = UserFactory.build(login="tla_omar", status="active")
    db_session.add_all([alex, priya, omar])
    await db_session.commit()
    await grant(db_session, alex, world.home, _EDITING)
    await grant(db_session, priya, world.home, ["view_issues", "view_wiki"])
    return Cast(world, alex, priya, omar)


def _wiki(world: World, slug: str) -> str:
    return f"wiki:{world.home.key}/{slug}"


async def _typed(client, url: str) -> list[dict]:
    resp = await client.get(url, params={"kinds": "typed_link"})
    assert resp.status_code == 200, resp.text
    return [edge for edge in resp.json()["edges"] if edge["kind"] == "typed_link"]


async def _post(client, source: str, target: str, link_type: str = "documents"):
    return await client.post("/api/v1/links/", json={"source": source, "target": target, "link_type": link_type})


async def test_add_shows_from_both_ends_and_a_repeat_is_link_exists(client, db_session, cast):
    db, world = db_session, cast.world
    spec = await page(db, world, world.home, "Billing spec")
    target = await issue(db, world, world.home, "Invoice export")
    await use_browser(client, cast.alex)

    resp = await _post(client, _wiki(world, spec.slug), target.display_key)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["source"] == _wiki(world, spec.slug) and body["target"] == target.display_key
    assert body["link_type"] == "documents" and body["kind"] == "typed_link"
    assert body["provenance"]["origin"] == "person"
    assert body["provenance"]["by"] == cast.alex.login

    # Read again from the issue's end, as Priya (a reader) would see it.
    await use_browser(client, cast.priya)
    (edge,) = await _typed(client, f"/api/v1/issues/{target.display_key}/links/")
    assert (edge["id"], edge["source"], edge["target"], edge["label"]) == (
        body["id"],
        _wiki(world, spec.slug),
        target.display_key,
        "documents",
    )
    (from_page,) = await _typed(client, f"/api/v1/projects/{world.home.key}/wiki/{spec.slug}/links/")
    assert from_page["id"] == body["id"]

    await use_browser(client, cast.alex)
    again = await _post(client, target.display_key, _wiki(world, spec.slug), "implements")
    assert again.status_code == 422
    error = again.json()["errors"][0]
    assert error["code"] == "link_exists"
    rows = (await db.execute(select(EntityLink).where(EntityLink.kind == KIND_TYPED_LINK))).scalars().all()
    assert len(rows) == 1


async def test_issue_pairs_point_at_relations_and_unknown_types_list_the_values(client, db_session, cast):
    db, world = db_session, cast.world
    a = await issue(db, world, world.home, "Alpha")
    b = await issue(db, world, world.home, "Beta")
    spec = await page(db, world, world.home, "Alpha notes")
    await use_browser(client, cast.alex)

    resp = await _post(client, a.display_key, b.display_key)
    assert resp.status_code == 422
    assert "relation" in resp.text
    resp = await _post(client, _wiki(world, spec.slug), a.display_key, "explains")
    assert resp.status_code == 422
    for value in ("documents", "implements", "decided_in", "supersedes", "see_also"):
        assert value in resp.text
    assert await _typed(client, f"/api/v1/issues/{a.display_key}/links/") == []


async def test_permission_matrix(client, db_session, cast):
    db, world = db_session, cast.world
    spec = await page(db, world, world.home, "Runbook")
    target = await issue(db, world, world.home, "Rotate keys")
    source, other = _wiki(world, spec.slug), target.display_key

    # Viewer only: sees both ends, may not edit the source page.
    await use_browser(client, cast.priya)
    resp = await _post(client, source, other)
    assert resp.status_code == 403, resp.text
    # Not a member: the page is not even found.
    await use_browser(client, cast.omar)
    resp = await _post(client, source, other)
    assert resp.status_code == 404, resp.text
    # Viewer only, issue source: edit_issues is missing too.
    await use_browser(client, cast.priya)
    resp = await _post(client, other, source, "implements")
    assert resp.status_code == 403, resp.text

    await use_browser(client, cast.alex)
    assert await _typed(client, f"/api/v1/issues/{other}/links/") == []
    resp = await _post(client, source, other)
    assert resp.status_code == 201, resp.text
    link_id = resp.json()["id"]

    # Removing: the viewer is refused, the non-member does not find it, the editor removes it.
    await use_browser(client, cast.priya)
    assert (await client.delete(f"/api/v1/links/{link_id}/")).status_code == 403
    await use_browser(client, cast.omar)
    assert (await client.delete(f"/api/v1/links/{link_id}/")).status_code == 404
    await use_browser(client, cast.alex)
    assert len(await _typed(client, f"/api/v1/issues/{other}/links/")) == 1
    resp = await client.delete(f"/api/v1/links/{link_id}/")
    assert resp.status_code == 204
    # Gone from both ends; a second removal is not found.
    assert await _typed(client, f"/api/v1/issues/{other}/links/") == []
    assert await _typed(client, f"/api/v1/projects/{world.home.key}/wiki/{spec.slug}/links/") == []
    assert (await client.delete(f"/api/v1/links/{link_id}/")).status_code == 404


async def test_a_private_target_the_caller_may_not_see_is_not_found_and_not_named(client, db_session, cast):
    db, world = db_session, cast.world
    spec = await page(db, world, world.home, "Incident notes")
    secret = await issue(db, world, world.home, "Quiet harbour plan", private=True)
    other_project = await issue(db, world, world.hidden, "Lantern rollout")
    await use_browser(client, cast.alex)
    for hidden, title in ((secret, "Quiet harbour plan"), (other_project, "Lantern rollout")):
        resp = await _post(client, _wiki(world, spec.slug), hidden.display_key)
        assert resp.status_code == 404, resp.text
        assert hidden.display_key not in resp.text
        assert title not in resp.text
    missing = await _post(client, _wiki(world, spec.slug), f"{world.home.key}-9999")
    assert missing.status_code == 404
    # The same answer for a missing and a hidden target.
    assert missing.json()["errors"][0]["message"] == resp.json()["errors"][0]["message"]
    rows = (await db.execute(select(EntityLink).where(EntityLink.kind == KIND_TYPED_LINK))).scalars().all()
    assert rows == []


async def test_an_agent_add_and_remove_are_audited_with_the_key(client, db_session, cast):
    db, world = db_session, cast.world
    spec = await page(db, world, world.home, "Deploy guide")
    target = await issue(db, world, world.home, "Deploy script")
    key_id = await use_key(client, db, cast.alex)
    resp = await _post(client, _wiki(world, spec.slug), target.display_key, "see_also")
    assert resp.status_code == 201, resp.text
    assert resp.json()["provenance"]["origin"] == "agent"
    link_id = resp.json()["id"]
    assert (await client.delete(f"/api/v1/links/{link_id}/")).status_code == 204

    rows = (
        (
            await db.execute(
                only_own_audit_rows(select(SecurityAuditLog)).where(
                    SecurityAuditLog.event_type.in_(["typed_link_added", "typed_link_removed"])
                )
            )
        )
        .scalars()
        .all()
    )
    by_event = {row.event_type: row for row in rows}
    assert set(by_event) == {"typed_link_added", "typed_link_removed"}
    for row in by_event.values():
        assert row.user_id == cast.alex.id and row.project_id == world.home.id
        assert row.details["source"] == "api"
        assert row.details["edge"] == link_id
        assert row.details["api_key_id"] == key_id
        assert (row.details["ref"], row.details["other_ref"]) == (_wiki(world, spec.slug), target.display_key)


async def test_a_project_limited_key_cannot_remove_a_link_from_another_project(client, db_session, cast):
    db, world = db_session, cast.world
    await grant(db, cast.alex, world.hidden, _EDITING)
    source = await page(db, world, world.hidden, "Operations playbook")
    target = await issue(db, world, world.home, "Rotate credentials")
    source_ref = f"wiki:{world.hidden.key}/{source.slug}"
    await use_browser(client, cast.alex)
    added = await _post(client, source_ref, target.display_key)

    assert added.status_code == 201, added.text
    link_id = added.json()["id"]
    await use_key(client, db, cast.alex, scopes={"projects": [world.home.id]})
    refused = await client.delete(f"/api/v1/links/{link_id}/")

    assert refused.status_code == 404, refused.text
    assert source_ref not in refused.text and source.title not in refused.text
    await use_browser(client, cast.alex)
    (edge,) = await _typed(client, f"/api/v1/issues/{target.display_key}/links/")
    assert edge["id"] == link_id
