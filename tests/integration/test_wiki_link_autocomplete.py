"""Wiki autocomplete offers only live pages in wikis the caller can read."""

from __future__ import annotations

import pytest
from sqlalchemy import delete

from specivo.models.project import EnabledModule
from tests.integration.link_graph_helpers import build_world, grant, page
from tests.integration.link_review_helpers import use_key, use_login_token

pytestmark = pytest.mark.integration


@pytest.fixture
async def wiki_link_world(db_session):
    world = await build_world(db_session, "WLA")
    await page(db_session, world, world.home, "Runbook checklist")
    await page(db_session, world, world.hidden, "Runbook archive")
    deleted = await page(db_session, world, world.hidden, "Runbook drafts")
    deleted.deleted_at = deleted.created_at
    await db_session.commit()
    return world


async def _suggest(client, world, query):
    response = await client.get(f"/api/v1/projects/{world.home.key}/wiki-link-targets/", params={"q": query})
    assert response.status_code == 200, response.text
    return response.json()


async def test_typed_prefix_uses_readable_wiki_and_unprefixed_text_stays_local(client, wiki_link_world):
    world = wiki_link_world
    await use_login_token(client, world.admin)
    assert await _suggest(client, world, "Run") == [{"title": "Runbook checklist", "target": "Runbook checklist"}]
    expected = [{"title": "Runbook archive", "target": f"{world.hidden.key}:Runbook archive"}]
    assert await _suggest(client, world, f"{world.hidden.key.lower()}:Run") == expected
    assert await _suggest(client, world, f"{world.hidden.key}:") == expected


async def test_hidden_and_out_of_scope_wikis_match_a_missing_key(client, db_session, wiki_link_world):
    world = wiki_link_world
    await use_login_token(client, world.reader)
    assert await _suggest(client, world, f"{world.hidden.key}:Run") == await _suggest(client, world, "MISSING:Run")
    assert await _suggest(client, world, "MISSING:Run") == []

    await grant(db_session, world.reader, world.hidden, ["view_wiki"])
    assert await _suggest(client, world, f"{world.hidden.key}:Run")
    await use_key(client, db_session, world.admin, scopes={"projects": [world.home.id]})
    assert await _suggest(client, world, f"{world.hidden.key}:Run") == []


async def test_a_disabled_wiki_is_not_suggested_even_to_an_admin(client, db_session, wiki_link_world):
    world = wiki_link_world
    await db_session.execute(
        delete(EnabledModule).where(EnabledModule.project_id == world.hidden.id, EnabledModule.name == "wiki")
    )
    await use_login_token(client, world.admin)
    assert await _suggest(client, world, f"{world.hidden.key}:Run") == []
