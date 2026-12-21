"""Edge times and the time filters of the link graph: ``since``, ``until`` and ``as_of`` (``entity_link_time``).

Every timestamp is set explicitly: nothing here relies on "now".
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.time_window import TimeWindow, parse_window
from specivo.models.attachment import Attachment
from specivo.models.entity_link import EntityLink
from specivo.models.issue import Issue
from specivo.models.journal import Journal, JournalDetail
from specivo.models.lookups import IssueStatus
from specivo.models.relation import IssueRelation
from specivo.models.tag import Tag, TagLink
from specivo.models.version import Version
from specivo.models.wiki import WikiPage
from specivo.services.entity_link_compact import compact_graph, compact_path
from specivo.services.entity_link_model import LinkGraph
from specivo.services.entity_link_nodes import DATED_SCAN_FACTOR
from specivo.services.entity_link_query import NO_PATH, find_path
from specivo.services.entity_link_time import EdgeClock, statuses_at
from specivo.services.journal_service import JournalService
from specivo.testing.factories.issue import IssueFactory
from specivo.testing.sql_recorder import recorded_statements
from tests.factories.lookups import StatusFactory
from tests.factories.user import UserFactory
from tests.integration.link_graph_helpers import World, build_world, grant, issue, links, page, rebuild

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_journals = JournalService()
EARLY = datetime(2026, 11, 1, 9, tzinfo=UTC)


def nov(day: int, hour: int = 12, minute: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=UTC)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "ELT")


async def _created(db: AsyncSession, row: Any, when: datetime) -> None:
    """Set *row*'s ``created_at`` (an issue, page, relation, link, tag link, attachment, journal)."""
    model = type(row)
    await db.execute(update(model).where(model.id == row.id).values(created_at=when))
    await db.commit()


async def _item(db: AsyncSession, world: World, subject: str, description: str = "", when: datetime = EARLY) -> Issue:
    created = await issue(db, world, world.home, subject, description)
    await _created(db, created, when)
    return created


async def _page(db: AsyncSession, world: World, title: str, text: str = "", when: datetime = EARLY) -> WikiPage:
    created = await page(db, world, world.home, title, text)
    await _created(db, created, when)
    return created


async def _relation(db: AsyncSession, a: Issue, b: Issue, when: datetime, kind: str = "relates") -> IssueRelation:
    relation = IssueRelation(issue_from_id=a.id, issue_to_id=b.id, relation_type=kind)
    db.add(relation)
    await db.flush()
    await _created(db, relation, when)
    return relation


async def _links_written(db: AsyncSession, source: Issue | WikiPage, when: datetime) -> None:
    """Rebuild *source*'s stored links and date them all *when*."""
    await rebuild(db, source)
    column = EntityLink.source_issue_id if isinstance(source, Issue) else EntityLink.source_wiki_page_id
    await db.execute(update(EntityLink).where(column == source.id).values(created_at=when))
    await db.commit()


async def _change(db: AsyncSession, world: World, item: Issue, when: datetime, **fields: Any) -> None:
    """Change fields of *item* as the issue service does (a history entry with field details), dated *when*."""
    old = {name: getattr(item, name) for name in fields}
    journal = await _journals.record_change(db, item, world.admin, old, fields)
    assert journal is not None
    for name, value in fields.items():
        setattr(item, name, value)
    await db.commit()
    await _created(db, journal, when)


def _edges(graph: LinkGraph) -> set[tuple[str, str, str]]:
    return {(e.source, e.kind, e.target) for e in graph.edges}


async def _read(db: AsyncSession, world: World, root: Issue | WikiPage, user=None, **window: str) -> LinkGraph:
    node = ("issue", root.id) if isinstance(root, Issue) else ("wiki_page", root.id)
    return await links.get_links(db, user or world.reader, node, window=parse_window(**window))


# -- the acceptance cases -----------------------------------------------------------


