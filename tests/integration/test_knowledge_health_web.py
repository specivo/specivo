"""Knowledge health uses scoped report counts and only offers actions to editors."""

from __future__ import annotations

import re

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.services import knowledge_health_report
from specivo.services.api_key_service import ApiKeyService
from specivo.services.entity_link_types import wiki_ref
from tests.factories.decision import add_decision
from tests.factories.user import ServiceAccountFactory
from tests.integration.decision_world import call
from tests.integration.knowledge_health_world import NOW, World, add_issue, add_page, at, build_world, finish, link
from tests.integration.meeting_world import _role, join
from tests.integration.test_entity_links_web import _cookie

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> World:
    monkeypatch.setattr(knowledge_health_report, "utcnow", lambda: NOW)
    w = await build_world(db_session, "KHW")
    w.user("editor").timezone = "Asia/Bangkok"
    await db_session.commit()
    return w


@pytest.mark.parametrize("who", ["editor", "viewer", "admin"])
async def test_report_and_banner(client: AsyncClient, db_session: AsyncSession, world: World, who: str) -> None:
    assert world.home is not None
    issue = await add_issue(db_session, world, "Publish receipt documentation", created=at("2026-10-25"))
    private = await add_issue(
        db_session,
        world,
        "Private billing review",
        created=at("2026-10-25"),
        is_private=True,
    )
    await link(db_session, world, world.home, issue, "documents")
    private_docs = await add_page(db_session, world, "Billing internal notes", edited=at("2026-10-25"))
    await link(db_session, world, private_docs, private, "documents")
    await finish(db_session, world, private, when=at("2026-11-28"))
    await finish(db_session, world, issue, when=at("2026-12-02T18:30:00"))
    await db_session.commit()

    client.cookies.clear()
    response = await call(client, world, who, "GET", world.base)
    assert response.status_code == 200, response.text
    totals = response.json()["totals"]
    cookies = await _cookie(client, world.user(who).login)
    url = f"/projects/{world.prefix}/knowledge-health/"
    html = await client.get(url, cookies=cookies)
    assert html.status_code == 200, html.text
    assert {rule: int(n) for rule, n in re.findall(r'data-rule="([^"]+)" data-count="(\d+)"', html.text)} == totals
    assert (world.ref(private) in html.text) is (who == "admin")
    assert ("Mark as reviewed" in html.text) is (who != "viewer")
    wiki = await client.get(f"/projects/{world.prefix}/wiki/home/", cookies=cookies)
    assert wiki.status_code == 200, wiki.text
    assert ('data-testid="wiki-stale-banner"' in wiki.text) is (who != "viewer")
    if who == "editor":
        assert "Dec 3, 2026" in wiki.text
        assert "Dec 3, 2026" in html.text


async def test_nonmember_and_keys_cannot_open_private_report(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    agent = ServiceAccountFactory.build(login="khw_agent", works_for_id=world.user("viewer").id)
    db_session.add(agent)
    await db_session.flush()
    role = await _role(db_session, "Knowledge reader", ["view_wiki", "view_issues"])
    await join(db_session, agent, world.project, role)
    _, world.keys["agent"] = await ApiKeyService().create_key(db_session, agent.id, "Knowledge reader")
    await db_session.commit()
    hidden = f"/projects/{world.hidden.key}/knowledge-health/"
    cookies = await _cookie(client, world.user("viewer").login)
    response = await client.get(hidden, cookies=cookies)
    assert response.status_code == 404
    client.cookies.clear()
    url = f"/projects/{world.prefix}/knowledge-health/"
    for who in ("scoped", "agent"):
        response = await call(client, world, who, "GET", url)
        assert response.status_code in {302, 401}
        assert 'id="sp-knowledge-health-results"' not in response.text


async def test_no_action_needed_updates_decision(client: AsyncClient, db_session: AsyncSession, world: World) -> None:

    decision = await add_decision(
        db_session,
        project=world.project,
        author=world.user("manager"),
        title="Use a CSV attachment",
        decided_on=at("2026-10-25").date(),
    )
    await db_session.commit()
    cookies = await _cookie(client, world.user("manager").login)
    url = f"/projects/{world.prefix}/knowledge-health/?rule=decision_without_issue"
    before = await client.get(url, cookies=cookies)
    assert before.status_code == 200 and decision.title in before.text
    assert "No implementation needed" in before.text
    csrf = client.cookies["csrf_token"]
    updated = await client.post(
        url,
        cookies={**cookies, "csrf_token": csrf},
        headers={"x-csrf-token": csrf},
        follow_redirects=False,
        data={
            "csrf_token": csrf,
            "op": "no_implementation",
            "subject_ref": f"decision:{world.prefix}/{decision.number}",
        },
    )
    assert updated.status_code == 303, updated.text
    after = await client.get(url, cookies=cookies)
    assert decision.title not in after.text
    await db_session.refresh(decision)
    assert decision.needs_implementation is False


async def test_finding_actions_use_localized_labels(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    editor = world.user("editor")
    editor.language = "th"
    page = await add_page(db_session, world, "Warehouse notes", edited=at("2026-10-25"))
    await db_session.commit()
    cookies = await _cookie(client, editor.login)
    url = f"/projects/{world.prefix}/knowledge-health/"
    params = {"rule": "orphan_page"}

    active = await client.get(url, params=params, cookies=cookies)
    assert active.status_code == 200
    assert page.title in active.text
    assert ">เปิดหน้า</a>" in active.text
    assert "ละเว้นรายการนี้" in active.text
    assert "แสดงรายการที่ละเว้นแล้ว" in active.text

    await knowledge_health_report.dismiss(
        db_session, editor, world.project, "orphan_page", wiki_ref(world.prefix, page.slug)
    )
    await db_session.commit()
    dismissed = await client.get(url, params={**params, "show_dismissed": "1"}, cookies=cookies)
    assert dismissed.status_code == 200
    assert page.title in dismissed.text
    assert "ละเว้นรายการนี้แล้ว" in dismissed.text
    assert "ซ่อนรายการที่ละเว้นแล้ว" in dismissed.text
