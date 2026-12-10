"""An external system of the credential broker can be switched off and on again.

- an administrator deactivates and reactivates a system over the admin API,
  and each change is written to the security audit log with actor and system;
- other users are refused, and an admin API key may switch a system off but
  not on again (that re-enables credentials);
- no credential is issued for an inactive system;
- credentials issued earlier do not validate while their system is off, and
  validate again after reactivation unless they expired or were revoked;
- the system list shows whether each system is active.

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
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from specivo.api.v1.admin.credentials import router as credentials_router
from specivo.core.database import get_db
from specivo.core.utils import utcnow
from specivo.models.credential import ExternalSystem, IssuedCredential
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.api_key_service import ApiKeyService
from specivo.services.credential_broker_service import CredentialBrokerService, ExternalSystemInactiveError
from specivo.services.security_audit_service import AuditEvent
from specivo.testing.conftest_base import _create_test_app, _make_test_get_db, only_own_audit_rows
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
    system = await _broker.register_system(db, system_type="gitlab", name=name, config={"url": "https://git.example"})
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
    app: FastAPI, db: AsyncSession, user: User | None, *, api_key: bool = False
) -> AsyncIterator[AsyncClient]:
    """A client for *user*: signed in with a session (JWT), or with an API key, or anonymous."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        if user is not None and api_key:
            _, raw = await ApiKeyService().create_key(db, user_id=user.id, name="extsys-automation")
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
    await _broker.issue_credential(db_session, system.id, agent.id, scope={})
    await db_session.flush()

    resp = await admin_http.post(_url(system, "deactivate"))
    assert resp.status_code == 200, resp.text
    assert resp.json()["is_active"] is False
    assert "updated_at" in resp.json()
    await db_session.refresh(system)
    assert system.is_active is False

    resp = await admin_http.post(_url(system, "reactivate"))
    assert resp.status_code == 200, resp.text
    assert resp.json()["is_active"] is True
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

    assert (await admin_http.post(_url(system, "reactivate"))).json()["is_active"] is True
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
        await _broker.issue_credential(db_session, system.id, agent.id, scope={})
    issued = await db_session.execute(select(IssuedCredential).where(IssuedCredential.system_id == system.id))
    assert issued.scalars().all() == []


async def test_issued_credential_stops_validating_and_comes_back_on_reactivation(
    db_session: AsyncSession, admin: User
) -> None:
    agent = await _user(db_session, ServiceAccountFactory, "extsys_agent_validate")
    system = await _system(db_session)
    other = await _system(db_session, "extsys-other")
    cred, token = await _broker.issue_credential(db_session, system.id, agent.id, scope={"repo": "acme/web"})
    _, other_token = await _broker.issue_credential(db_session, other.id, agent.id, scope={})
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
    cred, token = await _broker.issue_credential(db_session, system.id, agent.id, scope={})

    await _broker.deactivate_system(db_session, system.id, actor=admin)
    await _broker.revoke_credential(db_session, cred.id, actor_user_id=admin.id)
    await _broker.reactivate_system(db_session, system.id, actor=admin)
    await db_session.flush()

    assert await _broker.validate_credential(db_session, token) is None


async def test_reactivated_system_issues_credentials_again(db_session: AsyncSession, admin: User) -> None:
    agent = await _user(db_session, ServiceAccountFactory, "extsys_agent_again")
    system = await _system(db_session)
    await _broker.deactivate_system(db_session, system.id, actor=admin)
    await _broker.reactivate_system(db_session, system.id, actor=admin)

    cred, token = await _broker.issue_credential(db_session, system.id, agent.id, scope={})
    assert (await _broker.validate_credential(db_session, token)) == cred


async def test_reactivation_does_not_restore_an_expired_credential(db_session: AsyncSession, admin: User) -> None:
    agent = await _user(db_session, ServiceAccountFactory, "extsys_agent_expired")
    system = await _system(db_session)
    cred, token = await _broker.issue_credential(db_session, system.id, agent.id, scope={})

    await _broker.deactivate_system(db_session, system.id, actor=admin)
    cred.expires_at = utcnow() - timedelta(minutes=1)
    await _broker.reactivate_system(db_session, system.id, actor=admin)
    await db_session.flush()

    assert await _broker.validate_credential(db_session, token) is None
