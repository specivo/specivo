"""The quote read of an excerpt reads one passage for a single-passage part, and only its run for a range.

``excerpt_reads.quotes`` reads every part's words in one flat statement, one
row per passage of the part's run (``coalesce(end, start)`` for a single
passage, capped at the quote's length in passages for a range). An earlier
read aggregated a range's text in a correlated subquery that also ran for
single-passage parts, over up to the cap's worth of following passages, and
threw the result away. These tests pin the shape: the statement has no
subplan or aggregate, a single passage in a long meeting yields one row in
``EXPLAIN ANALYZE``, and a range yields one row per passage it covers.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.integration.meeting_world import World, add_issue, build_world, call, create_meeting
from tests.integration.passage_link_helpers import import_transcript, issue_quotes_path, link
from tests.sql_plans import plan_nodes, recorded

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Passages after the linked one: more than a single part may ever read.
_FOLLOWING = 40
#: A label only the quote rows statement selects (``excerpt_reads._quote_rows``).
_QUOTE_NEEDLE = "AS piece"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "QRS")


def _key(w: World, name: str) -> str:
    return f"{w.project.key}-{w.issues[name].sequence_number}"


async def _meeting(client: AsyncClient, w: World) -> int:
    number = int((await create_meeting(client, w))["number"])
    texts = [f"Point {n} of the weekly plan." for n in range(1, _FOLLOWING + 2)]
    resp = await import_transcript(client, w, number, *(("Alex Kim", text) for text in texts))
    assert resp.status_code == 201, resp.text
    return number


async def _quoted(
    client: AsyncClient, w: World, db: AsyncSession, name: str
) -> tuple[list[dict[str, Any]], list[tuple[str, Any]]]:
    """The issue's meeting quotes over REST, and the quote rows statements that read them."""
    with recorded(db, _QUOTE_NEEDLE) as seen:
        resp = await call(client, w, "author", "GET", issue_quotes_path(_key(w, name)))
    assert resp.status_code == 200, resp.text
    assert seen, "the quote rows statement did not run"
    return resp.json()["items"], seen


async def _analyzed(db: AsyncSession, statement: tuple[str, Any]) -> dict[str, Any]:
    """The top node of ``EXPLAIN ANALYZE`` of *statement* on the test's connection."""
    sql, params = statement
    connection = await db.connection()
    plan = (await connection.exec_driver_sql(f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}", params)).scalar_one()
    if isinstance(plan, str):
        plan = json.loads(plan)
    return dict(plan[0]["Plan"])


def _subplans_and_aggregates(top: dict[str, Any]) -> list[str]:
    return [
        str(node["Node Type"])
        for node in plan_nodes(top)
        if node.get("Parent Relationship") == "SubPlan" or node["Node Type"] == "Aggregate"
    ]


async def test_a_single_passage_quote_reads_only_its_passage(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await add_issue(db_session, world, "Single")
    number = await _meeting(client, world)
    resp = await link(client, world, "author", number, 1, _key(world, "Single"))
    assert resp.status_code == 201, resp.text

    items, seen = await _quoted(client, world, db_session, "Single")

    assert [item["text"] for item in items] == ["Point 1 of the weekly plan."]
    top = await _analyzed(db_session, seen[-1])
    assert _subplans_and_aggregates(top) == []
    assert top["Actual Rows"] == 1


async def test_a_range_quote_reads_one_row_per_passage_it_covers(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await add_issue(db_session, world, "Range")
    number = await _meeting(client, world)
    resp = await link(client, world, "author", number, 2, _key(world, "Range"), end_number=4)
    assert resp.status_code == 201, resp.text

    items, seen = await _quoted(client, world, db_session, "Range")

    assert [item["text"] for item in items] == [
        "Point 2 of the weekly plan. Point 3 of the weekly plan. Point 4 of the weekly plan."
    ]
    top = await _analyzed(db_session, seen[-1])
    assert _subplans_and_aggregates(top) == []
    assert top["Actual Rows"] == 3
