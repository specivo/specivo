"""Search impressions end to end: what the API, the web page and MCP store, the opens, the settings,
the purge, a deleted user, and the replay over what was stored."""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.utils import utcnow
from specivo.mcp.client_context import agent_session_id_var
from specivo.mcp.tools.search import _search as mcp_search
from specivo.models.search_impression import SearchImpression
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import search_eval, search_eval_logged, search_impressions
from specivo.services.search_impression_retention import purge_expired_impressions
from tests.factories.user import UserFactory
from tests.integration.decision_world import World, build_world, call

pytestmark = pytest.mark.integration

SEARCH_URL = "/api/v1/search/"


@pytest_asyncio.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "SIMP")
    w.project.settings = {**(w.project.settings or {}), "search_impressions": True}
    await db_session.commit()
    return w


async def _impressions(db: AsyncSession) -> list[SearchImpression]:
    stmt = select(SearchImpression).order_by(SearchImpression.occurred_at).execution_options(populate_existing=True)
    return list((await db.scalars(stmt)).all())


async def _audit_row(db: AsyncSession, search_id: uuid.UUID) -> SecurityAuditLog | None:
    return await db.scalar(select(SecurityAuditLog).where(SecurityAuditLog.event_id == search_id))


async def test_an_api_search_stores_refs_ranks_and_scores_under_its_audit_row(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    resp = await call(client, world, "recorder", "GET", SEARCH_URL, params={"q": "database", "mode": "keyword"})
    assert resp.status_code == 200, resp.text
    [row] = await _impressions(db_session)
    assert (row.channel, row.actor_kind, row.mode, row.user_id) == (
        "api",
        "person",
        "keyword",
        world.user("recorder").id,
    )
    assert row.results[0]["ref"] == f"issue:{world.issues['open'].id}"
    assert row.results[0]["rank"] == 1
    assert row.results[0]["source"] == "keyword"
    assert set(row.results[0]) == {"ref", "rank", "score", "source"}
    assert row.model_id is None and len(row.ranking_hash) == 16
    audit = await _audit_row(db_session, row.id)
    assert audit is not None and audit.details["query"] == "database"


async def test_a_private_project_that_did_not_opt_in_stores_nothing(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    world.project.settings = {}
    await db_session.commit()
    resp = await call(client, world, "recorder", "GET", SEARCH_URL, params={"q": "database", "mode": "keyword"})
    assert resp.status_code == 200
    assert await _impressions(db_session) == []
    # The audit row is written as before.
    rows = (
        await db_session.scalars(select(SecurityAuditLog).where(SecurityAuditLog.event_type == "search_query"))
    ).all()
    assert any(r.details.get("query") == "database" for r in rows)


async def test_a_scoped_search_of_a_project_that_did_not_opt_in_stores_nothing(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    params = {"q": "issue", "mode": "keyword", "project_key": world.other.key}
    resp = await call(client, world, "admin", "GET", SEARCH_URL, params=params)
    assert resp.status_code == 200
    assert await _impressions(db_session) == []


async def test_a_search_over_projects_keeps_only_the_results_of_projects_that_allow_it(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    world.project.settings = {}
    world.other.settings = {"search_impressions": True}
    await db_session.commit()
    resp = await call(client, world, "admin", "GET", SEARCH_URL, params={"q": "project issue", "mode": "keyword"})
    assert resp.status_code == 200
    returned = [item["id"] for item in resp.json()["items"]]
    assert world.issues["hidden"].id in returned
    [row] = await _impressions(db_session)
    assert [entry["ref"] for entry in row.results] == [f"issue:{world.issues['other'].id}"]
    # The total would count items of the project that does not allow it.
    assert row.total is None
    # The rank is the one the searcher saw.
    assert row.results[0]["rank"] == returned.index(world.issues["other"].id) + 1


async def test_the_instance_switch_turns_impressions_off(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    with patch.object(get_settings(), "search_impressions_enabled", False):
        resp = await call(client, world, "recorder", "GET", SEARCH_URL, params={"q": "database", "mode": "keyword"})
    assert resp.status_code == 200
    assert await _impressions(db_session) == []


async def test_an_mcp_search_by_an_agent_names_its_session(db_session: AsyncSession, world: World) -> None:
    token = agent_session_id_var.set(424242)
    try:
        await mcp_search(db_session, world.user("agent_for_recorder"), "database", mode="keyword")
    finally:
        agent_session_id_var.reset(token)
    [row] = await _impressions(db_session)
    assert (row.channel, row.actor_kind, row.agent_session_id) == ("mcp", "agent", 424242)
    audit = await _audit_row(db_session, row.id)
    assert audit is not None and audit.details["query"] == "database" and audit.agent_session_id == 424242


async def test_the_web_page_links_carry_the_search_and_the_open_is_recorded(
    admin_client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    cookies = {"access_token": admin_client.state.token}
    page = await admin_client.get("/search/", params={"q": "database", "mode": "keyword"}, cookies=cookies)
    assert page.status_code == 200
    [row] = await _impressions(db_session)
    assert row.channel == "web"
    ref = world.ref("open")
    assert f"/issue/{ref}/?sid={row.id}&amp;sr=1" in page.text

    opened = await admin_client.get(f"/issue/{ref}/", params={"sid": str(row.id), "sr": "1"}, cookies=cookies)
    assert opened.status_code == 200
    again = await admin_client.get(f"/issue/{ref}/", params={"sid": str(row.id), "sr": "1"}, cookies=cookies)
    assert again.status_code == 200
    [row] = await _impressions(db_session)
    assert row.opened == [1]


async def test_an_open_needs_the_searchers_own_row_and_a_rank_it_holds(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await call(client, world, "recorder", "GET", SEARCH_URL, params={"q": "database", "mode": "keyword"})
    [row] = await _impressions(db_session)
    sid = str(row.id)
    refs = (row.results[0]["ref"],)
    recorder = world.user("recorder")
    assert not await search_impressions.record_open(db_session, world.user("manager"), sid, "1", refs=refs)
    assert not await search_impressions.record_open(db_session, recorder, sid, "50", refs=refs)
    assert not await search_impressions.record_open(db_session, recorder, "garbage", "1", refs=refs)
    # The page opened must be the item at that rank.
    assert not await search_impressions.record_open(db_session, recorder, sid, "1", refs=("issue:0",))
    assert await search_impressions.record_open(db_session, recorder, sid, "1", refs=refs)
    [row] = await _impressions(db_session)
    assert row.opened == [1]


async def test_the_project_setting_is_set_shown_reset_and_audited_over_rest(
    admin_client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    # Signed in (a session token): only a person may make a project start storing impressions.
    path = f"/api/v1/projects/{world.other.key}/"
    before = (await admin_client.get(path)).json()
    assert (before["search_impressions"], before["search_impressions_effective"]) == (None, False)
    resp = await admin_client.patch(path, json={"search_impressions": True})
    assert resp.status_code == 200, resp.text
    assert (resp.json()["search_impressions"], resp.json()["search_impressions_effective"]) == (True, True)
    await db_session.refresh(world.other)
    assert world.other.settings["search_impressions"] is True
    # Leaving the field out keeps it; an explicit null follows the visibility again.
    kept = await admin_client.patch(path, json={"name": world.other.name})
    assert kept.json()["search_impressions"] is True
    reset = await admin_client.patch(path, json={"search_impressions": None})
    assert (reset.json()["search_impressions"], reset.json()["search_impressions_effective"]) == (None, False)
    audits = (
        await db_session.scalars(
            select(SecurityAuditLog)
            .where(SecurityAuditLog.event_type == "project_search_impressions_changed")
            .order_by(SecurityAuditLog.id)
        )
    ).all()
    assert [(a.details["old"], a.details["new"], a.details["effective"]) for a in audits] == [
        (None, True, True),
        (True, None, False),
    ]


async def test_an_api_key_cannot_make_a_project_store_impressions(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    from specivo.services.api_key_service import ApiKeyService

    _, raw = await ApiKeyService().create_key(db_session, user_id=world.user("admin").id, name="automation")
    await db_session.commit()
    headers = {"Authorization": f"Bearer {raw}"}
    path = f"/api/v1/projects/{world.other.key}/"
    refused = await client.patch(path, json={"search_impressions": True}, headers=headers)
    assert refused.status_code == 403
    assert refused.json()["errors"][0]["code"] == "api_key_not_allowed"
    # Turning it off stays allowed.
    narrowed = await client.patch(
        f"/api/v1/projects/{world.project.key}/", json={"search_impressions": False}, headers=headers
    )
    assert narrowed.status_code == 200, narrowed.text


def _row(user_id: int | None, age: timedelta) -> SearchImpression:
    return SearchImpression(
        id=uuid.uuid7(),
        occurred_at=utcnow() - age,
        user_id=user_id,
        actor_kind="person",
        channel="api",
        mode="keyword",
        scope="all",
        page_offset=0,
        total=0,
        ranking_hash="0" * 16,
        results=[],
    )


async def test_the_purge_deletes_rows_past_retention_and_audits_it(db_session: AsyncSession, world: World) -> None:
    user_id = world.user("recorder").id
    db_session.add_all(
        [_row(user_id, timedelta(days=40)), _row(user_id, timedelta(days=31)), _row(user_id, timedelta(days=2))]
    )
    await db_session.commit()
    assert await purge_expired_impressions(db_session, 30, batch_size=1) == 2
    assert len(await _impressions(db_session)) == 1
    audit = await db_session.scalar(
        select(SecurityAuditLog).where(SecurityAuditLog.event_type == "search_impressions_purged")
    )
    assert audit is not None and audit.details["deleted"] == 2 and audit.user_id is None


async def test_deleting_a_user_deletes_their_impressions(db_session: AsyncSession) -> None:
    user = UserFactory.build(login="simp_leaver", status="active")
    db_session.add(user)
    await db_session.flush()
    db_session.add(_row(user.id, timedelta(minutes=1)))
    await db_session.flush()
    await db_session.delete(user)
    await db_session.commit()
    assert await _impressions(db_session) == []


async def test_the_replay_reads_logged_searches_with_web_and_agent_opens(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await call(client, world, "recorder", "GET", SEARCH_URL, params={"q": "database", "mode": "keyword"})
    [person_row] = await _impressions(db_session)
    await search_impressions.record_open(
        db_session, world.user("recorder"), str(person_row.id), "1", refs=(person_row.results[0]["ref"],)
    )

    token = agent_session_id_var.set(515151)
    try:
        await mcp_search(db_session, world.user("agent_for_recorder"), "database", mode="keyword")
    finally:
        agent_session_id_var.reset(token)
    agent_row = next(r for r in await _impressions(db_session) if r.channel == "mcp")
    # The agent reads the issue a minute later, in the same session.
    db_session.add(
        SecurityAuditLog(
            event_type="issue_read",
            user_id=world.user("agent_for_recorder").id,
            agent_session_id=515151,
            details={"tool": "show_issue", "source": "mcp", "issue_ref": world.ref("open")},
            created_at=agent_row.occurred_at + timedelta(minutes=1),
        )
    )
    await db_session.commit()

    now = utcnow()
    period = search_eval_logged.Period(now - timedelta(days=1), now + timedelta(days=1))
    searches = await search_eval_logged.load_logged(db_session, period)
    assert {s.channel for s in searches} == {"api", "mcp"}
    assert all(s.query == "database" for s in searches)
    assert await search_eval_logged.add_agent_opens(db_session, searches, timedelta(minutes=30)) == 1
    open_ref = f"issue:{world.issues['open'].id}"
    assert all(s.opened == {open_ref} for s in searches)

    # A read outside the window is not an open.
    late = await search_eval_logged.load_logged(db_session, period)
    assert await search_eval_logged.add_agent_opens(db_session, late, timedelta(seconds=30)) == 0

    queries, skipped = await search_eval.logged_queries(db_session, searches)
    assert skipped == {} and {q.group for q in queries} == {"person", "agent"}
    baseline = search_eval.Setup("baseline", None, "keyword")
    candidate = search_eval.Setup("candidate", None, "keyword")
    report = await search_eval.compare(db_session, queries, baseline, candidate, k=5, per_query=True)
    data = report.as_dict()
    assert data["groups"]["all"]["queries"] == 2
    assert data["groups"]["all"]["overlap_at_k"] == 1.0
    assert data["groups"]["person"]["baseline"]["recall_at_k"] == 1.0
    assert data["groups"]["agent"]["candidate"]["mrr"] == 1.0
    assert "database" not in str(data)  # the report never names query text
    assert "Baseline" in report.as_text()


async def test_the_replay_skips_searches_of_a_deactivated_user(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await call(client, world, "recorder", "GET", SEARCH_URL, params={"q": "database", "mode": "keyword"})
    world.user("recorder").status = "locked"
    await db_session.commit()
    now = utcnow()
    searches = await search_eval_logged.load_logged(
        db_session, search_eval_logged.Period(now - timedelta(days=1), now + timedelta(days=1))
    )
    queries, skipped = await search_eval.logged_queries(db_session, searches)
    assert queries == [] and skipped == {"user_inactive_or_gone": 1}


async def test_the_replay_compares_two_rankings_and_survives_a_failing_query(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    rankings = {"baseline": ["issue:1", "issue:2"], "candidate": ["issue:2", "issue:3"]}

    async def fake_ranked(_session, query, setup, _k):
        if query.key == "broken":
            raise RuntimeError("model gone")
        return rankings[setup.label]

    monkeypatch.setattr(search_eval, "ranked_refs", fake_ranked)
    user = world.user("recorder")
    queries = [
        search_eval.Query("q1", "anything", user, "keyword", "person", labels={"issue:1": 1.0}),
        search_eval.Query("broken", "anything", user, "keyword", "person"),
    ]
    report = await search_eval.compare(
        db_session, queries, search_eval.Setup("baseline"), search_eval.Setup("candidate"), k=2, per_query=False
    )
    group = report.as_dict()["groups"]["person"]
    assert group["overlap_at_k"] == 0.5
    assert group["baseline"]["mrr"] == 1.0 and group["candidate"]["mrr"] == 0.0
    assert report.skipped == {"failed": 1}


async def test_a_golden_set_resolves_item_refs_for_its_user(db_session: AsyncSession, world: World) -> None:
    cases = search_eval.parse_golden(
        f'{{"query": "database", "relevant": ["{world.ref("open")}", "{world.ref("hidden")}"], "mode": "keyword"}}'
    )
    queries, skipped = await search_eval.golden_queries(db_session, world.user("recorder"), cases)
    assert queries[0].labels == {f"issue:{world.issues['open'].id}": 1.0}
    assert skipped == {"unknown_ref": 1}


async def test_an_agent_wiki_read_is_an_open_of_the_page_by_its_slug(db_session: AsyncSession, world: World) -> None:
    assert world.page is not None
    at = utcnow()
    search = search_eval_logged.LoggedSearch(
        search_id=uuid.uuid7(),
        occurred_at=at,
        user_id=world.user("agent_for_recorder").id,
        actor_kind="agent",
        channel="mcp",
        mode="hybrid",
        scope="all",
        project_id=None,
        agent_session_id=616161,
        query="design",
        results=[f"issue:{world.issues['open'].id}", f"wiki:{world.page.id}"],
    )
    db_session.add(
        SecurityAuditLog(
            event_type="wiki_read",
            user_id=world.user("agent_for_recorder").id,
            agent_session_id=616161,
            project_id=world.project.id,
            details={"tool": "read_wiki", "source": "mcp", "project_key": world.prefix, "slug": "design-notes"},
            created_at=at + timedelta(minutes=5),
        )
    )
    await db_session.commit()
    assert await search_eval_logged.add_agent_opens(db_session, [search], timedelta(minutes=30)) == 1
    assert search.opened == {f"wiki:{world.page.id}"}


async def test_a_failing_impression_write_leaves_the_search_and_its_audit_row(
    client: AsyncClient, db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Longer than the column: the INSERT fails in the database, inside the savepoint.
    monkeypatch.setattr(search_impressions, "ranking_hash", lambda *_args: "x" * 40)
    resp = await call(client, world, "recorder", "GET", SEARCH_URL, params={"q": "database", "mode": "keyword"})
    assert resp.status_code == 200
    assert await _impressions(db_session) == []
    audit = await db_session.scalar(
        select(SecurityAuditLog).where(
            SecurityAuditLog.event_type == "search_query", SecurityAuditLog.user_id == world.user("recorder").id
        )
    )
    assert audit is not None and audit.event_id is not None


async def test_the_replay_leaves_out_filtered_searches_and_agents_of_an_inactive_person(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await call(client, world, "recorder", "GET", SEARCH_URL, params={"q": "database", "mode": "keyword"})
    await mcp_search(db_session, world.user("agent_for_recorder"), "database", mode="keyword")
    await db_session.commit()
    rows = await _impressions(db_session)
    rows[0].filters = ["status_ids"]
    await db_session.commit()
    now = utcnow()
    period = search_eval_logged.Period(now - timedelta(days=1), now + timedelta(days=1))
    searches = await search_eval_logged.load_logged(db_session, period)
    assert [s.search_id for s in searches] == [rows[1].id]

    world.user("recorder").status = "locked"
    await db_session.commit()
    queries, skipped = await search_eval.logged_queries(db_session, searches)
    assert queries == [] and skipped == {"user_inactive_or_gone": 1}


async def test_the_replay_runs_in_a_read_only_transaction(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await call(client, world, "recorder", "GET", SEARCH_URL, params={"q": "database", "mode": "keyword"})
    await db_session.commit()
    now = utcnow()
    # As the command runs it: nothing on the search path may write.
    await db_session.execute(text("SET TRANSACTION READ ONLY"))
    searches = await search_eval_logged.load_logged(
        db_session, search_eval_logged.Period(now - timedelta(days=1), now + timedelta(days=1))
    )
    queries, _ = await search_eval.logged_queries(db_session, searches)
    report = await search_eval.compare(
        db_session,
        queries,
        search_eval.Setup("baseline", None, "keyword"),
        search_eval.Setup("candidate"),
        k=5,
        per_query=False,
    )
    await db_session.rollback()
    assert report.skipped == {}
    assert report.as_dict()["groups"]["all"]["queries"] == 1
