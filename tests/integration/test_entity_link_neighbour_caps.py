"""Neighbour reads of one node are capped per edge family and filtered for the reader before the cap.

``entity_link_frontier``: each family (text links in and out, relations,
children, files) reads at most ``limit + 1`` rows, and a family with more marks
the graph ``truncated``. Rows the reader may not see are left out in SQL, so
they never take a place under the cap and are never counted. A node with tens
of thousands of edges answers in a bounded number of statements and never
binds more ids than the cap (asyncpg refuses statements with over 32,767
parameters).
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.time_window import TimeWindow, parse_window
from specivo.models.attachment import Attachment
from specivo.models.issue import Issue
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule
from specivo.models.relation import IssueRelation
from specivo.models.repository import IssueCommitLink, IssuePullRequestLink, PullRequest, RepositoryCommit
from specivo.models.role import Role
from specivo.models.tag import Tag
from specivo.models.user import User
from specivo.models.wiki import WikiPage
from specivo.services.anonymous_user_service import get_anonymous_user
from specivo.services.entity_link_frontier import frontier_edges
from specivo.services.entity_link_kinds import (
    KIND_ATTACHMENT,
    KIND_CHILD,
    KIND_COMMIT,
    KIND_PARENT,
    KIND_PULL_REQUEST,
    KIND_RELATION,
)
from specivo.services.entity_link_neighbour_cap import NeighbourCap
from specivo.services.entity_link_reader import GraphReader
from specivo.services.permission_service import clear_role_cache
from specivo.testing.sql_recorder import recorded_statements
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory
from tests.fixtures.forge_hooks import make_integration
from tests.integration.link_graph_helpers import World, build_world, comment, grant, issue, links, page, rebuild

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

MENTIONS = frozenset({"mention"})
# Above asyncpg's 32,767 bind parameters: one IN list over these would be refused.
HUB_EDGES = 33_500


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "ENC")


async def _own_only_user(db: AsyncSession, world: World) -> User:
    """A member of ``home`` whose role shows only their own issues (``issues_visibility='own'``)."""
    user = UserFactory.build(login="enc_own", status="active")
    role = Role(name="enc-own", permissions=["view_issues", "view_wiki"], builtin=0, issues_visibility="own")
    db.add_all([user, role])
    await db.flush()
    member = Member(user_id=user.id, project_id=world.home.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.commit()
    clear_role_cache(db)
    return user


def _refs(graph) -> set[str]:
    return {node.ref for node in graph.nodes}


# ---------------------------------------------------------------------------
# Visibility is applied before the cap
# ---------------------------------------------------------------------------


async def test_hidden_sources_never_take_a_place_under_the_cap(db_session, world):
    """The oldest mentions come from what the reader may not see; the cap still fills with visible ones."""
    db = db_session
    root = await issue(db, world, world.home, "Root")
    mention = f"See {root.display_key}"
    # Hidden from the reader, oldest first: a private issue, an issue of a hidden project,
    # a private note, a page of a hidden project.
    private = await issue(db, world, world.home, "Private source", mention, private=True)
    elsewhere = await issue(db, world, world.hidden, "Hidden project source", mention)
    noted = await issue(db, world, world.home, "Noted")
    note = await comment(db, world, noted, mention, private=True)
    hidden_page = await page(db, world, world.hidden, "Hidden source page", mention)
    # Visible: two issues and a page.
    seen = [await issue(db, world, world.home, f"Visible {i}", mention) for i in range(2)]
    seen_page = await page(db, world, world.home, "Visible source page", mention)
    await rebuild(db, private, elsewhere, note, hidden_page, *seen, seen_page)

    graph = await links.get_links(db, world.reader, ("issue", root.id), direction="in", kinds=MENTIONS, limit=3)
    assert _refs(graph) == {seen[0].display_key, seen[1].display_key, f"wiki:{world.home.key}/visible-source-page"}
    assert not graph.truncated  # nothing the reader may see was left out

    tight = await links.get_links(db, world.reader, ("issue", root.id), direction="in", kinds=MENTIONS, limit=2)
    assert _refs(tight) == {seen[0].display_key, seen[1].display_key}
    assert tight.truncated

    # The admin sees all seven sources: the same read is cut, and says so.
    admin_view = await links.get_links(db, world.admin, ("issue", root.id), direction="in", kinds=MENTIONS, limit=3)
    assert _refs(admin_view) == {private.display_key, elsewhere.display_key, noted.display_key}
    assert admin_view.truncated


async def test_an_own_only_role_fills_the_cap_with_its_own_issues(db_session, world):
    db = db_session
    own_user = await _own_only_user(db, world)
    root = await issue(db, world, world.home, "Root")
    root.assigned_to_id = own_user.id
    others = [await issue(db, world, world.home, f"Not mine {i}", f"About {root.display_key}") for i in range(3)]
    mine = await issue(db, world, world.home, "Mine", f"About {root.display_key}")
    mine.assigned_to_id = own_user.id
    await db.commit()
    await rebuild(db, *others, mine)

    graph = await links.get_links(db, own_user, ("issue", root.id), direction="in", kinds=MENTIONS, limit=1)
    assert _refs(graph) == {mine.display_key}
    assert not graph.truncated


async def test_relations_and_children_are_filtered_before_the_cap(db_session, world):
    db = db_session
    epic = await issue(db, world, world.home, "Epic")
    hidden_child = await issue(db, world, world.home, "Private child", private=True)
    other_project_child = await issue(db, world, world.hidden, "Child elsewhere")
    visible_child = await issue(db, world, world.home, "Visible child")
    for child in (hidden_child, other_project_child, visible_child):
        child.parent_id = epic.id
    hidden_blocker = await issue(db, world, world.hidden, "Hidden blocker")
    visible_blocker = await issue(db, world, world.home, "Visible blocker")
    db.add_all(
        [
            IssueRelation(issue_from_id=hidden_blocker.id, issue_to_id=epic.id, relation_type="blocks"),
            IssueRelation(issue_from_id=visible_blocker.id, issue_to_id=epic.id, relation_type="blocks"),
        ]
    )
    await db.commit()

    for direction in ("in", "out"):
        children = await links.get_links(
            db, world.reader, ("issue", epic.id), direction=direction, kinds={KIND_PARENT, KIND_CHILD}, limit=1
        )
        assert _refs(children) == {visible_child.display_key}, direction
        assert not children.truncated, direction
        relations = await links.get_links(
            db, world.reader, ("issue", epic.id), direction=direction, kinds={KIND_RELATION}, limit=1
        )
        assert _refs(relations) == {visible_blocker.display_key}, direction
        assert not relations.truncated, direction

    admin_children = await links.get_links(
        db, world.admin, ("issue", epic.id), direction="in", kinds={KIND_PARENT}, limit=1
    )
    assert _refs(admin_children) == {hidden_child.display_key}
    assert admin_children.truncated


# ---------------------------------------------------------------------------
# Every family stops at the cap and says so
# ---------------------------------------------------------------------------


async def test_each_family_reads_at_most_the_cap_and_notes_more(db_session, world):
    db = db_session
    root = await issue(db, world, world.home, "Root")
    for i in range(3):
        child = await issue(db, world, world.home, f"Child {i}", f"Mentions {root.display_key}")
        child.parent_id = root.id
        db.add(IssueRelation(issue_from_id=child.id, issue_to_id=root.id, relation_type="relates"))
        db.add(
            Attachment(
                container_type="Issue",
                container_id=root.id,
                filename=f"file-{i}.txt",
                disk_filename=f"enc-file-{i}",
                filesize=1,
                author_id=world.admin.id,
            )
        )
        await rebuild(db, child)
    targets = [await issue(db, world, world.home, f"Target {i}") for i in range(3)]
    root.description = " ".join(t.display_key for t in targets)
    await db.commit()
    await rebuild(db, root)

    reader = GraphReader(db, world.reader)
    node = ("issue", root.id)
    for direction, kinds in (
        ("in", MENTIONS),
        ("out", MENTIONS),
        ("in", frozenset({KIND_RELATION})),
        ("out", frozenset({KIND_RELATION})),
        ("in", frozenset({KIND_PARENT})),
        ("out", frozenset({KIND_CHILD})),
        ("out", frozenset({KIND_ATTACHMENT})),
    ):
        cap = NeighbourCap(2, reader.decisions)
        edges = await frontier_edges(db, [node], direction, kinds, cap)
        assert len(edges) == 2, (direction, kinds)
        assert cap.hit, (direction, kinds)
        roomy = NeighbourCap(3, reader.decisions)
        assert len(await frontier_edges(db, [node], direction, kinds, roomy)) == 3, (direction, kinds)
        assert not roomy.hit, (direction, kinds)


async def test_the_cap_counts_neighbours_not_edges(db_session, world):
    """Seven comments of B mention A, then C does: two neighbours, both shown, nothing left out."""
    db = db_session
    root = await issue(db, world, world.home, "A")
    talker = await issue(db, world, world.home, "B")
    notes = [await comment(db, world, talker, f"Again {root.display_key} ({i})") for i in range(7)]
    late = await issue(db, world, world.home, "C", f"Also {root.display_key}")
    await rebuild(db, *notes, late)

    graph = await links.get_links(db, world.reader, ("issue", root.id), direction="in", kinds=MENTIONS, limit=2)
    assert _refs(graph) == {talker.display_key, late.display_key}
    assert len(graph.edges) == 8
    assert not graph.truncated

    # One more neighbour than the limit: the read says more.
    tight = await links.get_links(db, world.reader, ("issue", root.id), direction="in", kinds=MENTIONS, limit=1)
    assert _refs(tight) == {talker.display_key}
    assert tight.truncated


async def test_edges_to_one_neighbour_stop_at_their_own_bound(db_session, world):
    db = db_session
    root = await issue(db, world, world.home, "A")
    talker = await issue(db, world, world.home, "B")
    notes = [await comment(db, world, talker, f"Again {root.display_key} ({i})") for i in range(5)]
    await rebuild(db, *notes)
    reader = GraphReader(db, world.reader)

    cap = NeighbourCap(5, reader.decisions, per_neighbour=3)
    edges = await frontier_edges(db, [("issue", root.id)], "in", MENTIONS, cap)
    assert len(edges) == 3
    assert cap.hit
    roomy = NeighbourCap(5, reader.decisions, per_neighbour=5)
    assert len(await frontier_edges(db, [("issue", root.id)], "in", MENTIONS, roomy)) == 5
    assert not roomy.hit


async def test_a_batch_of_one_neighbour_reads_on_to_the_next(db_session, world):
    """The first rows all come from B: the read looks past them and still finds C."""
    db = db_session
    root = await issue(db, world, world.home, "A")
    talker = await issue(db, world, world.home, "B")
    notes = [await comment(db, world, talker, f"Again {root.display_key} ({i})") for i in range(7)]
    late = await issue(db, world, world.home, "C", f"Also {root.display_key}")
    await rebuild(db, *notes, late)

    cap = NeighbourCap(2, GraphReader(db, world.reader).decisions, per_neighbour=1)
    assert cap.batch == 6
    edges = await frontier_edges(db, [("issue", root.id)], "in", MENTIONS, cap)
    assert sorted(edge.source[1] for edge in edges) == sorted([talker.id, late.id])
    assert cap.hit  # B has more than one edge


# ---------------------------------------------------------------------------
# A window applies before the cap
# ---------------------------------------------------------------------------


async def _age(db: AsyncSession, model: Any, ids: list[int], days: int) -> None:
    await db.execute(update(model).where(model.id.in_(ids)).values(created_at=datetime.now(UTC) - timedelta(days=days)))
    await db.commit()


def _since_yesterday() -> TimeWindow:
    return parse_window(since=(datetime.now(UTC) - timedelta(days=1)).date().isoformat())


async def test_a_window_keeps_new_children_under_a_cap_of_old_ones(db_session, world):
    db = db_session
    epic = await issue(db, world, world.home, "Epic")
    old = [await issue(db, world, world.home, f"Old child {i}") for i in range(4)]
    new = [await issue(db, world, world.home, f"New child {i}") for i in range(2)]
    for child in (*old, *new):
        child.parent_id = epic.id
    await db.commit()
    await _age(db, Issue, [child.id for child in old], 400)
    top = await page(db, world, world.home, "Top")
    old_pages = [await page(db, world, world.home, f"Old page {i}") for i in range(4)]
    new_page = await page(db, world, world.home, "New page")
    for child_page in (*old_pages, new_page):
        child_page.parent_id = top.id
    await db.commit()
    await _age(db, WikiPage, [p.id for p in old_pages], 400)

    children = await links.get_links(
        db, world.reader, ("issue", epic.id), direction="out", kinds={KIND_CHILD}, limit=2, window=_since_yesterday()
    )
    assert _refs(children) == {child.display_key for child in new}
    assert not children.truncated
    pages = await links.get_links(
        db, world.reader, ("wiki_page", top.id), direction="out", kinds={KIND_CHILD}, limit=1, window=_since_yesterday()
    )
    assert _refs(pages) == {f"wiki:{world.home.key}/{new_page.slug}"}
    assert not pages.truncated


async def test_a_window_keeps_new_commits_and_pull_requests_under_a_cap_of_old_ones(db_session, world):
    db = db_session
    root = await issue(db, world, world.home, "Root")
    integration = await make_integration(db, world.home)
    commits = [RepositoryCommit(integration_id=integration.id, sha=f"{i:040x}", message=f"C{i}") for i in range(4)]
    prs = [
        PullRequest(integration_id=integration.id, provider="github", number=i, title=f"P{i}", state="open")
        for i in range(4)
    ]
    db.add_all([*commits, *prs])
    await db.flush()
    commit_links = [IssueCommitLink(commit_id=c.id, issue_id=root.id, source="message") for c in commits]
    pr_links = [IssuePullRequestLink(pull_request_id=p.id, issue_id=root.id, source="title") for p in prs]
    db.add_all([*commit_links, *pr_links])
    await db.commit()
    long_ago = datetime.now(UTC) - timedelta(days=400)
    await db.execute(
        update(IssueCommitLink)
        .where(IssueCommitLink.commit_id.in_([c.id for c in commits[:3]]))
        .values(created_at=long_ago)
    )
    await db.execute(
        update(IssuePullRequestLink)
        .where(IssuePullRequestLink.pull_request_id.in_([p.id for p in prs[:3]]))
        .values(created_at=long_ago)
    )
    await db.commit()

    graph = await links.get_links(
        db,
        world.reader,
        ("issue", root.id),
        direction="out",
        kinds={KIND_COMMIT, KIND_PULL_REQUEST},
        limit=2,
        window=_since_yesterday(),
    )
    assert {node.type for node in graph.nodes} == {"commit", "pull_request"}
    assert len(graph.nodes) == 2
    assert not graph.truncated


# ---------------------------------------------------------------------------
# What the reader cannot see never marks the read truncated
# ---------------------------------------------------------------------------


async def test_hidden_missing_and_unknown_targets_look_the_same_under_the_cap(db_session, world):
    db = db_session
    visible = await issue(db, world, world.home, "Visible")
    hidden = [await issue(db, world, world.hidden, f"Hidden {i}") for i in range(3)]
    probes = [
        await issue(db, world, world.home, "Probe hidden", " ".join(h.display_key for h in hidden)),
        await issue(db, world, world.home, "Probe missing", " ".join(f"{world.hidden.key}-90{i}" for i in range(3))),
        await issue(db, world, world.home, "Probe unknown", "QZXA-1 QZXB-2 QZXC-3"),
    ]
    for probe in probes:
        probe.description = f"{probe.description} {visible.display_key}"
    await db.commit()
    await rebuild(db, *probes)

    shapes = []
    for probe in probes:
        graph = await links.get_links(db, world.reader, ("issue", probe.id), direction="out", kinds=MENTIONS, limit=1)
        shapes.append(([(e.kind, e.target, e.broken) for e in graph.edges], _refs(graph), graph.truncated))
    assert shapes == [([("mention", visible.display_key, False)], {visible.display_key}, False)] * 3


async def test_an_anonymous_reader_gets_no_files_and_no_more_hint(db_session, world):
    db = db_session
    root = await issue(db, world, world.home, "With files")
    db.add_all(
        Attachment(
            container_type="Issue",
            container_id=root.id,
            filename=f"f{i}.txt",
            disk_filename=f"enc-anon-{i}",
            filesize=1,
            author_id=world.admin.id,
        )
        for i in range(5)
    )
    await db.commit()
    anonymous = await get_anonymous_user(db)
    assert anonymous is not None
    cap = NeighbourCap(2, GraphReader(db, anonymous).decisions)
    assert await frontier_edges(db, [("issue", root.id)], "out", frozenset({KIND_ATTACHMENT}), cap) == []
    assert not cap.hit


async def test_own_wiki_readings_never_take_a_place_under_the_cap(db_session, world):
    """``[[KEY:Page]]`` read as a link into KEY's wiki by a reader of that wiki: its own-wiki row is left out."""
    db = db_session
    shared = ProjectFactory.build(key="ENCS", name="ENC Shared", is_public=False)
    db.add(shared)
    await db.flush()
    db.add(EnabledModule(project_id=shared.id, name="wiki"))
    await db.commit()
    await grant(db, world.reader, shared, ["view_wiki"])
    await page(db, world, shared, "Design")
    own = await page(db, world, world.home, f"{shared.key}:Design")
    readings = [await page(db, world, world.home, f"Pointer {i}", f"[[{shared.key}:Design]]") for i in range(3)]
    plain = await page(db, world, world.home, "Plain", f"[x](/projects/{world.home.key}/wiki/{own.slug}/)")
    await rebuild(db, *readings, plain)

    kinds = {"wiki_link", "mention"}
    graph = await links.get_links(db, world.reader, ("wiki_page", own.id), direction="in", kinds=kinds, limit=1)
    assert _refs(graph) == {f"wiki:{world.home.key}/{plain.slug}"}
    assert not graph.truncated
    # Someone who may not read KEY's wiki sees the own-wiki readings, and more than fits.
    outsider = UserFactory.build(login="enc_outsider", status="active")
    db.add(outsider)
    await db.commit()
    await grant(db, outsider, world.home, ["view_issues", "view_wiki"])
    theirs = await links.get_links(db, outsider, ("wiki_page", own.id), direction="in", kinds=kinds, limit=1)
    assert _refs(theirs) == {f"wiki:{world.home.key}/{readings[0].slug}"}
    assert theirs.truncated


