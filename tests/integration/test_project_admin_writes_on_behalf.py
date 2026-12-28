"""A project's admin writes over REST, made by an agent acting for a person.

World: ``on_behalf_setup_world``. Outgoing webhooks (create, update, delete,
test event), repository integrations (create, update, delete, rotate secret,
and the ``$git`` role choice, ``manage_members``), billing rates, the
project's search language and reindex, a concept extraction run and a link
graph rebuild need ``manage_project``. When the person the agent works for
lacks it they are refused with 403 ``on_behalf_of_not_permitted`` (audited,
nothing stored, nothing queued), though the agent itself holds it; a person
who cannot reach the project at all makes it an audited 404 for the agent. An agent
for a member and an autonomous agent work as before; the reads of these
admin pages follow the person too (``agent_read_guard``); people signed in
keep their own rules. None of these writes has
an MCP tool.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.api.v1.billing_rates import create_billing_rate, delete_billing_rate, update_billing_rate
from specivo.core.exceptions import AppError
from specivo.core.money import Money
from specivo.models.ai_provider import ProjectAiProvider
from specivo.models.billing_rate import BillingRate
from specivo.models.project import Project
from specivo.models.repository import RepositoryIntegration
from specivo.models.role import Role
from specivo.models.webhook import Webhook, WebhookDelivery
from specivo.schemas.billing_rate import BillingRateCreate, BillingRateUpdate
from specivo.schemas.money import MoneyIn
from specivo.services import acting_principal
from specivo.services.billing_rate_service import BillingRateService
from specivo.services.concept_extraction import ENABLED_BY_SETTING, ENABLED_SETTING
from specivo.tasks.entity_links import rebuild_link_graph_task
from tests.integration.on_behalf_rest import (
    audited_permissions,
    denied_by_own_rules,
    refusal_code,
    refused,
    refused_for,
    send,
)
from tests.integration.on_behalf_setup_world import (
    ADMIN_ALLOWED,
    ADMIN_BARRED,
    ALLOWED,
    BARRED,
    Setup,
    build_setup_world,
)
from tests.integration.on_behalf_writes_world import World, grant, refusals

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_HOOK_URL = "https://hooks.example.com/receiver"
_OTHER = {
    "provider": "github",
    "repo_full_name": "example-org/other",
    "repo_url": "https://github.example.com/example-org/other",
}
_REPO = {
    "provider": "github",
    "repo_full_name": "example-org/gadgets",
    "repo_url": "https://github.example.com/example-org/gadgets",
}
_WEBHOOK_TASK = "specivo.tasks.webhooks.deliver_webhook.apply_async"


@dataclass
class Admin:
    """The setup world plus one webhook, one repository integration and one billing rate of ``home``."""

    s: Setup
    webhook_id: int
    integration_id: int
    rate_id: int
    queued: list[str] = field(default_factory=list)

    @property
    def w(self) -> World:
        return self.s.w


@pytest.fixture
def queued(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Record the reindex, rebuild and extraction tasks instead of sending them; the webhook test event too."""
    calls: list[str] = []

    class _Reindex:
        def apply_async(self, args: Any = None, task_id: str | None = None, **_kwargs: Any) -> None:
            calls.append("reindex")

    def rebuild(args: Any = None, task_id: str | None = None, **_kwargs: Any) -> None:
        calls.append("rebuild")

    def extract(project_id: int, user_id: int | None = None) -> bool:
        calls.append("extract")
        return True

    monkeypatch.setattr("specivo.api.v1.search_admin.reindex_fts_task", _Reindex())
    monkeypatch.setattr("specivo.api.v1.search_admin._task_state", lambda task_id: "SUCCESS")
    monkeypatch.setattr(rebuild_link_graph_task, "apply_async", rebuild)
    monkeypatch.setattr("specivo.api.v1.link_graph_admin._task_state", lambda task_id: ("SUCCESS", None))
    monkeypatch.setattr("specivo.api.v1.concepts.dispatch_extract", extract)
    with patch(_WEBHOOK_TASK, side_effect=lambda *a, **k: calls.append("webhook")):
        yield calls


