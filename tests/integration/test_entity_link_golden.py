"""The link graph reads stay exactly as recorded in ``snapshots/entity_link_golden.json``.

One fixture world holds every kind of item the graph knows: issues (one of
them private), wiki pages, a broken wiki link, attachments (on an issue, a
wiki page and a private comment), commits, pull requests and tags (the root issue has three and
the wiki page two, linked in another order than the tag ids, so the order of tag edges is covered).
Three readers read it: an insider who may see the private issue (it is assigned to
them), the plain reader, who may not, and an admin, who also sees the file on
the private comment. For each the snapshot
records ``get_links`` at depth 2 over the agent's default kinds (hubs on, as
``specivo_get_links`` reads it), the REST default kinds at depth 1 (attachment
edges included), the compact text, the project graph, and the shortest path
between two issues whose shortest route runs through the private issue, and the path from the root
issue to the wiki page over tags only (two routes of equal length, through "design" or "ops").

It guards refactors of the read side: any change in output, order or
visibility fails here. When a change is intended, regenerate the file and
review its diff::

    SPECIVO_UPDATE_LINK_SNAPSHOT=1 uv run pytest -n 0 tests/integration/test_entity_link_golden.py

The plain reader's case also asserts directly that the private issue is
absent from the nodes, the edges and the path, so a snapshot regenerated
with a leak still fails.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.attachment import Attachment
from specivo.models.relation import IssueRelation
from specivo.models.repository import IssueCommitLink, IssuePullRequestLink, PullRequest, RepositoryCommit
from specivo.models.tag import Tag, TagLink
from specivo.models.user import User
from specivo.services.entity_link_compact import compact_graph, compact_path
from specivo.services.entity_link_query import find_path
from specivo.services.entity_link_service import AGENT_DEFAULT_KINDS, ITEM_KINDS, resolve_root
from tests.factories.user import UserFactory
from tests.fixtures.forge_hooks import make_integration
from tests.integration.link_graph_helpers import (
    World,
    build_world,
    comment,
    grant,
    issue,
    links,
    page,
    rebuild,
    wiki_ref,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

SNAPSHOT = Path(__file__).parent / "snapshots" / "entity_link_golden.json"
_UPDATE = os.environ.get("SPECIVO_UPDATE_LINK_SNAPSHOT") == "1"

SHA_PUBLIC = "c0ffee00" + "1" * 32
SHA_PRIVATE = "deadbeef" + "2" * 32
PRIVATE_TITLE = "Private rollout plan"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "ELG")


async def _build(db: AsyncSession, world: World) -> dict[str, Any]:
    """The fixture world; returns the refs and ids the reads and the normalisation need."""
    home = world.home
    insider = UserFactory.build(login="elg_insider", status="active")
    db.add(insider)
    await db.flush()
    await grant(db, insider, home, ["view_issues", "view_wiki"])

    target = await issue(db, world, home, "Target")
    bridge = await issue(db, world, home, "Bridge", f"Leads on to {target.display_key}")
    private = await issue(db, world, home, PRIVATE_TITLE, f"Shortcut to {target.display_key}", private=True)
    private.assigned_to_id = insider.id
    blocked = await issue(db, world, home, "Blocked work")
    notes = await page(db, world, home, "Design Notes", f"Background in {bridge.display_key}")
    root = await issue(
        db,
        world,
        home,
        "Root",
        f"See [[Design Notes]] and [[Missing Page]]; {private.display_key} and {blocked.display_key}. "
        "![chart](chart.png)",
    )
    db.add(IssueRelation(issue_from_id=root.id, issue_to_id=blocked.id, relation_type="blocks"))
    chart = Attachment(
        container_type="Issue",
        container_id=root.id,
        filename="chart.png",
        disk_filename="elg-chart-1",
        filesize=1,
        author_id=world.admin.id,
    )
    db.add(chart)
    tag = Tag(project_id=home.id, name="rollout")
    db.add(tag)
    await db.flush()
    # Two more tags, created after "rollout" so their ids are higher. The links below are added in
    # an order that differs from the tag id order (root: ops, rollout, design; notes: ops, design),
    # so the heap order of the link rows is not the expected edge order and a sequential scan without
    # ORDER BY shows it.
    design_tag = Tag(project_id=home.id, name="design")
    ops_tag = Tag(project_id=home.id, name="ops")
    db.add_all([design_tag, ops_tag])
    await db.flush()
    db.add(TagLink(tag_id=ops_tag.id, issue_id=root.id))
    db.add(TagLink(tag_id=tag.id, issue_id=root.id))
    db.add(TagLink(tag_id=design_tag.id, issue_id=root.id))
    db.add(TagLink(tag_id=tag.id, issue_id=private.id))
    db.add(TagLink(tag_id=ops_tag.id, wiki_page_id=notes.id))
    db.add(TagLink(tag_id=design_tag.id, wiki_page_id=notes.id))
    integration = await make_integration(db, home)
    public_commit = RepositoryCommit(integration_id=integration.id, sha=SHA_PUBLIC, message="Unblock the work\n\nbody")
    private_commit = RepositoryCommit(integration_id=integration.id, sha=SHA_PRIVATE, message="Private rollout")
    db.add_all([public_commit, private_commit])
    await db.flush()
    db.add(IssueCommitLink(commit_id=public_commit.id, issue_id=blocked.id, source="message"))
    db.add(IssueCommitLink(commit_id=private_commit.id, issue_id=private.id, source="message"))
    public_pr = PullRequest(integration_id=integration.id, provider="github", number=7, title="Unblock", state="open")
    private_pr = PullRequest(
        integration_id=integration.id, provider="github", number=8, title="Rollout", state="closed"
    )
    db.add_all([public_pr, private_pr])
    await db.flush()
    db.add(IssuePullRequestLink(pull_request_id=public_pr.id, issue_id=blocked.id, source="branch"))
    db.add(IssuePullRequestLink(pull_request_id=private_pr.id, issue_id=private.id, source="branch"))
    sketch = Attachment(
        container_type="WikiPage",
        container_id=notes.id,
        filename="sketch.png",
        disk_filename="elg-sketch-1",
        filesize=1,
        author_id=world.admin.id,
    )
    db.add(sketch)
    await db.commit()
    note = await comment(db, world, root, "Draft numbers: ![numbers](numbers.png)", private=True)
    numbers = Attachment(
        container_type="Journal",
        container_id=note.id,
        filename="numbers.png",
        disk_filename="elg-numbers-1",
        filesize=1,
        author_id=world.admin.id,
    )
    db.add(numbers)
    await db.commit()
    await rebuild(db, target, bridge, private, blocked, notes, root, note)
    return {
        "insider": insider,
        "root": root.display_key,
        "target": target.display_key,
        "notes": wiki_ref(home, notes.slug),
        "private": private.display_key,
        "ids": {
            "attachment": {chart.id: "chart", sketch.id: "sketch", numbers.id: "numbers"},
            "pr": {public_pr.id: "public", private_pr.id: "private"},
            "journal": {note.id: "note"},
        },
    }


def _normalise(data: Any, ids: dict[str, dict[int, str]]) -> Any:
    """Replace the database ids that leak into refs and URLs (attachments, pull requests, comments)."""
    text = json.dumps(data, ensure_ascii=False, sort_keys=False)
    for item_id, name in ids["attachment"].items():
        text = text.replace(f"attachment:{item_id}", f"attachment:<{name}>")
        text = text.replace(f"/attachments/{item_id}/", f"/attachments/<{name}>/")
    for item_id, name in ids["pr"].items():
        text = text.replace(f"pr:{item_id}", f"pr:<{name}>")
    for item_id, name in ids["journal"].items():
        text = text.replace(f"#journal-{item_id}", f"#journal-<{name}>")
    # Edge ids are row ids: number them in the order they first appear.
    seen: dict[str, str] = {}

    def edge_id(match: re.Match[str]) -> str:
        return seen.setdefault(match.group(0), f'"{match.group(1)}:<{len(seen) + 1}>"')

    text = re.sub(r'"(link|relation|mention):\d+"', edge_id, text)
    return json.loads(text)


async def _reads(db: AsyncSession, user: User, world: World, made: dict[str, Any]) -> dict[str, Any]:
    root = await resolve_root(db, user, made["root"], hubs=True)
    goal = await resolve_root(db, user, made["target"], hubs=True)
    agent = await links.get_links(
        db, user, root, depth=2, default_kinds=AGENT_DEFAULT_KINDS, count_attachments=True, limit=50
    )
    agent_dict = agent.as_dict()
    agent_compact = compact_graph(agent)
    rest = await links.get_links(db, user, root, default_kinds=ITEM_KINDS)
    project = await links.get_project_graph(db, user, world.home.id)
    path = await find_path(db, user, root, goal)
    notes = await resolve_root(db, user, made["notes"], hubs=True)
    # Over tags only, the issue and the page meet through "design" or "ops": which one is found
    # first follows the order of the batched tag read.
    tag_path = await find_path(db, user, root, notes, types=["tagged"])
    out = {
        "agent_depth_2": agent_dict,
        "agent_depth_2_compact": agent_compact.splitlines(),
        "rest_depth_1": rest.as_dict(),
        "project_graph": project.as_dict(),
        "path": path.as_dict(),
        "path_compact": compact_path(path).splitlines(),
        "tag_path": tag_path.as_dict(),
        "tag_path_compact": compact_path(tag_path).splitlines(),
    }
    return _normalise(out, made["ids"])


def _refs_in(read: dict[str, Any]) -> set[str]:
    refs: set[str] = set()
    for graph in (read["agent_depth_2"], read["rest_depth_1"], read["project_graph"]):
        refs |= {n["ref"] for n in graph["nodes"]}
        refs |= {e["source"] for e in graph["edges"]} | {e["target"] for e in graph["edges"]}
    for found in (read["path"], read["tag_path"]):
        path = found["path"] or {"nodes": [], "edges": []}
        refs |= {n["ref"] for n in path["nodes"]}
        refs |= {e["source"] for e in path["edges"]} | {e["target"] for e in path["edges"]}
    return refs


async def test_link_graph_reads_match_the_snapshot(db_session, world):
    made = await _build(db_session, world)
    current = {
        "insider": await _reads(db_session, made["insider"], world, made),
        "reader": await _reads(db_session, world.reader, world, made),
        "admin": await _reads(db_session, world.admin, world, made),
    }

    # The insider sees the private issue, and the shortest path runs through it.
    assert made["private"] in _refs_in(current["insider"])
    assert current["insider"]["path"]["path"]["hops"] == 2
    # The plain reader never meets it: not as a node, not at either end of an edge, not on the path.
    hidden = current["reader"]
    assert made["private"] not in _refs_in(hidden)
    assert PRIVATE_TITLE not in json.dumps(hidden)
    assert SHA_PRIVATE[:12] not in json.dumps(hidden)
    assert hidden["path"]["path"]["hops"] == 3
    assert "pr:<private>" not in json.dumps(hidden)
    # The file on the private comment is the admin's alone.
    assert "numbers.png" not in json.dumps(current["insider"]) + json.dumps(hidden)
    assert "numbers.png" in json.dumps(current["admin"])

    if _UPDATE:
        SNAPSHOT.parent.mkdir(exist_ok=True)
        SNAPSHOT.write_text(json.dumps(current, ensure_ascii=False, indent=1) + "\n")
    recorded = json.loads(SNAPSHOT.read_text())
    assert current == recorded


#: Planner settings that change how Postgres reads a table (a scan type, a join method). Which plan it
#: picks moves with the table statistics, so on a long-lived database the same read can come back
#: through another one.
PLANNER_SETTINGS = (
    "enable_seqscan",
    "enable_indexscan",
    "enable_bitmapscan",
    "enable_hashjoin",
    "enable_nestloop",
    "enable_mergejoin",
    "enable_hashagg",
    "enable_sort",
)


async def test_link_graph_reads_do_not_depend_on_the_query_plan(db_session, world):
    """Every read orders its rows on a unique key, so the snapshot holds whichever plan Postgres picks."""
    made = await _build(db_session, world)
    recorded = json.loads(SNAPSHOT.read_text())
    for setting in PLANNER_SETTINGS:
        await db_session.execute(text(f"SET LOCAL {setting} = off"))
        for name, user in (("insider", made["insider"]), ("reader", world.reader), ("admin", world.admin)):
            assert await _reads(db_session, user, world, made) == recorded[name], f"{setting} off, read as {name}"
        assert (await db_session.execute(text(f"SHOW {setting}"))).scalar() == "off", setting
        await db_session.execute(text(f"SET LOCAL {setting} = DEFAULT"))