async def test_a_small_graph_reads_the_same_at_depth_two(db_session, world):
    """Nothing near any cap: every neighbour and edge two hops out, as before the caps."""
    db = db_session
    root = await issue(db, world, world.home, "Root")
    a = await issue(db, world, world.home, "A", f"Mentions {root.display_key}")
    b = await issue(db, world, world.home, "B", f"Mentions {a.display_key}")
    b.parent_id = a.id
    note = await comment(db, world, a, f"See {root.display_key} again")
    doc = await page(db, world, world.home, "Doc", f"About {a.display_key}")
    db.add(IssueRelation(issue_from_id=b.id, issue_to_id=root.id, relation_type="blocks"))
    await db.commit()
    await rebuild(db, a, b, note, doc)

    graph = await links.get_links(
        db, world.reader, ("issue", root.id), depth=2, kinds={"mention", "relation", "parent", "child"}
    )
    assert _refs(graph) == {a.display_key, b.display_key, f"wiki:{world.home.key}/{doc.slug}"}
    doc_ref = f"wiki:{world.home.key}/{doc.slug}"
    assert Counter(frozenset((e.source, e.target)) for e in graph.edges) == Counter(
        [
            frozenset((a.display_key, root.display_key)),  # its description
            frozenset((a.display_key, root.display_key)),  # its comment
            frozenset((b.display_key, root.display_key)),  # the relation
            frozenset((a.display_key, b.display_key)),  # B mentions A
            frozenset((a.display_key, b.display_key)),  # B is A's child
            frozenset((doc_ref, a.display_key)),
        ]
    )
    assert not graph.truncated


