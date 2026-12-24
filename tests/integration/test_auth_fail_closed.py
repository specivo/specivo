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
    return [
        r
        for r in caplog.records
        if r.name == AUDIT_LOGGER and r.levelno >= logging.WARNING and "security_audit.write_failed" in r.getMessage()
    ]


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


class TestAuditWriteFailsInTheDatabase:
    """The audit insert fails in PostgreSQL itself, not in a mock: the savepoint keeps the request's transaction."""

    @pytest.fixture
    def failing_insert(self, monkeypatch):
        from sqlalchemy import text

        from specivo.services.security_audit_service import SecurityAuditService

        async def divide_by_zero(session: AsyncSession, *, savepoint: bool = False, **_fields):
            await session.execute(text("SELECT 1/0"))

        monkeypatch.setattr(SecurityAuditService, "_persist", staticmethod(divide_by_zero))

    async def test_sign_in_succeeds_and_its_refresh_row_is_committed(
        self, client: AsyncClient, db_session: AsyncSession, failing_insert, caplog
    ):
        from sqlalchemy import select

        from specivo.models.auth import RefreshToken

        user = await _user(db_session, login="fc_db_audit_login")
        with caplog.at_level(logging.WARNING, logger=AUDIT_LOGGER):
            resp = await client.post(
                "/api/v1/auth/login/", json={"login": "fc_db_audit_login", "password": TEST_PASSWORD}
            )
        assert resp.status_code == 200, resp.text
        assert len(_audit_failures(caplog)) == 1
        rows = (await db_session.scalars(select(RefreshToken).where(RefreshToken.user_id == user.id))).all()
        assert len(rows) == 1
        renewed = await client.post("/api/v1/auth/refresh/", json={"refresh_token": resp.json()["refresh_token"]})
        assert renewed.status_code == 200, renewed.text

    async def test_a_password_change_is_saved(self, client: AsyncClient, db_session: AsyncSession, monkeypatch, caplog):
        from sqlalchemy import text

        from specivo.services.security_audit_service import SecurityAuditService

        await _user(db_session, login="fc_db_audit_pwd")
        signed_in = await client.post(
            "/api/v1/auth/login/", json={"login": "fc_db_audit_pwd", "password": TEST_PASSWORD}
        )
        assert signed_in.status_code == 200, signed_in.text

        async def divide_by_zero(session: AsyncSession, *, savepoint: bool = False, **_fields):
            await session.execute(text("SELECT 1/0"))

        monkeypatch.setattr(SecurityAuditService, "_persist", staticmethod(divide_by_zero))
        new_password = "An0ther-Long-Passphrase-71"
        with caplog.at_level(logging.WARNING, logger=AUDIT_LOGGER):
            resp = await client.post(
                "/api/v1/auth/change-password/",
                json={"current_password": TEST_PASSWORD, "new_password": new_password},
                headers={"Authorization": f"Bearer {signed_in.json()['access_token']}"},
            )
        assert resp.status_code == 200, resp.text
        assert _audit_failures(caplog)
        monkeypatch.undo()
        again = await client.post("/api/v1/auth/login/", json={"login": "fc_db_audit_pwd", "password": new_password})
        assert again.status_code == 200, again.text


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


