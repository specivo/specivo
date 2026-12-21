"""The frontier reads (``entity_link_frontier``): the SQL shape of the per-node reads, and the whole-family re-read."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.time_window import TimeWindow
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.relation import IssueRelation
from specivo.services.entity_link_frontier import frontier_edges
from specivo.services.entity_link_frontier_ranks import limited_per_node
from specivo.services.entity_link_neighbour_cap import NeighbourCap
from specivo.services.entity_link_reader import GraphReader
from specivo.services.entity_link_service import ITEM_KINDS
from specivo.testing.sql_recorder import recorded_statements
from tests.integration.link_graph_helpers import build_world, comment, issue, page, rebuild

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

MENTIONS = frozenset({"mention"})
#: How the frontier's node rows render; a nested subquery that stops correlating to the node
#: renders them again, inside its own FROM.
FRONTIER = " AS frontier("

NOW = datetime.now(UTC)
WINDOWS = (
    None,
    TimeWindow(since=NOW - timedelta(days=1)),
    TimeWindow(until=NOW + timedelta(days=1)),
    TimeWindow(as_of=NOW + timedelta(days=1)),
)


def _edges(edges: list[Any]) -> list[tuple]:
    return [(e.source, e.target, e.kind, e.identity) for e in edges]


async def test_every_per_node_read_correlates_to_the_frontier(db_session: AsyncSession) -> None:
    """No per-node subquery lists the frontier in its own FROM: each reads the node of its row."""
    db = db_session
    world = await build_world(db, "EFC")
    root = await issue(db, world, world.home, "Root")
    other = await issue(db, world, world.home, "Other", f"Mentions {root.display_key}")
    child = await issue(db, world, world.home, "Child")
    child.parent_id = root.id
    db.add(IssueRelation(issue_from_id=root.id, issue_to_id=other.id, relation_type="relates"))
    root.description = f"See {other.display_key}"
    await db.commit()
    note = await comment(db, world, root, f"And {other.display_key}")
    sheet = await page(db, world, world.home, "Sheet", f"About {root.display_key}")
    await rebuild(db, root, other, note, sheet)
    frontier = [("issue", root.id), ("issue", other.id), ("wiki_page", sheet.id)]

    checked = 0
    for window in WINDOWS:
        reader = GraphReader(db, world.reader)
        if window is not None:
            reader.hubs.window = window
        for direction in ("out", "in", "both"):
            with recorded_statements(db) as statements:
                await frontier_edges(db, frontier, direction, ITEM_KINDS, NeighbourCap(5, reader.decisions))
            for statement in statements:
                if FRONTIER in statement:
                    assert statement.count(FRONTIER) == 1, statement
                    checked += 1
    # Text links out and in, relations both ways and children were read per node, at least.
    assert checked >= 4 * 3 * 3


async def test_the_check_catches_a_subquery_that_does_not_correlate() -> None:
    """The control for the check above: a nested subquery left uncorrelated renders the frontier twice."""
    captured: list[Any] = []

    class _Session:
        async def execute(self, stmt: Any) -> list[Any]:
            captured.append(stmt)
            return []

    def uncorrelated(node: Any) -> Any:
        parents = select(Issue.parent_id).where(Issue.id == node).scalar_subquery()
        return select(Journal.id).where(Journal.issue_id == parents)

    def correlated(node: Any) -> Any:
        parents = select(Issue.parent_id).where(Issue.id == node).correlate_except(Issue).scalar_subquery()
        return select(Journal.id).where(Journal.issue_id == parents)

    session: Any = _Session()
    for build in (uncorrelated, correlated):
        await limited_per_node(session, Issue.id, [1, 2], build, 3)
    rendered = [str(stmt.compile(dialect=postgresql.dialect())) for stmt in captured]
    assert [sql.count(FRONTIER) for sql in rendered] == [2, 1]


async def test_a_node_whose_batch_is_one_neighbour_is_read_whole_alone(db_session: AsyncSession) -> None:
    """Node A's batch holds only one neighbour (seven comments of one issue), B's does not fill: only A is read
    again in full, and both keep what a read of each alone keeps, ``hit`` included."""
    db = db_session
    world = await build_world(db, "EFW")
    a = await issue(db, world, world.home, "Node A")
    b = await issue(db, world, world.home, "Node B")
    busy = await issue(db, world, world.home, "Busy")
    notes = [await comment(db, world, busy, f"Again {a.display_key}") for _ in range(7)]
    later = [await issue(db, world, world.home, f"Later {n}", f"See {a.display_key}") for n in range(3)]
    about_b = await issue(db, world, world.home, "About B", f"See {b.display_key}")
    await rebuild(db, *notes, *later, about_b)
    reader = GraphReader(db, world.reader)
    nodes = [("issue", a.id), ("issue", b.id)]

    def cap() -> NeighbourCap:
        # Two neighbours, one edge each: a batch of six rows.
        return NeighbourCap(2, reader.decisions, per_neighbour=1)

    alone: list[Any] = []
    hits = []
    for node in nodes:
        one = cap()
        alone.extend(await frontier_edges(db, [node], "in", MENTIONS, one))
        hits.append(one.hit)
    together = cap()
    with recorded_statements(db) as statements:
        batched = await frontier_edges(db, nodes, "in", MENTIONS, together)

    assert _edges(batched) == _edges(alone)
    assert hits == [True, False]
    assert together.hit
    # A's two neighbours: the busy issue (one of its seven comment links) and the first later issue.
    assert [e.source for e in batched if e.target == nodes[0]] == [("issue", busy.id), ("issue", later[0].id)]
    # The batch of both nodes, then A's whole family alone.
    assert len(statements) == 2
    assert statements[1].count(FRONTIER) == 1
