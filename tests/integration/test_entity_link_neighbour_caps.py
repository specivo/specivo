"""Neighbour reads of one node are capped per edge family and filtered for the reader before the cap.

``entity_link_neighbours``: each family (text links in and out, relations,
children, files) reads at most ``limit + 1`` rows, and a family with more marks
the graph ``truncated``. Rows the reader may not see are left out in SQL, so
they never take a place under the cap and are never counted. A node with tens
of thousands of edges answers in a bounded number of statements and never
binds more ids than the cap (asyncpg refuses statements with over 32,767
parameters).
"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.attachment import Attachment
from specivo.models.issue import Issue
from specivo.models.member import Member, MemberRole
from specivo.models.relation import IssueRelation
from specivo.models.role import Role
from specivo.models.tag import Tag
from specivo.models.user import User
from specivo.services.entity_link_kinds import KIND_ATTACHMENT, KIND_CHILD, KIND_PARENT, KIND_RELATION
from specivo.services.entity_link_neighbours import NeighbourCap
from specivo.services.entity_link_service import _Reader
from specivo.services.permission_service import clear_role_cache
from specivo.testing.sql_recorder import recorded_statements
from tests.factories.user import UserFactory
from tests.integration.link_graph_helpers import World, build_world, comment, issue, links, page, rebuild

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

    reader = _Reader(db, world.reader)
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
        edges = await links._raw_edges(db, node, direction, kinds, cap=cap)
        assert len(edges) == 2, (direction, kinds)
        assert cap.hit, (direction, kinds)
        roomy = NeighbourCap(3, reader.decisions)
        assert len(await links._raw_edges(db, node, direction, kinds, cap=roomy)) == 3, (direction, kinds)
        assert not roomy.hit, (direction, kinds)


async def test_several_edges_from_one_neighbour_still_say_more(db_session, world):
    """Five comments of one issue mention the root: one neighbour, but the read stopped before the last links."""
    db = db_session
    root = await issue(db, world, world.home, "Root")
    talker = await issue(db, world, world.home, "Talker")
    notes = [await comment(db, world, talker, f"Again {root.display_key} ({i})") for i in range(5)]
    await rebuild(db, *notes)

    graph = await links.get_links(db, world.reader, ("issue", root.id), direction="in", kinds=MENTIONS, limit=1)
    assert _refs(graph) == {talker.display_key}
    assert len(graph.edges) == 2  # limit + 1 rows read
    assert graph.truncated
    roomy = await links.get_links(db, world.reader, ("issue", root.id), direction="in", kinds=MENTIONS, limit=5)
    assert len(roomy.edges) == 5
    assert not roomy.truncated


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

    for reader in (world.reader, world.admin):
        with recorded_statements(db) as statements:
            graph = await links.get_links(db, reader, ("issue", root.id), direction="both", limit=50)
        assert _refs(graph) == {source.display_key}
        assert len(graph.edges) <= 51
        assert graph.truncated
        assert len(statements) <= 40, len(statements)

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
    assert len(statements) <= 40, len(statements)

    with recorded_statements(db) as statements:
        members = await links.get_links(db, world.reader, ("tag", tag.id), limit=200)
    assert len(members.nodes) == 200
    assert members.truncated
    assert len(statements) <= 40, len(statements)

    # Two hops read each expanded member on its own (at most ENTITY_LINKS_MAX_EXPANDED of them): no
    # statement grows with the hub, and the read still answers.
    deeper = await links.get_links(db, world.reader, ("tag", tag.id), depth=2, limit=200)
    assert len(deeper.nodes) == 200
    assert deeper.truncated