async def test_a_window_keeps_the_edges_made_inside_it(db_session, world):
    db = db_session
    doc = await _page(db, world, "Design notes")
    other = await _item(db, world, "Other")
    root = await _item(db, world, "Root", "See [[Design notes]].")
    await _links_written(db, root, nov(20))
    await _relation(db, root, other, nov(10))
    page_ref = f"wiki:{world.home.key}/design-notes"

    early = await _read(db, world, root, until="2026-11-15")
    assert _edges(early) == {(root.display_key, "relation", other.display_key)}
    assert {n.ref for n in early.nodes} == {other.display_key}

    late = await _read(db, world, root, since="2026-11-15")
    assert _edges(late) == {(root.display_key, "wiki_link", page_ref)}
    assert {n.ref for n in late.nodes} == {page_ref}

    everything = await _read(db, world, root)
    assert {e.kind: e.at for e in everything.edges} == {"relation": nov(10), "wiki_link": nov(20)}
    assert doc.id


async def test_editing_the_text_elsewhere_does_not_move_a_link(db_session, world):
    db = db_session
    await _page(db, world, "Runbook")
    root = await _item(db, world, "Root", "See [[Runbook]].")
    await _links_written(db, root, nov(20))
    root.description = "Intro added on the 25th. See [[Runbook]]."
    await db.commit()
    await rebuild(db, root)  # the link is still in the text: its row stays, and with it its time

    assert [e.at for e in (await _read(db, world, root)).edges] == [nov(20)]
    assert len((await _read(db, world, root, since="2026-11-15", until="2026-11-21")).edges) == 1
    assert (await _read(db, world, root, since="2026-11-22")).edges == []


async def test_as_of_leaves_out_later_items_and_reports_the_status_then(db_session, world):
    db = db_session
    started = StatusFactory.build(name="ELT Started", position=2, category="active")
    review = StatusFactory.build(name="ELT Review", position=3, category="active")
    db.add_all([started, review])
    await db.flush()
    root = await _item(db, world, "Root")
    original_status = root.status_id
    await _change(db, world, root, nov(5), status_id=started.id)
    await _change(db, world, root, nov(17), status_id=review.id)
    earlier = await _item(db, world, "Earlier")
    await _relation(db, root, earlier, nov(8))
    late = await _item(db, world, "Late", when=nov(18))
    await _relation(db, root, late, nov(18))
    # A link written before its target existed: the link is older, the target is not.
    await _page(db, world, "Later page", when=nov(19))
    await db.execute(update(Issue).where(Issue.id == root.id).values(description="[[Later page]]"))
    await db.commit()
    await _links_written(db, root, nov(3))

    graph = await _read(db, world, root, as_of="2026-11-15")
    assert {n.ref for n in graph.nodes} == {earlier.display_key}
    assert _edges(graph) == {(root.display_key, "relation", earlier.display_key)}
    assert graph.root is not None and graph.root.status == "ELT Started"
    assert graph.root.status_as_of == nov(15, 0)
    assert graph.as_dict()["as_of_semantics"] == "created_before"
    assert graph.as_dict()["window"] == {"as_of": "2026-11-15T00:00:00+00:00"}
    assert graph.as_dict()["root"]["status_as_of"] == "2026-11-15T00:00:00+00:00"

    # Before the first change, the status the issue started with; after the last, today's.
    statuses = await statuses_at(db, {root.id}, nov(2))
    initial = await db.scalar(select(IssueStatus.name).where(IssueStatus.id == original_status))
    assert statuses == {root.id: initial}
    assert await statuses_at(db, {root.id}, nov(30)) == {root.id: "ELT Review"}
    assert await statuses_at(db, {earlier.id}, nov(30)) == {}


