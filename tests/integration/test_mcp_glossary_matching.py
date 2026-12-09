"""Glossary mentions in the link graph over MCP: ``specivo_get_links`` from a concept and from an item.

A private issue's rule mention is invisible to a reader who may not see the issue and is not counted
in the concept's ``degree``. No AI provider is configured; extraction stays off.
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.tools import _get_links
from specivo.schemas.glossary import GlossaryConceptCreate
from specivo.services import acting_principal
from specivo.services.glossary_rematch import rematch_project
from specivo.services.glossary_service import GlossaryService
from tests.integration.link_graph_helpers import World, build_world, issue, page

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.serial]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "GMX")
    with acting_principal.signed_in(w.admin.id):
        await GlossaryService().create(
            db_session, w.home, GlossaryConceptCreate(name="Single sign-on", aliases=["SSO"]), w.admin
        )
    await db_session.commit()
    return w


async def test_a_concept_lists_the_matching_items_the_caller_may_see(db_session, world):
    public = await issue(db_session, world, world.home, "Payments", "Payments need single sign-on.")
    await issue(db_session, world, world.home, "Vendor terms", "The vendor asks for SSO.", private=True)
    notes = await page(db_session, world, world.home, "Login notes", "How SSO works here.")
    await issue(db_session, world, world.home, "Crossover", "Nothing about it.")
    await rematch_project(db_session, world.home.id)

    out = json.loads(await _get_links(db_session, world.reader, f"concept:{world.home.key}/single sign-on"))
    assert out["root"]["type"] == "concept" and out["root"]["title"] == "Single sign-on"
    assert sorted(n["ref"] for n in out["nodes"]) == sorted([public.display_key, f"wiki:{world.home.key}/{notes.slug}"])
    assert "Vendor" not in json.dumps(out)
    by_alias = json.loads(await _get_links(db_session, world.reader, f"concept:{world.home.key}/sso"))
    assert by_alias["root"]["ref"] == out["root"]["ref"]

    admin = json.loads(await _get_links(db_session, world.admin, f"concept:{world.home.key}/single sign-on"))
    assert len(admin["nodes"]) == 3


async def test_an_item_lists_its_concepts_and_degree_leaves_out_the_private_issue(db_session, world):
    public = await issue(db_session, world, world.home, "Payments", "Payments need single sign-on (SSO).")
    await issue(db_session, world, world.home, "Vendor terms", "The vendor asks for SSO.", private=True)
    await rematch_project(db_session, world.home.id)

    out = json.loads(await _get_links(db_session, world.reader, public.display_key, types=["mentions"]))
    [edge] = out["edges"]
    assert (edge["kind"], edge["target"], edge["label"]) == (
        "mentions",
        f"concept:{world.home.key}/single sign-on",
        "1.00",
    )
    assert edge["provenance"]["origin"] == "rule"
    concept = next(n for n in out["nodes"] if n["type"] == "concept")
    assert concept["degree"] == 1

    seen_by_admin = json.loads(await _get_links(db_session, world.admin, public.display_key, types=["mentions"]))
    assert next(n for n in seen_by_admin["nodes"] if n["type"] == "concept")["degree"] == 2

    compact = await _get_links(db_session, world.reader, public.display_key, types=["mentions"], format="compact")
    assert "{rule:glossary}" in compact
