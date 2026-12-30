"""People edges of the link graph (opt-in per project) and "who knows about X".

Every visibility check reads as a non-admin member: admins bypass the checks,
so they prove nothing. The default-off case comes first, because it is the
privacy promise: with the setting empty nobody but the assignee is ever named.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AppError, NotFoundError
from specivo.core.time_window import TimeWindow
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.project import EnabledModule, Project
from specivo.models.time_entry import TimeEntry
from specivo.models.user import User
from specivo.models.wiki import WikiContent
from specivo.services.anonymous_access_service import set_anonymous_access_enabled, set_anonymous_permissions
from specivo.services.anonymous_user_service import get_anonymous_user
from specivo.services.entity_link_model import LinkGraph
from specivo.services.entity_link_nodes import HubReader
from specivo.services.entity_link_people import PEOPLE_EDGES_SETTING, PEOPLE_KINDS
from specivo.services.entity_link_query import find_path
from specivo.services.entity_link_service import AGENT_DEFAULT_KINDS, resolve_root
from specivo.services.journal_service import JournalService
from specivo.services.who_knows import who_knows
from specivo.testing.sql_recorder import recorded_statements
from tests.factories.time_entry import TimeEntryActivityFactory
from tests.factories.user import UserFactory
from tests.integration.link_graph_helpers import World, build_world, grant, issue, links, page

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

READ = ["view_issues", "view_wiki"]
EVERYONE_COMMENTS = ["view_issues", "view_wiki", "add_issue_notes", "log_time", "view_time_entries"]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    built = await build_world(db_session, "GPE")
    db_session.add(EnabledModule(project_id=built.home.id, name="time_tracking"))
    await db_session.commit()
    return built


async def _person(db: AsyncSession, world: World, login: str, permissions: list[str] | None = None) -> User:
    user = UserFactory.build(login=login, display_name=login.title(), status="active")
    db.add(user)
    await db.commit()
    await grant(db, user, world.home, permissions or EVERYONE_COMMENTS)
    return user


async def _enable(db: AsyncSession, project: Project, *values: str) -> None:
    project.settings = {**(project.settings or {}), PEOPLE_EDGES_SETTING: list(values)}
    await db.commit()


async def _authored(db: AsyncSession, world: World, author: User, subject: str, *, private: bool = False) -> Issue:
    created = await issue(db, world, world.home, subject, private=private)
    created.author_id = author.id
    await db.commit()
    return created


async def _comment(
    db: AsyncSession, on: Issue, author: User, notes: str, *, private: bool = False, at: datetime | None = None
) -> Journal:
    journal = await JournalService().add_comment(db, on, author, notes)
    journal.is_private = private
    if at is not None:
        journal.created_at = at
    await db.commit()
    return journal


async def _time(db: AsyncSession, on: Issue, who: User, hours: str = "1.00") -> TimeEntry:
    activity = TimeEntryActivityFactory.build()
    db.add(activity)
    await db.flush()
    entry = TimeEntry(
        project_id=on.project_id,
        issue_id=on.id,
        user_id=who.id,
        activity_id=activity.id,
        hours=hours,
        spent_on=datetime.now(UTC).date(),
    )
    db.add(entry)
    await db.commit()
    return entry


def _people(graph: LinkGraph) -> dict[tuple[str, str], str | None]:
    """``(kind, user ref) -> label`` of the people edges of *graph*."""
    return {(e.kind, e.target): e.label for e in graph.edges if e.kind in PEOPLE_KINDS}


async def _read(db: AsyncSession, reader: User, item: Issue, **kwargs) -> LinkGraph:
    return await links.get_links(
        db, reader, ("issue", item.id), default_kinds=AGENT_DEFAULT_KINDS, window=TimeWindow(), **kwargs
    )


# -- off by default ------------------------------------------------------------------


async def test_with_the_setting_empty_only_the_assignee_is_ever_named(db_session, world):
    db = db_session
    alex = await _person(db, world, "gpe_alex")
    bea = await _person(db, world, "gpe_bea")
    target = await _authored(db, world, alex, "Billing export")
    target.assigned_to_id = bea.id
    await db.commit()
    await _comment(db, target, alex, "First thought")
    await _time(db, target, alex)

    graph = await _read(db, bea, target)
    assert _people(graph) == {}
    assert {(e.kind, e.target) for e in graph.edges if e.target.startswith("user:")} == {
        ("assigned_to", f"user:{bea.login}")
    }
    # A person root lists nothing they wrote, and their degree counts the assignee only.
    alex_root = await resolve_root(db, bea, f"user:{alex.login}", hubs=True)
    assert (await links.get_links(db, bea, alex_root, kinds=["authored", "commented"])).nodes == []
    bea_node = next(n for n in graph.nodes if n.ref == f"user:{bea.login}")
    assert bea_node.degree == 1
    # Who knows without the assignee has nothing to count.
    with pytest.raises(AppError) as refused:
        await who_knows(db, bea, world.home, ref=target.display_key, include_assignee=False)
    assert refused.value.code == "people_edges_off"
    # With the assignee it still answers, naming only the assignee.
    answer = await who_knows(db, bea, world.home, ref=target.display_key)
    assert [p["login"] for p in answer.people] == [bea.login]
    assert answer.kinds == ["assigned_to"]


async def test_meeting_speaker_alone_names_no_author_of_an_issue(db_session, world):
    """Speakers are named from meetings only: an issue no meeting discussed gets no people from it."""
    db = db_session
    alex = await _person(db, world, "gpe_alex")
    target = await _authored(db, world, alex, "Speaker only")
    await _enable(db, world.home, "meeting_speaker")
    assert _people(await _read(db, alex, target)) == {}
    answer = await who_knows(db, alex, world.home, ref=target.display_key, include_assignee=False)
    assert answer.people == [] and answer.kinds == ["spoke_in"]


# -- edges from an item ---------------------------------------------------------------


async def test_each_kind_appears_only_when_switched_on_and_carries_its_count(db_session, world):
    db = db_session
    alex = await _person(db, world, "gpe_alex")
    bea = await _person(db, world, "gpe_bea")
    target = await _authored(db, world, alex, "Ledger sync")
    await _comment(db, target, alex, "One")
    await _comment(db, target, alex, "Two")
    await _comment(db, target, bea, "Three")
    await _time(db, target, bea)
    alex_ref, bea_ref = f"user:{alex.login}", f"user:{bea.login}"

    await _enable(db, world.home, "author", "commenter")
    assert _people(await _read(db, bea, target)) == {
        ("authored", alex_ref): "1",
        ("commented", alex_ref): "2",
        ("commented", bea_ref): "1",
    }
    await _enable(db, world.home, "time_logger")
    assert _people(await _read(db, bea, target)) == {("logged_time", bea_ref): "1"}
    await _enable(db, world.home, "author", "commenter", "time_logger")
    people = _people(await _read(db, bea, target, kinds=["commented"]))
    assert set(people) == {("commented", alex_ref), ("commented", bea_ref)}


async def test_wiki_editors_point_from_the_page_with_their_version_count(db_session, world):
    db = db_session
    alex = await _person(db, world, "gpe_alex")
    doc = await page(db, world, world.home, "Runbook")
    for version in (2, 3):
        db.add(WikiContent(page_id=doc.id, author_id=alex.id, text=f"v{version}", version=version))
    await db.commit()
    await _enable(db, world.home, "wiki_editor")

    graph = await links.get_links(db, alex, ("wiki_page", doc.id), kinds=["edited"], window=TimeWindow())
    assert _people(graph) == {("edited", f"user:{alex.login}"): "2", ("edited", f"user:{world.admin.login}"): "1"}


async def test_wiki_editors_stay_hidden_from_a_reader_without_the_wiki(db_session, world):
    db = db_session
    alex = await _person(db, world, "gpe_alex")
    bea = await _person(db, world, "gpe_bea", ["view_issues"])
    doc = await page(db, world, world.home, "Runbook")
    db.add(WikiContent(page_id=doc.id, author_id=alex.id, text="v2", version=2))
    await db.commit()
    await _enable(db, world.home, "wiki_editor")

    alex_root = await resolve_root(db, bea, f"user:{alex.login}", hubs=True)
    assert (await links.get_links(db, bea, alex_root, kinds=["edited"])).nodes == []
    degrees = await HubReader(db, bea).people.degrees([alex.id], ["edited"], assigned=False)
    assert degrees.get(alex.id, 0) == 0


async def test_a_private_note_counts_only_for_a_reader_who_may_read_it(db_session, world):
    db = db_session
    alex = await _person(db, world, "gpe_alex")
    bea = await _person(db, world, "gpe_bea")
    carl = await _person(db, world, "gpe_carl", [*EVERYONE_COMMENTS, "view_private_notes"])
    target = await _authored(db, world, bea, "Supplier dispute")
    await _comment(db, target, alex, "Internal remark", private=True)
    await _enable(db, world.home, "commenter")

    assert _people(await _read(db, bea, target)) == {}
    assert _people(await _read(db, carl, target)) == {("commented", f"user:{alex.login}"): "1"}
    # The author of the note reads their own note.
    assert _people(await _read(db, alex, target)) == {("commented", f"user:{alex.login}"): "1"}
    # The person root and the degree never count it for Bea.
    alex_root = await resolve_root(db, bea, f"user:{alex.login}", hubs=True)
    assert (await links.get_links(db, bea, alex_root, kinds=["commented"])).nodes == []


async def test_logged_time_shows_only_with_view_time_entries(db_session, world):
    db = db_session
    alex = await _person(db, world, "gpe_alex")
    dora = await _person(db, world, "gpe_dora", READ)
    target = await _authored(db, world, alex, "Timesheet import")
    await _time(db, target, alex)
    await _time(db, target, alex, "2.50")
    await _enable(db, world.home, "time_logger")

    assert _people(await _read(db, alex, target)) == {("logged_time", f"user:{alex.login}"): "2"}
    assert _people(await _read(db, dora, target)) == {}

    # With the time tracking module off, nobody sees who logged time, setting or not.
    await db.execute(
        delete(EnabledModule).where(EnabledModule.project_id == world.home.id, EnabledModule.name == "time_tracking")
    )
    await db.commit()
    assert _people(await _read(db, alex, target)) == {}


async def test_an_inactive_person_stays_listed_and_is_marked(db_session, world):
    db = db_session
    alex = await _person(db, world, "gpe_alex")
    bea = await _person(db, world, "gpe_bea")
    target = await _authored(db, world, alex, "Old work")
    alex.status = "deactivated"
    await db.commit()
    await _enable(db, world.home, "author")

    graph = await _read(db, bea, target)
    node = next(n for n in graph.nodes if n.ref == f"user:{alex.login}")
    assert node.status == "inactive"
    answer = await who_knows(db, bea, world.home, ref=target.display_key)
    assert answer.people[0]["active"] is False


# -- a person as the root, and degrees ----------------------------------------------------


async def test_a_person_root_lists_what_the_reader_may_see_and_the_degree_counts_nothing_else(db_session, world):
    db = db_session
    alex = await _person(db, world, "gpe_alex")
    bea = await _person(db, world, "gpe_bea")
    seen = await _authored(db, world, alex, "Visible work")
    hidden = await _authored(db, world, alex, "Private work", private=True)
    await _comment(db, seen, alex, "Note")
    await _comment(db, hidden, alex, "Note on the private one")
    other = await _authored(db, world, bea, "Neighbour")
    await _enable(db, world.home, "author", "commenter")

    root = await resolve_root(db, bea, f"user:{alex.login}", hubs=True)
    commented = await links.get_links(db, bea, root, kinds=["commented"], window=TimeWindow())
    assert {n.ref for n in commented.nodes} == {seen.display_key}
    everything = await links.get_links(db, bea, root, default_kinds=AGENT_DEFAULT_KINDS)
    assert {n.ref for n in everything.nodes} == {seen.display_key}
    assert hidden.display_key not in str(everything.as_dict())
    # Alex as a leaf of Bea's read: one visible item points at Alex (authored and commented count once).
    graph = await _read(db, bea, seen)
    node = next(n for n in graph.nodes if n.ref == f"user:{alex.login}")
    assert node.degree == 1
    # The admin sees both.
    admin_root = await resolve_root(db, world.admin, f"user:{alex.login}", hubs=True)
    admin_read = await links.get_links(db, world.admin, admin_root, kinds=["authored"])
    assert {n.ref for n in admin_read.nodes} == {seen.display_key, hidden.display_key}
    assert other.display_key not in {n.ref for n in admin_read.nodes}


async def test_another_project_with_the_setting_off_lends_no_edges(db_session, world):
    db = db_session
    alex = await _person(db, world, "gpe_alex")
    await grant(db, alex, world.hidden, READ)
    here = await _authored(db, world, alex, "Home work")
    there = await issue(db, world, world.hidden, "Away work")
    there.author_id = alex.id
    await db.commit()
    await _enable(db, world.home, "author")

    root = await resolve_root(db, alex, f"user:{alex.login}", hubs=True)
    graph = await links.get_links(db, alex, root, kinds=["authored"])
    assert {n.ref for n in graph.nodes} == {here.display_key}


# -- time windows ------------------------------------------------------------------------


async def test_the_window_counts_only_contributions_inside_it(db_session, world):
    db = db_session
    alex = await _person(db, world, "gpe_alex")
    bea = await _person(db, world, "gpe_bea")
    target = await _authored(db, world, bea, "Window work")
    early = datetime.now(UTC) - timedelta(days=30)
    # The issue itself must exist at the as_of time, or the read has no root.
    target.created_at = early - timedelta(days=1)
    await db.commit()
    await _comment(db, target, alex, "Early", at=early)
    late = await _comment(db, target, alex, "Late")
    await _enable(db, world.home, "commenter")

    graph = await _read(db, bea, target)
    edge = next(e for e in graph.edges if e.kind == "commented")
    assert edge.label == "2" and edge.at == late.created_at
    then = TimeWindow(as_of=early + timedelta(days=1))
    graph = await links.get_links(db, bea, ("issue", target.id), kinds=["commented"], window=then)
    edge = next(e for e in graph.edges if e.kind == "commented")
    assert edge.label == "1" and edge.at == early
    after = TimeWindow(since=datetime.now(UTC) + timedelta(days=1))
    graph = await links.get_links(db, bea, ("issue", target.id), kinds=["commented"], window=after)
    assert _people(graph) == {}


# -- anonymous, paths and query counts ---------------------------------------------------


async def test_the_anonymous_reader_gets_no_people_at_all(db_session, world):
    db = db_session
    alex = await _person(db, world, "gpe_alex")
    world.home.is_public = True
    await set_anonymous_permissions(db, world.home, ["view_issues"], world.admin)
    await set_anonymous_access_enabled(db, True, world.admin, confirmed_projects=[world.home.key])
    await db.commit()
    anonymous = await get_anonymous_user(db)
    assert anonymous is not None
    target = await _authored(db, world, alex, "Public work")
    await _comment(db, target, alex, "Public comment")
    await _enable(db, world.home, "author", "commenter")

    graph = await _read(db, anonymous, target)
    assert [n for n in graph.nodes if n.type == "user"] == []
    assert _people(graph) == {}
    answer = await who_knows(db, anonymous, world.home, ref=target.display_key)
    assert answer.people == []
    with pytest.raises(NotFoundError):
        await resolve_root(db, anonymous, f"user:{alex.login}", hubs=True)


async def test_a_path_steps_through_a_person_only_when_their_kind_is_named(db_session, world):
    db = db_session
    alex = await _person(db, world, "gpe_alex")
    one = await _authored(db, world, world.admin, "One")
    two = await _authored(db, world, world.admin, "Two")
    await _comment(db, one, alex, "Here")
    await _comment(db, two, alex, "And here")
    await _enable(db, world.home, "commenter")

    plain = await find_path(db, alex, ("issue", one.id), ("issue", two.id))
    assert plain.edges is None
    named = await find_path(db, alex, ("issue", one.id), ("issue", two.id), types=["commented"])
    assert named.edges is not None and named.nodes is not None
    assert [e.kind for e in named.edges] == ["commented", "commented"]
    assert f"user:{alex.login}" in {n.ref for n in named.nodes}


async def test_people_edges_of_fifty_issues_take_a_bounded_number_of_queries(db_session, world):
    db = db_session
    alex = await _person(db, world, "gpe_alex")
    await _enable(db, world.home, "author", "commenter", "time_logger")
    made = [await _authored(db, world, alex, f"Item {n}") for n in range(50)]
    for item in made[:10]:
        await _comment(db, item, alex, "Seen")

    async def count(ids: set[int]) -> int:
        hubs = HubReader(db, alex)
        with recorded_statements(db) as statements:
            edges, _hit = await hubs.people.item_edges([("issue", i) for i in ids], PEOPLE_KINDS, 1000)
        assert edges
        return len(statements)

    await count({made[0].id})  # warms the session's caches (roles, settings)
    few = await count({made[0].id, made[1].id})
    many = await count({item.id for item in made})
    assert many == few
    assert many <= 12


async def test_get_links_reads_people_edges_once_per_hop_not_per_item(db_session, world):
    db = db_session
    alex = await _person(db, world, "gpe_alex")
    await _enable(db, world.home, "author", "commenter", "time_logger")
    hub = await _authored(db, world, alex, "Hub")
    spokes = [await _authored(db, world, alex, f"Spoke {n}") for n in range(12)]
    hub.description = " ".join(spoke.display_key for spoke in spokes)
    await db.commit()
    await links.rebuild_sources(db, [("issue", hub.id)])
    await db.commit()

    async def count(kinds: list[str]) -> int:
        with recorded_statements(db) as statements:
            graph = await links.get_links(db, alex, ("issue", hub.id), kinds=kinds, depth=2)
        assert len(graph.nodes) >= 12
        return len(statements)

    await count(["mention"])  # warms the session's caches
    without = await count(["mention"])
    with_people = await count(["mention", "authored", "commented"])
    # Thirteen items over two hops: reading per item would add 2 statements each (26+), batched about 13 in all.
    assert with_people - without < 20


# -- who knows ------------------------------------------------------------------------------


async def test_who_knows_ranks_authorship_and_comments_above_a_single_comment(db_session, world):
    db = db_session
    alex = await _person(db, world, "gpe_alex")
    bea = await _person(db, world, "gpe_bea")
    carl = await _person(db, world, "gpe_carl")
    target = await _authored(db, world, alex, "Invoice rounding")
    await _comment(db, target, alex, "Root cause")
    await _comment(db, target, alex, "Fixed")
    await _comment(db, target, carl, "Thanks")
    linked = await _authored(db, world, carl, f"Follow-up of {target.display_key}")
    linked.description = f"See {target.display_key}"
    await db.commit()
    await links.rebuild_sources(db, [("issue", linked.id)])
    await db.commit()
    await _enable(db, world.home, "author", "commenter")

    answer = await who_knows(db, bea, world.home, ref=target.display_key)
    logins = [p["login"] for p in answer.people]
    assert logins[:2] == [alex.login, carl.login]
    alex_row = answer.people[0]
    assert alex_row["score"] == 3  # authored 2 + commented 1
    assert alex_row["evidence"] == [{"ref": target.display_key, "kinds": ["authored", "commented"]}]
    carl_refs = {e["ref"] for e in answer.people[1]["evidence"]}
    assert carl_refs == {target.display_key, linked.display_key}
    assert answer.items == 2


async def test_a_hidden_comment_does_not_lift_a_rank_and_a_hidden_ref_is_not_found(db_session, world):
    db = db_session
    alex = await _person(db, world, "gpe_alex")
    bea = await _person(db, world, "gpe_bea")
    carl = await _person(db, world, "gpe_carl")
    target = await _authored(db, world, world.admin, "Contract terms")
    await _comment(db, target, alex, "Public view")
    for n in range(3):
        await _comment(db, target, carl, f"Private {n}", private=True)
    secret = await _authored(db, world, alex, "Secret plan", private=True)
    await _enable(db, world.home, "commenter")

    answer = await who_knows(db, bea, world.home, ref=target.display_key, include_assignee=False)
    assert [p["login"] for p in answer.people] == [alex.login]
    with pytest.raises(NotFoundError):
        await who_knows(db, bea, world.home, ref=secret.display_key)
    with pytest.raises(NotFoundError):
        await who_knows(db, bea, world.home, ref=f"{world.home.key}-9999")


async def test_who_knows_by_query_uses_keyword_search_without_a_model(db_session, world):
    db = db_session
    alex = await _person(db, world, "gpe_alex")
    bea = await _person(db, world, "gpe_bea")
    await _authored(db, world, alex, "Quarterly reconciliation report")
    await _authored(db, world, bea, "Unrelated topic")
    await _enable(db, world.home, "author")

    answer = await who_knows(db, bea, world.home, query="reconciliation")
    assert [p["login"] for p in answer.people] == [alex.login]
    assert answer.query == "reconciliation" and answer.ref is None