async def test_the_root_is_always_kept_and_an_empty_window_is_not_an_error(db_session, world):
    db = db_session
    other = await _item(db, world, "Other")
    root = await _item(db, world, "Root", when=nov(20))
    await _relation(db, root, other, nov(21))

    instant = {"since": "2026-11-21T12:00Z", "until": "2026-11-21T12:00Z"}
    for window in ({"since": "2026-12-01"}, {"as_of": "2026-11-10"}, instant):
        graph = await _read(db, world, root, **window)
        assert graph.root is not None and graph.root.ref == root.display_key
        assert graph.nodes == [] and graph.edges == []


# -- edge time per kind --------------------------------------------------------------


async def test_structural_edges_take_their_time_from_history(db_session, world):
    db = db_session
    first = UserFactory.build(login="elt_first", status="active")
    second = UserFactory.build(login="elt_second", status="active")
    db.add_all([first, second])
    await db.flush()
    for person in (first, second):
        await grant(db, person, world.home, ["view_issues"])
    version = Version(project_id=world.home.id, name="2.0", sharing="none")
    db.add(version)
    await db.flush()
    root = await _item(db, world, "Root", when=nov(2))
    root.fixed_version_id = version.id  # set without a history entry: the issue's creation counts
    await db.commit()
    await _change(db, world, root, nov(3), assigned_to_id=first.id)
    await _change(db, world, root, nov(12), assigned_to_id=second.id)
    await _change(db, world, root, nov(8), issue_metadata={"component": "importer"})
    await _change(db, world, root, nov(14), issue_metadata={"component": "importer", "commits": ["abc1234def"]})

    graph = await links.get_links(
        db,
        world.reader,
        ("issue", root.id),
        kinds=["assigned_to", "targets_version", "in_component", "commit"],
        window=TimeWindow(),
    )
    times = {e.kind: e.at for e in graph.edges}
    assert times == {
        "assigned_to": nov(12),  # the second change, which set the current value
        "targets_version": nov(2),
        "in_component": nov(8),
        "commit": nov(14),
    }
    kept = await links.get_links(
        db, world.reader, ("issue", root.id), kinds=["assigned_to"], window=parse_window(until="2026-11-10")
    )
    assert kept.edges == []  # the current assignee was set on the 12th; the first one is history


async def test_parent_tag_and_attachment_edges_have_their_own_times(db_session, world):
    db = db_session
    parent = await _item(db, world, "Parent")
    child = await _item(db, world, "Child", when=nov(4))
    child.parent_id = parent.id
    moved = await _item(db, world, "Moved child", when=nov(2))
    moved.parent_id = parent.id
    await db.commit()
    # An import records a change of parent: the newest one that set the current parent counts.
    journal = Journal(issue_id=moved.id, project_id=world.home.id, user_id=world.admin.id, sequence=99)
    db.add(journal)
    await db.flush()
    db.add(JournalDetail(journal_id=journal.id, property="attr", prop_key="parent_id", new_value=str(parent.id)))
    await db.commit()
    await _created(db, journal, nov(9))
    tag = Tag(project_id=world.home.id, name="elt-tag")
    db.add(tag)
    await db.flush()
    tagged = TagLink(tag_id=tag.id, issue_id=parent.id)
    file = Attachment(
        container_type="Issue",
        container_id=parent.id,
        filename="plan.txt",
        disk_filename="elt-plan-1",
        filesize=1,
        author_id=world.admin.id,
    )
    db.add_all([tagged, file])
    await db.flush()
    await _created(db, tagged, nov(6))
    await _created(db, file, nov(7))
    top = await _page(db, world, "Handbook")
    sub = await _page(db, world, "Handbook chapter", when=nov(11))
    sub.parent_id = top.id
    await db.commit()

    graph = await links.get_links(
        db, world.reader, ("issue", parent.id), kinds=["child", "tagged", "attachment"], window=TimeWindow()
    )
    times = {(e.kind, e.target): e.at for e in graph.edges}
    assert times[("child", child.display_key)] == nov(4)  # no history: the child's creation
    assert times[("child", moved.display_key)] == nov(9)
    assert times[("tagged", f"tag:{world.home.key}/elt-tag")] == nov(6)
    assert times[("attachment", f"attachment:{file.id}")] == nov(7)

    pages = await links.get_links(db, world.reader, ("wiki_page", top.id), kinds=["child"], window=TimeWindow())
    assert [e.at for e in pages.edges] == [nov(11)]


