"""How a time entry was written (``source``, API key, agent session), and people's hours without agents'.

One private project ``TSR`` with time tracking on. ``pat`` is a person with
``log_time`` and ``view_time_entries`` (visibility "all") and an API key;
``bot`` is a service account in the same role. Entries written:

- through the REST API with a JWT (the web UI): ``manual``;
- through the REST API with an API key: ``api``, with the key and the agent
  session the call opened;
- by a timer, marked by the call that stops it;
- by the importer: ``import`` (``tests/integration/importers``);
- over MCP: ``mcp`` (``test_mcp_time_entry_source.py``).

People's spent hours leave out agent-logged entries everywhere hours are
summed: the issue sidebar and Time tab, a version, a sprint, the dashboard
and the time lists; the hours agents logged are shown beside them.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.agent_session import AgentSession
from specivo.models.issue import Issue
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.time_entry import ActiveTimer, TimeEntry, TimeEntryActivity
from specivo.models.user import User
from specivo.schemas.time_entry import TimeEntryCreate, TimeEntryUpdate
from specivo.services.api_key_service import ApiKeyService
from specivo.services.auth_service import _make_access_token
from specivo.services.dashboard_activity import activity_groups
from specivo.services.dashboard_service import load_scope, logged_hours
from specivo.services.permission_service import clear_role_cache
from specivo.services.time_entry_service import (
    IMPORT_ORIGIN,
    TimeEntryOrigin,
    TimeEntryService,
    agent_logged_clause,
)
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.time_entry import TimeEntryActivityFactory, TimeEntryFactory
from tests.factories.user import ServiceAccountFactory, UserFactory
from tests.factories.version import VersionFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_svc = TimeEntryService()
_UA = {"User-Agent": "tsr-script/1.0"}


class World:
    project: Project
    issue: Issue
    activity: TimeEntryActivity
    pat: User
    viewer: User
    bot: User
    api_key_id: int
    raw_key: str


@pytest_asyncio.fixture
async def w(db_session: AsyncSession) -> World:
    db = db_session
    world = World()
    status = StatusFactory.build(name="Tsr Open")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name="Tsr Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="Tsr Normal")
    world.activity = TimeEntryActivityFactory.build(name="Tsr Development")
    world.project = ProjectFactory.build(key="TSR", identifier="tsr", name="Ledger TSR", is_public=False)
    db.add_all([tracker, priority, world.activity, world.project])
    await db.flush()
    db.add(EnabledModule(project_id=world.project.id, name="time_tracking"))
    role = Role(
        name="Tsr Logger",
        permissions=["view_issues", "log_time", "view_time_entries"],
        builtin=0,
        issues_visibility="all",
        time_entries_visibility="all",
    )
    db.add(role)
    world.pat = UserFactory.build(login="tsr_pat", display_name="Tsr Pat", status="active")
    world.viewer = UserFactory.build(login="tsr_viewer", display_name="Tsr Viewer", status="active")
    world.bot = ServiceAccountFactory.build(login="tsr_bot", status="active")
    db.add_all([world.pat, world.viewer, world.bot])
    await db.flush()
    for user in (world.pat, world.viewer, world.bot):
        member = Member(project_id=world.project.id, user_id=user.id)
        db.add(member)
        await db.flush()
        db.add(MemberRole(member_id=member.id, role_id=role.id))
    world.issue = IssueFactory.build(
        project_id=world.project.id,
        project_key=world.project.key,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
        author_id=world.pat.id,
        subject="Tsr wire the relay",
    )
    db.add(world.issue)
    key, raw = await ApiKeyService().create_key(session=db, user_id=world.pat.id, name="tsr-script")
    world.api_key_id, world.raw_key = key.id, raw
    await db.commit()
    clear_role_cache(db)
    return world


def _jwt(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_access_token(user, get_settings())}"}


def _key(w: World) -> dict[str, str]:
    return {"Authorization": f"Bearer {w.raw_key}", **_UA}


def _cookies(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


async def _entry(db: AsyncSession, entry_id: int) -> TimeEntry:
    found = await db.get(TimeEntry, entry_id, populate_existing=True)
    assert found is not None
    return found


def _add(w: World, db: AsyncSession, user: User, hours: str, source: str = "manual", **kw) -> TimeEntry:
    entry = TimeEntryFactory.build(
        project_id=w.project.id,
        issue_id=w.issue.id,
        user_id=user.id,
        activity_id=w.activity.id,
        hours=Decimal(hours),
        spent_on=date(2026, 11, 20),
        source=source,
        **kw,
    )
    db.add(entry)
    return entry


async def _create(client: AsyncClient, headers: dict[str, str], w: World, hours: str = "1.5") -> Response:
    payload = {"issue_id": w.issue.id, "activity_id": w.activity.id, "hours": hours, "spent_on": "2026-11-20"}
    return await client.post(f"/api/v1/projects/{w.project.key}/time-entries/", json=payload, headers=headers)


# ---------------------------------------------------------------------------
# Writers
# ---------------------------------------------------------------------------


async def test_the_service_writes_the_origin_and_an_edit_keeps_it(db_session: AsyncSession, w: World) -> None:
    data = TimeEntryCreate(issue_id=w.issue.id, activity_id=w.activity.id, hours=Decimal(1), spent_on=date.today())
    manual = await _svc.create(db_session, w.project.id, data, w.pat)
    assert (manual.source, manual.api_key_id, manual.agent_session_id) == ("manual", None, None)

    imported = await _svc.create(db_session, w.project.id, data, w.pat, origin=IMPORT_ORIGIN)
    assert imported.source == "import"

    keyed = await _svc.create(
        db_session, w.project.id, data, w.pat, origin=TimeEntryOrigin("api", api_key_id=w.api_key_id)
    )
    keyed = await _svc.get_by_id(db_session, keyed.id)
    await _svc.update(db_session, keyed, TimeEntryUpdate(hours=Decimal(3), comments="edited"), w.pat)
    edited = await _entry(db_session, keyed.id)
    assert (edited.source, edited.api_key_id, edited.hours) == ("api", w.api_key_id, Decimal("3.00"))


async def test_rest_with_a_signed_in_session_is_manual(client: AsyncClient, db_session: AsyncSession, w: World) -> None:
    resp = await _create(client, _jwt(w.pat), w)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert (body["source"], body["agent_logged"], body["client_name"]) == ("manual", False, None)
    entry = await _entry(db_session, body["id"])
    assert (entry.source, entry.api_key_id, entry.agent_session_id) == ("manual", None, None)


async def test_rest_with_an_api_key_is_api_with_the_key_and_the_session(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    resp = await _create(client, _key(w), w)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert (body["source"], body["agent_logged"], body["client_name"]) == ("api", True, "tsr-script")
    entry = await _entry(db_session, body["id"])
    assert entry.source == "api" and entry.api_key_id == w.api_key_id
    session_row = await db_session.get(AgentSession, entry.agent_session_id)
    assert session_row is not None and session_row.api_key_id == w.api_key_id
    # A script is an API client, not an agent: its window is hidden from the agent lists, the entry keeps it.
    assert session_row.client_kind == "api"

    # A background call opens no agent session; the entry still records the key.
    resp = await _create(client, {**_key(w), "X-Agent-Background": "1"}, w)
    background = await _entry(db_session, resp.json()["id"])
    assert background.source == "api" and background.api_key_id == w.api_key_id
    assert background.agent_session_id is None


async def test_deleting_the_key_keeps_the_source(client: AsyncClient, db_session: AsyncSession, w: World) -> None:
    from specivo.models.auth import ApiKey

    resp = await _create(client, _key(w), w)
    entry_id = resp.json()["id"]
    await db_session.execute(AgentSession.__table__.delete().where(AgentSession.api_key_id == w.api_key_id))
    await db_session.execute(ApiKey.__table__.delete().where(ApiKey.id == w.api_key_id))
    await db_session.commit()
    entry = await _entry(db_session, entry_id)
    assert (entry.source, entry.api_key_id, entry.agent_session_id) == ("api", None, None)

    got = await client.get(f"/api/v1/time-entries/{entry_id}/", headers=_jwt(w.pat))
    assert got.status_code == 200
    assert (got.json()["source"], got.json()["agent_logged"], got.json()["client_name"]) == ("api", True, None)


async def _start(client: AsyncClient, headers: dict[str, str], w: World) -> None:
    resp = await client.post(
        "/api/v1/timer/start/", json={"project_id": w.project.id, "issue_id": w.issue.id}, headers=headers
    )
    assert resp.status_code == 201, resp.text


async def _backdate_timer(db: AsyncSession, user: User) -> None:
    timer = (await db.execute(select(ActiveTimer).where(ActiveTimer.user_id == user.id))).scalar_one()
    timer.started_at = datetime.now(UTC) - timedelta(minutes=30)
    await db.commit()


async def test_the_call_that_stops_a_timer_decides_the_source(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    # Started with the API key, stopped in the web UI: manual.
    await _start(client, _key(w), w)
    await _backdate_timer(db_session, w.pat)
    resp = await client.post("/api/v1/timer/stop/", json={"activity_id": w.activity.id}, headers=_jwt(w.pat))
    assert resp.status_code == 201, resp.text
    assert resp.json()["source"] == "manual"
    entry = await _entry(db_session, resp.json()["id"])
    assert (entry.source, entry.api_key_id) == ("manual", None)

    # Started in the web UI, stopped with the API key: api.
    await _start(client, _jwt(w.pat), w)
    await _backdate_timer(db_session, w.pat)
    resp = await client.post("/api/v1/timer/stop/", json={"activity_id": w.activity.id}, headers=_key(w))
    assert resp.status_code == 201, resp.text
    entry = await _entry(db_session, resp.json()["id"])
    assert (entry.source, entry.api_key_id) == ("api", w.api_key_id)
    assert entry.agent_session_id is not None


async def test_a_timer_replaced_by_a_new_start_takes_the_starting_call_as_its_writer(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    await _start(client, _jwt(w.pat), w)
    await _backdate_timer(db_session, w.pat)
    resp = await client.post(
        "/api/v1/timer/start/", json={"project_id": w.project.id, "issue_id": w.issue.id}, headers=_key(w)
    )
    assert resp.status_code == 201, resp.text
    replaced = resp.json()["replaced"]
    assert replaced["outcome"] == "logged"
    entry = await _entry(db_session, replaced["entry_id"])
    assert (entry.source, entry.api_key_id) == ("api", w.api_key_id)


# ---------------------------------------------------------------------------
# The agent-logged predicate and the REST list
# ---------------------------------------------------------------------------


async def test_agent_logged_means_api_mcp_or_a_service_account_not_imported(db_session: AsyncSession, w: World) -> None:
    rows = {
        "person-manual": _add(w, db_session, w.pat, "1"),
        "person-import": _add(w, db_session, w.pat, "1", "import"),
        "person-api": _add(w, db_session, w.pat, "1", "api"),
        "person-mcp": _add(w, db_session, w.pat, "1", "mcp"),
        "bot-manual": _add(w, db_session, w.bot, "1"),
        "bot-import": _add(w, db_session, w.bot, "1", "import"),
    }
    await db_session.commit()
    agent_ids = set(
        await db_session.scalars(
            select(TimeEntry.id).where(agent_logged_clause(), TimeEntry.project_id == w.project.id)
        )
    )
    assert agent_ids == {rows[k].id for k in ("person-api", "person-mcp", "bot-manual")}
    for name, row in rows.items():
        loaded = await _svc.get_by_id(db_session, row.id)
        assert loaded.is_agent_logged == (row.id in agent_ids), name


async def test_rest_list_filters_by_source_and_agent_logged(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    _add(w, db_session, w.pat, "1", comments="by-hand")
    _add(w, db_session, w.pat, "2", "mcp", comments="by-mcp")
    _add(w, db_session, w.pat, "3", "api", comments="by-api")
    _add(w, db_session, w.bot, "4", comments="by-bot")
    await db_session.commit()
    url = f"/api/v1/projects/{w.project.key}/time-entries/"

    async def comments(**params: str) -> set[str]:
        resp = await client.get(url, params=params, headers=_jwt(w.viewer))
        assert resp.status_code == 200, resp.text
        return {item["comments"] for item in resp.json()["items"]}

    assert await comments() == {"by-hand", "by-mcp", "by-api", "by-bot"}
    assert await comments(source="mcp") == {"by-mcp"}
    assert await comments(source="manual") == {"by-hand", "by-bot"}
    assert await comments(agent_logged="true") == {"by-mcp", "by-api", "by-bot"}
    assert await comments(agent_logged="false") == {"by-hand"}
    bad = await client.get(url, params={"source": "robot"}, headers=_jwt(w.viewer))
    assert bad.status_code == 422

    items = (await client.get(url, headers=_jwt(w.viewer))).json()["items"]
    by = {i["comments"]: i for i in items}
    assert by["by-bot"]["source"] == "manual" and by["by-bot"]["agent_logged"] is True
    # Neither the key nor the session id is part of the output.
    assert not {"api_key_id", "agent_session_id"} & set(by["by-api"])


async def test_rest_output_names_the_client_of_the_agent_session(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    agent_session = AgentSession(
        api_key_id=w.api_key_id,
        user_id=w.pat.id,
        client_type="mcp",
        client_name="claude-code",
        connection_hash="a" * 64,
    )
    db_session.add(agent_session)
    await db_session.flush()
    entry = _add(w, db_session, w.pat, "1", "mcp", api_key_id=w.api_key_id, agent_session_id=agent_session.id)
    await db_session.commit()
    resp = await client.get(f"/api/v1/time-entries/{entry.id}/", headers=_jwt(w.viewer))
    assert resp.status_code == 200
    assert (resp.json()["source"], resp.json()["client_name"]) == ("mcp", "claude-code")


# ---------------------------------------------------------------------------
# People's hours leave out agent-logged ones
# ---------------------------------------------------------------------------


async def _people_and_agents(w: World, db: AsyncSession) -> None:
    _add(w, db, w.pat, "2", comments="tsr-person")
    _add(w, db, w.pat, "1.5", "mcp", comments="tsr-mcp")
    _add(w, db, w.bot, "0.5", comments="tsr-bot")
    await db.commit()


async def test_hours_sums_split_people_and_agents(db_session: AsyncSession, w: World) -> None:
    await _people_and_agents(w, db_session)
    split = await _svc.sum_hours_for_issues(db_session, [w.issue.id], w.project, w.viewer)
    assert (split.people, split.agents, split.total) == (Decimal("2.00"), Decimal("2.00"), Decimal("4.00"))

    entries, total, hours = await _svc.list_entries(db_session, w.viewer, project=w.project)
    assert (total, hours.people, hours.agents) == (3, Decimal("2.00"), Decimal("2.00"))
    _e, total, hours = await _svc.list_entries(db_session, w.viewer, project=w.project, logged_by="agents")
    assert (total, hours.people, hours.agents) == (2, Decimal(0), Decimal("2.00"))
    _e, total, hours = await _svc.list_entries(db_session, w.viewer, logged_by="people")
    assert (total, hours.people, hours.agents) == (1, Decimal("2.00"), Decimal(0))

    scope = await load_scope(db_session, w.viewer)
    agents, people = await logged_hours(db_session, scope, date(2026, 11, 1), date(2026, 11, 30), {w.project.id})
    assert (agents, people) == (Decimal("2.00"), Decimal("2.00"))


async def test_a_version_and_a_sprint_count_people_hours(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    from specivo.models.sprint import Sprint
    from specivo.services.sprint_service import sprint_time

    version = VersionFactory.build(project_id=w.project.id, name="Tsr 1.0")
    sprint = Sprint(project_id=w.project.id, name="Tsr Sprint", status="active")
    db_session.add_all([version, sprint])
    await db_session.flush()
    w.issue.fixed_version_id = version.id
    w.issue.sprint_id = sprint.id
    await _people_and_agents(w, db_session)

    timed = await sprint_time(db_session, sprint, w.viewer, can_view_time=True)
    assert (timed.logged, timed.agent_logged) == (Decimal("2.00"), Decimal("2.00"))

    resp = await client.get(f"/projects/{w.project.key}/versions/{version.id}/", cookies=_cookies(w.viewer))
    assert resp.status_code == 200, resp.text[:500]
    text = " ".join(resp.text.split())
    assert 'data-testid="version-time-logged">2.0h' in text
    assert 'data-testid="version-agent-time-logged">2.0h' in text


async def test_issue_sidebar_and_time_tab_show_people_hours_and_agents_apart(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    agent_session = AgentSession(
        api_key_id=w.api_key_id,
        user_id=w.pat.id,
        client_type="mcp",
        client_name="claude-code",
        connection_hash="b" * 64,
    )
    db_session.add(agent_session)
    await db_session.flush()
    _add(w, db_session, w.pat, "2")
    _add(w, db_session, w.pat, "1.5", "mcp", agent_session_id=agent_session.id)
    _add(w, db_session, w.pat, "0.25", "api")
    await db_session.commit()
    key = w.issue.display_key

    page = await client.get(f"/issue/{key}/", cookies=_cookies(w.viewer))
    assert page.status_code == 200, page.text[:500]
    text = " ".join(page.text.split())
    assert 'data-testid="sidebar-time-logged"' in text
    assert ">2.0h</span>" in text
    assert "+ 1.8h agents (logged)" in text

    tab = await client.get(f"/partials/issues/{key}/time/", cookies=_cookies(w.viewer))
    assert tab.status_code == 200, tab.text[:500]
    text = " ".join(tab.text.split())
    assert 'data-testid="time-tab-people-hours">2.00h' in text
    assert 'data-testid="time-tab-agent-hours">1.75h' in text
    assert text.count('data-testid="time-agent-badge"') == 2
    assert 'data-source="mcp"' in text and "Agent · claude-code" in text
    assert 'data-source="api"' in text and ">API<" in text.replace(" <", "<")


async def test_issue_without_agent_time_shows_one_total(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    _add(w, db_session, w.pat, "2")
    await db_session.commit()
    key = w.issue.display_key
    page = " ".join((await client.get(f"/issue/{key}/", cookies=_cookies(w.viewer))).text.split())
    assert "agents (logged)" not in page
    tab = " ".join((await client.get(f"/partials/issues/{key}/time/", cookies=_cookies(w.viewer))).text.split())
    assert "time-tab-agent-hours" not in tab and "time-agent-badge" not in tab


async def test_time_lists_show_the_badge_the_filter_and_the_split(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    await _people_and_agents(w, db_session)
    for url in ("/time-entries/", f"/projects/{w.project.key}/time-entries/"):
        resp = await client.get(url, cookies=_cookies(w.viewer))
        assert resp.status_code == 200, resp.text[:500]
        text = " ".join(resp.text.split())
        assert 'data-testid="time-filter-logged-by"' in text
        assert text.count('data-testid="time-agent-badge"') == 2
        assert "people 2.00h · agents (logged) 2.00h" in text

        async def listed(logged_by: str, url: str = url) -> str:
            got = await client.get(url, params={"logged_by": logged_by}, cookies=_cookies(w.viewer))
            return " ".join(got.text.split())

        agents = await listed("agents")
        assert "tsr-mcp" in agents and "tsr-bot" in agents and "tsr-person" not in agents
        assert '<option value="agents" selected>' in agents

        people = await listed("people")
        assert "tsr-person" in people and "tsr-mcp" not in people and "tsr-bot" not in people

        # An unknown value lists everyone.
        anyone = await listed("robots")
        assert "tsr-person" in anyone and "tsr-mcp" in anyone


async def test_the_filter_form_with_empty_dates_lists_entries(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    """The filter form sends every field; empty or broken dates mean no date filter, not a 422."""
    await _people_and_agents(w, db_session)
    params = {"issue": "", "from_date": "", "to_date": "nonsense", "logged_by": "agents"}
    for url in ("/time-entries/", f"/projects/{w.project.key}/time-entries/"):
        resp = await client.get(url, params=params, cookies=_cookies(w.viewer))
        assert resp.status_code == 200, resp.text[:300]
        assert "tsr-mcp" in resp.text and "tsr-person" not in resp.text


async def test_dashboard_feed_shows_agent_logged_time_as_an_agent_s(db_session: AsyncSession, w: World) -> None:
    """An MCP entry whose key is gone still reads as agent work in the activity feed, apart from the person's."""
    _add(w, db_session, w.pat, "2", comments="tsr-person")
    _add(w, db_session, w.pat, "1.5", "mcp", comments="tsr-mcp")
    await db_session.commit()
    scope = await load_scope(db_session, w.viewer)

    agents = [g for g in await activity_groups(db_session, scope, "agents") if g.target_key == w.issue.display_key]
    assert [(g.is_agent, g.hours) for g in agents] == [(True, Decimal("1.50"))]
    people = [g for g in await activity_groups(db_session, scope, "people") if g.target_key == w.issue.display_key]
    assert [(g.is_agent, g.hours) for g in people] == [(False, Decimal("2.00"))]


async def test_time_imported_for_the_import_account_is_people_s_hours(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    """The import attributes authorless entries to a service account; they are still history of people's work."""
    importer = ServiceAccountFactory.build(login="tsr-import", status="active")
    db_session.add(importer)
    await db_session.flush()
    _add(w, db_session, w.pat, "2")
    _add(w, db_session, importer, "3", "import", comments="tsr-imported")
    _add(w, db_session, w.pat, "1", "mcp")
    await db_session.commit()

    split = await _svc.sum_hours_for_issues(db_session, [w.issue.id], w.project, w.viewer)
    assert (split.people, split.agents) == (Decimal("5.00"), Decimal("1.00"))
    _e, total, _h = await _svc.list_entries(db_session, w.viewer, project=w.project, logged_by="people")
    assert total == 2

    tab = await client.get(f"/partials/issues/{w.issue.display_key}/time/", cookies=_cookies(w.viewer))
    assert tab.status_code == 200, tab.text[:500]
    text = " ".join(tab.text.split())
    assert 'data-testid="time-tab-people-hours">5.00h' in text
    # Only the MCP entry carries the badge; the imported one does not.
    assert text.count('data-testid="time-agent-badge"') == 1
    assert 'data-source="mcp"' in text and 'data-source="import"' not in text
