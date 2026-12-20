"""Who really acted on an audit row: the resolver, the quick filters, the admin page and its session steps.

Also: a refused MCP permission check writes ``access_denied`` naming the call's agent session.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import PermissionDeniedError
from specivo.core.utils import utcnow
from specivo.mcp.client_context import agent_session_id_var
from specivo.mcp.tools._common import _require_permission
from specivo.models.agent_session import AgentSession
from specivo.models.member import Member, MemberRole
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.sso import SsoProvider
from specivo.models.user import User
from specivo.services.audit_actor import ActorType, Channel, QuickFilter, quick_filter_clause, resolve_actors
from specivo.services.permission_service import clear_role_cache
from specivo.services.security_audit_service import (
    AuditEvent,
    SecurityAuditService,
    bind_audit_context,
    release_audit_context,
)
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


async def _user(db: AsyncSession, factory: Any = UserFactory, **fields: Any) -> User:
    user = factory.build(status="active", **fields)
    db.add(user)
    await db.flush()
    return user


async def _webhook_session(db: AsyncSession, user: User, client_name: str) -> AgentSession:
    session = AgentSession(user_id=user.id, client_type="webhook", client_name=client_name)
    db.add(session)
    await db.flush()
    return session


async def _provider(db: AsyncSession, display_name: str) -> SsoProvider:
    slug = f"idp-{uuid.uuid4().hex[:8]}"
    provider = SsoProvider(
        slug=slug, display_name=display_name, issuer=f"https://{slug}.example.com", client_id="specivo"
    )
    db.add(provider)
    await db.flush()
    return provider


def _log(event: AuditEvent, **fields: Any) -> SecurityAuditLog:
    fields.setdefault("details", {})
    return SecurityAuditLog(event_type=event.value, **fields)


# ---------------------------------------------------------------------------
# The resolver
# ---------------------------------------------------------------------------


async def test_scim_row_names_the_provider_and_the_affected_user(db_session: AsyncSession) -> None:
    provider = await _provider(db_session, "Keycloak")
    affected = await _user(db_session, login=f"lena-{uuid.uuid4().hex[:6]}")
    log = _log(
        AuditEvent.SCIM_USER_UPDATED,
        details={"source": "scim", "provider": provider.slug, "scim_id": "abc", "user_id": affected.id},
    )

    [actor] = await resolve_actors(db_session, [log])

    assert actor.type is ActorType.IDENTITY_PROVIDER
    assert actor.channel is Channel.SCIM
    assert actor.provider is not None and actor.provider.name == "Keycloak"
    assert actor.subject is not None and actor.subject.login == affected.login
    assert actor.account is None
    exported = actor.as_dict()
    assert exported["provider"] == {"slug": provider.slug, "name": "Keycloak"}
    assert exported["subject"] == {"id": affected.id, "login": affected.login}


async def test_sso_row_without_a_user_is_the_provider_over_sso(db_session: AsyncSession) -> None:
    provider = await _provider(db_session, "Entra ID")
    log = _log(AuditEvent.SSO_BACKCHANNEL_LOGOUT, details={"provider": provider.slug}, ip_address="192.0.2.7")

    [actor] = await resolve_actors(db_session, [log])

    assert actor.type is ActorType.IDENTITY_PROVIDER
    assert actor.channel is Channel.SSO


async def test_a_failed_browser_sign_in_and_a_config_change_are_not_the_provider(db_session: AsyncSession) -> None:
    provider = await _provider(db_session, "Okta")
    browser = _log(AuditEvent.SSO_LOGIN_FAILURE, details={"provider": provider.slug}, ip_address="192.0.2.17")
    command = _log(AuditEvent.SSO_PROVIDER_UPDATED, details={"provider": provider.slug})

    actors = await resolve_actors(db_session, [browser, command])

    assert [a.type for a in actors] == [ActorType.ANONYMOUS, ActorType.SYSTEM]
    assert all(a.provider is None for a in actors)


async def test_deleted_provider_keeps_its_slug(db_session: AsyncSession) -> None:
    log = _log(AuditEvent.SCIM_GROUP_DELETED, details={"source": "scim", "provider": "gone-idp"})

    [actor] = await resolve_actors(db_session, [log])

    assert actor.provider is not None
    assert (actor.provider.slug, actor.provider.name) == ("gone-idp", None)


async def test_service_account_row_names_its_client_and_the_person_it_works_for(db_session: AsyncSession) -> None:
    person = await _user(db_session)
    agent = await _user(db_session, ServiceAccountFactory, works_for_id=person.id)
    session = await _webhook_session(db_session, agent, "hermes")
    log = _log(AuditEvent.API_REQUEST, user_id=agent.id, agent_session_id=session.id, details={"source": "rest"})

    [actor] = await resolve_actors(db_session, [log])

    assert actor.type is ActorType.AGENT
    assert actor.channel is Channel.API
    assert actor.client == "hermes"
    assert actor.is_service_account
    assert actor.works_for is not None and actor.works_for.login == person.login
    assert actor.as_dict()["works_for"] == {"id": person.id, "login": person.login, "as_of": "now"}


async def test_person_working_through_mcp_is_an_agent_actor_without_works_for(db_session: AsyncSession) -> None:
    person = await _user(db_session)
    log = _log(AuditEvent.ISSUE_READ, user_id=person.id, details={"source": "mcp", "tool": "show_issue"})

    [actor] = await resolve_actors(db_session, [log])

    assert actor.type is ActorType.AGENT
    assert actor.channel is Channel.MCP
    assert actor.works_for is None
    assert not actor.is_service_account


async def test_person_in_the_browser_anonymous_request_and_system_job(db_session: AsyncSession) -> None:
    person = await _user(db_session)
    rows = [
        _log(AuditEvent.LOGIN_SUCCESS, user_id=person.id, ip_address="192.0.2.8", request_id="r-1"),
        _log(AuditEvent.LOGIN_FAILURE, ip_address="192.0.2.9"),
        _log(AuditEvent.CONVERSATION_PARTITIONS_CREATED),
    ]

    actors = await resolve_actors(db_session, rows)

    assert [(a.type, a.channel) for a in actors] == [
        (ActorType.USER, Channel.WEB),
        (ActorType.ANONYMOUS, Channel.WEB),
        (ActorType.SYSTEM, Channel.SYSTEM),
    ]


async def test_resolver_reads_a_fixed_number_of_queries(db_session: AsyncSession) -> None:
    from specivo.testing.sql_recorder import recorded_statements

    person = await _user(db_session)
    agents = [await _user(db_session, ServiceAccountFactory, works_for_id=person.id) for _ in range(5)]
    sessions = [await _webhook_session(db_session, agent, "codex") for agent in agents]
    provider = await _provider(db_session, "Keycloak")
    rows = [
        _log(AuditEvent.API_REQUEST, user_id=a.id, agent_session_id=s.id) for a, s in zip(agents, sessions, strict=True)
    ]
    rows.append(_log(AuditEvent.SCIM_USER_CREATED, details={"source": "scim", "provider": provider.slug, "user_id": 1}))

    with recorded_statements(db_session) as statements:
        await resolve_actors(db_session, rows)

    # Users, the people they work for (already loaded here), agent sessions, providers.
    assert len(statements) <= 4


# ---------------------------------------------------------------------------
# Quick filters
# ---------------------------------------------------------------------------


async def test_quick_filters_split_people_agents_and_refusals(db_session: AsyncSession) -> None:
    person = await _user(db_session)
    agent = await _user(db_session, ServiceAccountFactory)
    address = f"198.51.100.{uuid.uuid4().int % 250 + 1}"
    marker = uuid.uuid4().hex
    rows = {
        "person": _log(AuditEvent.LOGIN_SUCCESS, user_id=person.id),
        "person_mcp": _log(AuditEvent.ISSUE_READ, user_id=person.id, details={"source": "mcp"}),
        "agent": _log(AuditEvent.API_REQUEST, user_id=agent.id, details={"source": "rest"}),
        "denied": _log(AuditEvent.ACCESS_DENIED, user_id=person.id),
        "anonymous": _log(AuditEvent.LOGIN_FAILURE),
    }
    for row in rows.values():
        row.ip_address = address
        row.request_id = marker[:36]
        db_session.add(row)
    await db_session.flush()
    by_id = {row.id: name for name, row in rows.items()}

    async def kept(name: QuickFilter) -> set[str]:
        page = await SecurityAuditService().list_events(
            db_session, ip_address=address, extra_conditions=[quick_filter_clause(name)], limit=100
        )
        return {by_id[item.id] for item in page.items if item.id in by_id}

    assert await kept(QuickFilter.PEOPLE) == {"person", "denied"}
    assert await kept(QuickFilter.AGENTS) == {"person_mcp", "agent"}
    assert await kept(QuickFilter.DENIED) == {"denied", "anonymous"}


# ---------------------------------------------------------------------------
# The admin page
# ---------------------------------------------------------------------------


async def test_page_shows_provider_client_works_for_and_quick_filters(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    provider = await _provider(db_session, "Keycloak")
    person = await _user(db_session)
    agent = await _user(db_session, ServiceAccountFactory, works_for_id=person.id)
    session = await _webhook_session(db_session, agent, "claude-code")
    address = f"203.0.113.{uuid.uuid4().int % 250 + 1}"
    db_session.add_all(
        [
            _log(
                AuditEvent.SCIM_USER_CREATED,
                ip_address=address,
                details={"source": "scim", "provider": provider.slug, "user_id": person.id},
            ),
            _log(AuditEvent.API_REQUEST, user_id=agent.id, agent_session_id=session.id, ip_address=address),
        ]
    )
    await db_session.commit()

    resp = await admin_client.get("/admin/audit-log/", params={"ip": address})

    assert resp.status_code == 200, resp.text
    html = resp.text
    assert "Keycloak" in html and "(SCIM)" in html
    assert 'data-testid="audit-client"' in html and ">claude-code</span>" in html
    assert f"works for {person.login}" in html
    assert 'data-testid="audit-quick-agents"' in html
    assert f"/admin/audit-log/sessions/{session.id}/" in html


async def test_page_quick_filter_keeps_other_filters_and_refuses_unknown(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    person = await _user(db_session)
    address = f"203.0.113.{uuid.uuid4().int % 250 + 1}"
    db_session.add_all(
        [
            _log(AuditEvent.ACCESS_DENIED, user_id=person.id, ip_address=address, permission="edit_issues"),
            _log(AuditEvent.LOGIN_SUCCESS, user_id=person.id, ip_address=address),
        ]
    )
    await db_session.commit()

    denied = await admin_client.get("/admin/audit-log/", params={"ip": address, "who": "denied"})
    unknown = await admin_client.get("/admin/audit-log/", params={"ip": address, "who": "robots"})

    assert denied.status_code == 200
    assert "access_denied" in denied.text and "login_success" not in denied.text
    assert 'name="who" value="denied"' in denied.text
    assert "Unknown quick filter." in unknown.text


async def test_session_steps_fragment_lists_the_session_rows(
    admin_client: AsyncClient, auth_client: AsyncClient, db_session: AsyncSession
) -> None:
    agent = await _user(db_session, ServiceAccountFactory)
    session = await _webhook_session(db_session, agent, "codex")
    project = ProjectFactory.build()
    db_session.add(project)
    await db_session.flush()
    now = utcnow()
    for minutes, event in ((2, AuditEvent.ISSUE_READ), (1, AuditEvent.ISSUE_UPDATED)):
        row = _log(event, user_id=agent.id, agent_session_id=session.id, project_id=project.id)
        row.created_at = now - timedelta(minutes=minutes)
        db_session.add(row)
    await db_session.commit()

    resp = await admin_client.get(f"/admin/audit-log/sessions/{session.id}/", params={"project": project.key})
    refused = await auth_client.get(f"/admin/audit-log/sessions/{session.id}/")

    assert resp.status_code == 200
    assert "issue_read" in resp.text and "issue_updated" in resp.text
    assert resp.text.index("issue_updated") < resp.text.index("issue_read")  # newest first
    assert f"/projects/{project.key}/agent-sessions/by-connection/{session.id}/" in resp.text
    assert refused.status_code == 403


# ---------------------------------------------------------------------------
# MCP refusals
# ---------------------------------------------------------------------------


async def test_refused_mcp_permission_writes_access_denied_with_the_agent_session(db_session: AsyncSession) -> None:
    agent = await _user(db_session, ServiceAccountFactory)
    session = await _webhook_session(db_session, agent, "claude-code")
    project = ProjectFactory.build()
    db_session.add(project)
    await db_session.flush()
    role = Role(name=f"Reader-{project.key}", permissions=["view_issues"], builtin=0, issues_visibility="default")
    db_session.add(role)
    await db_session.flush()
    member = Member(user_id=agent.id, project_id=project.id)
    db_session.add(member)
    await db_session.flush()
    db_session.add(MemberRole(member_id=member.id, role_id=role.id))
    await db_session.commit()
    clear_role_cache(db_session)

    events: list[dict[str, Any]] = []
    token = bind_audit_context(events, ip_address="192.0.2.44", hold_throttled=True)
    session_token = agent_session_id_var.set(session.id)
    try:
        for _ in range(3):  # an agent retrying: one row, the repeats counted
            with pytest.raises(PermissionDeniedError):
                await _require_permission(db_session, agent, project.id, "edit_issues")
    finally:
        agent_session_id_var.reset(session_token)
        held = release_audit_context(token)
        clear_role_cache(db_session)

    assert events == []
    from specivo.services import audit_throttle

    written = [admission.row for admission in await audit_throttle.admit_held(held)]
    [event] = [e for e in written if e["event_type"] == AuditEvent.ACCESS_DENIED.value]
    assert event["user_id"] == agent.id
    assert event["project_id"] == project.id
    assert event["permission"] == "edit_issues"
    assert event["agent_session_id"] == session.id
    assert event["details"]["source"] == "mcp"
    assert "api_key_id" in event["details"]
    assert event["ip_address"] == "192.0.2.44"


async def test_new_rows_get_an_event_id_and_schema_version(db_session: AsyncSession) -> None:
    log = await SecurityAuditService().log_event(db_session, AuditEvent.LOGIN_FAILURE, ip_address="192.0.2.45")

    stored = await db_session.scalar(select(SecurityAuditLog).where(SecurityAuditLog.id == log.id))

    assert stored is not None
    assert stored.event_id.version == 7
    assert stored.schema_version == 1