async def test_a_parent_change_away_from_a_hidden_issue_does_not_date_the_edge(db_session, world):
    db = db_session
    parent = await _item(db, world, "Visible parent")
    hidden = await issue(db, world, world.hidden, "Former parent")
    child = await _item(db, world, "Moved child", when=nov(2))
    for old, when in ((None, nov(3)), (hidden.id, nov(9))):
        journal = Journal(issue_id=child.id, project_id=world.home.id, user_id=world.admin.id, sequence=90 + when.day)
        db.add(journal)
        await db.flush()
        new_value = str(hidden.id) if old is None else str(parent.id)
        db.add(
            JournalDetail(
                journal_id=journal.id,
                property="attr",
                prop_key="parent_id",
                old_value=None if old is None else str(old),
                new_value=new_value,
            )
        )
        await db.commit()
        await _created(db, journal, when)
    child.parent_id = parent.id
    await db.commit()

    graph = await links.get_links(db, world.reader, ("issue", parent.id), kinds=["child"], window=TimeWindow())
    # The reader's history does not show the move away from the hidden issue: the edge keeps the creation.
    assert [e.at for e in graph.edges] == [nov(2)]
    seen = await links.get_links(db, world.admin, ("issue", parent.id), kinds=["child"], window=TimeWindow())
    assert [e.at for e in seen.edges] == [nov(9)]


async def test_a_read_without_a_window_has_no_times(db_session, world):
    db = db_session
    other = await _item(db, world, "Other")
    root = await _item(db, world, "Root")
    await _relation(db, root, other, nov(10))
    graph = await links.get_links(db, world.reader, ("issue", root.id))
    assert [e.at for e in graph.edges] == [None]
    assert "at" not in graph.as_dict()["edges"][0]
    assert "window" not in graph.as_dict()


# -- second hop, paths, the project graph ----------------------------------------------


async def test_a_second_hop_starts_only_from_nodes_reached_inside_the_window(db_session, world):
    db = db_session
    root = await _item(db, world, "Root")
    near = await _item(db, world, "Near")
    far = await _item(db, world, "Far")
    beyond = await _item(db, world, "Beyond")
    await _relation(db, root, near, nov(3))
    await _relation(db, near, far, nov(20))
    await _relation(db, root, beyond, nov(20))
    await _relation(db, beyond, far, nov(21))

    window = parse_window(since="2026-11-15")
    graph = await links.get_links(db, world.reader, ("issue", root.id), depth=2, window=window)
    assert {n.ref for n in graph.nodes} == {beyond.display_key, far.display_key}
    assert near.display_key not in {ref for e in graph.edges for ref in (e.source, e.target)}


async def test_a_path_with_as_of_refuses_a_later_edge(db_session, world):
    db = db_session
    start = await _item(db, world, "Start")
    middle = await _item(db, world, "Middle", "See [[Goal page]].")
    goal = await _page(db, world, "Goal page")
    await _relation(db, start, middle, nov(2))
    await _links_written(db, middle, nov(20))

    found = await find_path(db, world.reader, ("issue", start.id), ("wiki_page", goal.id))
    assert found.edges is not None and len(found.edges) == 2

    window = parse_window(as_of="2026-11-15")
    refused = await find_path(db, world.reader, ("issue", start.id), ("wiki_page", goal.id), window=window)
    assert refused.edges is None
    assert refused.reason == NO_PATH
    assert refused.as_dict()["as_of_semantics"] == "created_before"
    assert "as of 2026-11-15T00:00Z" in compact_path(refused)

    # The neighbourhood agrees: the link is not there as of the 15th.
    middle_then = await _read(db, world, middle, as_of="2026-11-15")
    # Relations are read from the middle, which is then the source.
    assert _edges(middle_then) == {(middle.display_key, "relation", start.display_key)}

    later = await find_path(
        db, world.reader, ("issue", start.id), ("wiki_page", goal.id), window=parse_window(as_of="2026-11-21")
    )
    assert later.edges is not None
    assert [e.at for e in later.edges] == [nov(2), nov(20)]


