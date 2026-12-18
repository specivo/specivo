"""An external system of the credential broker can be switched off and on again.

- an administrator deactivates and reactivates a system over the admin API,
  and each change is written to the security audit log with actor and system;
- other users are refused, and an admin API key may switch a system off but
  not on again (that re-enables credentials);
- no credential is issued for an inactive system;
- credentials issued earlier do not validate while their system is off, and
  validate again after reactivation unless they expired or were revoked;
- the system list shows whether each system is active;
- secret values of a system's configuration are masked in responses and sealed
  at rest; deleting a system keeps its credential history;
- issuing and revoking are audited with the actor, a second revoke changes
  nothing, and only active agent accounts get credentials, for 1 to 1440
  minutes; the audit log is paged.

The credential broker router is not mounted in the product app, so this module
mounts it on an app of its own.
"""

from __future__ import annotations

import contextlib
import functools
from collections.abc import AsyncGenerator, AsyncIterator
from datetime import timedelta
from typing import Any

import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from specivo.api.v1.admin.credentials import router as credentials_router
from specivo.core.constants import CREDENTIAL_TTL_MAX_MINUTES, MAX_PAGE_LIMIT
from specivo.core.database import get_db
from specivo.core.exceptions import ValidationError
from specivo.core.utils import utcnow
from specivo.models.credential import CredentialAuditLog, ExternalSystem, IssuedCredential
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.api_key_service import ApiKeyService
from specivo.services.credential_broker_service import CredentialBrokerService, ExternalSystemInactiveError
from specivo.services.external_system_config import SECRET_MASK
from specivo.services.security_audit_service import AuditEvent
from specivo.testing.conftest_base import _create_test_app, _make_test_get_db, only_own_audit_rows
from tests.factories.project import ProjectFactory
from tests.factories.user import TEST_PASSWORD, AdminUserFactory, ServiceAccountFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_broker = CredentialBrokerService()


@functools.cache
def _broker_app() -> FastAPI:
    """The test app with the (otherwise unmounted) credential broker router."""
    app = _create_test_app()
    app.include_router(credentials_router, prefix="/api/v1")
    return app


async def _user(db: AsyncSession, factory: Any, login: str) -> User:
    user = factory.build(login=login, status="active")
    db.add(user)
    await db.flush()
    return user


async def _system(db: AsyncSession, name: str = "extsys-gitlab") -> ExternalSystem:
    system = ExternalSystem(system_type="gitlab", name=name, config={"url": "https://git.example"})
    db.add(system)
    await db.flush()
    return system


@pytest_asyncio.fixture
async def broker_app(
    db_engine: AsyncEngine, _test_connection: AsyncConnection, db_session: AsyncSession
) -> AsyncGenerator[FastAPI]:
    from specivo.core.database import set_engine

    app = _broker_app()
    set_engine(db_engine)
    app.dependency_overrides[get_db] = _make_test_get_db(_test_connection)
    yield app
    app.dependency_overrides.clear()