@pytest.fixture
async def admin(client: AsyncClient, db_session: AsyncSession, queued: list[str]) -> Admin:
    s = await build_setup_world(db_session, "PAW")
    w = s.w
    home = w.home.key
    resp = await send(
        client, w, "alex", "POST", f"/projects/{home}/webhooks/", json={"url": _HOOK_URL, "events": ["issue.created"]}
    )
    assert resp.status_code == 201, resp.text
    webhook_id = resp.json()["id"]
    resp = await send(client, w, "alex", "POST", f"/projects/{home}/repositories/", json=_REPO)
    assert resp.status_code == 201, resp.text
    integration_id = resp.json()["id"]
    rate = await BillingRateService().create_rate(
        db_session,
        w.home.id,
        BillingRateCreate(
            user_id=None, hourly_rate=MoneyIn(amount="80", currency="USD"), effective_from=date(2026, 1, 1)
        ),
    )
    db_session.add(
        ProjectAiProvider(project_id=w.home.id, provider="openai", base_url="http://models.example.test/v1", model="m")
    )
    project = await db_session.get(Project, w.home.id)
    assert project is not None
    project.settings = {**(project.settings or {}), ENABLED_SETTING: True, ENABLED_BY_SETTING: w.user("alex").id}
    await db_session.commit()
    queued.clear()
    return Admin(s, webhook_id, integration_id, rate.id, queued)


async def _count(db: AsyncSession, model: Any, project_id: int) -> int:
    return int(await db.scalar(select(func.count(model.id)).where(model.project_id == project_id)) or 0)


async def _webhook(db: AsyncSession, webhook_id: int) -> Webhook | None:
    stmt = select(Webhook).where(Webhook.id == webhook_id).execution_options(populate_existing=True)
    return await db.scalar(stmt)


async def _integration(db: AsyncSession, integration_id: int) -> RepositoryIntegration | None:
    stmt = (
        select(RepositoryIntegration)
        .where(RepositoryIntegration.id == integration_id)
        .execution_options(populate_existing=True)
    )
    return await db.scalar(stmt)


async def _fts_language(db: AsyncSession, project_id: int) -> str | None:
    stmt = select(Project.fts_language).where(Project.id == project_id).execution_options(populate_existing=True)
    return await db.scalar(stmt)


async def _deliveries(db: AsyncSession, webhook_id: int) -> int:
    stmt = select(func.count(WebhookDelivery.id)).where(WebhookDelivery.webhook_id == webhook_id)
    return int(await db.scalar(stmt) or 0)


# ---------------------------------------------------------------------------
# Outgoing webhooks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", BARRED)
async def test_webhook_writes_are_refused_when_the_person_may_not(
    client: AsyncClient, db_session: AsyncSession, admin: Admin, who: str
) -> None:
    a, w = admin, admin.w
    base = f"/projects/{w.home.key}/webhooks/"
    evil = {"url": "https://evil.example.com/", "events": ["issue.created"]}
    refused_for(who, await send(client, w, who, "POST", base, json=evil))
    hook = f"{base}{a.webhook_id}/"
    refused_for(who, await send(client, w, who, "PATCH", hook, json={"url": "https://evil.example.com/"}))
    refused_for(who, await send(client, w, who, "POST", f"{hook}test/"))
    refused_for(who, await send(client, w, who, "DELETE", hook))
    assert await _count(db_session, Webhook, w.home.id) == 1
    stored = await _webhook(db_session, a.webhook_id)
    assert stored is not None and stored.url == _HOOK_URL
    assert await _deliveries(db_session, a.webhook_id) == 0
    assert a.queued == []
    rows = await refusals(db_session, w.user(who))
    assert rows and {r.permission for r in rows} == audited_permissions(who, "manage_project")


