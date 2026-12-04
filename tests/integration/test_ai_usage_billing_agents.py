"""An agent (service account) that works for a person is billed through that person's accounts and plans.

The world of ``test_ai_usage_billing`` plus ``agent``, a service account that
reports usage with its own API key. ``alice`` holds a subscription covering
``claude-code`` and, in some tests, a personal key routed ``home-*``.
"""

from __future__ import annotations

from typing import Any

import pytest
import pytest_asyncio
from httpx import AsyncClient, Response
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.issue import Issue
from specivo.models.member import Member, MemberRole
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.user import ServiceAccountFactory, UserFactory
from tests.integration.test_ai_usage_billing import URL, World, billing, build_world, gateway, one, record, stored

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest_asyncio.fixture
async def w(db_session: AsyncSession) -> World:
    return await build_world(db_session)


async def _agent(db: AsyncSession, w: World) -> User:
    agent: User = ServiceAccountFactory.build(login="bilr_agent", status="active")
    db.add(agent)
    await db.flush()
    _key, raw = await ApiKeyService().create_key(db, user_id=agent.id, name="agent-key", check_scope_access=False)
    w.keys["agent"] = raw
    _key, raw = await ApiKeyService().create_key(db, user_id=w.admin.id, name="admin-key", check_scope_access=False)
    w.keys["admin"] = raw
    await db.commit()
    return agent


async def _works_for(client: AsyncClient, w: World, agent: User, owner: User | None) -> Response:
    """Set it as the administrator signed in: the route refuses every API key."""
    from specivo.core.config import get_settings
    from specivo.services.auth_service import _make_access_token

    return await client.put(
        f"/api/v1/admin/users/{agent.id}/works-for/",
        json={"works_for_id": owner.id if owner else None},
        headers={"Authorization": f"Bearer {_make_access_token(w.admin, get_settings())}"},
    )


