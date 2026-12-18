"""The credential broker's hardening: secrets apart from settings, kept history, audited issue and revoke.

- a system's secrets are sent apart from its settings, sealed at rest, and
  shown only by name; settings or a scope holding a secret are refused with
  422 ``secret_in_config``, and the mask is never a value;
- deleting a system or an agent keeps the credential history, and the kill
  switch's revocations write it too;
- issuing and revoking write security audit rows with the actor and the
  key's principal; a second revoke changes nothing;
- credentials go only to active agent accounts whose person is active, for 1
  to 1440 minutes, and stop validating when either is no longer active; the
  audit log is paged.

The credential broker router is not mounted in the product app; the package's
conftest mounts it on an app of its own.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import CREDENTIAL_TTL_MAX_MINUTES, MAX_PAGE_LIMIT
from specivo.core.exceptions import AppError, ValidationError
from specivo.core.utils import utcnow
from specivo.models.credential import CredentialAuditLog, ExternalSystem, IssuedCredential
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.credential_broker_service import CredentialBrokerService
from specivo.services.external_system_config import SECRET_MASK
from specivo.services.kill_switch_service import KillSwitchService
from specivo.services.security_audit_service import AuditEvent
from specivo.testing.conftest_base import only_own_audit_rows
from tests.factories.user import AdminUserFactory, ServiceAccountFactory, UserFactory
from tests.integration.credential_broker.conftest import broker as _broker
from tests.integration.credential_broker.conftest import client_for as _client_for
from tests.integration.credential_broker.conftest import make_system as _system
from tests.integration.credential_broker.conftest import make_user as _user

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_SYSTEMS = "/api/v1/admin/external-systems/"
_ISSUE = "/api/v1/admin/credentials/issue/"


# ---------------------------------------------------------------------------
# Secrets apart from settings
# ---------------------------------------------------------------------------


async def test_secrets_are_sealed_and_shown_only_by_name(admin_http: AsyncClient, db_session: AsyncSession) -> None:
    data = {
        "system_type": "gitlab",
        "name": "extsys-secret",
        "config": {"url": "https://git.example", "app": {"client_id": "acme-app"}},
        "secrets": {"api_token": "sample-token-value", "client_secret": "sample-client-secret"},
    }
    created = await admin_http.post(_SYSTEMS, json=data)
    assert created.status_code == 201, created.text
    assert created.json()["config"] == data["config"]
    assert created.json()["secret_names"] == ["api_token", "client_secret"]
    listed = await admin_http.get(_SYSTEMS)
    [item] = [row for row in listed.json() if row["name"] == "extsys-secret"]
    assert item["secret_names"] == ["api_token", "client_secret"]
    for response in (created, listed):
        assert "sample-token-value" not in response.text and "sample-client-secret" not in response.text

    system = await db_session.get(ExternalSystem, created.json()["id"])
    assert system is not None
    raw = await db_session.scalar(
        text("SELECT config::text || coalesce(config_secrets_encrypted, '') FROM external_systems WHERE id = :i"),
        {"i": system.id},
    )
    assert "sample-token-value" not in raw and "sample-client-secret" not in raw
    assert CredentialBrokerService.system_config(system) == {**data["config"], **data["secrets"]}


async def test_settings_without_secrets_need_no_sealing(db_session: AsyncSession, admin: User) -> None:
    config = {"url": "https://git.example", "group": "acme", "hosts": ["a.example", "b.example"]}
    system = await _broker.register_system(db_session, "gitlab", "extsys-plain", config, actor=admin)
    assert (system.config, system.config_secrets_encrypted, system.secret_names) == (config, None, [])
    assert CredentialBrokerService.system_config(system) == config


@pytest.mark.parametrize(
    ("config", "path"),
    [
        ({"webhooks": [{"url": "https://a.example", "secret": "s1"}]}, "config.webhooks"),
        ({"hooks": [{"url": "https://a.example", "secret": "s1"}]}, "config.hooks[0].secret"),
        ({"bearer": "abc"}, "config.bearer"),
        ({"accessToken": "abc"}, "config.accessToken"),
        ({"db": {"dsn": "postgres://u:PASS@h/db"}}, "config.db.dsn"),
        ({"db": {"url": "postgres://u:PASS@h/db"}}, "config.db.url"),
        ({"url": "https://u:p@host.example"}, "config.url"),
        ({"url": "https://host.example/x?access_token=abc"}, "config.url"),
        ({"notify": "https://hooks.slack.com/services/T0/B0/xyz"}, "config.notify"),
        ({"db": "Server=h;Database=d;User Id=u;Password=p;"}, "config.db"),
        ({"cert_pem": "x"}, "config.cert_pem"),
        ({"ca": "-----BEGIN PRIVATE KEY-----\nabc"}, "config.ca"),
        ({"headers": ["Accept: json", "Authorization: x"]}, "config.headers[1]"),
    ],
)
async def test_a_secret_in_config_is_refused_with_its_path_and_never_echoed(
    admin_http: AsyncClient, db_session: AsyncSession, config: dict, path: str
) -> None:
    data = {"system_type": "gitlab", "name": "extsys-leak", "config": config}
    response = await admin_http.post(_SYSTEMS, json=data)
    assert response.status_code == 422, response.text
    [error] = response.json()["errors"]
    assert (error["code"], error["field"]) == ("secret_in_config", path)
    assert "move it to secrets" in error["message"]
    for leaked in ("PASS", "abc", "xyz", "s1", "Password=p"):
        assert leaked not in response.text
    assert await db_session.scalar(select(ExternalSystem).where(ExternalSystem.name == "extsys-leak")) is None


@pytest.mark.parametrize(
    "secrets",
    [{"token": SECRET_MASK}, {"token": ""}, {"token": 7}, {"bad name": "x"}, {"url": "x"}],
)
async def test_masked_empty_or_misnamed_secrets_are_refused(admin_http: AsyncClient, secrets: dict[str, Any]) -> None:
    data = {"system_type": "gitlab", "name": "extsys-bad", "config": {"url": "https://git.example"}, "secrets": secrets}
    response = await admin_http.post(_SYSTEMS, json=data)
    assert response.status_code == 422, response.text
    assert response.json()["errors"][0]["field"] == "secrets"


async def test_a_secret_value_in_a_scope_is_refused(
    admin: User, admin_http: AsyncClient, db_session: AsyncSession
) -> None:
    agent = await _user(db_session, ServiceAccountFactory, "extsys_agent_scope")
    system = await _system(db_session, "extsys-scope")
    scope = {"repo": "acme/web", "headers": ["Accept: json", "Authorization: Bearer sample-bearer-value"]}
    body = {"system_id": system.id, "agent_user_id": agent.id, "scope": scope}
    response = await admin_http.post(_ISSUE, json=body)
    assert response.status_code == 422, response.text
    assert (response.json()["errors"][0]["code"], response.json()["errors"][0]["field"]) == (
        "secret_in_config",
        "scope.headers[1]",
    )
    assert "sample-bearer-value" not in response.text
    with pytest.raises(AppError):
        await _broker.issue_credential(db_session, system.id, agent.id, scope={"u": "https://a:b@h"}, actor=admin)


async def test_a_github_permission_map_is_a_valid_scope(admin_http: AsyncClient, db_session: AsyncSession) -> None:
    # Scopes are checked by value only: these keys name what the credential may reach.
    agent = await _user(db_session, ServiceAccountFactory, "extsys_agent_gh_scope")
    system = await _system(db_session, "extsys-gh-scope")
    scope = {
        "repositories": ["acme/web"],
        "include_private": True,
        "permissions": {
            "contents": "read",
            "secrets": "read",
            "secret_scanning_alerts": "read",
            "gpg_keys": "read",
            "actions": "write",
        },
    }
    body = {"system_id": system.id, "agent_user_id": agent.id, "scope": scope}
    response = await admin_http.post(_ISSUE, json=body)
    assert response.status_code == 201, response.text
    assert response.json()["credential"]["scope"] == scope


async def test_secrets_over_the_caps_are_refused(admin_http: AsyncClient) -> None:
    base = {"system_type": "gitlab", "name": "extsys-caps", "config": {"url": "https://git.example"}}
    too_many = {f"s{n}": "v" for n in range(51)}
    too_long = {"token": "x" * (8 * 1024 + 1)}
    for secrets in (too_many, too_long):
        response = await admin_http.post(_SYSTEMS, json={**base, "secrets": secrets})
        assert response.status_code == 422, response.text
        assert response.json()["errors"][0]["field"] == "secrets"
    response = await admin_http.post(_SYSTEMS, json={**base, "secrets": {"token": "x" * (8 * 1024)}})
    assert response.status_code == 201, response.text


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
    assert [(r.action, r.system_id, r.system_name, r.credential_id, r.agent_login) for r in rows] == [
        ("issued", None, "extsys-gone", None, "extsys_agent_history"),
        ("revoked", None, "extsys-gone", None, "extsys_agent_history"),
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
    # A person's own key: the key and its agent session, and no one acted for.
    principal = {k: revoke_row.details[k] for k in ("api_key_id", "agent_session") if k in revoke_row.details}
    assert revoke_row.details == {**base, **principal}
    assert isinstance(principal["api_key_id"], int)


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


# ---------------------------------------------------------------------------
# The agent's person, the key's principal, the kill switch, a deleted agent
# ---------------------------------------------------------------------------


async def _agent_for(db: AsyncSession, login: str, person: User) -> User:
    agent = ServiceAccountFactory.build(login=login, status="active", works_for_id=person.id)
    db.add(agent)
    await db.flush()
    return agent


@pytest.mark.parametrize("status", ["locked", "deactivated"])
async def test_an_agent_whose_person_is_not_active_gets_no_credential(
    admin_http: AsyncClient, db_session: AsyncSession, status: str
) -> None:
    person = await _user(db_session, UserFactory, "extsys_person_off")
    agent = await _agent_for(db_session, "extsys_agent_person_off", person)
    system = await _system(db_session, "extsys-person-off")
    person.status = status
    await db_session.flush()

    response = await admin_http.post(_ISSUE, json={"system_id": system.id, "agent_user_id": agent.id, "scope": {}})
    assert response.status_code == 422, response.text
    assert response.json()["errors"][0]["code"] == "credential_agent_invalid"
    assert "person" in response.json()["errors"][0]["message"]


async def test_credential_stops_validating_when_the_agents_person_is_not_active(
    admin: User, db_session: AsyncSession
) -> None:
    person = await _user(db_session, UserFactory, "extsys_person_later")
    agent = await _agent_for(db_session, "extsys_agent_person_later", person)
    system = await _system(db_session, "extsys-person-later")
    cred, token = await _broker.issue_credential(db_session, system.id, agent.id, scope={}, actor=admin)
    assert await _broker.validate_credential(db_session, token) == cred

    person.status = "deactivated"
    await db_session.flush()
    assert await _broker.validate_credential(db_session, token) is None
    assert cred not in await _broker.list_active_credentials(db_session, system_id=system.id)


async def test_a_revoke_through_an_agents_key_says_whom_it_acted_for(
    broker_app: FastAPI, admin: User, db_session: AsyncSession
) -> None:
    admin_agent = ServiceAccountFactory.build(
        login="extsys_admin_agent", status="active", is_admin=True, works_for_id=admin.id
    )
    db_session.add(admin_agent)
    target = await _user(db_session, ServiceAccountFactory, "extsys_agent_principal")
    system = await _system(db_session, "extsys-principal")
    cred, _ = await _broker.issue_credential(db_session, system.id, target.id, scope={}, actor=admin)
    await db_session.flush()

    async with _client_for(broker_app, db_session, admin_agent, api_key=True) as client:
        response = await client.post(f"/api/v1/admin/credentials/{cred.id}/revoke/")
    assert response.status_code == 200, response.text

    stmt = select(SecurityAuditLog).where(
        SecurityAuditLog.event_type == AuditEvent.CREDENTIAL_REVOKED, SecurityAuditLog.resource_id == cred.id
    )
    [row] = (await db_session.scalars(only_own_audit_rows(stmt))).all()
    assert row.user_id == admin_agent.id
    assert row.details["on_behalf_of"] == admin.id
    assert isinstance(row.details["api_key_id"], int)


@pytest.mark.parametrize("level", ["agent", "system", "all"])
async def test_kill_switch_revocations_write_the_credential_history(
    admin: User, db_session: AsyncSession, level: str
) -> None:
    agent = await _user(db_session, ServiceAccountFactory, "extsys_agent_killed")
    system = await _system(db_session, "extsys-killed")
    creds = [(await _broker.issue_credential(db_session, system.id, agent.id, scope={}, actor=admin))[0] for _ in "ab"]
    await _broker.revoke_credential(db_session, creds[0].id, actor=admin)
    await db_session.flush()

    ids = [cred.id for cred in creds]
    kill = KillSwitchService()
    if level == "agent":
        await kill.kill_agent(db_session, agent.id, triggered_by="extsys-test", reason="drill", actor=admin)
    elif level == "system":
        await kill.kill_system(db_session, system.id, triggered_by="extsys-test", reason="drill", actor=admin)
    else:
        await kill.kill_all(db_session, triggered_by="extsys-test", reason="drill", actor=admin)
    # The credentials loaded before the kill are expired, so their next read loads the revoke.
    assert all(inspect(cred).expired for cred in creds)
    await db_session.refresh(creds[1])
    assert creds[1].revoked_at is not None

    rows = (
        await db_session.scalars(
            select(CredentialAuditLog)
            .where(CredentialAuditLog.action == "revoked", CredentialAuditLog.system_id == system.id)
            .order_by(CredentialAuditLog.id)
        )
    ).all()
    # The credential revoked before keeps its one row; the other gets one from the kill switch.
    assert [(r.credential_id, r.details.get("kill_switch")) for r in rows] == [
        (ids[0], None),
        (ids[1], level),
    ]
    assert rows[1].system_name == "extsys-killed" and rows[1].agent_login == "extsys_agent_killed"
    assert rows[1].details["triggered_by"] == "extsys-test"
    assert rows[1].details["actor_id"] == admin.id


async def test_deleting_an_agent_keeps_its_credential_history(admin: User, db_session: AsyncSession) -> None:
    agent = await _user(db_session, ServiceAccountFactory, "extsys_agent_deleted")
    system = await _system(db_session, "extsys-agent-deleted")
    await _broker.issue_credential(db_session, system.id, agent.id, scope={}, actor=admin)
    await db_session.flush()
    agent_id = agent.id

    await db_session.execute(text("DELETE FROM users WHERE id = :i"), {"i": agent_id})
    rows = (
        await db_session.scalars(
            select(CredentialAuditLog)
            .where(CredentialAuditLog.system_id == system.id)
            .execution_options(populate_existing=True)
        )
    ).all()
    assert [(r.agent_user_id, r.agent_login, r.credential_id) for r in rows] == [(None, "extsys_agent_deleted", None)]
