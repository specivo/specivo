"""People edges, follow-ups: hub degrees under ``as_of``, the ``inactive`` status in a restricted directory, and
who-knows saying when an edge read was capped.

Every check reads as a non-admin member: admins see all users and bypass the
visibility checks, so they prove nothing here.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.time_window import TimeWindow
from specivo.models.issue import Issue
from specivo.models.role import USERS_VISIBILITY_ALL, USERS_VISIBILITY_MEMBERS, Role
from specivo.models.sprint import Sprint
from specivo.models.tag import Tag, TagLink
from specivo.models.user import User
from specivo.models.version import Version
from specivo.services import context_pack
from specivo.services import who_knows as who_knows_module
from specivo.services.entity_link_people import PEOPLE_EDGES_SETTING
from specivo.services.journal_service import JournalService
from specivo.services.permission_service import clear_role_cache
from specivo.services.who_knows import who_knows
from tests.factories.user import ServiceAccountFactory, UserFactory
from tests.integration.link_graph_helpers import World, build_world, grant, issue, links, page
from tests.integration.link_review_helpers import use_browser, use_key

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

EARLY = datetime.now(UTC) - timedelta(days=30)
THEN = TimeWindow(as_of=EARLY + timedelta(days=10))


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "PEF")


async def _person(db: AsyncSession, world: World, login: str) -> User:
    user = UserFactory.build(login=login, display_name=login.title(), status="active")
    db.add(user)
    await db.commit()
    await grant(db, user, world.home, ["view_issues", "view_wiki", "add_issue_notes"])
    return user


async def _directory(db: AsyncSession, world: World, user: User, visibility: str) -> None:
    """Set the users visibility of the role ``grant`` gave *user* in the home project."""
    role = (await db.execute(select(Role).where(Role.name == f"role-{world.home.key}-{user.login}"))).scalar_one()
    role.users_visibility = visibility
    await db.commit()
    clear_role_cache(db)


async def _enable(db: AsyncSession, world: World, *values: str) -> None:
    world.home.settings = {**(world.home.settings or {}), PEOPLE_EDGES_SETTING: list(values)}
    await db.commit()


def _degrees(graph) -> dict[str, int | None]:
    return {node.ref: node.degree for node in graph.nodes}


# -- one window rule for every hub degree ---------------------------------------------------


async def test_with_as_of_every_hub_degree_counts_only_the_items_that_existed_then(db_session, world):
    db = db_session
    key = world.home.key
    bea = await _person(db, world, "pef_bea")
    old = await issue(db, world, world.home, "Old work")
    new = await issue(db, world, world.home, "New work")
    later_page = await page(db, world, world.home, "Later notes")
    version = Version(project_id=world.home.id, name="1.0", sharing="none")
    sprint = Sprint(project_id=world.home.id, name="Sprint 1")
    tag = Tag(project_id=world.home.id, name="billing")
    db.add_all([version, sprint, tag])
    await db.flush()
    for item in (old, new):
        item.assigned_to_id = bea.id
        item.fixed_version_id = version.id
        item.sprint_id = sprint.id
        item.issue_metadata = {"component": "billing"}
        db.add(TagLink(tag_id=tag.id, issue_id=item.id, created_at=EARLY))
    db.add(TagLink(tag_id=tag.id, wiki_page_id=later_page.id, created_at=EARLY))
    old.created_at = EARLY
    await db.commit()

    hubs = [
        f"user:{bea.login}",
        f"version:{key}/1.0",
        f"sprint:{key}/Sprint 1",
        f"tag:{key}/billing",
        f"component:{key}/billing",
    ]
    now = _degrees(await links.get_links(db, world.reader, ("issue", old.id)))
    assert {ref: now[ref] for ref in hubs} == {
        f"user:{bea.login}": 2,
        f"version:{key}/1.0": 2,
        f"sprint:{key}/Sprint 1": 2,
        f"tag:{key}/billing": 3,  # both issues and the page
        f"component:{key}/billing": 2,
    }
    then = _degrees(await links.get_links(db, world.reader, ("issue", old.id), window=THEN))
    # Only the old issue existed at as_of: the new issue and the page created since count for none of them.
    assert {ref: then.get(ref) for ref in hubs} == dict.fromkeys(hubs, 1)


async def test_the_assignee_part_of_a_person_degree_follows_as_of_with_people_kinds_too(db_session, world):
    db = db_session
    bea = await _person(db, world, "pef_bea")
    old = await issue(db, world, world.home, "Old assignment")
    new = await issue(db, world, world.home, "New assignment")
    old.assigned_to_id = new.assigned_to_id = bea.id
    old.author_id = bea.id
    old.created_at = EARLY
    await db.commit()
    await _enable(db, world, "author")

    kinds = ["assigned_to", "authored"]
    now = _degrees(await links.get_links(db, world.reader, ("issue", old.id), kinds=kinds))
    assert now[f"user:{bea.login}"] == 2
    then = _degrees(await links.get_links(db, world.reader, ("issue", old.id), kinds=kinds, window=THEN))
    assert then[f"user:{bea.login}"] == 1


# -- the inactive status in a restricted directory ------------------------------------------


@pytest.mark.parametrize(
    ("visibility", "status", "active"),
    [(USERS_VISIBILITY_ALL, "inactive", False), (USERS_VISIBILITY_MEMBERS, None, None)],
)
async def test_inactive_is_shown_only_to_a_reader_who_may_list_every_user(
    db_session, world, visibility, status, active
):
    db = db_session
    alex = await _person(db, world, "pef_alex")
    bea = await _person(db, world, "pef_bea")
    target = await issue(db, world, world.home, "Old work")
    target.author_id = alex.id
    target.assigned_to_id = alex.id
    alex.status = "locked"
    await db.commit()
    await _enable(db, world, "author")
    await _directory(db, world, bea, visibility)

    # Alex is a member of a project Bea sees, so both directories list Alex; only the status differs.
    graph = await links.get_links(db, bea, ("issue", target.id), kinds=["assigned_to", "authored"])
    node = next(n for n in graph.nodes if n.ref == f"user:{alex.login}")
    assert node.status == status
    answer = await who_knows(db, bea, world.home, ref=target.display_key)
    assert [(p["login"], p["active"]) for p in answer.people] == [(alex.login, active)]


async def test_an_active_person_reads_active_true_only_where_the_status_is_shown(db_session, world):
    db = db_session
    alex = await _person(db, world, "pef_alex")
    bea = await _person(db, world, "pef_bea")
    target = await issue(db, world, world.home, "Current work")
    target.assigned_to_id = alex.id
    await db.commit()

    assert (await who_knows(db, bea, world.home, ref=target.display_key)).people[0]["active"] is True
    await _directory(db, world, bea, USERS_VISIBILITY_MEMBERS)
    assert (await who_knows(db, bea, world.home, ref=target.display_key)).people[0]["active"] is None


async def test_rest_who_knows_hides_the_status_and_says_truncated(client, db_session, world):
    db = db_session
    alex = await _person(db, world, "pef_alex")
    bea = await _person(db, world, "pef_bea")
    target = await issue(db, world, world.home, "Rest work")
    target.author_id = alex.id
    alex.status = "deactivated"
    await db.commit()
    await _enable(db, world, "author")
    await _directory(db, world, bea, USERS_VISIBILITY_MEMBERS)
    await use_browser(client, bea)

    resp = await client.get(f"/api/v1/projects/{world.home.key}/who-knows/", params={"ref": target.display_key})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["truncated"] is False
    assert [(p["login"], p["active"]) for p in data["people"]] == [(alex.login, None)]
    links_resp = await client.get(f"/api/v1/issues/{target.display_key}/links/", params={"kinds": "authored"})
    assert links_resp.status_code == 200, links_resp.text
    node = next(n for n in links_resp.json()["nodes"] if n["ref"] == f"user:{alex.login}")
    assert node.get("status") is None


# -- who-knows says when an edge read was capped ----------------------------------------------


async def _two_commenters(db: AsyncSession, world: World) -> tuple[Issue, User, User]:
    alex = await _person(db, world, "pef_alex")
    bea = await _person(db, world, "pef_bea")
    target = await issue(db, world, world.home, "Busy thread")
    journals = JournalService()
    await journals.add_comment(db, target, alex, "First")
    await journals.add_comment(db, target, alex, "Second")
    await journals.add_comment(db, target, bea, "Third")
    await db.commit()
    await _enable(db, world, "commenter")
    return target, alex, bea


async def test_who_knows_is_not_truncated_under_the_cap(db_session, world):
    target, alex, bea = await _two_commenters(db_session, world)
    answer = await who_knows(db_session, world.reader, world.home, ref=target.display_key, include_assignee=False)
    assert answer.truncated is False and answer.as_dict()["truncated"] is False
    assert [p["login"] for p in answer.people] == [alex.login, bea.login]


async def test_who_knows_says_truncated_when_an_item_has_more_people_than_one_read_takes(
    db_session, world, monkeypatch
):
    target, alex, _bea = await _two_commenters(db_session, world)
    monkeypatch.setattr(who_knows_module, "EDGE_ROW_CAP", 1)
    answer = await who_knows(db_session, world.reader, world.home, ref=target.display_key, include_assignee=False)
    assert answer.truncated is True and answer.as_dict()["truncated"] is True
    # The read keeps the person with the most contributions.
    assert [p["login"] for p in answer.people] == [alex.login]


# -- the status for an agent and in the context pack ------------------------------------------


async def test_an_agent_is_told_the_status_only_when_its_person_may_list_every_user(client, db_session, world):
    db = db_session
    alex = await _person(db, world, "pef_alex")
    carol = await _person(db, world, "pef_carol")
    bot = ServiceAccountFactory.build(login="pef_bot", status="active", works_for_id=alex.id)
    db.add(bot)
    await db.commit()
    await grant(db, bot, world.home, ["view_issues", "view_wiki"])
    target = await issue(db, world, world.home, "Agent work")
    target.assigned_to_id = carol.id
    carol.status = "locked"
    await db.commit()
    url = f"/api/v1/projects/{world.home.key}/who-knows/"

    # The agent's own role lists every user, its person's does not: the status stays hidden.
    await _directory(db, world, alex, USERS_VISIBILITY_MEMBERS)
    await use_key(client, db, bot)
    resp = await client.get(url, params={"ref": target.display_key})
    assert resp.status_code == 200, resp.text
    assert [(p["login"], p["active"]) for p in resp.json()["people"]] == [(carol.login, None)]

    await _directory(db, world, alex, USERS_VISIBILITY_ALL)
    resp = await client.get(url, params={"ref": target.display_key})
    assert resp.status_code == 200, resp.text
    assert [(p["login"], p["active"]) for p in resp.json()["people"]] == [(carol.login, False)]


@pytest.mark.parametrize(
    ("visibility", "status"), [(USERS_VISIBILITY_ALL, "inactive"), (USERS_VISIBILITY_MEMBERS, None)]
)
async def test_the_context_pack_marks_an_inactive_person_only_where_the_status_is_shown(
    db_session, world, visibility, status
):
    db = db_session
    alex = await _person(db, world, "pef_alex")
    bea = await _person(db, world, "pef_bea")
    target = await issue(db, world, world.home, "Pack work")
    target.assigned_to_id = alex.id
    alex.status = "deactivated"
    await db.commit()
    await _directory(db, world, bea, visibility)

    built = (await context_pack.build(db, bea, target.display_key)).as_dict()
    people = next(s for s in built["sections"] if s["name"] == "people")["items"]
    assert [(p["ref"], p["status"]) for p in people] == [(f"user:{alex.login}", status)]
