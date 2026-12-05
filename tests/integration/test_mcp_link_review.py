"""Link provenance in ``specivo_get_links`` (JSON and compact) and in the ``Links to:`` lines.

The JSON carries ``id`` and ``provenance`` on every stored edge; the compact
format marks a link nobody made on purpose (``{llm 0.90 unconfirmed}``) and an
agent's (``{agent for alex}``), never a person's or a text link; the inline
lines of ``specivo_show_issue`` mark only what is not explicit.
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.tools import _get_links
from specivo.mcp.tools.links import _link_lines
from specivo.models.relation import IssueRelation
from tests.integration.link_graph_helpers import issue, rebuild
from tests.integration.link_review_helpers import Cast, build_cast, mention

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.serial]


@pytest.fixture
async def cast(db_session: AsyncSession) -> Cast:
    return await build_cast(db_session, "LRM")


async def _world(db: AsyncSession, cast: Cast):
    world = cast.world
    target = await issue(db, world, world.home, "Target")
    typed = await issue(db, world, world.home, "Accepted")
    root = await issue(db, world, world.home, "Root", f"See {target.display_key}")
    await rebuild(db, root)
    db.add_all(
        [
            IssueRelation(
                issue_from_id=root.id,
                issue_to_id=target.id,
                relation_type="relates",
                origin="agent",
                created_by_id=cast.bot.id,
                created_on_behalf_of_id=cast.alex.id,
            ),
            IssueRelation(
                issue_from_id=root.id,
                issue_to_id=typed.id,
                relation_type="blocks",
                origin="similarity",
                origin_detail="keyword",
                created_by_id=cast.alex.id,
                confirmed_by_id=cast.alex.id,
                confirmed_at=root.created_at,
            ),
        ]
    )
    await db.commit()
    row = await mention(db, root, "Ledger", on_behalf_of=cast.alex)
    return root, target, typed, row


async def test_json_carries_the_provenance_of_every_stored_edge(db_session, cast):
    root, _target, _typed, row = await _world(db_session, cast)
    data = json.loads(
        await _get_links(db_session, cast.alex, root.display_key, types=["mention", "relation", "concept"])
    )
    by_id = {edge["id"]: edge["provenance"] for edge in data["edges"]}
    assert by_id[f"mention:{row.id}"]["confirmation"] == "unconfirmed"
    assert by_id[f"mention:{row.id}"]["on_behalf_of"] == cast.alex.login
    origins = sorted(shape["origin"] for shape in by_id.values())
    assert origins == ["agent", "llm", "similarity", "text"]


async def test_compact_marks_only_what_nobody_made_on_purpose_and_agents(db_session, cast):
    root, target, typed, _row = await _world(db_session, cast)
    compact = await _get_links(
        db_session, cast.alex, root.display_key, types=["mention", "relation", "concept"], format="compact"
    )
    lines = compact.splitlines()[1:]
    text = next(line for line in lines if "-mention->" in line)
    assert "{" not in text.split("@")[-1]  # a text link has no marker
    agent = next(line for line in lines if "-relation:relates->" in line)
    assert agent.endswith(f"{{agent for {cast.alex.login}}}")
    similar = next(line for line in lines if "-relation:blocks->" in line)
    assert similar.endswith("{similarity confirmed}")
    concept = next(line for line in lines if "-mentions:" in line)
    assert concept.endswith("{llm 0.90 unconfirmed}")

    inline = await _link_lines(db_session, cast.alex, ("issue", root.id))
    related = next(line for line in inline if line.startswith("Related:"))
    assert "{similarity confirmed}" in related and "{agent" not in related
    links_to = next(line for line in inline if line.startswith("Links to:"))
    assert target.display_key in links_to and "{" not in links_to
    assert typed.display_key in related


async def test_filters_on_provenance_through_the_tool(db_session, cast):
    root, _target, _typed, row = await _world(db_session, cast)
    data = json.loads(
        await _get_links(
            db_session,
            cast.alex,
            root.display_key,
            types=["mention", "relation", "concept"],
            filter={"confirmed": False},
        )
    )
    assert [edge["id"] for edge in data["edges"]] == [f"mention:{row.id}"]
    data = json.loads(
        await _get_links(
            db_session, cast.alex, root.display_key, types=["mention", "relation", "concept"], filter={"origin": "text"}
        )
    )
    assert {edge["provenance"]["origin"] for edge in data["edges"]} == {"text"}