async def test_the_project_graph_ranks_and_shows_only_the_window(db_session, world):
    db = db_session
    old_a = await _item(db, world, "Old A")
    old_b = await _item(db, world, "Old B")
    new_a = await _item(db, world, "New A")
    new_b = await _item(db, world, "New B")
    await _relation(db, old_a, old_b, nov(2))
    await _relation(db, new_a, new_b, nov(20))

    graph = await links.get_project_graph(db, world.reader, world.home.id, window=parse_window(since="2026-11-15"))
    assert {n.ref for n in graph.nodes} == {new_a.display_key, new_b.display_key}
    assert [e.at for e in graph.edges] == [nov(20)]
    then = await links.get_project_graph(db, world.reader, world.home.id, window=parse_window(as_of="2026-11-10"))
    assert {n.ref for n in then.nodes} == {old_a.display_key, old_b.display_key}


async def test_project_graph_ranks_hierarchy_by_the_visible_parent_change(db_session, world):
    old_parent = await _item(db_session, world, "Older parent")
    old_children = [await _item(db_session, world, f"Older child {n}") for n in range(3)]
    for child in old_children:
        child.parent_id = old_parent.id
    new_parent = await _item(db_session, world, "Current parent")
    new_child = await _item(db_session, world, "Moved child")
    new_child.parent_id = new_parent.id
    journal = Journal(
        issue_id=new_child.id, project_id=world.home.id, user_id=world.admin.id, sequence=1, created_at=nov(20)
    )
    db_session.add(journal)
    await db_session.flush()
    db_session.add(
        JournalDetail(journal_id=journal.id, property="attr", prop_key="parent_id", new_value=str(new_parent.id))
    )
    await db_session.commit()

    graph = await links.get_project_graph(
        db_session,
        world.reader,
        world.home.id,
        kinds={"parent", "child"},
        limit=2,
        window=parse_window(since="2026-11-15"),
    )
    assert {node.ref for node in graph.nodes} == {new_parent.display_key, new_child.display_key}
    assert [edge.at for edge in graph.edges] == [nov(20)]


@pytest.mark.parametrize("former_visible", [True, False])
async def test_a_move_away_from_a_former_parent_dates_the_hierarchy_only_when_it_is_visible(
    db_session, world, former_visible
):
    """The previous parent is its own row, never the child the date is read for."""
    former = await (
        _item(db_session, world, "Former parent")
        if former_visible
        else issue(db_session, world, world.hidden, "Former parent")
    )
    parent = await _item(db_session, world, "Current parent")
    child = await _item(db_session, world, "Moved child")
    child.parent_id = parent.id
    journal = Journal(
        issue_id=child.id, project_id=world.home.id, user_id=world.admin.id, sequence=1, created_at=nov(20)
    )
    db_session.add(journal)
    await db_session.flush()
    db_session.add(
        JournalDetail(
            journal_id=journal.id,
            property="attr",
            prop_key="parent_id",
            old_value=str(former.id),
            new_value=str(parent.id),
        )
    )
    await db_session.commit()

    graph = await links.get_project_graph(
        db_session,
        world.reader,
        world.home.id,
        kinds={"parent", "child"},
        limit=5,
        window=parse_window(since="2026-11-15"),
    )
    # A visible move dates the edge on the 20th; one away from a hidden parent
    # falls back to the child's creation, before the window.
    expected = {parent.display_key, child.display_key} if former_visible else set()
    assert {node.ref for node in graph.nodes} & {parent.display_key, child.display_key} == expected