@pytest.mark.parametrize("who", ALLOWED)
async def test_webhook_writes_work_for_an_agent_of_a_member_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, admin: Admin, who: str
) -> None:
    a, w = admin, admin.w
    base = f"/projects/{w.home.key}/webhooks/"
    resp = await send(client, w, who, "POST", base, json={"url": _HOOK_URL, "events": ["issue.created"]})
    assert resp.status_code == 201, resp.text
    hook = f"{base}{a.webhook_id}/"
    resp = await send(client, w, who, "PATCH", hook, json={"url": "https://hooks.example.com/moved"})
    assert resp.status_code == 200, resp.text
    resp = await send(client, w, who, "POST", f"{hook}test/")
    assert resp.status_code == 202, resp.text
    assert (await send(client, w, who, "DELETE", hook)).status_code == 204
    assert await _webhook(db_session, a.webhook_id) is None
    assert await refusals(db_session, w.user(who)) == []


# ---------------------------------------------------------------------------
# Repository integrations
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", BARRED)
async def test_repository_writes_are_refused_when_the_person_may_not(
    client: AsyncClient, db_session: AsyncSession, admin: Admin, who: str
) -> None:
    a, w = admin, admin.w
    base = f"/projects/{w.home.key}/repositories/"
    refused_for(who, await send(client, w, who, "POST", base, json=_OTHER), "secret")
    repo = f"{base}{a.integration_id}/"
    refused_for(who, await send(client, w, who, "PATCH", repo, json={"is_active": False}))
    refused_for(who, await send(client, w, who, "POST", f"{repo}rotate-secret/"), "secret")
    refused_for(who, await send(client, w, who, "POST", f"{repo}replay-key/"), "replay_key")
    refused_for(who, await send(client, w, who, "DELETE", f"{repo}replay-key/"))
    refused_for(who, await send(client, w, who, "DELETE", repo))
    assert await _count(db_session, RepositoryIntegration, w.home.id) == 1
    stored = await _integration(db_session, a.integration_id)
    assert stored is not None and stored.is_active and stored.created_by_id == w.user("alex").id
    rows = await refusals(db_session, w.user(who))
    assert rows and {r.permission for r in rows} == audited_permissions(who, "manage_project")


@pytest.mark.parametrize("who", ALLOWED)
async def test_repository_writes_work_for_an_agent_of_a_member_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, admin: Admin, who: str
) -> None:
    a, w = admin, admin.w
    base = f"/projects/{w.home.key}/repositories/"
    resp = await send(client, w, who, "POST", base, json=_OTHER)
    assert resp.status_code == 201, resp.text
    repo = f"{base}{a.integration_id}/"
    resp = await send(client, w, who, "PATCH", repo, json={"is_active": False})
    assert resp.status_code == 200, resp.text
    resp = await send(client, w, who, "POST", f"{repo}rotate-secret/")
    assert resp.status_code == 200, resp.text
    assert len(resp.json()["secret"]) == 64
    resp = await send(client, w, who, "POST", f"{repo}replay-key/")
    assert resp.status_code == 201, resp.text
    assert (await send(client, w, who, "DELETE", f"{repo}replay-key/")).status_code == 204
    assert (await send(client, w, who, "DELETE", repo)).status_code == 204
    assert await _integration(db_session, a.integration_id) is None


async def test_the_git_role_choice_needs_the_person_to_manage_members(
    client: AsyncClient, db_session: AsyncSession, admin: Admin
) -> None:
    """``for_alex`` may manage members itself, ``alex`` may not: picking a role for ``$git`` is refused."""
    a, w = admin, admin.w
    await grant(db_session, w, "for_alex", "home", ["manage_members"])
    bot = Role(name="PAW Bot", permissions=["view_issues", "edit_issues"])
    db_session.add(bot)
    await db_session.commit()
    body = {
        "settings": {"merge_automation_enabled": True, "merge_status_id": w.status.id},
        "automation_role_id": bot.id,
    }
    repo = f"/projects/{w.home.key}/repositories/{a.integration_id}/"
    refused(await send(client, w, "for_alex", "PATCH", repo, json=body))
    stored = await _integration(db_session, a.integration_id)
    assert stored is not None and not (stored.settings or {}).get("merge_automation_enabled")
    rows = await refusals(db_session, w.user("for_alex"))
    assert [r.permission for r in rows] == ["manage_members"]
    await grant(db_session, w, "alex", "home", ["manage_members"])
    resp = await send(client, w, "for_alex", "PATCH", repo, json=body)
    assert resp.status_code == 200, resp.text
    assert resp.json()["automation_role_id"] == bot.id