@contextlib.asynccontextmanager
async def _client_for(
    app: FastAPI, db: AsyncSession, user: User | None, *, api_key: bool = False, project_key: str | None = None
) -> AsyncIterator[AsyncClient]:
    """A client for *user*: signed in with a session (JWT), or with an API key, or anonymous."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        if user is not None and api_key:
            scopes = {"projects": [project_key]} if project_key is not None else None
            _, raw = await ApiKeyService().create_key(db, user_id=user.id, name="extsys-automation", scopes=scopes)
            await db.flush()
            client.headers["Authorization"] = f"Bearer {raw}"
        elif user is not None:
            resp = await client.post("/api/v1/auth/login/", json={"login": user.login, "password": TEST_PASSWORD})
            assert resp.status_code == 200, resp.text
            client.headers["Authorization"] = f"Bearer {resp.json()['access_token']}"
        yield client


@pytest_asyncio.fixture
async def admin(db_session: AsyncSession) -> User:
    return await _user(db_session, AdminUserFactory, "extsys_admin")


@pytest_asyncio.fixture
async def admin_http(broker_app: FastAPI, db_session: AsyncSession, admin: User) -> AsyncGenerator[AsyncClient]:
    async with _client_for(broker_app, db_session, admin) as client:
        yield client


def _url(system: ExternalSystem, action: str) -> str:
    return f"/api/v1/admin/external-systems/{system.id}/{action}/"


async def _audit_rows(db: AsyncSession, system: ExternalSystem) -> list[SecurityAuditLog]:
    stmt = only_own_audit_rows(
        select(SecurityAuditLog)
        .where(
            SecurityAuditLog.event_type.in_(
                [AuditEvent.EXTERNAL_SYSTEM_DEACTIVATED.value, AuditEvent.EXTERNAL_SYSTEM_REACTIVATED.value]
            ),
            SecurityAuditLog.resource_id == system.id,
        )
        .order_by(SecurityAuditLog.id)
    )
    return list((await db.execute(stmt)).scalars().all())


# ---------------------------------------------------------------------------
# Deactivate and reactivate over the admin API
# ---------------------------------------------------------------------------


async def test_admin_deactivates_and_reactivates_a_system_and_both_are_audited(
    admin_http: AsyncClient, admin: User, db_session: AsyncSession
) -> None:
    system = await _system(db_session)

    agent = await _user(db_session, ServiceAccountFactory, "extsys_agent_audit")
    await _broker.issue_credential(db_session, system.id, agent.id, scope={}, actor=admin)
    expired, _ = await _broker.issue_credential(db_session, system.id, agent.id, scope={}, actor=admin)
    expired.expires_at = utcnow() - timedelta(minutes=1)
    revoked, _ = await _broker.issue_credential(db_session, system.id, agent.id, scope={}, actor=admin)
    await _broker.revoke_credential(db_session, revoked.id, actor=admin)
    await db_session.flush()

    resp = await admin_http.post(_url(system, "deactivate"))
    assert resp.status_code == 200, resp.text
    assert resp.json()["is_active"] is False
    assert "updated_at" in resp.json()
    await db_session.refresh(system)
    assert system.is_active is False

    preview = await admin_http.get(_url(system, "reactivation-preview"))
    assert preview.status_code == 200 and preview.json() == {"restorable_credentials": 1}, preview.text
    resp = await admin_http.post(_url(system, "reactivate"))
    assert resp.status_code == 200, resp.text
    assert resp.json()["is_active"] is True
    assert resp.json()["restored_credentials"] == 1
    await db_session.refresh(system)
    assert system.is_active is True

    rows = await _audit_rows(db_session, system)
    assert [r.event_type for r in rows] == ["external_system_deactivated", "external_system_reactivated"]
    for row in rows:
        assert row.user_id == admin.id
        assert row.resource_type == "external_system"
        assert row.details == {
            "system_id": system.id,
            "name": "extsys-gitlab",
            "system_type": "gitlab",
            "credentials": 1,
        }


async def test_repeating_a_change_writes_nothing(admin_http: AsyncClient, db_session: AsyncSession) -> None:
    system = await _system(db_session)

    assert (await admin_http.post(_url(system, "reactivate"))).json()["restored_credentials"] == 0
    assert (await admin_http.post(_url(system, "deactivate"))).status_code == 200
    resp = await admin_http.post(_url(system, "deactivate"))
    assert resp.status_code == 200, resp.text
    assert resp.json()["is_active"] is False

    assert [r.event_type for r in await _audit_rows(db_session, system)] == ["external_system_deactivated"]


async def test_unknown_system_is_not_found(admin_http: AsyncClient) -> None:
    resp = await admin_http.post("/api/v1/admin/external-systems/987654321/deactivate/")
    assert resp.status_code == 404, resp.text


async def test_list_shows_whether_each_system_is_active(admin_http: AsyncClient, db_session: AsyncSession) -> None:
    on = await _system(db_session, "extsys-on")
    off = await _system(db_session, "extsys-off")
    assert (await admin_http.post(_url(off, "deactivate"))).status_code == 200

    resp = await admin_http.get("/api/v1/admin/external-systems/")
    assert resp.status_code == 200, resp.text
    status = {item["id"]: item["is_active"] for item in resp.json()}
    assert status[on.id] is True
    assert status[off.id] is False


async def test_register_and_delete_audit_the_system_without_config(
    admin_http: AsyncClient, admin: User, db_session: AsyncSession
) -> None:
    url = "/api/v1/admin/external-systems/"
    data = {"system_type": "gitlab", "name": "extsys-managed", "config": {"token": "sample-secret"}}
    response = await admin_http.post(url, json=data)
    assert response.status_code == 201, response.text
    system_id = response.json()["id"]
    assert (await admin_http.post(url, json=data)).status_code == 409
    assert (await admin_http.delete(f"{url}{system_id}/")).status_code == 204
    assert (await admin_http.delete(f"{url}{system_id}/")).status_code == 404

    stmt = select(SecurityAuditLog).where(
        SecurityAuditLog.resource_type == "external_system", SecurityAuditLog.resource_id == system_id
    )
    rows = (await db_session.scalars(only_own_audit_rows(stmt).order_by(SecurityAuditLog.id))).all()
    assert [row.event_type for row in rows] == ["external_system_registered", "external_system_deleted"]
    for row in rows:
        assert row.user_id == admin.id
        assert row.details == {"system_id": system_id, "name": "extsys-managed", "system_type": "gitlab"}


async def test_external_system_change_and_audit_roll_back_together(db_session: AsyncSession, admin: User) -> None:
    request = Request({"type": "http", "headers": [(b"user-agent", b"broker-test")]})
    request.state.audit_events = []
    async with db_session.begin_nested() as transaction:
        system = await _broker.register_system(
            db_session, "gitlab", "extsys-rolled-back", {}, actor=admin, request=request
        )
        system_id = system.id
        stmt = select(SecurityAuditLog).where(
            SecurityAuditLog.resource_type == "external_system", SecurityAuditLog.resource_id == system_id
        )
        [audit] = (await db_session.scalars(only_own_audit_rows(stmt))).all()
        assert audit.user_agent == "broker-test"
        assert request.state.audit_events == []
        await transaction.rollback()

    assert await db_session.get(ExternalSystem, system_id) is None
    assert await db_session.scalar(only_own_audit_rows(stmt)) is None


async def test_active_credential_list_excludes_paused_credentials(
    admin_http: AsyncClient, admin: User, db_session: AsyncSession
) -> None:
    agent = await _user(db_session, ServiceAccountFactory, "extsys_agent_list")
    on = await _system(db_session, "extsys-on")
    off = await _system(db_session, "extsys-off")
    visible, _ = await _broker.issue_credential(db_session, on.id, agent.id, scope={}, actor=admin)
    await _broker.issue_credential(db_session, off.id, agent.id, scope={}, actor=admin)
    assert (await admin_http.post(_url(off, "deactivate"))).status_code == 200

    url = "/api/v1/admin/credentials/"
    response = await admin_http.get(url)
    assert response.status_code == 200, response.text
    assert [row["id"] for row in response.json()] == [visible.id]
    response = await admin_http.get(url, params={"system_id": off.id})
    assert response.status_code == 200 and response.json() == [], response.text


# ---------------------------------------------------------------------------
# Who may switch a system
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("action", ["deactivate", "reactivate"])
async def test_non_admin_is_refused_and_nothing_changes(
    broker_app: FastAPI, db_session: AsyncSession, action: str
) -> None:
    user = await _user(db_session, UserFactory, "extsys_member")
    system = await _system(db_session)
    if action == "reactivate":
        system.is_active = False
        await db_session.flush()

    async with _client_for(broker_app, db_session, user) as client:
        resp = await client.post(_url(system, action))
    assert resp.status_code == 403, resp.text

    await db_session.refresh(system)
    assert system.is_active is (action == "deactivate")  # unchanged
    assert await _audit_rows(db_session, system) == []


async def test_anonymous_request_is_refused(broker_app: FastAPI, db_session: AsyncSession) -> None:
    system = await _system(db_session)
    async with _client_for(broker_app, db_session, None) as client:
        resp = await client.post(_url(system, "deactivate"))
    assert resp.status_code == 401, resp.text
    await db_session.refresh(system)
    assert system.is_active is True


async def test_admin_api_key_may_deactivate_but_not_reactivate(
    broker_app: FastAPI, db_session: AsyncSession, admin: User
) -> None:
    system = await _system(db_session)
    async with _client_for(broker_app, db_session, admin, api_key=True) as client:
        resp = await client.post(_url(system, "deactivate"))
        assert resp.status_code == 200, resp.text

        resp = await client.post(_url(system, "reactivate"))
        assert resp.status_code == 403, resp.text
        assert resp.json()["errors"][0]["code"] == "api_key_not_allowed"

    await db_session.refresh(system)
    assert system.is_active is False
    [row] = await _audit_rows(db_session, system)
    assert row.event_type == "external_system_deactivated"
    assert isinstance(row.details["api_key_id"], int)


@pytest.mark.parametrize("action", ["deactivate", "reactivate"])
async def test_project_limited_admin_key_cannot_switch_an_external_system(
    broker_app: FastAPI, db_session: AsyncSession, admin: User, action: str
) -> None:
    project = ProjectFactory.build(key="EXTPROBE")
    system = await _system(db_session)
    system.is_active = action == "deactivate"
    db_session.add(project)
    await db_session.flush()

    async with _client_for(broker_app, db_session, admin, api_key=True, project_key=project.key) as client:
        response = await client.post(_url(system, action))
    assert response.status_code == 403, response.text
    assert response.json()["errors"][0]["code"] == "permission_denied"
    await db_session.refresh(system)
    assert system.is_active is (action == "deactivate")
    assert await _audit_rows(db_session, system) == []


# ---------------------------------------------------------------------------
# Issuing and validating credentials
# ---------------------------------------------------------------------------


async def test_issuing_for_an_inactive_system_is_refused(
    admin_http: AsyncClient, admin: User, db_session: AsyncSession
) -> None:
    agent = await _user(db_session, ServiceAccountFactory, "extsys_agent_issue")
    system = await _system(db_session)
    await _broker.deactivate_system(db_session, system.id, actor=admin)
    await db_session.flush()

    resp = await admin_http.post(
        "/api/v1/admin/credentials/issue/",
        json={"system_id": system.id, "agent_user_id": agent.id, "scope": {"repo": "acme/web"}},
    )
    assert resp.status_code == 409, resp.text
    assert resp.json()["errors"][0]["code"] == "external_system_inactive"

    with pytest.raises(ExternalSystemInactiveError):
        await _broker.issue_credential(db_session, system.id, agent.id, scope={}, actor=admin)
    issued = await db_session.execute(select(IssuedCredential).where(IssuedCredential.system_id == system.id))
    assert issued.scalars().all() == []


async def test_issued_credential_stops_validating_and_comes_back_on_reactivation(
    db_session: AsyncSession, admin: User
) -> None:
    agent = await _user(db_session, ServiceAccountFactory, "extsys_agent_validate")
    system = await _system(db_session)
    other = await _system(db_session, "extsys-other")
    cred, token = await _broker.issue_credential(
        db_session, system.id, agent.id, scope={"repo": "acme/web"}, actor=admin
    )
    _, other_token = await _broker.issue_credential(db_session, other.id, agent.id, scope={}, actor=admin)
    assert (await _broker.validate_credential(db_session, token)) == cred

    await _broker.deactivate_system(db_session, system.id, actor=admin)
    await db_session.flush()
    assert await _broker.validate_credential(db_session, token) is None
    # Another system's credentials are untouched, and the credential itself is not revoked.
    assert await _broker.validate_credential(db_session, other_token) is not None
    await db_session.refresh(cred)
    assert cred.revoked_at is None

    await _broker.reactivate_system(db_session, system.id, actor=admin)
    await db_session.flush()
    assert (await _broker.validate_credential(db_session, token)) == cred


async def test_reactivation_does_not_restore_a_revoked_credential(db_session: AsyncSession, admin: User) -> None:
    agent = await _user(db_session, ServiceAccountFactory, "extsys_agent_revoked")
    system = await _system(db_session)
    cred, token = await _broker.issue_credential(db_session, system.id, agent.id, scope={}, actor=admin)

    await _broker.deactivate_system(db_session, system.id, actor=admin)
    await _broker.revoke_credential(db_session, cred.id, actor=admin)
    await _broker.reactivate_system(db_session, system.id, actor=admin)
    await db_session.flush()

    assert await _broker.validate_credential(db_session, token) is None


async def test_reactivated_system_issues_credentials_again(db_session: AsyncSession, admin: User) -> None:
    agent = await _user(db_session, ServiceAccountFactory, "extsys_agent_again")
    system = await _system(db_session)
    await _broker.deactivate_system(db_session, system.id, actor=admin)
    await _broker.reactivate_system(db_session, system.id, actor=admin)

    cred, token = await _broker.issue_credential(db_session, system.id, agent.id, scope={}, actor=admin)
    assert (await _broker.validate_credential(db_session, token)) == cred


async def test_reactivation_does_not_restore_an_expired_credential(db_session: AsyncSession, admin: User) -> None:
    agent = await _user(db_session, ServiceAccountFactory, "extsys_agent_expired")
    system = await _system(db_session)
    cred, token = await _broker.issue_credential(db_session, system.id, agent.id, scope={}, actor=admin)

    await _broker.deactivate_system(db_session, system.id, actor=admin)
    cred.expires_at = utcnow() - timedelta(minutes=1)
    await _broker.reactivate_system(db_session, system.id, actor=admin)
    await db_session.flush()

    assert await _broker.validate_credential(db_session, token) is None


# ---------------------------------------------------------------------------
# Secrets of a system's configuration
# ---------------------------------------------------------------------------

_SECRET_CONFIG = {
    "url": "https://git.example",
    "api_token": "sample-token-value",
    "app": {"client_id": "acme-app", "client_secret": "sample-client-secret"},
    "PrivateKey": {"pem": "sample-pem"},
}
_MASKED_CONFIG = {
    "url": "https://git.example",
    "api_token": SECRET_MASK,
    "app": {"client_id": "acme-app", "client_secret": SECRET_MASK},
    "PrivateKey": SECRET_MASK,
}


async def test_secret_config_values_are_masked_in_responses_and_sealed_at_rest(
    admin_http: AsyncClient, db_session: AsyncSession
) -> None:
    url = "/api/v1/admin/external-systems/"
    data = {"system_type": "gitlab", "name": "extsys-secret", "config": _SECRET_CONFIG}
    created = await admin_http.post(url, json=data)
    assert created.status_code == 201, created.text
    assert created.json()["config"] == _MASKED_CONFIG
    listed = await admin_http.get(url)
    [item] = [row for row in listed.json() if row["name"] == "extsys-secret"]
    assert item["config"] == _MASKED_CONFIG
    for response in (created, listed):
        for secret in ("sample-token-value", "sample-client-secret", "sample-pem"):
            assert secret not in response.text

    system = await db_session.get(ExternalSystem, created.json()["id"])
    assert system is not None
    raw = await db_session.scalar(
        text("SELECT config::text || coalesce(config_secrets_encrypted, '') FROM external_systems WHERE id = :i"),
        {"i": system.id},
    )
    assert "sample-token-value" not in raw and "sample-client-secret" not in raw
    assert system.config_secrets_encrypted is not None
    assert CredentialBrokerService.system_config(system) == _SECRET_CONFIG


async def test_config_without_secret_keys_is_stored_as_given(db_session: AsyncSession, admin: User) -> None:
    config = {"url": "https://git.example", "group": "acme"}
    system = await _broker.register_system(db_session, "gitlab", "extsys-plain", config, actor=admin)
    assert system.config == config
    assert system.config_secrets_encrypted is None
    assert CredentialBrokerService.system_config(system) == config


# ---------------------------------------------------------------------------
# History outlives the system
# ---------------------------------------------------------------------------


async def test_deleting_a_system_keeps_its_credential_history(
    admin_http: AsyncClient, admin: User, db_session: AsyncSession
) -> None:
    agent = await _user(db_session, ServiceAccountFactory, "extsys_agent_history")
    system = await _system(db_session, "extsys-gone")
    cred, _ = await _broker.issue_credential(db_session, system.id, agent.id, scope={}, actor=admin)
    await _broker.revoke_credential(db_session, cred.id, actor=admin)
    await db_session.flush()

    assert (await admin_http.delete(f"/api/v1/admin/external-systems/{system.id}/")).status_code == 204

    rows = (
        await db_session.scalars(
            select(CredentialAuditLog)
            .where(CredentialAuditLog.agent_user_id == agent.id)
            .order_by(CredentialAuditLog.id)
            .execution_options(populate_existing=True)
        )
    ).all()
    assert [(r.action, r.system_id, r.system_name, r.credential_id) for r in rows] == [
        ("issued", None, "extsys-gone", None),
        ("revoked", None, "extsys-gone", None),
    ]
    page = await admin_http.get("/api/v1/admin/credentials/audit-log/", params={"agent_user_id": agent.id})
    assert page.status_code == 200, page.text
    assert [(i["system_id"], i["system_name"]) for i in page.json()["items"]] == [(None, "extsys-gone")] * 2


# ---------------------------------------------------------------------------
# Issue and revoke are audited with the actor
# ---------------------------------------------------------------------------


async def _credential_audit(db: AsyncSession, cred_id: int) -> list[SecurityAuditLog]:
    stmt = select(SecurityAuditLog).where(
        SecurityAuditLog.resource_type == "issued_credential", SecurityAuditLog.resource_id == cred_id
    )
    return list((await db.scalars(only_own_audit_rows(stmt).order_by(SecurityAuditLog.id))).all())


async def test_issue_and_revoke_write_security_audit_rows_with_the_actor_and_key(
    broker_app: FastAPI, admin_http: AsyncClient, admin: User, db_session: AsyncSession
) -> None:
    agent = await _user(db_session, ServiceAccountFactory, "extsys_agent_actor")
    system = await _system(db_session, "extsys-actor")
    issued = await admin_http.post(
        "/api/v1/admin/credentials/issue/",
        json={"system_id": system.id, "agent_user_id": agent.id, "scope": {"repo": "acme/web"}, "ttl_minutes": 30},
    )
    assert issued.status_code == 201, issued.text
    cred_id = issued.json()["credential"]["id"]

    async with _client_for(broker_app, db_session, admin, api_key=True) as key_client:
        revoked = await key_client.post(f"/api/v1/admin/credentials/{cred_id}/revoke/")
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["revoked_at"] is not None

    issue_row, revoke_row = await _credential_audit(db_session, cred_id)
    base = {"credential_id": cred_id, "system_id": system.id, "system_name": "extsys-actor", "agent_user_id": agent.id}
    assert issue_row.event_type == AuditEvent.CREDENTIAL_ISSUED
    assert issue_row.user_id == admin.id
    assert issue_row.details == {
        **base,
        "ttl_minutes": 30,
        "expires_at": issue_row.details["expires_at"],
    }
    assert issued.json()["raw_token"] not in str(issue_row.details)
    assert revoke_row.event_type == AuditEvent.CREDENTIAL_REVOKED
    assert revoke_row.user_id == admin.id
    assert revoke_row.details == {**base, "api_key_id": revoke_row.details["api_key_id"]}
    assert isinstance(revoke_row.details["api_key_id"], int)


async def test_second_revoke_keeps_the_first_time_and_writes_nothing(
    admin_http: AsyncClient, admin: User, db_session: AsyncSession
) -> None:
    agent = await _user(db_session, ServiceAccountFactory, "extsys_agent_twice")
    system = await _system(db_session, "extsys-twice")
    cred, _ = await _broker.issue_credential(db_session, system.id, agent.id, scope={}, actor=admin)
    await db_session.flush()

    first = await admin_http.post(f"/api/v1/admin/credentials/{cred.id}/revoke/")
    second = await admin_http.post(f"/api/v1/admin/credentials/{cred.id}/revoke/")
    assert first.status_code == 200 and second.status_code == 200, second.text
    assert second.json()["revoked_at"] == first.json()["revoked_at"]

    assert [r.event_type for r in await _credential_audit(db_session, cred.id)] == [
        "credential_issued",
        "credential_revoked",
    ]
    actions = await db_session.scalars(
        select(CredentialAuditLog.action)
        .where(CredentialAuditLog.credential_id == cred.id)
        .order_by(CredentialAuditLog.id)
    )
    assert actions.all() == ["issued", "revoked"]
    assert (await admin_http.post("/api/v1/admin/credentials/987654321/revoke/")).status_code == 404


# ---------------------------------------------------------------------------
# Validation of issue requests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ttl", [0, -5, CREDENTIAL_TTL_MAX_MINUTES + 1, 5_000_000, 10**12])
async def test_ttl_out_of_bounds_is_refused(
    admin_http: AsyncClient, admin: User, db_session: AsyncSession, ttl: int
) -> None:
    agent = await _user(db_session, ServiceAccountFactory, "extsys_agent_ttl")
    system = await _system(db_session, "extsys-ttl")
    response = await admin_http.post(
        "/api/v1/admin/credentials/issue/",
        json={"system_id": system.id, "agent_user_id": agent.id, "scope": {}, "ttl_minutes": ttl},
    )
    assert response.status_code == 422, response.text
    with pytest.raises(ValidationError):
        await _broker.issue_credential(db_session, system.id, agent.id, scope={}, ttl_minutes=ttl, actor=admin)


async def test_ttl_bounds_themselves_are_accepted(admin: User, db_session: AsyncSession) -> None:
    agent = await _user(db_session, ServiceAccountFactory, "extsys_agent_ttl_ok")
    system = await _system(db_session, "extsys-ttl-ok")
    for ttl in (1, CREDENTIAL_TTL_MAX_MINUTES):
        cred, _ = await _broker.issue_credential(
            db_session, system.id, agent.id, scope={}, ttl_minutes=ttl, actor=admin
        )
        assert timedelta(minutes=ttl - 1) < cred.expires_at - utcnow() <= timedelta(minutes=ttl)


async def test_missing_agent_user_is_not_found(admin_http: AsyncClient, db_session: AsyncSession) -> None:
    system = await _system(db_session, "extsys-nouser")
    response = await admin_http.post(
        "/api/v1/admin/credentials/issue/",
        json={"system_id": system.id, "agent_user_id": 987654321, "scope": {}},
    )
    assert response.status_code == 404, response.text
    assert response.json()["errors"][0]["code"] == "not_found"


@pytest.mark.parametrize(
    ("factory", "status"),
    [
        (UserFactory, "active"),
        (AdminUserFactory, "active"),
        (ServiceAccountFactory, "locked"),
        (ServiceAccountFactory, "deactivated"),
    ],
)
async def test_credential_only_goes_to_an_active_agent_account(
    admin_http: AsyncClient, db_session: AsyncSession, factory: Any, status: str
) -> None:
    user = factory.build(login="extsys_not_agent", status=status)
    db_session.add(user)
    await db_session.flush()
    system = await _system(db_session, "extsys-notagent")
    response = await admin_http.post(
        "/api/v1/admin/credentials/issue/",
        json={"system_id": system.id, "agent_user_id": user.id, "scope": {}},
    )
    assert response.status_code == 422, response.text
    assert response.json()["errors"][0]["code"] == "credential_agent_invalid"
    issued = await db_session.scalars(select(IssuedCredential).where(IssuedCredential.agent_user_id == user.id))
    assert issued.all() == []


async def test_credential_of_a_deactivated_agent_does_not_validate(admin: User, db_session: AsyncSession) -> None:
    agent = await _user(db_session, ServiceAccountFactory, "extsys_agent_gone")
    system = await _system(db_session, "extsys-agent-gone")
    cred, token = await _broker.issue_credential(db_session, system.id, agent.id, scope={}, actor=admin)
    assert await _broker.validate_credential(db_session, token) == cred

    agent.status = "deactivated"
    await db_session.flush()
    assert await _broker.validate_credential(db_session, token) is None
    assert cred not in await _broker.list_active_credentials(db_session, system_id=system.id)


async def test_token_hash_is_unique(admin: User, db_session: AsyncSession) -> None:
    agent = await _user(db_session, ServiceAccountFactory, "extsys_agent_hash")
    system = await _system(db_session, "extsys-hash")
    cred, _ = await _broker.issue_credential(db_session, system.id, agent.id, scope={}, actor=admin)
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                IssuedCredential(
                    system_id=system.id,
                    agent_user_id=agent.id,
                    scope={},
                    token_hash=cred.token_hash,
                    expires_at=cred.expires_at,
                )
            )
            await db_session.flush()


# ---------------------------------------------------------------------------
# Audit log pages
# ---------------------------------------------------------------------------


async def test_audit_log_is_paged_newest_first(admin_http: AsyncClient, admin: User, db_session: AsyncSession) -> None:
    agent = await _user(db_session, ServiceAccountFactory, "extsys_agent_pages")
    system = await _system(db_session, "extsys-pages")
    creds = [
        (await _broker.issue_credential(db_session, system.id, agent.id, scope={}, actor=admin))[0] for _ in range(3)
    ]
    await db_session.flush()

    url = "/api/v1/admin/credentials/audit-log/"
    first = await admin_http.get(url, params={"system_id": system.id, "limit": 2})
    assert first.status_code == 200, first.text
    body = first.json()
    assert (body["total_count"], body["offset"], body["limit"]) == (3, 0, 2)
    assert [i["credential_id"] for i in body["items"]] == [creds[2].id, creds[1].id]
    second = (await admin_http.get(url, params={"system_id": system.id, "limit": 2, "offset": 2})).json()
    assert [i["credential_id"] for i in second["items"]] == [creds[0].id]
    assert (await admin_http.get(url, params={"limit": MAX_PAGE_LIMIT + 1})).status_code == 422
