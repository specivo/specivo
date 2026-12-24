"""An agent working for a person reads only what both may see (world: ``on_behalf_writes_world``).

Reads follow the same rule as writes: whatever the agent's own roles allow, an
issue, a wiki page, a user name or a search hit its person may not see is
hidden from it like a missing one. Issue tracking switched off in a project
hides its issues from everyone, administrators included, as a project
without issues. Also covered here: the statuses offered to an agent (only
those its person may pick) and the administrator's list of issues assigned
to an agent that its person may not see, after the agent is moved;
decisions in search, and the time an agent logged
for a person it no longer works for.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.decision import Decision
from specivo.models.issue import Issue
from specivo.models.project import EnabledModule
from specivo.models.role import Role
from specivo.models.time_entry import TimeEntry, TimeEntryActivity
from specivo.models.workflow import WorkflowTransition
from specivo.schemas.issue import IssueCreate
from specivo.services.issue_service import IssueService
from specivo.services.permission_service import clear_role_cache
from tests.factories.lookups import StatusFactory
from tests.factories.user import AdminUserFactory
from tests.integration.on_behalf_rest import UNSEEN, headers, hidden, send, send_in_browser
from tests.integration.on_behalf_writes_world import World, build_world, grant, stored_issue
from tests.integration.scenario_surfaces import cookie

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Agents whose person sees ``seed``, and one working for nobody.
SEEING = ("for_alex", "for_dana", "loner")


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "OBR")
    admin = AdminUserFactory.build(login="obr_admin", status="active")
    db_session.add(admin)
    await db_session.commit()
    w.users["admin"] = admin
    return w


async def _issues_off(db: AsyncSession, w: World) -> None:
    await db.execute(
        delete(EnabledModule).where(EnabledModule.project_id == w.home.id, EnabledModule.name == "issue_tracking")
    )
    await db.commit()
    clear_role_cache(db)


# ---------------------------------------------------------------------------
# Issues, wiki, users and search follow the person
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", sorted(UNSEEN))
async def test_an_issue_the_person_cannot_see_is_hidden_from_their_agent(
    client: AsyncClient, world: World, who: str
) -> None:
    w = world
    hidden(await send(client, w, who, "GET", f"/issues/{w.seed_key}/"), "Seed")
    listed = await send(client, w, who, "GET", f"/projects/{w.home.key}/issues/?status=all")
    assert listed.status_code in (200, 404), listed.text
    assert w.seed_key not in listed.text


@pytest.mark.parametrize("who", SEEING)
async def test_an_issue_the_person_sees_stays_open_to_their_agent(client: AsyncClient, world: World, who: str) -> None:
    w = world
    resp = await send(client, w, who, "GET", f"/issues/{w.seed_key}/")
    assert resp.status_code == 200, resp.text
    listed = await send(client, w, who, "GET", f"/projects/{w.home.key}/issues/?status=all")
    assert w.seed_key in listed.text


async def test_a_wiki_page_the_person_cannot_read_is_hidden_from_their_agent(client: AsyncClient, world: World) -> None:
    w = world
    url = f"/projects/{w.home.key}/wiki/{w.page_slug}/"
    assert (await send(client, w, "for_alex", "GET", url)).status_code == 200
    resp = await send(client, w, "for_priya", "GET", url)
    assert resp.status_code in (403, 404), resp.text
    assert "First text" not in resp.text


async def test_search_finds_only_what_the_person_may_see(client: AsyncClient, world: World) -> None:
    w = world
    found = {}
    for who in ("for_alex", "for_priya", "for_omar", "loner"):
        resp = await send(client, w, who, "GET", "/search/", params={"q": "Seed", "scope": "issues"})
        assert resp.status_code == 200, resp.text
        found[who] = w.seed_key in resp.text
    assert found == {"for_alex": True, "for_priya": False, "for_omar": False, "loner": True}


async def test_search_finds_no_wiki_page_the_person_may_not_read(client: AsyncClient, world: World) -> None:
    w = world
    for who, expected in (("for_alex", True), ("for_priya", False)):
        resp = await send(client, w, who, "GET", "/search/", params={"q": "First text", "scope": "wiki"})
        assert resp.status_code == 200, resp.text
        assert (w.page_slug in resp.text) is expected, (who, resp.text)


async def test_user_names_are_limited_to_those_the_person_may_list(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """``priya`` shares no project with ``dana``; her agent (a member of ``home``) may not list dana either."""
    w = world
    for role in await db_session.scalars(select(Role).where(Role.name.like("OBR %"))):
        role.users_visibility = "members_of_visible_projects"
    await db_session.commit()
    clear_role_cache(db_session)
    dana = w.user("dana").login

    def logins(resp) -> list[str]:
        assert resp.status_code == 200, resp.text
        return [u["login"] for u in resp.json()]

    assert dana in logins(await send(client, w, "for_alex", "GET", "/users/autocomplete/", params={"q": dana}))
    assert logins(await send(client, w, "for_priya", "GET", "/users/autocomplete/", params={"q": dana})) == []
    own = w.user("for_priya").login
    assert own in logins(await send(client, w, "for_priya", "GET", "/users/autocomplete/", params={"q": own}))


# ---------------------------------------------------------------------------
# Issue tracking off
# ---------------------------------------------------------------------------


async def test_issues_of_a_project_with_issue_tracking_off_are_hidden_from_everyone(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await _issues_off(db_session, w)
    for who in ("admin", "alex", "for_alex", "loner"):
        hidden(await send(client, w, who, "GET", f"/issues/{w.seed_key}/"), "Seed")
        listed = await send(client, w, who, "GET", f"/projects/{w.home.key}/issues/?status=all")
        assert w.seed_key not in listed.text, (who, listed.text)
        searched = await send(client, w, who, "GET", "/search/", params={"q": "Seed", "scope": "issues"})
        assert w.seed_key not in searched.text, (who, searched.text)
    # The other project keeps its issues.
    assert (await send(client, w, "admin", "GET", f"/issues/{w.abroad_key}/")).status_code == 200


async def test_no_issue_is_created_where_issue_tracking_is_off(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await _issues_off(db_session, w)
    body = {"project_key": w.home.key, "tracker_id": w.tracker.id, "subject": "Off"}
    resp = await send(client, w, "admin", "POST", f"/projects/{w.home.key}/issues/", json=body)
    assert resp.status_code in (403, 404), resp.text
    assert await db_session.scalar(select(Issue.id).where(Issue.subject == "Off")) is None


async def test_issue_pages_answer_404_where_issue_tracking_is_off(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    admin = cookie(w.user("admin"))
    assert (await client.get(f"/projects/{w.home.key}/issues/", cookies=admin)).status_code == 200
    await _issues_off(db_session, w)
    for path in (f"/projects/{w.home.key}/issues/", f"/projects/{w.home.key}/issues/new/", f"/issue/{w.seed_key}/"):
        resp = await client.get(path, cookies=admin)
        assert resp.status_code == 404, (path, resp.status_code)
    assert (await client.get(f"/issue/{w.abroad_key}/", cookies=admin)).status_code == 200


# ---------------------------------------------------------------------------
# Allowed statuses
# ---------------------------------------------------------------------------


async def test_an_agent_is_offered_only_the_statuses_its_person_may_pick(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The agent's extra role may close ``seed``; ``alex``'s roles may only start it."""
    w = world
    started = StatusFactory.build(name="OBR Started", position=50)
    closed = StatusFactory.build(name="OBR Closed", position=60, category="closed")
    db_session.add_all([started, closed])
    await db_session.flush()
    writer = await db_session.scalar(select(Role).where(Role.name == "OBR Writer"))
    await grant(db_session, w, "for_alex", "home", ["view_issues", "edit_issues"])
    await grant(db_session, w, "loner", "home", ["view_issues", "edit_issues"])
    closer_roles = list(await db_session.scalars(select(Role).where(Role.name.like(f"{w.home.key} % + %"))))
    seed = await stored_issue(db_session, w.seed_id)
    assert seed is not None and writer is not None and len(closer_roles) == 2
    db_session.add(
        WorkflowTransition(
            tracker_id=w.tracker.id, role_id=writer.id, old_status_id=seed.status_id, new_status_id=started.id
        )
    )
    for role in closer_roles:
        db_session.add(
            WorkflowTransition(
                tracker_id=w.tracker.id, role_id=role.id, old_status_id=seed.status_id, new_status_id=closed.id
            )
        )
    await db_session.commit()
    clear_role_cache(db_session)

    def allowed(resp) -> set[int]:
        assert resp.status_code == 200, resp.text
        return set(resp.json()["allowed_status_ids"])

    url = f"/issues/{w.seed_key}/allowed-statuses/"
    person = allowed(await send(client, w, "alex", "GET", url))
    agent = allowed(await send(client, w, "for_alex", "GET", url))
    autonomous = allowed(await send(client, w, "loner", "GET", url))
    assert started.id in person and closed.id not in person
    assert agent == person
    assert {started.id, closed.id} <= autonomous


