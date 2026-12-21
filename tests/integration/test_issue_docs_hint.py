"""Documentation hints use the same visible facts and dismissals as knowledge health."""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.project import EnabledModule
from specivo.services.api_key_service import ApiKeyService
from specivo.services.knowledge_health_report import dismiss
from tests.factories.user import ServiceAccountFactory
from tests.integration.decision_world import call
from tests.integration.knowledge_health_world import World, add_issue, add_page, at, build_world, finish, link
from tests.integration.meeting_world import _role, join

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "IDH")


async def _change(client: AsyncClient, world: World, who: str, issue: Issue, status: str):
    return await call(
        client,
        world,
        who,
        "PATCH",
        f"/api/v1/issues/{world.ref(issue)}/",
        json={"lock_version": issue.lock_version, "status_id": world.statuses[status].id},
    )


async def test_hint_only_when_finishing(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    issue = await add_issue(db_session, world, "Add receipt exports")
    await db_session.commit()
    unchanged = await _change(client, world, "editor", issue, "new")
    assert unchanged.status_code == 200, unchanged.text
    assert unchanged.json()["hints"] == []
    finished = await _change(client, world, "editor", issue, "resolved")
    assert finished.status_code == 200, finished.text
    assert [hint["code"] for hint in finished.json()["hints"]] == ["no_docs_link"]
    await db_session.refresh(issue)
    closed = await _change(client, world, "editor", issue, "closed")
    assert closed.status_code == 200, closed.text
    assert closed.json()["hints"] == []


@pytest.mark.parametrize("reason", ["linked", "other_tracker", "disabled"])
async def test_suppress_hint(client: AsyncClient, db_session: AsyncSession, world: World, reason: str) -> None:
    issue = await add_issue(
        db_session, world, "Export formats", tracker="task" if reason == "other_tracker" else "feature"
    )
    if reason == "linked":
        assert world.home is not None
        await link(db_session, world, world.home, issue, "documents")
    if reason == "disabled":
        configured = await call(
            client,
            world,
            "manager",
            "PATCH",
            f"/api/v1/projects/{world.prefix}/",
            json={"typed_link_hints": False},
        )
        assert configured.status_code == 200, configured.text
        assert configured.json()["typed_link_hints"] is False
    await db_session.commit()
    response = await _change(client, world, "editor", issue, "resolved")
    assert response.status_code == 200, response.text
    assert response.json()["hints"] == []


async def test_dismissed_finding_is_preserved(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    from specivo.core.utils import utcnow

    issue = await add_issue(db_session, world, "Skip docs for internal export")
    await finish(db_session, world, issue, when=utcnow(), status="resolved")
    await dismiss(db_session, world.user("editor"), world.project, "resolved_without_docs", world.ref(issue))
    await db_session.commit()
    response = await _change(client, world, "editor", issue, "closed")
    assert response.status_code == 200, response.text
    assert response.json()["hints"] == []
    report = await call(client, world, "editor", "GET", world.base, params={"rules": "resolved_without_docs"})
    assert report.json()["items"] == []
    assert report.json()["dismissed"]["resolved_without_docs"] == 1


async def test_docs_visibility_matches_person_agent_admin_and_scoped_key(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
) -> None:
    role = await _role(db_session, "Documentation writer", ["view_issues", "view_wiki", "edit_issues"])
    agent = ServiceAccountFactory.build(login="idh_agent", works_for_id=world.user("editor").id)
    db_session.add(agent)
    await db_session.flush()
    await join(db_session, agent, world.project, role)
    await join(db_session, agent, world.hidden, role)
    service = ApiKeyService()
    _, world.keys["agent"] = await service.create_key(db_session, agent.id, "Agent docs")
    _, world.keys["limited"] = await service.create_key(
        db_session,
        world.user("manager").id,
        "Limited docs",
        scopes={"projects": [world.project.id]},
    )
    hidden = await add_page(db_session, world, "Internal release plan", project=world.hidden, edited=at("2026-12-01"))
    issues = {}
    for who in ("editor", "agent", "admin", "limited"):
        issue = await add_issue(db_session, world, "Export receipts")
        await link(db_session, world, hidden, issue, "documents")
        issues[who] = issue
    await db_session.commit()
    for who, issue in issues.items():
        response = await _change(client, world, who, issue, "resolved")
        assert response.status_code == 200, response.text
        assert bool(response.json()["hints"]) is (who != "admin")
        assert hidden.title not in response.text

    module_off = await add_issue(db_session, world, "Export cancelled receipts")
    await link(db_session, world, hidden, module_off, "documents")
    await db_session.execute(
        delete(EnabledModule).where(
            EnabledModule.project_id == world.hidden.id,
            EnabledModule.name == "wiki",
        )
    )
    await db_session.commit()
    response = await _change(client, world, "admin", module_off, "resolved")
    assert response.status_code == 200
    assert response.json()["hints"]


async def test_no_hint_when_the_wiki_is_off(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    issue = await add_issue(db_session, world, "Archive exports")
    await db_session.execute(
        delete(EnabledModule).where(EnabledModule.project_id == world.project.id, EnabledModule.name == "wiki")
    )
    await db_session.commit()
    finished = await _change(client, world, "editor", issue, "resolved")
    assert finished.status_code == 200, finished.text
    assert finished.json()["hints"] == []