async def test_compact_text_carries_the_times_and_the_window(db_session, world):
    db = db_session
    other = await _item(db, world, "Other")
    root = await _item(db, world, "Root")
    await _relation(db, root, other, nov(10, 8, 15))
    lines = compact_graph(await _read(db, world, root, since="2026-11-01")).splitlines()
    assert lines[0].endswith("since 2026-11-01T00:00Z)")
    assert lines[1].endswith("@2026-11-10T08:15Z")
    head = compact_graph(await _read(db, world, root, as_of="2026-11-20")).splitlines()[0]
    assert "as of 2026-11-20T00:00Z (created_before: links removed since are not shown)" in head


# -- visibility, suggestions, query counts ------------------------------------------------


async def test_a_hidden_item_stays_hidden_under_every_filter(db_session, world):
    db = db_session
    root = await _item(db, world, "Root")
    secret = await issue(db, world, world.home, "Private neighbour", private=True)
    await _created(db, secret, EARLY)
    elsewhere = await issue(db, world, world.hidden, "Other project")
    await _created(db, elsewhere, EARLY)
    await _relation(db, root, secret, nov(10))
    await _relation(db, root, elsewhere, nov(10))
    outsider = UserFactory.build(login="elt_outsider", status="active")
    db.add(outsider)
    await db.flush()
    await grant(db, outsider, world.home, ["view_issues", "view_wiki"])

    windows: list[dict[str, str]] = [
        {},
        {"since": "2026-11-01"},
        {"until": "2026-11-30"},
        {"since": "2026-11-09", "until": "2026-11-11"},
        {"as_of": "2026-11-20"},
    ]
    for window in windows:
        graph = await _read(db, world, root, user=outsider, **window)
        assert graph.nodes == [] and graph.edges == [], window
        assert "Private neighbour" not in str(graph.as_dict())
        assert "Other project" not in compact_graph(graph)
    admin_view = await _read(db, world, root, user=world.admin, since="2026-11-01")
    assert {n.ref for n in admin_view.nodes} == {secret.display_key, elsewhere.display_key}


async def test_suggested_links_are_never_read_as_of(db_session, world, monkeypatch):
    """No model runs: a suggestion is read from its table, and ``as_of`` never asks for it."""
    from specivo.services import link_suggestion_service

    db = db_session
    root = await _item(db, world, "Root")
    asked: list[Any] = []

    async def no_model(_session):
        asked.append(True)
        return None

    monkeypatch.setattr(link_suggestion_service, "default_model_id", no_model)
    window = parse_window(as_of="2026-11-20")
    graph = await links.get_links(
        db, world.reader, ("issue", root.id), kinds=["similar", "relation"], suggestions=True, window=window
    )
    assert asked == []
    assert [e for e in graph.edges if e.kind == "similar"] == []
    await links.get_links(db, world.reader, ("issue", root.id), kinds=["similar"], window=TimeWindow())
    assert asked == [True]


async def test_the_times_of_200_edges_are_read_in_a_bounded_number_of_queries(db_session, world):
    db = db_session
    template = await _item(db, world, "Template")
    version = Version(project_id=world.home.id, name="3.0", sharing="none")
    db.add(version)
    await db.flush()
    members = [
        IssueFactory.build(
            project_id=world.home.id,
            project_key=world.home.key,
            sequence_number=1000 + i,
            tracker_id=template.tracker_id,
            status_id=template.status_id,
            priority_id=template.priority_id,
            author_id=world.admin.id,
            subject=f"Member {i}",
            fixed_version_id=version.id,
            created_at=EARLY,
        )
        for i in range(200)
    ]
    db.add_all(members)
    await db.flush()
    journals = [Journal(issue_id=m.id, project_id=world.home.id, user_id=world.admin.id, sequence=1) for m in members]
    db.add_all(journals)
    await db.flush()
    db.add_all(
        JournalDetail(journal_id=j.id, property="attr", prop_key="fixed_version_id", new_value=str(version.id))
        for j in journals
    )
    await db.commit()
    root = ("version", version.id)

    with recorded_statements(db) as plain:
        await links.get_links(db, world.reader, root, limit=200)
    with recorded_statements(db) as timed:
        graph = await links.get_links(db, world.reader, root, limit=200, window=parse_window(since="2026-11-01"))
    assert len(graph.edges) == 200
    assert all(e.at is not None for e in graph.edges)
    assert len(timed) - len(plain) <= 3


