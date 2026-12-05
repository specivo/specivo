"""``specivo_get_links`` with a time window: ``since``, ``until``, ``as_of``, edge times and the semantics note."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import ValidationError
from specivo.mcp import server
from specivo.mcp.tools import _get_links
from specivo.models.issue import Issue
from specivo.models.relation import IssueRelation
from tests.integration.link_graph_helpers import World, build_world, issue

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.serial]

EARLY = datetime(2026, 11, 1, 9, tzinfo=UTC)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "EMW")


async def _pair(db: AsyncSession, world: World) -> tuple[Issue, Issue, Issue]:
    root = await issue(db, world, world.home, "Root")
    near = await issue(db, world, world.home, "Near")
    late = await issue(db, world, world.home, "Late")
    await db.execute(update(Issue).where(Issue.id.in_([root.id, near.id])).values(created_at=EARLY))
    await db.execute(update(Issue).where(Issue.id == late.id).values(created_at=datetime(2026, 11, 18, tzinfo=UTC)))
    for other, day in ((near, 10), (late, 18)):
        relation = IssueRelation(issue_from_id=root.id, issue_to_id=other.id, relation_type="relates")
        db.add(relation)
        await db.flush()
        await db.execute(
            update(IssueRelation)
            .where(IssueRelation.id == relation.id)
            .values(created_at=datetime(2026, 11, day, 8, 15, tzinfo=UTC))
        )
    await db.commit()
    return root, near, late


async def test_json_and_compact_carry_the_edge_times_and_the_window(db_session, world):
    root, near, late = await _pair(db_session, world)

    data = json.loads(await _get_links(db_session, world.reader, root.display_key))
    assert {e["target"]: e["at"] for e in data["edges"]} == {
        near.display_key: "2026-11-10T08:15:00+00:00",
        late.display_key: "2026-11-18T08:15:00+00:00",
    }
    assert "window" not in data

    windowed = json.loads(await _get_links(db_session, world.reader, root.display_key, since="2026-11-15"))
    assert [e["target"] for e in windowed["edges"]] == [late.display_key]
    assert windowed["window"] == {"since": "2026-11-15T00:00:00+00:00"}

    then = json.loads(await _get_links(db_session, world.reader, root.display_key, as_of="2026-11-15"))
    assert [n["ref"] for n in then["nodes"]] == [near.display_key]
    assert then["as_of_semantics"] == "created_before"
    assert then["root"]["status_as_of"] == "2026-11-15T00:00:00+00:00"

    compact = await _get_links(db_session, world.reader, root.display_key, as_of="2026-11-15", format="compact")
    head, *lines = compact.splitlines()
    assert "as of 2026-11-15T00:00Z (created_before" in head
    assert lines == [f'{root.display_key} -relation:relates-> {near.display_key} "Near" [EMW New] @2026-11-10T08:15Z']

    path = json.loads(
        await _get_links(db_session, world.reader, near.display_key, to=late.display_key, as_of="2026-11-15")
    )
    assert path["path"] is None
    assert path["as_of_semantics"] == "created_before"


async def test_a_bad_window_is_refused_with_its_field(db_session, world):
    root = await issue(db_session, world, world.home, "Root")
    for kwargs, field in (
        ({"since": "2026-11-16", "until": "2026-11-14"}, "until"),
        ({"as_of": "2026-11-15", "since": "2026-11-01"}, "as_of"),
        ({"until": "next friday"}, "until"),
        ({"as_of": "2026-11-15", "filter": {"status": "open"}}, "filter"),
    ):
        with pytest.raises(ValidationError) as caught:
            await _get_links(db_session, world.reader, root.display_key, **kwargs)
        assert caught.value.field == field


async def test_the_tool_lists_the_window_parameters():
    tool = server.mcp._tool_manager.get_tool("specivo_get_links")
    assert tool is not None
    properties = tool.parameters["properties"]
    for name in ("since", "until", "as_of"):
        assert name in properties
        assert "time zone" in properties[name]["description"]
    assert "as_of_semantics" in (tool.description or "")