# ---------------------------------------------------------------------------
# A hub with more edges than asyncpg can bind
# ---------------------------------------------------------------------------


async def _bulk_mentions(db: AsyncSession, world: World, source: Issue, target: Issue, count: int) -> None:
    """*count* comments on *source*, each holding one mention of *target*, written in two statements."""
    await db.execute(
        text(
            "INSERT INTO journals (issue_id, project_id, user_id, notes, sequence, created_at)"
            " SELECT :issue, :project, :user, 'mention', 1000 + g, now() FROM generate_series(1, :count) AS g"
        ),
        {"issue": source.id, "project": world.home.id, "user": world.admin.id, "count": count},
    )
    await db.execute(
        text(
            "INSERT INTO entity_links (source_type, source_journal_id, source_project_id, kind, target_type,"
            " target_issue_id, target_project_id, target_ref, origin)"
            " SELECT 'journal', j.id, :project, 'mention', 'issue', :target, :project, :ref, 'text'"
            " FROM journals j WHERE j.issue_id = :issue AND j.sequence > 1000"
        ),
        {"issue": source.id, "project": world.home.id, "target": target.id, "ref": target.display_key},
    )
    await db.commit()


async def _bulk_issues(db: AsyncSession, template: Issue, count: int) -> None:
    """*count* copies of *template* (same project and fields, new numbers), written in one statement."""
    columns = [
        name
        for (name,) in await db.execute(
            text(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'issues'"
                " AND column_name NOT IN ('id', 'sequence_number', 'subject') AND is_generated = 'NEVER'"
            )
        )
    ]
    listed = ", ".join(columns)
    await db.execute(
        text(
            f"INSERT INTO issues ({listed}, sequence_number, subject)"
            f" SELECT {listed}, 100000 + g, 'Copy ' || g FROM issues, generate_series(1, :count) AS g"
            " WHERE issues.id = :template"
        ),
        {"template": template.id, "count": count},
    )
    await db.commit()