class TestServiceBusy:
    """A full Redis pool (``service_busy``, 503) is neither a bad token nor an anonymous visitor."""

    @pytest.fixture
    def busy(self, monkeypatch):
        from specivo.core import security
        from specivo.core.redis import pool_exhausted

        async def full_pool(*_args, **_kwargs):
            raise pool_exhausted()

        audit = AsyncMock()
        monkeypatch.setattr(security, "is_access_token_revoked", full_pool)
        monkeypatch.setattr(security, "_log_auth_failure", audit)
        return audit

    async def _token(self, client: AsyncClient, db: AsyncSession, login: str) -> str:
        await _user(db, login=login)
        resp = await client.post("/api/v1/auth/login/", json={"login": login, "password": TEST_PASSWORD})
        assert resp.status_code == 200, resp.text
        return resp.json()["access_token"]

    async def test_the_api_answers_503_and_audits_no_bad_token(
        self, client: AsyncClient, db_session: AsyncSession, busy
    ):
        token = await self._token(client, db_session, "fc_busy_api")
        resp = await client.get(_PROBE, headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 503
        assert resp.headers["Retry-After"] == "1"
        busy.assert_not_awaited()

    async def test_a_web_page_is_not_rendered_as_anonymous(self, client: AsyncClient, db_session: AsyncSession, busy):
        token = await self._token(client, db_session, "fc_busy_web")
        resp = await client.get("/my/password/", cookies={"access_token": token})
        assert resp.status_code == 503
        busy.assert_not_awaited()

    async def test_get_current_user_optional_reraises(self, db_session: AsyncSession, monkeypatch):
        from specivo.core import security
        from specivo.core.exceptions import AppError
        from specivo.core.redis import pool_exhausted
        from specivo.web import deps

        monkeypatch.setattr(security, "authenticate_request", AsyncMock(side_effect=pool_exhausted()))
        request = Request({"type": "http", "method": "GET", "path": "/", "headers": []})
        with pytest.raises(AppError) as caught:
            await deps.get_current_user_optional(request, db_session)
        assert caught.value.code == "service_busy"

    async def test_get_current_user_optional_reads_a_refusal_as_anonymous(self, db_session: AsyncSession, monkeypatch):
        from specivo.core import security
        from specivo.core.exceptions import AppError
        from specivo.web import deps

        refused = AppError(code="auth_token_invalid", message="Invalid access token", status_code=401)
        monkeypatch.setattr(security, "authenticate_request", AsyncMock(side_effect=refused))
        request = Request({"type": "http", "method": "GET", "path": "/", "headers": []})
        assert await deps.get_current_user_optional(request, db_session) is None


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

    async def test_redis_down_during_a_silent_refresh_keeps_the_session(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        """Refused because Redis is down (fail closed), but the refresh row is not claimed for good."""
        import specivo.core.redis as redis_module

        await _user(db_session, login="fc_silent_redis")
        signed_in = await client.post(
            "/api/v1/auth/login/", json={"login": "fc_silent_redis", "password": TEST_PASSWORD}
        )
        refresh = signed_in.json()["refresh_token"]

        monkeypatch.setattr(get_settings(), "rate_limit_enabled", False)
        monkeypatch.setattr(redis_module, "get_redis", AsyncMock(side_effect=RedisConnectionError("down")))
        resp = await client.get(_PROBE, cookies={"refresh_token": refresh})
        assert resp.status_code == 401
        monkeypatch.undo()

        renewed = await client.post("/api/v1/auth/refresh/", json={"refresh_token": refresh})
        assert renewed.status_code == 200, renewed.text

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
# Administrator changes to accounts
# ---------------------------------------------------------------------------


class TestAdminUserAudit:
    async def test_lock_stands_when_its_audit_write_fails(
        self, admin_browser_client: AsyncClient, db_session: AsyncSession, monkeypatch, caplog
    ):
        from specivo.api.v1.admin import users as admin_users

        target = await _user(db_session, login="fc_lock_target")
        monkeypatch.setattr(admin_users._audit, "log_event", AsyncMock(side_effect=_boom))

        with caplog.at_level(logging.WARNING, logger=AUDIT_LOGGER):
            resp = await admin_browser_client.post(f"/api/v1/admin/users/{target.id}/lock/")

        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "locked"
        records = _audit_failures(caplog)
        assert len(records) == 1
        assert "action=user_locked" in records[0].getMessage()
        assert f"target_user_id={target.id}" in records[0].getMessage()
        _assert_absent(caplog, SECRET)

    async def test_new_key_is_never_logged_when_its_audit_write_fails(
        self, admin_browser_client: AsyncClient, db_session: AsyncSession, monkeypatch, caplog
    ):
        from specivo.api.v1.admin import users as admin_users

        agent = ServiceAccountFactory.build(login="fc_key_target")
        db_session.add(agent)
        await db_session.commit()
        monkeypatch.setattr(admin_users._audit, "log_event", AsyncMock(side_effect=_boom))

        with caplog.at_level(logging.DEBUG):
            resp = await admin_browser_client.post(f"/api/v1/admin/users/{agent.id}/api-keys/", json={"name": "fc"})

        assert resp.status_code == 201, resp.text
        raw_key = resp.json()["raw_key"]
        assert len(_audit_failures(caplog)) == 1
        _assert_absent(caplog, raw_key, SECRET)
