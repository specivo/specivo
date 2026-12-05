"""REST: the ``graph_people_edges`` project setting and ``GET /projects/{key}/who-knows/``.

The setting is validated, switched on by a person only (a key may only narrow
it), echoed on the project and audited. Who-knows answers by ``ref`` and by
``q``, 404 for a ref the caller may not see exactly like a missing one, and
422 ``people_edges_off`` when only the assignee could count and is left out.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.security_audit import SecurityAuditLog
from specivo.services.journal_service import JournalService
from specivo.services.security_audit_service import AuditEvent
from specivo.testing.conftest_base import only_own_audit_rows
from tests.integration.link_graph_helpers import issue
from tests.integration.link_review_helpers import Cast, add_permissions, build_cast, use_browser, use_key

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def cast(db_session: AsyncSession) -> Cast:
    return await build_cast(db_session, "WKA")


async def _patch(client, key: str, values):
    return await client.patch(f"/api/v1/projects/{key}/", json={"graph_people_edges": values})


# -- the setting ---------------------------------------------------------------------


async def test_the_setting_is_validated_echoed_and_off_by_default(client, db_session, cast):
    db, world = db_session, cast.world
    await add_permissions(db, cast.alex, world.home, ["manage_project"])
    await use_browser(client, cast.alex)
    resp = await client.get(f"/api/v1/projects/{world.home.key}/")
    assert resp.status_code == 200 and resp.json()["graph_people_edges"] == []

    resp = await _patch(client, world.home.key, ["author", "gossip"])
    assert resp.status_code == 422, resp.text
    assert "gossip" in resp.text

    resp = await _patch(client, world.home.key, ["commenter", "author", "author", "meeting_speaker"])
    assert resp.status_code == 200, resp.text
    assert resp.json()["graph_people_edges"] == ["author", "commenter", "meeting_speaker"]


async def test_a_member_without_manage_project_cannot_switch_it(client, db_session, cast):
    await use_browser(client, cast.priya)
    resp = await _patch(client, cast.world.home.key, ["author"])
    assert resp.status_code in (403, 404), resp.text


async def test_only_a_person_widens_it_and_a_key_may_narrow_it(client, db_session, cast):
    db, world = db_session, cast.world
    await add_permissions(db, cast.alex, world.home, ["manage_project"])
    await use_key(client, db, cast.alex)
    resp = await _patch(client, world.home.key, ["author"])
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == "api_key_not_allowed"

    await use_browser(client, cast.alex)
    resp = await _patch(client, world.home.key, ["author", "commenter"])
    assert resp.status_code == 200, resp.text

    await use_key(client, db, cast.alex)
    resp = await _patch(client, world.home.key, ["commenter", "time_logger"])
    assert resp.status_code == 403, resp.text
    resp = await _patch(client, world.home.key, ["commenter"])
    assert resp.status_code == 200 and resp.json()["graph_people_edges"] == ["commenter"]
    resp = await _patch(client, world.home.key, [])
    assert resp.status_code == 200 and resp.json()["graph_people_edges"] == []


async def test_every_change_is_audited(client, db_session, cast):
    db, world = db_session, cast.world
    await add_permissions(db, cast.alex, world.home, ["manage_project"])
    await use_browser(client, cast.alex)
    assert (await _patch(client, world.home.key, ["author"])).status_code == 200
    assert (await _patch(client, world.home.key, ["author"])).status_code == 200  # no change, no row
    assert (await _patch(client, world.home.key, [])).status_code == 200
    rows = (
        (
            await db.execute(
                only_own_audit_rows(
                    select(SecurityAuditLog)
                    .where(SecurityAuditLog.event_type == AuditEvent.PROJECT_PEOPLE_EDGES_CHANGED)
                    .order_by(SecurityAuditLog.id)
                )
            )
        )
        .scalars()
        .all()
    )
    assert [(r.user_id, r.details["old"], r.details["new"]) for r in rows] == [
        (cast.alex.id, [], ["author"]),
        (cast.alex.id, ["author"], []),
    ]


# -- who knows ---------------------------------------------------------------------------


async def _world_with_work(db: AsyncSession, cast: Cast):
    world = cast.world
    target = await issue(db, world, world.home, "Payment retries")
    target.author_id = cast.alex.id
    await db.commit()
    await JournalService().add_comment(db, target, cast.alex, "Backoff tuned")
    await JournalService().add_comment(db, target, cast.priya, "Looks good")
    await db.commit()
    return target


async def test_who_knows_by_ref_and_by_query(client, db_session, cast):
    db, world = db_session, cast.world
    target = await _world_with_work(db, cast)
    world.home.settings = {**world.home.settings, "graph_people_edges": ["author", "commenter"]}
    await db.commit()
    await use_browser(client, cast.priya)

    resp = await client.get(f"/api/v1/projects/{world.home.key}/who-knows/", params={"ref": target.display_key})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert [p["login"] for p in data["people"]] == [cast.alex.login, cast.priya.login]
    assert data["people"][0]["evidence"] == [{"ref": target.display_key, "kinds": ["authored", "commented"]}]
    assert data["people"][0]["user"] == f"user:{cast.alex.login}" and data["people"][0]["active"] is True
    assert data["kinds"] == ["assigned_to", "authored", "commented"]

    resp = await client.get(f"/api/v1/projects/{world.home.key}/who-knows/", params={"q": "payment retries"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["people"][0]["login"] == cast.alex.login

    # The people edges are on the link reads too, counts in label.
    resp = await client.get(f"/api/v1/issues/{target.display_key}/links/", params={"kinds": "commented"})
    assert resp.status_code == 200, resp.text
    labels = {(e["target"], e["label"]) for e in resp.json()["edges"]}
    assert labels == {(f"user:{cast.alex.login}", "1"), (f"user:{cast.priya.login}", "1")}
    assert all(e["provenance"] is None and e["at"] for e in resp.json()["edges"])


async def test_who_knows_refuses_what_it_cannot_answer(client, db_session, cast):
    db, world = db_session, cast.world
    target = await _world_with_work(db, cast)
    secret = await issue(db, world, world.home, "Secret", private=True)
    await use_browser(client, cast.priya)
    url = f"/api/v1/projects/{world.home.key}/who-knows/"

    resp = await client.get(url, params={"ref": target.display_key, "include_assignee": "false"})
    assert resp.status_code == 422 and resp.json()["errors"][0]["code"] == "people_edges_off"

    hidden = await client.get(url, params={"ref": secret.display_key})
    missing = await client.get(url, params={"ref": f"{world.home.key}-9999"})
    assert hidden.status_code == missing.status_code == 404
    assert hidden.json()["errors"][0]["code"] == missing.json()["errors"][0]["code"]

    assert (await client.get(url)).status_code == 422
    both = await client.get(url, params={"ref": target.display_key, "q": "retries"})
    assert both.status_code == 422

    resp = await client.get(f"/api/v1/projects/{world.hidden.key}/who-knows/", params={"q": "x"})
    assert resp.status_code == 404
