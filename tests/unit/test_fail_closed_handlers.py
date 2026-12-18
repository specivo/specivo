"""Broad exception handlers on the authentication paths fail closed.

Each guarded call is made to raise an error it does not normally raise (a
``RuntimeError`` from the dependency, never from the handler), and the test
checks what the caller gets: a refusal, or the error itself. Handlers that
log are checked for one record at the right level, with context, and without
the secret the test used.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Mapping
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from starlette.requests import Request

from specivo.core.config import get_settings
from specivo.services.audit_best_effort import best_effort_audit

pytestmark = pytest.mark.unit

SECRET = "s3cret-Passw0rd-9f2c"


def _records_with(caplog: pytest.LogCaptureFixture, text: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if text in r.getMessage()]


def _assert_secret_absent(caplog: pytest.LogCaptureFixture, secret: str = SECRET) -> None:
    for record in caplog.records:
        assert secret not in record.getMessage()
        assert secret not in (record.exc_text or "")
        if record.exc_info:
            assert secret not in str(record.exc_info[1])


# ---------------------------------------------------------------------------
# best_effort_audit: the shared wrapper of audit writes after a decision
# ---------------------------------------------------------------------------


class _Savepoint:
    def __init__(self) -> None:
        self.rolled_back = False

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        self.rolled_back = exc_type is not None
        return False


def _session() -> MagicMock:
    session = MagicMock()
    session.flush = AsyncMock()
    session.savepoint = _Savepoint()
    session.begin_nested = MagicMock(return_value=session.savepoint)
    return session


class TestBestEffortAudit:
    async def test_failure_is_logged_once_without_the_error_text(self, caplog):
        async def failing_write() -> None:
            raise RuntimeError(f"INSERT failed for login {SECRET}")

        session = _session()
        with caplog.at_level(logging.INFO):
            async with best_effort_audit(session, "login_failure", user_id=7, reason="auth_invalid_credentials"):
                await failing_write()

        records = _records_with(caplog, "security_audit.write_failed")
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING
        message = records[0].getMessage()
        assert "action=login_failure" in message
        assert "user_id=7" in message
        assert "RuntimeError" in message
        _assert_secret_absent(caplog)
        assert session.savepoint.rolled_back

    async def test_the_frames_are_logged_at_debug_without_the_message(self, caplog):
        with caplog.at_level(logging.DEBUG):
            async with best_effort_audit(_session(), "login_success"):
                raise RuntimeError(f"row rejected for {SECRET}")
        debug = [r for r in caplog.records if r.levelno == logging.DEBUG and "write_failed" in r.getMessage()]
        assert len(debug) == 1
        assert "test_fail_closed_handlers.py" in debug[0].getMessage()
        _assert_secret_absent(caplog)

    async def test_the_requests_own_writes_fail_outside_the_handler(self, caplog):
        session = _session()
        session.flush.side_effect = RuntimeError("the login's own write failed")
        with pytest.raises(RuntimeError, match="own write"):
            async with best_effort_audit(session, "login_success"):
                pass
        assert not _records_with(caplog, "security_audit.write_failed")
        session.begin_nested.assert_not_called()

    async def test_cancellation_is_not_swallowed(self):
        with pytest.raises(asyncio.CancelledError):
            async with best_effort_audit(_session(), "login_success"):
                raise asyncio.CancelledError


# ---------------------------------------------------------------------------
# The "remember me" claim read from an expired access cookie
# ---------------------------------------------------------------------------


def _request_with_cookie(value: str) -> Request:
    return Request({"type": "http", "headers": [(b"cookie", f"access_token={value}".encode())]})


class TestRememberCookie:
    def test_an_unreadable_cookie_keeps_the_default(self):
        from specivo.api.v1.auth import _read_remember_from_access_cookie
        from specivo.core.remember_claim import remember_claim

        assert _read_remember_from_access_cookie(_request_with_cookie("not-a-jwt")) is True
        assert remember_claim(None) is True

    def test_the_claim_is_read(self):
        import jwt

        from specivo.core.remember_claim import remember_claim
        from specivo.core.security import JWT_ALGORITHM

        token = jwt.encode({"rem": False}, get_settings().secret_key, algorithm=JWT_ALGORITHM)
        assert remember_claim(token) is False

    def test_an_unexpected_error_propagates(self, monkeypatch):
        import jwt

        from specivo.api.v1.auth import _read_remember_from_access_cookie

        monkeypatch.setattr(jwt, "decode", MagicMock(side_effect=RuntimeError("decoder bug")))
        with pytest.raises(RuntimeError, match="decoder bug"):
            _read_remember_from_access_cookie(_request_with_cookie("a.b.c"))


# ---------------------------------------------------------------------------
# Token blocklist and revoked sessions in Redis
# ---------------------------------------------------------------------------


class TestRevocationChecks:
    async def test_an_unreachable_redis_denies_the_token(self):
        from specivo.core.security import is_access_token_revoked

        with patch("specivo.core.redis.get_redis", AsyncMock(side_effect=RedisConnectionError("down"))):
            assert await is_access_token_revoked("jti-1", "sid-1") is True

    async def test_an_unexpected_error_propagates_instead_of_allowing(self):
        from specivo.core.security import is_access_token_revoked

        with (
            patch("specivo.core.redis.get_redis", AsyncMock(side_effect=RuntimeError("bug"))),
            pytest.raises(RuntimeError),
        ):
            await is_access_token_revoked("jti-1", "sid-1")

    async def test_a_blocklist_write_without_redis_is_logged_without_the_jti(self, caplog):
        from specivo.core.security import blocklist_token

        with (
            patch("specivo.core.redis.get_redis", AsyncMock(side_effect=RedisConnectionError("down"))),
            caplog.at_level(logging.WARNING, logger="specivo.core.security"),
        ):
            await blocklist_token(SECRET, 60)
        records = _records_with(caplog, "blocklist write failed")
        assert len(records) == 1
        assert records[0].levelno == logging.ERROR
        _assert_secret_absent(caplog)

    async def test_a_blocklist_write_bug_propagates(self):
        from specivo.core.security import blocklist_token

        with (
            patch("specivo.core.redis.get_redis", AsyncMock(side_effect=RuntimeError("bug"))),
            pytest.raises(RuntimeError),
        ):
            await blocklist_token("jti-1", 60)

    async def test_a_revoked_session_write_without_redis_still_notifies_sockets(self):
        from specivo.core.security import mark_sessions_revoked

        notify = AsyncMock()
        with (
            patch("specivo.core.redis.get_redis", AsyncMock(side_effect=RedisConnectionError("down"))),
            patch("specivo.realtime.control.sessions_revoked", notify),
        ):
            await mark_sessions_revoked(["sid-1"])
        notify.assert_awaited_once()

    async def test_a_revoked_session_write_without_redis_logs_an_error(self, caplog):
        from specivo.core.security import mark_sessions_revoked

        with (
            patch("specivo.core.redis.get_redis", AsyncMock(side_effect=RedisConnectionError("down"))),
            patch("specivo.realtime.control.sessions_revoked", AsyncMock()),
            caplog.at_level(logging.WARNING, logger="specivo.core.security"),
        ):
            await mark_sessions_revoked([SECRET])
        records = _records_with(caplog, "revoked-session write failed")
        assert len(records) == 1
        assert records[0].levelno == logging.ERROR
        _assert_secret_absent(caplog)

    async def test_a_full_pool_is_busy_not_revoked(self):
        from redis.exceptions import MaxConnectionsError

        from specivo.core.exceptions import AppError
        from specivo.core.security import is_access_token_revoked

        redis = MagicMock(exists=AsyncMock(side_effect=MaxConnectionsError("full")))
        with patch("specivo.core.redis.get_redis", AsyncMock(return_value=redis)), pytest.raises(AppError) as caught:
            await is_access_token_revoked("jti-1", "sid-1")
        assert caught.value.status_code == 503
        assert caught.value.code == "service_busy"

    async def test_a_revoked_session_write_bug_propagates(self):
        from specivo.core.security import mark_sessions_revoked

        with (
            patch("specivo.core.redis.get_redis", AsyncMock(side_effect=RuntimeError("bug"))),
            patch("specivo.realtime.control.sessions_revoked", AsyncMock()),
            pytest.raises(RuntimeError),
        ):
            await mark_sessions_revoked(["sid-1"])


# ---------------------------------------------------------------------------
# Password hashers: an error inside a hasher is "no match", never a sign-in
# ---------------------------------------------------------------------------


@pytest.fixture
def cheap_bcrypt(monkeypatch):
    monkeypatch.setattr(get_settings(), "bcrypt_rounds", 4)


class TestHashers:
    def test_a_hasher_that_raises_does_not_match_and_logs_no_password(self, monkeypatch, caplog, cheap_bcrypt):
        from specivo.services.auth_utils import hash_password, verify_password
        from specivo.services.password_hashers import get_password_hasher_registry

        stored = hash_password(SECRET)
        preferred = get_password_hasher_registry().preferred

        check = preferred.verify

        def broken(password: str, encoded: str) -> bool:
            if encoded == stored:  # the user's hash; the timing-floor burn after it still works
                raise RuntimeError(f"cannot check {password}")
            return check(password, encoded)

        monkeypatch.setattr(preferred, "verify", broken)
        with caplog.at_level(logging.DEBUG, logger="specivo.services.auth_utils"):
            assert verify_password(SECRET, stored, user_id=42) is False

        records = _records_with(caplog, "raised while verifying user 42")
        assert len(records) == 1
        assert records[0].levelno == logging.ERROR
        assert "RuntimeError" in records[0].getMessage()
        _assert_secret_absent(caplog)

    def test_a_wrapped_hash_that_cannot_be_read_does_not_match(self, monkeypatch, caplog, cheap_bcrypt):
        from specivo.services.password_hashers import WrappedLegacyHasher

        class SaltedSha(WrappedLegacyHasher):
            algorithm = "salted_sha_test"

            def source_params(self, fields: Mapping[str, str]) -> tuple[dict[str, str], str]:
                return {"salt": fields["salt"]}, fields["digest"]

            def inner_digest(self, password: str, params: Mapping[str, str]) -> str:
                return hashlib.sha256((params["salt"] + password).encode()).hexdigest()

        hasher = SaltedSha()
        encoded = hasher.from_source({"salt": "ab", "digest": hashlib.sha256(f"ab{SECRET}".encode()).hexdigest()})
        assert hasher.verify(SECRET, encoded) is True

        monkeypatch.setattr(hasher, "decode_params", MagicMock(side_effect=RuntimeError("parser bug")))
        with caplog.at_level(logging.WARNING, logger="specivo.services.password_hashers"):
            assert hasher.verify(SECRET, encoded) is False
        assert len(_records_with(caplog, "Unreadable salted_sha_test password hash")) == 1
        _assert_secret_absent(caplog)


# ---------------------------------------------------------------------------
# SSO session re-check guard: no guard, no renewal
# ---------------------------------------------------------------------------


class TestRecheckGuard:
    @pytest.mark.parametrize("error", [RedisConnectionError("down"), RuntimeError("bug")])
    async def test_any_failure_means_no_guard(self, error):
        from specivo.services.sso.session_check import recheck_guard

        with patch("specivo.core.redis.get_redis", AsyncMock(side_effect=error)):
            async with recheck_guard(12345) as held:
                assert held is False


# ---------------------------------------------------------------------------
# Live-update tickets: a ticket that cannot be redeemed signs nobody in
# ---------------------------------------------------------------------------


class TestTicketRedeem:
    async def test_an_unexpected_error_refuses_the_ticket_and_logs_no_ticket(self, caplog):
        from specivo.realtime import tickets

        with (
            patch.object(tickets, "get_redis", AsyncMock(side_effect=RuntimeError("bug"))),
            caplog.at_level(logging.WARNING, logger="specivo.realtime.tickets"),
        ):
            assert await tickets.redeem_ticket(SECRET) is None
        records = _records_with(caplog, "could not be redeemed")
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING
        _assert_secret_absent(caplog)


# ---------------------------------------------------------------------------
# The shared Redis pool: a full pool is MaxConnectionsError, an outage is not
# ---------------------------------------------------------------------------


class TestBlockingPool:
    async def test_a_wait_that_times_out_is_max_connections(self):
        from redis.exceptions import MaxConnectionsError

        from specivo.core.redis import _BlockingPool

        pool = _BlockingPool(max_connections=1, timeout=0.05)
        pool._in_use_connections.add(MagicMock())  # the one connection is taken
        with pytest.raises(MaxConnectionsError):
            await pool.get_connection()

    async def test_an_os_level_timeout_while_connecting_is_an_outage(self, monkeypatch):
        import errno

        import redis.asyncio as redis_asyncio
        from redis.exceptions import ConnectionError as RedisConnError
        from redis.exceptions import MaxConnectionsError

        from specivo.core.redis import _BlockingPool

        async def connect_timed_out(self, *args, **kwargs):
            raise RedisConnError("Error connecting") from TimeoutError(errno.ETIMEDOUT, "Operation timed out")

        monkeypatch.setattr(redis_asyncio.BlockingConnectionPool, "get_connection", connect_timed_out)
        with pytest.raises(RedisConnError) as caught:
            await _BlockingPool(max_connections=1, timeout=0.05).get_connection()
        assert not isinstance(caught.value, MaxConnectionsError)

    async def test_the_shared_pool_has_socket_timeouts(self, monkeypatch):
        from specivo.core import redis as redis_core

        monkeypatch.setattr(redis_core, "_redis", None)
        client = await redis_core.get_redis()
        try:
            pool = client.connection_pool
            assert isinstance(pool, redis_core._BlockingPool)
            assert pool.timeout == redis_core.POOL_WAIT_SECONDS <= 1.0
            assert pool.connection_kwargs["socket_connect_timeout"] == redis_core.SOCKET_CONNECT_TIMEOUT_SECONDS
            assert pool.connection_kwargs["socket_timeout"] == redis_core.SOCKET_TIMEOUT_SECONDS
        finally:
            await pool.disconnect()
            monkeypatch.setattr(redis_core, "_redis", None)

    async def test_an_outage_stays_a_connection_error(self):
        from redis.exceptions import ConnectionError as RedisConnError
        from redis.exceptions import MaxConnectionsError

        from specivo.core.redis import _BlockingPool

        pool = _BlockingPool.from_url("redis://127.0.0.1:1/0", max_connections=2, timeout=0.5)
        with pytest.raises(RedisConnError) as caught:
            await pool.get_connection()
        assert not isinstance(caught.value, MaxConnectionsError)
        await pool.disconnect()
