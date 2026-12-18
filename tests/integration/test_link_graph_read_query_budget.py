"""How many SQL statements the link graph reads run, and that the count does not grow with the frontier.

The neighbour reads used to run every edge family once per node, so depth 2 over fifty neighbours
cost several hundred round trips. They now read each family once per depth level for the whole
frontier. These tests pin a budget for a read at depth 1 and 2, for the project graph and for a
path search, on the world of the equivalence test (``link_reads_world``), and check that a depth-2
read and a path search run the same number of statements however many neighbours the frontier holds.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.services.entity_link_nodes import COMMITS_KEY
from specivo.services.entity_link_query import find_path
from specivo.services.entity_link_service import ALL_KINDS, ITEM_KINDS
from specivo.testing.sql_recorder import recorded_statements
from tests.integration.link_graph_helpers import issue, links, rebuild
from tests.integration.link_reads_world import ReadsWorld, build_reads_world, node_of

pytestmark = [pytest.mark.vector_storage, pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

# Each budget is the count measured on this world plus two, so an added statement shows up.
# Every edge family of an issue at depth 1, all kinds, with the reader's checks, the node descriptions,
# the hub degrees and the provenance (71; one node reads the same either way).
DEPTH_1_BUDGET = 73
# Depth 2 from the hub (7 neighbours): one more level of the same families for the whole frontier at
# once (60; before the reads were batched, about 8 more per neighbour).
DEPTH_2_BUDGET = 62
# The project graph: the seed ranking, then each family once for all the seeds (87; 191 before).
PROJECT_GRAPH_BUDGET = 89
# A path of three hops: a fixed number of statements per hop (35; text links now index probes).
PATH_BUDGET = 37


@pytest.fixture
async def rw(db_session: AsyncSession) -> ReadsWorld:
    return await build_reads_world(db_session, "LRB")


async def _count(db: AsyncSession, read: Any) -> int:
    await read()  # warm-up: the role and module caches of the session, as on a running server
    with recorded_statements(db) as statements:
        await read()
    return len(statements)


async def _counts(db: AsyncSession, rw: ReadsWorld) -> dict[str, int]:
    reader = rw.users["reader"]
    root, hub = node_of(rw, "root"), node_of(rw, "hub")
    return {
        "depth_1": await _count(db, lambda: links.get_links(db, reader, root, kinds=ALL_KINDS, limit=50)),
        "depth_2": await _count(
            db, lambda: links.get_links(db, reader, hub, depth=2, default_kinds=ITEM_KINDS, limit=50)
        ),
        "project": await _count(db, lambda: links.get_project_graph(db, reader, rw.projects["home"].id)),
        "path": await _count(db, lambda: find_path(db, reader, node_of(rw, "c3"), node_of(rw, "m4"))),
    }


async def test_link_graph_reads_stay_within_budget(db_session, rw):
    counts = await _counts(db_session, rw)
    assert counts["depth_1"] <= DEPTH_1_BUDGET, counts
    assert counts["depth_2"] <= DEPTH_2_BUDGET, counts
    assert counts["project"] <= PROJECT_GRAPH_BUDGET, counts
    assert counts["path"] <= PATH_BUDGET, counts


async def test_the_count_does_not_grow_with_the_frontier(db_session, rw):
    before = await _counts(db_session, rw)
    hub = rw.issues["hub"]
    home = rw.projects["home"]
    more = [await issue(db_session, rw.base, home, f"More {n}", f"Also {hub.display_key}") for n in range(12)]
    # Each with a hand-typed SHA: their lookup is one statement for the whole frontier, not one per issue.
    for n, item in enumerate(more):
        item.issue_metadata = {COMMITS_KEY: [f"{n:x}abcdef0"]}
    await db_session.commit()
    await rebuild(db_session, *more)
    after = await _counts(db_session, rw)
    assert after == before