@pytest.mark.serial
async def test_an_issue_mentioned_more_times_than_asyncpg_can_bind(db_session, world):
    db = db_session
    root = await issue(db, world, world.home, "Much referenced")
    source = await issue(db, world, world.home, "Chatty")
    await _bulk_mentions(db, world, source, root, HUB_EDGES)

    for reader, budget in ((world.reader, 38), (world.admin, 33)):
        with recorded_statements(db) as statements:
            graph = await links.get_links(db, reader, ("issue", root.id), direction="both", limit=50)
        assert _refs(graph) == {source.display_key}
        assert len(graph.edges) <= 51
        assert graph.truncated
        # Measured 37 (reader) and 32 (admin) before the one-neighbour batch fell back to the whole family.
        assert len(statements) <= budget, len(statements)

    depth_two = await links.get_links(db, world.reader, ("issue", source.id), depth=2, limit=200)
    assert root.display_key in _refs(depth_two)
    assert depth_two.truncated


@pytest.mark.serial
async def test_a_tag_and_an_epic_with_more_members_than_asyncpg_can_bind(db_session, world):
    db = db_session
    epic = await issue(db, world, world.home, "Epic")
    template = await issue(db, world, world.home, "Member")
    template.parent_id = epic.id
    tag = Tag(project_id=world.home.id, name="crowded")
    db.add(tag)
    await db.commit()
    await _bulk_issues(db, template, HUB_EDGES)
    await db.execute(
        text("INSERT INTO tag_links (tag_id, issue_id) SELECT :tag, id FROM issues WHERE parent_id = :epic"),
        {"tag": tag.id, "epic": epic.id},
    )
    await db.commit()
    assert await db.scalar(text("SELECT count(*) FROM tag_links WHERE tag_id = :t"), {"t": tag.id}) > HUB_EDGES

    with recorded_statements(db) as statements:
        children = await links.get_links(db, world.reader, ("issue", epic.id), direction="both", limit=50)
    assert len(children.nodes) == 50
    assert children.truncated
    assert len(statements) <= 32, len(statements)

    with recorded_statements(db) as statements:
        members = await links.get_links(db, world.reader, ("tag", tag.id), limit=200)
    assert len(members.nodes) == 200
    assert members.truncated
    assert len(statements) == 9, len(statements)

    # Two hops read each expanded member on its own (at most ENTITY_LINKS_MAX_EXPANDED of them): no
    # statement grows with the hub, and the read still answers.
    deeper = await links.get_links(db, world.reader, ("tag", tag.id), depth=2, limit=200)
    assert len(deeper.nodes) == 200
    assert deeper.truncated