# ---------------------------------------------------------------------------
# Moving an agent: issues assigned to it that the new person may not see
# ---------------------------------------------------------------------------


async def _private_for_agent(db: AsyncSession, w: World) -> str:
    """A private issue of ``home`` by ``alex``, assigned to ``for_alex``: its key."""
    data = IssueCreate(
        project_key=w.home.key, tracker_id=w.tracker.id, subject="Private plan", assigned_to_id=w.user("for_alex").id
    )
    issue = await IssueService().create(db, w.home, data, w.user("alex"))
    issue.is_private = True
    await db.commit()
    return issue.display_key


async def test_moving_an_agent_lists_the_previous_persons_private_issues_and_unassigns_them(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    key = await _private_for_agent(db_session, w)
    agent = w.user("for_alex")
    url = f"/admin/users/{agent.id}/works-for/hidden-issues/"
    assert (await send_in_browser(client, w, "admin", "GET", url)).json()["issues"] == []

    agent.works_for_id = w.user("dana").id
    await db_session.commit()

    listed = await send_in_browser(client, w, "admin", "GET", url)
    assert listed.status_code == 200, listed.text
    assert [i["key"] for i in listed.json()["issues"]] == [key]
    hidden(await send(client, w, "for_alex", "GET", f"/issues/{key}/"), "Private plan")
    page = await client.get(f"/admin/users/{agent.id}/", cookies=cookie(w.user("admin")))
    assert 'data-testid="works-for-hidden-issues"' in page.text and key in page.text

    done = await send_in_browser(client, w, "admin", "POST", f"{url}unassign/")
    assert done.status_code == 200, done.text
    assert done.json() == {"issues": [], "unassigned": [key]}
    stmt = select(Issue.assigned_to_id).where(Issue.project_key == w.home.key, Issue.subject == "Private plan")
    assert await db_session.scalar(stmt.execution_options(populate_existing=True)) is None


async def test_the_hidden_issue_list_needs_a_signed_in_administrator(client: AsyncClient, world: World) -> None:
    w = world
    url = f"/admin/users/{w.user('for_alex').id}/works-for/hidden-issues/"
    assert (await send(client, w, "alex", "GET", url)).status_code == 403
    assert (await client.get(f"/api/v1{url}", headers=headers(w, "for_alex"))).status_code == 403


async def test_the_hidden_issue_list_skips_issue_tracking_off_and_an_inactive_person(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Neither a switched-off module nor a deactivated person makes an assignment "hidden" (one click clears all)."""
    w = world
    key = await _private_for_agent(db_session, w)
    agent = w.user("for_alex")
    agent.works_for_id = w.user("dana").id
    await db_session.commit()
    url = f"/admin/users/{agent.id}/works-for/hidden-issues/"
    assert [i["key"] for i in (await send_in_browser(client, w, "admin", "GET", url)).json()["issues"]] == [key]

    # An issue dana sees by her roles stays off the list while issue tracking is off.
    open_issue = await IssueService().create(
        db_session,
        w.home,
        IssueCreate(project_key=w.home.key, tracker_id=w.tracker.id, subject="Open plan", assigned_to_id=agent.id),
        w.user("alex"),
    )
    await db_session.commit()
    await _issues_off(db_session, w)
    off = await send_in_browser(client, w, "admin", "GET", url)
    assert off.status_code == 200, off.text
    assert [i["key"] for i in off.json()["issues"]] == [key]
    assert open_issue.display_key not in off.text
    db_session.add(EnabledModule(project_id=w.home.id, name="issue_tracking"))
    w.user("dana").status = "locked"
    await db_session.commit()
    clear_role_cache(db_session)

    done = await send_in_browser(client, w, "admin", "POST", f"{url}unassign/")
    assert done.status_code == 200, done.text
    assert done.json() == {"issues": [], "unassigned": []}
    stmt = select(Issue.assigned_to_id).where(Issue.project_key == w.home.key, Issue.subject == "Private plan")
    assert await db_session.scalar(stmt.execution_options(populate_existing=True)) == agent.id


# ---------------------------------------------------------------------------
# Review follow-ups: decisions in search, time entries after a move
# ---------------------------------------------------------------------------


async def test_search_finds_no_decision_the_person_may_not_read(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    db_session.add(
        Decision(
            project_id=w.home.id,
            number=1,
            title="Rotate the signing keys",
            statement="Signing keys rotate every quarter.",
            author_id=w.user("alex").id,
        )
    )
    await db_session.commit()
    params = {"q": "signing keys", "scope": "decisions", "mode": "keyword"}
    for who, expected in (("for_alex", True), ("loner", True), ("for_priya", False), ("for_omar", True)):
        resp = await send(client, w, who, "GET", "/search/", params=params)
        assert resp.status_code == 200, resp.text
        assert ("Rotate the signing keys" in resp.text) is expected, (who, resp.text)


async def _entry(db: AsyncSession, w: World, issue_key: str, on_behalf_of: str, comment: str) -> None:
    """A time entry ``for_alex`` logged on *issue_key* for *on_behalf_of*."""
    issue = await db.scalar(select(Issue).where(Issue.project_key == w.home.key, Issue.subject == "Private plan"))
    assert issue is not None and issue.display_key == issue_key
    activity = await db.scalar(select(TimeEntryActivity).where(TimeEntryActivity.name == "OBR work"))
    if activity is None:
        activity = TimeEntryActivity(name="OBR work", position=950, active=True)
        db.add(activity)
        await db.flush()
    db.add(
        TimeEntry(
            project_id=w.home.id,
            issue_id=issue.id,
            user_id=w.user("for_alex").id,
            activity_id=activity.id,
            hours=Decimal("1.5"),
            comments=comment,
            spent_on=date(2026, 12, 1),
            source="api",
            on_behalf_of_id=w.user(on_behalf_of).id,
        )
    )
    await db.commit()


async def test_an_agent_moved_to_another_person_no_longer_reads_time_it_logged_for_the_first(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Time on alex's private issue: what the agent logged for alex stays alex's; for dana, dana's own."""
    w = world
    key = await _private_for_agent(db_session, w)
    for who in ("for_alex", "dana", "alex"):
        await grant(db_session, w, who, "home", ["view_time_entries"])
    await _entry(db_session, w, key, "alex", "Drafted for alex")
    await _entry(db_session, w, key, "dana", "Drafted for dana")
    url = f"/projects/{w.home.key}/time-entries/"

    before = await send(client, w, "for_alex", "GET", url)
    assert before.status_code == 200, before.text
    assert "Drafted for alex" in before.text and "Drafted for dana" in before.text

    w.user("for_alex").works_for_id = w.user("dana").id
    await db_session.commit()
    clear_role_cache(db_session)

    after = await send(client, w, "for_alex", "GET", url)
    assert after.status_code == 200, after.text
    assert "Drafted for alex" not in after.text
    assert "Drafted for dana" in after.text
