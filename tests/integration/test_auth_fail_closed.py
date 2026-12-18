"""Authentication and authorisation fail closed when something unexpected breaks.

Each test makes a dependency of a guarded step raise an error it does not
normally raise (``RuntimeError``, through monkeypatch of the dependency, never
of the handler) and checks the answer the caller sees: no tokens, no access,
no kill without a valid credential. An error nobody expected now fails the
request: the test transport re-raises it, a server answers 500.

The audit writes after a decision are best effort on purpose: a failure is
logged (one WARNING, with ids and the error's class, never its text) and the
decision stands, a refusal as much as a success.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient, Response
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from specivo.core.config import get_settings
from specivo.models.user import User
from tests.factories.user import TEST_PASSWORD, ServiceAccountFactory, UserFactory

pytestmark = pytest.mark.integration

SECRET = "s3cret-Typed-Into-Login-4b7e"
AUDIT_LOGGER = "specivo.services.audit_best_effort"


async def _user(db: AsyncSession, **kwargs) -> User:
    user = UserFactory.build(**kwargs)
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def _refused(call: Awaitable[Response]) -> None:
    """The request is not served: the unexpected error fails it instead of letting it through."""
    try:
        response = await call
    except RuntimeError:
        return
    assert response.status_code >= 500, response.text


def _audit_failures(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == AUDIT_LOGGER and "security_audit.write_failed" in r.getMessage()]


def _assert_absent(caplog: pytest.LogCaptureFixture, *secrets: str) -> None:
    for record in caplog.records:
        text = record.getMessage() + (record.exc_text or "")
        for secret in secrets:
            assert secret not in text


def _boom(*_args, **_kwargs):
    raise RuntimeError(f"audit store rejected the row for {SECRET}")


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------


class TestLogin:
    async def test_failed_login_stays_refused_when_its_audit_write_fails(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch, caplog
    ):
        from specivo.services.security_audit_service import SecurityAuditService

        await _user(db_session, login="fc_login_refused")
        monkeypatch.setattr(SecurityAuditService, "log_login_failure", AsyncMock(side_effect=_boom))

        with caplog.at_level(logging.DEBUG):
            resp = await client.post("/api/v1/auth/login/", json={"login": "fc_login_refused", "password": SECRET})

        assert resp.status_code == 401
        assert "access_token" not in resp.text
        records = _audit_failures(caplog)
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING
        assert "action=login_failure" in records[0].getMessage()
        _assert_absent(caplog, SECRET)

    async def test_login_success_audit_failure_is_logged_and_the_login_stands(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch, caplog
    ):
        from specivo.services.security_audit_service import SecurityAuditService

        user = await _user(db_session, login="fc_login_ok")
        monkeypatch.setattr(SecurityAuditService, "log_login_success", AsyncMock(side_effect=_boom))

        with caplog.at_level(logging.WARNING, logger=AUDIT_LOGGER):
            resp = await client.post("/api/v1/auth/login/", json={"login": "fc_login_ok", "password": TEST_PASSWORD})

        assert resp.status_code == 200
        records = _audit_failures(caplog)
        assert len(records) == 1
        assert f"user_id={user.id}" in records[0].getMessage()
        _assert_absent(caplog, SECRET, TEST_PASSWORD, resp.json()["access_token"])

    async def test_an_error_while_picking_the_avatar_colour_refuses_the_login(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        from specivo.services.settings_service import SettingsService

        await _user(db_session, login="fc_avatar", preferences={})
        monkeypatch.setattr(SettingsService, "get_avatar_palette", AsyncMock(side_effect=RuntimeError("db gone")))

        await _refused(client.post("/api/v1/auth/login/", json={"login": "fc_avatar", "password": TEST_PASSWORD}))

    async def test_a_hasher_error_refuses_the_login_and_logs_no_password(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch, caplog
    ):
        from specivo.services.password_hashers import get_password_hasher_registry

        user = await _user(db_session, login="fc_hasher")
        preferred = get_password_hasher_registry().preferred
        check = preferred.verify

        def broken(password: str, encoded: str) -> bool:
            if encoded == user.password_hash:
                raise RuntimeError(f"cannot check {password}")
            return check(password, encoded)

        monkeypatch.setattr(preferred, "verify", broken)
        with caplog.at_level(logging.DEBUG):
            resp = await client.post("/api/v1/auth/login/", json={"login": "fc_hasher", "password": TEST_PASSWORD})

        assert resp.status_code == 401
        errors = [r for r in caplog.records if "raised while verifying user" in r.getMessage()]
        assert len(errors) == 1
        assert errors[0].levelno == logging.ERROR
        _assert_absent(caplog, TEST_PASSWORD)


# ---------------------------------------------------------------------------
# Rate limiter: fail-open on a Redis outage only
# ---------------------------------------------------------------------------


class TestRateLimiter:
    async def test_an_unexpected_limiter_error_does_not_let_the_login_through(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        import specivo.core.redis as redis_module

        monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)
        await _user(db_session, login="fc_rl_bug")
        monkeypatch.setattr(redis_module, "get_redis", AsyncMock(side_effect=RuntimeError("bug")))

        await _refused(client.post("/api/v1/auth/login/", json={"login": "fc_rl_bug", "password": TEST_PASSWORD}))

    async def test_a_redis_outage_lets_the_request_through_by_design(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        import specivo.core.redis as redis_module

        monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)
        await _user(db_session, login="fc_rl_outage")
        monkeypatch.setattr(redis_module, "get_redis", AsyncMock(side_effect=RedisConnectionError("down")))

        resp = await client.post("/api/v1/auth/login/", json={"login": "fc_rl_outage", "password": TEST_PASSWORD})
        assert resp.status_code == 200


# ---------------------------------------------------------------------------
# Access tokens and silent refresh
# ---------------------------------------------------------------------------

_PROBE = "/api/v1/auth/sessions/"


class TestAccessToken:
    async def test_redis_outage_denies_the_token(self, auth_client: AsyncClient, monkeypatch):
        import specivo.core.redis as redis_module

        monkeypatch.setattr(get_settings(), "rate_limit_enabled", False)
        monkeypatch.setattr(redis_module, "get_redis", AsyncMock(side_effect=RedisConnectionError("down")))

        resp = await auth_client.get(_PROBE)
        assert resp.status_code == 401
        assert resp.json()["errors"][0]["code"] == "auth_token_revoked"

    async def test_an_unexpected_revocation_check_error_denies_the_token(self, auth_client: AsyncClient, monkeypatch):
        import specivo.core.redis as redis_module

        monkeypatch.setattr(get_settings(), "rate_limit_enabled", False)
        monkeypatch.setattr(redis_module, "get_redis", AsyncMock(side_effect=RuntimeError("bug")))

        await _refused(auth_client.get(_PROBE))

    async def test_a_refused_refresh_reads_as_not_signed_in(self, client: AsyncClient):
        resp = await client.get(_PROBE, cookies={"refresh_token": "not-a-real-refresh-token"})
        assert resp.status_code == 401

    async def test_an_unexpected_refresh_error_is_not_read_as_signed_out(self, client: AsyncClient, monkeypatch):
        from specivo.services.auth_service import AuthService

        monkeypatch.setattr(AuthService, "refresh", AsyncMock(side_effect=RuntimeError("db gone")))

        await _refused(client.get(_PROBE, cookies={"refresh_token": "any-refresh-token"}))

    async def test_web_page_with_a_refused_refresh_goes_to_login(self, client: AsyncClient):
        resp = await client.get("/my/password/", cookies={"refresh_token": "not-a-real-refresh-token"})
        assert resp.status_code in (302, 303)
        assert "/login" in resp.headers["location"]

    async def test_web_page_with_an_unexpected_auth_error_is_not_served(self, client: AsyncClient, monkeypatch):
        from specivo.services.auth_service import AuthService

        monkeypatch.setattr(AuthService, "refresh", AsyncMock(side_effect=RuntimeError("db gone")))

        await _refused(client.get("/my/password/", cookies={"refresh_token": "any-refresh-token"}))


# ---------------------------------------------------------------------------
# API keys
# ---------------------------------------------------------------------------


class TestApiKey:
    async def test_session_tracking_failure_is_logged_without_the_key(
        self, agent_client: AsyncClient, monkeypatch, caplog
    ):
        from specivo.services.agent_session_service import AgentSessionService

        raw_key = agent_client.state.raw_key
        monkeypatch.setattr(
            AgentSessionService,
            "get_or_create_session",
            AsyncMock(side_effect=RuntimeError(f"insert failed for {raw_key}")),
        )
        with caplog.at_level(logging.DEBUG, logger="specivo.core.security"):
            resp = await agent_client.get("/api/v1/projects/")

        # The key was already checked; tracking its session is bookkeeping.
        assert resp.status_code == 200
        records = [r for r in caplog.records if "Agent session tracking failed" in r.getMessage()]
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING
        assert "api_key_id=" in records[0].getMessage()
        _assert_absent(caplog, raw_key)

    async def test_a_refused_key_stays_refused_when_its_audit_write_fails(self, client: AsyncClient, monkeypatch):
        from specivo.services import audit_throttle

        monkeypatch.setattr(audit_throttle, "write_per_address", AsyncMock(side_effect=RuntimeError("bug")))

        resp = await client.get(_PROBE, headers={"Authorization": "Bearer spv_" + "x" * 40})
        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Kill switch
# ---------------------------------------------------------------------------


class TestKillSwitch:
    """The actor check of the kill endpoints (``_resolve_kill_actor``), called as FastAPI calls it."""

    @staticmethod
    def _request() -> Request:
        return Request({"type": "http", "method": "POST", "path": "/", "headers": [(b"authorization", b"Bearer x")]})

    async def test_a_refused_credential_answers_unauthorized(self, db_session: AsyncSession, monkeypatch):
        from specivo.api.v1.admin import kill_switch
        from specivo.core.exceptions import AppError

        refused = AppError(code="auth_token_invalid", message="Invalid access token", status_code=401)
        monkeypatch.setattr(kill_switch, "get_current_user", AsyncMock(side_effect=refused))

        with pytest.raises(AppError) as caught:
            await kill_switch._resolve_kill_actor(self._request(), db_session)
        assert (caught.value.code, caught.value.status_code) == ("unauthorized", 401)

    async def test_an_unexpected_auth_error_propagates_and_names_no_actor(self, db_session: AsyncSession, monkeypatch):
        from specivo.api.v1.admin import kill_switch

        monkeypatch.setattr(kill_switch, "get_current_user", AsyncMock(side_effect=RuntimeError("bug")))

        with pytest.raises(RuntimeError):
            await kill_switch._resolve_kill_actor(self._request(), db_session)


# ---------------------------------------------------------------------------
# Administrator changes to accounts
# ---------------------------------------------------------------------------


class TestAdminUserAudit:
    async def test_lock_stands_when_its_audit_write_fails(
        self, admin_client: AsyncClient, db_session: AsyncSession, monkeypatch, caplog
    ):
        from specivo.api.v1.admin import users as admin_users

        target = await _user(db_session, login="fc_lock_target")
        monkeypatch.setattr(admin_users._audit, "log_event", AsyncMock(side_effect=_boom))

        with caplog.at_level(logging.WARNING, logger=AUDIT_LOGGER):
            resp = await admin_client.post(f"/api/v1/admin/users/{target.id}/lock/")

        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "locked"
        records = _audit_failures(caplog)
        assert len(records) == 1
        assert "action=user_locked" in records[0].getMessage()
        assert f"target_user_id={target.id}" in records[0].getMessage()
        _assert_absent(caplog, SECRET)

    async def test_new_key_is_never_logged_when_its_audit_write_fails(
        self, admin_client: AsyncClient, db_session: AsyncSession, monkeypatch, caplog
    ):
        from specivo.api.v1.admin import users as admin_users

        agent = ServiceAccountFactory.build(login="fc_key_target")
        db_session.add(agent)
        await db_session.commit()
        monkeypatch.setattr(admin_users._audit, "log_event", AsyncMock(side_effect=_boom))

        with caplog.at_level(logging.DEBUG):
            resp = await admin_client.post(f"/api/v1/admin/users/{agent.id}/api-keys/", json={"name": "fc"})

        assert resp.status_code == 201, resp.text
        raw_key = resp.json()["raw_key"]
        assert len(_audit_failures(caplog)) == 1
        _assert_absent(caplog, raw_key, SECRET)