# ---------------------------------------------------------------------------
# Billing rates (the router is not mounted by core: the route functions are called directly)
# ---------------------------------------------------------------------------


def _rate_calls(db: AsyncSession, a: Admin, who: str) -> list[Callable[[], Awaitable[object]]]:
    """Create, update and delete a rate of ``home`` as *who* (route functions, called directly)."""
    w, user = a.w, a.w.user(who)
    new = BillingRateCreate(
        user_id=None, hourly_rate=MoneyIn(amount="99", currency="USD"), effective_from=date(2026, 2, 1)
    )
    change = BillingRateUpdate(hourly_rate=MoneyIn(amount="1", currency="USD"))
    return [
        lambda: create_billing_rate(w.home.key, new, request=None, current_user=user, db=db),  # type: ignore[arg-type]
        lambda: update_billing_rate(w.home.key, a.rate_id, change, request=None, current_user=user, db=db),  # type: ignore[arg-type]
        lambda: delete_billing_rate(w.home.key, a.rate_id, request=None, current_user=user, db=db),  # type: ignore[arg-type]
    ]


@pytest.mark.parametrize("who", BARRED)
async def test_billing_rate_writes_are_refused_when_the_person_may_not(
    db_session: AsyncSession, admin: Admin, who: str
) -> None:
    a, w = admin, admin.w
    with acting_principal.bound(acting_principal.account_principal(w.user(who))):
        for call in _rate_calls(db_session, a, who):
            with pytest.raises(AppError) as caught:
                await call()
            assert caught.value.code == refusal_code(who)
    rates = await BillingRateService().list_rates(db_session, w.home.id)
    assert [(r.id, r.rate) for r in rates] == [(a.rate_id, Money("80", "USD"))]
    rows = await refusals(db_session, w.user(who))
    assert rows and {r.permission for r in rows} == audited_permissions(who, "manage_project")


@pytest.mark.parametrize("who", ALLOWED)
async def test_billing_rate_writes_work_for_an_agent_of_a_member_and_an_autonomous_one(
    db_session: AsyncSession, admin: Admin, who: str
) -> None:
    a, w = admin, admin.w
    with acting_principal.bound(acting_principal.account_principal(w.user(who))):
        for call in _rate_calls(db_session, a, who):
            await call()
    stmt = select(BillingRate.id).where(BillingRate.project_id == w.home.id)
    assert a.rate_id not in list(await db_session.scalars(stmt))
    assert await _count(db_session, BillingRate, w.home.id) == 1  # one made, one deleted


# ---------------------------------------------------------------------------
# Search language and reindex, concept extraction run, link graph rebuild
# ---------------------------------------------------------------------------


def _task_writes(home: str) -> list[tuple[str, str, dict | None]]:
    return [
        ("PUT", f"/projects/{home}/search/fts/language/", {"language": "simple"}),
        ("POST", f"/projects/{home}/search/reindex/", None),
        ("POST", f"/projects/{home}/concept-extraction/run/", None),
        ("POST", f"/projects/{home}/links/rebuild/", None),
    ]


@pytest.mark.parametrize("who", BARRED)
async def test_search_concept_and_link_writes_are_refused_when_the_person_may_not(
    client: AsyncClient, db_session: AsyncSession, admin: Admin, who: str
) -> None:
    a, w = admin, admin.w
    for method, url, body in _task_writes(w.home.key):
        refused_for(who, await send(client, w, who, method, url, json=body))
    assert await _fts_language(db_session, w.home.id) is None
    assert a.queued == []
    rows = await refusals(db_session, w.user(who))
    assert rows and {r.permission for r in rows} == audited_permissions(who, "manage_project")


@pytest.mark.parametrize("who", ALLOWED)
async def test_search_concept_and_link_writes_work_for_an_agent_of_a_member_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, admin: Admin, who: str
) -> None:
    a, w = admin, admin.w
    for method, url, body in _task_writes(w.home.key):
        resp = await send(client, w, who, method, url, json=body)
        assert resp.status_code in (200, 202), (url, resp.text)
    assert await _fts_language(db_session, w.home.id) == "simple"
    assert a.queued == ["reindex", "extract", "rebuild"]


