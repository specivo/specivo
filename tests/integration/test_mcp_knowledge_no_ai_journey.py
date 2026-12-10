"""One MCP journey over the graph features with no AI configured: every step through the registered tools.

A curator writes a glossary concept, a page documents an issue by a typed link, a decision is recorded
from the issue and gets an implementing issue, and the same agent then reads the result: the knowledge
report, the context pack (the documenting page first), the link graph with ``since`` and ``as_of``, and who
knows about the issue. The world is built by the test (the decision world); the ``no_ai_instance``
fixture removes the default embedding model and fails the test on any call to a model.
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.register.knowledge import (
    specivo_decisions,
    specivo_glossary,
    specivo_knowledge_report,
    specivo_who_knows,
)
from specivo.mcp.register.links import specivo_context_pack, specivo_get_links, specivo_link
from specivo.services.entity_link_people import PEOPLE_EDGES_SETTING
from specivo.services.glossary_rematch import rematch_project
from specivo.testing.no_ai import AiGuard
from tests.integration.decision_world import _issue
from tests.integration.glossary_world import World, build_glossary_world
from tests.integration.link_graph_helpers import rebuild
from tests.integration.mcp_meeting_world import call, use_test_session  # noqa: F401

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    built = await build_glossary_world(db_session, "KNJ")
    built.issues["open"].description = "Reports read from the reporting DB."
    built.project.settings = {**(built.project.settings or {}), PEOPLE_EDGES_SETTING: ["author", "commenter"]}
    donor = built.issues["open"]
    built.issues["migrate"] = await _issue(
        db_session,
        built.project,
        3,
        built.user("manager"),
        (donor.tracker_id, donor.status_id, donor.priority_id),
        subject="Migrate the reports",
    )
    built.project.issue_sequence = 3
    built.refs["migrate"] = f"{built.prefix}-3"
    await db_session.commit()
    return built


async def test_the_journey_with_no_ai(world: World, db_session: AsyncSession, no_ai_instance: AiGuard):
    key, open_ref, migrate_ref, page_ref = world.prefix, world.ref("open"), world.ref("migrate"), world.page_ref

    # A curator writes a glossary concept with an alias; the rule finds the issue that uses the alias.
    created = await call(
        world,
        "recorder",
        specivo_glossary,
        project_key=key,
        op="create",
        name="Reporting database",
        aliases=["reporting DB"],
    )
    assert "Reporting database" in created
    await rematch_project(db_session, world.project.id)
    shown = await call(world, "recorder", specivo_glossary, project_key=key, op="get", concept="Reporting database")
    assert "mention:" in shown and open_ref in shown, shown
    assert "1 mentions" in await call(world, "recorder", specivo_glossary, project_key=key, op="list")

    # A page documents the issue by hand.
    added = await call(
        world, "manager", specivo_link, op="add", ref=page_ref, other_ref=open_ref, link_type="documents"
    )
    assert "documents" in added, added
    again = await call(
        world, "manager", specivo_link, op="add", ref=page_ref, other_ref=open_ref, link_type="documents"
    )
    assert "Already linked" in again

    # A decision is recorded from the issue and gets an implementing issue.
    decision = await call(
        world,
        "recorder",
        specivo_decisions,
        project_key=key,
        op="create",
        title="One reporting database",
        statement="Reports read from one server.",
        source=open_ref,
    )
    assert f"decision:{key}/1" in decision
    linked = await call(
        world,
        "recorder",
        specivo_decisions,
        project_key=key,
        op="link",
        number=1,
        link_type="implemented_by",
        target_ref=migrate_ref,
    )
    assert migrate_ref in linked

    # The reads: the report, the context pack with the documenting page first, the graph and who knows.
    report = await call(world, "recorder", specivo_knowledge_report, project_key=key)
    assert report.startswith(f"Knowledge health of {key}:")
    await rebuild(db_session, world.issues["open"])

    pack = json.loads(_block(await call(world, "recorder", specivo_context_pack, ref=open_ref)))
    assert pack["ai_level"] == 0
    specs = next(s for s in pack["sections"] if s["name"] == "specs")["items"]
    assert specs[0]["ref"] == page_ref and specs[0]["why"] == ["typed_link:documented_by"]
    assert next(s for s in pack["sections"] if s["name"] == "decisions")["items"][0]["ref"] == f"decision:{key}/1"
    assert {"section": "suggested", "code": "ai_level_0"} in pack["gaps"]

    now = json.loads(_block(await call(world, "recorder", specivo_get_links, ref=open_ref)))
    assert page_ref in {n["ref"] for n in now["nodes"]}
    future = json.loads(_block(await call(world, "recorder", specivo_get_links, ref=open_ref, since="2100-01-01")))
    assert future["edges"] == [] and "window" in future
    past = json.loads(_block(await call(world, "recorder", specivo_get_links, ref=open_ref, as_of="2000-01-01")))
    assert past["edges"] == [] and past["as_of_semantics"] == "created_before"

    who = json.loads(_block(await call(world, "recorder", specivo_who_knows, project_key=key, ref=open_ref)))
    assert who["people"] and who["people"][0]["evidence"], who
    no_ai_instance.assert_none()


def _block(text: str) -> str:
    """The JSON inside the marked block of a tool answer (the tools wrap user text in a block)."""
    start, end = text.find("{"), text.rfind("}")
    return text[start : end + 1]