async def test_an_agent_is_billed_through_the_accounts_of_the_person_it_works_for(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    agent = await _agent(db_session, w)
    await gateway(
        db_session, w, "alice-home", owner=w.alice, kind="api_key", payer="employee", route_patterns=["home-*"]
    )

    routed = await one(client, w, "agent", record("k-agent-route", route="home-1", cost_type="api"))
    covered = await one(client, w, "agent", record("k-agent-plan"))
    # On its own the agent has no account and no plan.
    assert billing(routed) == ("unknown", None) and billing(covered) == ("unknown", None)

    resp = await _works_for(client, w, agent, w.alice)
    assert resp.status_code == 200, resp.text
    assert resp.json()["works_for_id"] == w.alice.id

    # Its entries were resolved again as alice's: her key, her plan; they stay the agent's.
    entry = await stored(db_session, routed["entry_id"])
    assert (entry.user_id, entry.payer, entry.billing_method) == (agent.id, "employee", "personal_route")
    entry = await stored(db_session, covered["entry_id"])
    assert (entry.billing_method, entry.cost_type, entry.subscription_id) == (
        "subscription",
        "subscription",
        w.subscription.id,
    )
    assert entry.marginal is not None and entry.marginal.amount == 0

    # New usage resolves the same way, and a slug may name alice's account.
    named = await one(client, w, "agent", record("k-agent-slug", billing_account="alice-home", cost_type="api"))
    assert billing(named) == ("employee", "alice-home")

    audit: Any = await db_session.scalar(
        SecurityAuditLog.__table__.select().where(
            SecurityAuditLog.details["action"].astext == "agent_works_for_changed"
        )
    )
    assert audit is not None

    # Cleared: billed as itself again.
    resp = await _works_for(client, w, agent, None)
    assert resp.status_code == 200 and resp.json()["works_for_id"] is None
    entry = await stored(db_session, routed["entry_id"])
    assert (entry.payer, entry.billing_account_id) == ("unknown", None)


async def test_a_change_to_the_owners_account_reaches_the_agents_entries(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    agent = await _agent(db_session, w)
    assert (await _works_for(client, w, agent, w.alice)).status_code == 200
    result = await one(client, w, "agent", record("k-agent-late", route="home-1", cost_type="api"))
    assert billing(result) == ("unknown", None)

    await gateway(
        db_session, w, "alice-home", owner=w.alice, kind="api_key", payer="employee", route_patterns=["home-*"]
    )
    entry = await stored(db_session, result["entry_id"])
    assert entry.payer == "employee"


@pytest.mark.parametrize("case", ["owner_is_agent", "owner_is_self", "target_is_person", "owner_inactive"])
async def test_only_an_agent_works_for_an_active_person(
    client: AsyncClient, db_session: AsyncSession, w: World, case: str
) -> None:
    agent = await _agent(db_session, w)
    other: User = ServiceAccountFactory.build(login="bilr_agent_two", status="active")
    gone: User = UserFactory.build(login="bilr_gone", status="deactivated")
    db_session.add_all([other, gone])
    await db_session.commit()
    target, owner = {
        "owner_is_agent": (agent, other),
        "owner_is_self": (agent, agent),
        "target_is_person": (w.bob, w.alice),
        "owner_inactive": (agent, gone),
    }[case]
    resp = await _works_for(client, w, target, owner)
    assert resp.status_code == 422, resp.text
    await db_session.refresh(target)
    assert target.works_for_id is None


async def test_the_admin_page_sets_and_clears_works_for(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    from tests.integration.test_email_change_web import Browser

    agent = await _agent(db_session, w)
    browser = Browser(client)
    await browser.sign_in(w.admin.login)

    page = await browser.get(f"/admin/users/{agent.id}/")
    assert page.status_code == 200
    assert 'data-testid="works-for"' in page.text and 'data-testid="works-for-none"' in page.text

    resp = await browser.post(f"/admin/users/{agent.id}/works-for/", {"works_for_login": w.alice.login})
    assert resp.status_code == 303 and "account=works_for_set" in resp.headers["location"]
    await db_session.refresh(agent)
    assert agent.works_for_id == w.alice.id
    page = await browser.get(f"/admin/users/{agent.id}/?account=works_for_set")
    assert 'data-testid="works-for-current"' in page.text and w.alice.login in page.text

    resp = await browser.post(f"/admin/users/{agent.id}/works-for/", {"works_for_login": "nobody-here"})
    assert "account=works_for_invalid" in resp.headers["location"]

    resp = await browser.post(f"/admin/users/{agent.id}/works-for/", {"clear": "1"})
    assert "account=works_for_cleared" in resp.headers["location"]
    await db_session.refresh(agent)
    assert agent.works_for_id is None

    # A person's page has no such section.
    page = await browser.get(f"/admin/users/{w.bob.id}/")
    assert 'data-testid="works-for"' not in page.text


async def test_a_deactivated_owner_no_longer_pays_for_the_agent(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    """Nor does the agent push usage for them: the push is refused, nothing is stored or billed."""
    agent = await _agent(db_session, w)
    assert (await _works_for(client, w, agent, w.alice)).status_code == 200
    covered = await one(client, w, "agent", record("k-agent-before"))
    assert billing(covered)[0] == "employee"

    w.alice.status = "deactivated"
    await db_session.commit()
    resp = await client.post(URL, json=_batch(record("k-agent-after")), headers=w.auth("agent"))
    assert resp.status_code == 403 and resp.json()["errors"][0]["code"] == "on_behalf_of_inactive"
    assert await _entries(db_session, "k-agent-after") == 0


# ---------------------------------------------------------------------------
# An agent whose person is gone pushes nothing on their behalf
# ---------------------------------------------------------------------------


def _batch(*records: dict[str, Any]) -> dict[str, Any]:
    return {"schema": "specivo.ai-usage.v1", "client": {"name": "billing-tests"}, "records": list(records)}


async def _entries(db: AsyncSession, *keys: str) -> int:
    stmt = select(func.count()).select_from(AiUsageEntry).where(AiUsageEntry.idempotency_key.in_(keys))
    return int(await db.scalar(stmt) or 0)


async def _logging_agent(db: AsyncSession, w: World, person: User) -> tuple[User, str]:
    """The agent, a logger in ``BILR`` working for *person*, and an issue of ``BILR`` both may see."""
    agent = await _agent(db, w)
    role = (await db.execute(select(Role).where(Role.name == "Bilr Logger"))).scalar_one()
    for user in {agent.id: agent, person.id: person}.values():
        if await db.scalar(select(Member.id).where(Member.project_id == w.p.id, Member.user_id == user.id)) is None:
            member = Member(project_id=w.p.id, user_id=user.id)
            db.add(member)
            await db.flush()
            db.add(MemberRole(member_id=member.id, role_id=role.id))
    status = StatusFactory.build(name="Bilr New", position=1, category="backlog")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name="Bilr Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="Bilr Normal", position=1, is_default=True)
    db.add_all([tracker, priority])
    await db.flush()
    issue = IssueFactory.build(
        project_id=w.p.id,
        project_key=w.p.key,
        sequence_number=1,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
        author_id=w.admin.id,
        subject="Bilr roadmap",
    )
    db.add(issue)
    await db.flush()
    issue.root_id = issue.id
    w.p.issue_sequence = 1
    agent.works_for_id = person.id
    await db.commit()
    clear_role_cache(db)
    return agent, f"{w.p.key}-1"


def _attributed(key: str, issue_ref: str) -> dict[str, Any]:
    return record(key, attribution={"project_key": "BILR", "issue_ref": issue_ref})


async def test_an_agent_whose_person_is_deactivated_pushes_no_usage_on_their_behalf(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    _agent_user, issue_ref = await _logging_agent(db_session, w, w.alice)
    before = await one(client, w, "agent", _attributed("k-gone-before", issue_ref))
    entry = await stored(db_session, before["entry_id"])
    assert (entry.project_id, entry.issue_id) == (w.p.id, await _issue_id(db_session, w))

    resp = await client.post(f"/api/v1/admin/users/{w.alice.id}/deactivate/", headers=w.auth("admin"))
    assert resp.status_code == 200, resp.text
    totals = await _entries(db_session, "k-gone-before")
    for method, kw in (("POST", {"json": _batch(_attributed("k-gone-after", issue_ref))}), ("GET", {})):
        resp = await client.request(method, URL + "/", headers=w.auth("agent"), **kw)  # type: ignore[arg-type]
        assert resp.status_code == 403, (method, resp.text)
        assert resp.json()["errors"][0]["code"] == "on_behalf_of_inactive"
        assert "Bilr roadmap" not in resp.text
    assert await _entries(db_session, "k-gone-after") == 0
    assert await _entries(db_session, "k-gone-before") == totals == 1


async def test_an_agents_person_cannot_be_deleted_so_its_usage_stays_on_their_behalf(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    carol: User = UserFactory.build(login="bilr_carol", status="active")
    db_session.add(carol)
    await db_session.flush()
    agent, issue_ref = await _logging_agent(db_session, w, carol)
    carol_id, agent_id = carol.id, agent.id

    with pytest.raises(IntegrityError, match="fk_users_works_for_id"):
        await db_session.execute(delete(User).where(User.id == carol_id))
    await db_session.rollback()

    reloaded = await db_session.get(User, agent_id, populate_existing=True)
    assert reloaded is not None and reloaded.works_for_id == carol_id
    result = await one(client, w, "agent", _attributed("k-carol", issue_ref))
    entry = await stored(db_session, result["entry_id"])
    assert entry.user_id == agent_id and entry.project_id is not None and entry.issue_id is not None


async def _issue_id(db: AsyncSession, w: World) -> int:
    return int(await db.scalar(select(Issue.id).where(Issue.project_id == w.p.id, Issue.sequence_number == 1)))