async def test_each_node_of_a_frontier_keeps_its_own_cap(db_session, world):
    """Three issues read in one frontier: each keeps its own first two neighbours, as if read alone."""
    db = db_session
    roots = [await issue(db, world, world.home, f"Root {n}") for n in range(3)]
    sources = []
    for n, root in enumerate(roots):
        for i in range(n + 1):
            sources.append(await issue(db, world, world.home, f"About {n}.{i}", f"See {root.display_key}"))
    await rebuild(db, *sources)
    reader = GraphReader(db, world.reader)
    nodes = [("issue", root.id) for root in roots]

    alone: list = []
    hits = []
    for node in nodes:
        cap = NeighbourCap(2, reader.decisions)
        alone.extend(await frontier_edges(db, [node], "in", MENTIONS, cap))
        hits.append(cap.hit)
    together = NeighbourCap(2, reader.decisions)
    with recorded_statements(db) as statements:
        batched = await frontier_edges(db, nodes, "in", MENTIONS, together)

    assert [(e.source, e.target, e.identity) for e in batched] == [(e.source, e.target, e.identity) for e in alone]
    assert [len([e for e in batched if e.target == node]) for node in nodes] == [1, 2, 2]
    assert hits == [False, False, True]
    assert together.hit
    # One statement for the three nodes' inbound text links.
    assert len(statements) == 1