async def test_a_hub_read_as_of_reaches_past_its_newer_members(db_session, world, monkeypatch):
    db = db_session
    template = await _item(db, world, "Template")
    version = Version(project_id=world.home.id, name="4.0", sharing="none")
    db.add(version)
    await db.flush()
    members = [
        IssueFactory.build(
            project_id=world.home.id,
            project_key=world.home.key,
            sequence_number=2000 + i,
            tracker_id=template.tracker_id,
            status_id=template.status_id,
            priority_id=template.priority_id,
            author_id=world.admin.id,
            subject=f"Hub member {i}",
            fixed_version_id=version.id,
            # The two oldest ids existed early; the newer ones came after the 15th.
            created_at=EARLY if i < 2 else nov(20),
        )
        for i in range(300)
    ]
    db.add_all(members)
    await db.commit()
    root = ("version", version.id)

    then = await links.get_links(db, world.reader, root, limit=3, window=parse_window(as_of="2026-11-15"))
    assert {n.title for n in then.nodes} == {"Hub member 0", "Hub member 1"}
    assert not then.truncated

    for member in members[2:]:
        member.created_at = EARLY
    await db.flush()
    newer_assignments = [
        Journal(issue_id=member.id, project_id=world.home.id, user_id=world.admin.id, sequence=1, created_at=nov(20))
        for member in members[2:]
    ]
    db.add_all(newer_assignments)
    await db.flush()
    db.add_all(
        JournalDetail(journal_id=j.id, property="attr", prop_key="fixed_version_id", new_value=str(version.id))
        for j in newer_assignments
    )
    await db.commit()
    # The two members still on the version before the 15th have the oldest ids:
    # a small read stops scanning well before them and says it may have missed some.
    scanned: list[int] = []
    keep = EdgeClock.keep

    async def counting_keep(self, edges):
        scanned.append(len(edges))
        return await keep(self, edges)

    monkeypatch.setattr(EdgeClock, "keep", counting_keep)
    window = await links.get_links(db, world.reader, root, limit=3, window=parse_window(until="2026-11-15"))
    assert window.truncated
    assert {n.title for n in window.nodes if n.title.startswith("Hub member")} <= {"Hub member 0", "Hub member 1"}
    # limit 3 reads up to 4 members: the scan stops at DATED_SCAN_FACTOR rows per member.
    assert sum(scanned) <= 4 * DATED_SCAN_FACTOR
    monkeypatch.undo()
    # A read large enough to scan back to them finds both, untruncated.
    wide = await links.get_links(db, world.reader, root, limit=50, window=parse_window(until="2026-11-15"))
    assert {node.title for node in wide.nodes} == {"Hub member 0", "Hub member 1"}
    assert not wide.truncated
    plain = await links.get_links(db, world.reader, root, limit=20, window=TimeWindow())
    assert len(plain.nodes) == 20 and plain.truncated


async def test_field_history_accepts_ten_thousand_edge_keys(db_session, world):
    wanted = {(issue_id, "fixed_version_id", "1") for issue_id in range(1, 10_001)}
    clock = EdgeClock(db_session, TimeWindow(), world.reader)
    with recorded_statements(db_session) as queries:
        assert await clock._field_history(wanted) == {}
    assert len(queries) == 10


async def test_a_root_younger_than_as_of_keeps_its_status(db_session, world):
    db = db_session
    root = await _item(db, world, "Young root", when=nov(20))
    graph = await _read(db, world, root, as_of="2026-11-15")
    assert graph.root is not None and graph.root.status_as_of is None
    assert graph.edges == []