# ---------------------------------------------------------------------------
# Reads, administrator agents, people
# ---------------------------------------------------------------------------


async def test_reads_follow_the_person_too(client: AsyncClient, db_session: AsyncSession, admin: Admin) -> None:
    """``dana`` may not manage ``home``; her agent, which may, reads none of the admin pages (403, audited)."""
    a, w = admin, admin.w
    home = w.home.key
    for url in (
        f"/projects/{home}/webhooks/",
        f"/projects/{home}/webhooks/{a.webhook_id}/deliveries/",
        f"/projects/{home}/repositories/",
        f"/projects/{home}/repositories/{a.integration_id}/",
        f"/projects/{home}/search/fts/",
        f"/projects/{home}/concept-extraction/",
        f"/projects/{home}/links/stats/",
    ):
        refused(await send(client, w, "for_dana", "GET", url), _HOOK_URL)
        resp = await send(client, w, "for_alex", "GET", url)
        assert resp.status_code == 200, (url, resp.text)
    rows = await refusals(db_session, w.user("for_dana"))
    assert rows and {(r.project_id, r.permission) for r in rows} == {(w.home.id, "manage_project")}


async def test_an_administrator_agent_is_held_to_its_person(
    client: AsyncClient, db_session: AsyncSession, admin: Admin
) -> None:
    """An administrator agent for ``dana`` holds no admin rights in ``home``; one for ``chief`` does."""
    a, w = admin, admin.w
    home = w.home.key
    webhook = {"url": _HOOK_URL, "events": ["issue.created"]}
    resp = await send(client, w, ADMIN_BARRED, "POST", f"/projects/{home}/webhooks/", json=webhook)
    assert resp.status_code == 404, resp.text  # no membership, no admin rights: home is private
    await grant(db_session, w, ADMIN_BARRED, "home", ["view_issues", "manage_project"])
    refused(await send(client, w, ADMIN_BARRED, "POST", f"/projects/{home}/webhooks/", json=webhook))
    refused(
        await send(client, w, ADMIN_BARRED, "POST", f"/projects/{home}/repositories/{a.integration_id}/rotate-secret/")
    )
    assert await _count(db_session, Webhook, w.home.id) == 1
    resp = await send(client, w, ADMIN_ALLOWED, "POST", f"/projects/{home}/webhooks/", json=webhook)
    assert resp.status_code == 201, resp.text
    resp = await send(client, w, ADMIN_ALLOWED, "POST", f"/projects/{home}/links/rebuild/")
    assert resp.status_code == 202, resp.text


async def test_people_signed_in_keep_their_own_rules(
    client: AsyncClient, db_session: AsyncSession, admin: Admin
) -> None:
    """Alex manages ``home``; Dana, a reader, gets the ordinary refusal, not the agents' one."""
    a, w = admin, admin.w
    home = w.home.key
    resp = await send(
        client, w, "alex", "PATCH", f"/projects/{home}/webhooks/{a.webhook_id}/", json={"is_active": False}
    )
    assert resp.status_code == 200, resp.text
    resp = await send(client, w, "alex", "POST", f"/projects/{home}/repositories/{a.integration_id}/rotate-secret/")
    assert resp.status_code == 200, resp.text
    resp = await send(client, w, "alex", "POST", f"/projects/{home}/links/rebuild/")
    assert resp.status_code == 202, resp.text
    webhook = {"url": _HOOK_URL, "events": ["issue.created"]}
    denied_by_own_rules(await send(client, w, "dana", "POST", f"/projects/{home}/webhooks/", json=webhook))
    denied_by_own_rules(await send(client, w, "dana", "POST", f"/projects/{home}/repositories/", json=_REPO))
    denied_by_own_rules(await send(client, w, "dana", "POST", f"/projects/{home}/search/reindex/"))
    assert await refusals(db_session, w.user("alex")) == []
    assert await refusals(db_session, w.user("dana")) == []
