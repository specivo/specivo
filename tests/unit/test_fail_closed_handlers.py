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


class TestBestEffortAudit:
    async def test_failure_is_logged_once_without_the_error_text(self, caplog):
        async def failing_write() -> None:
            raise RuntimeError(f"INSERT failed for login {SECRET}")

        with caplog.at_level(logging.DEBUG):
            with best_effort_audit("login_failure", user_id=7, reason="auth_invalid_credentials"):
                await failing_write()

        records = _records_with(caplog, "security_audit.write_failed")
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING
        message = records[0].getMessage()
        assert "action=login_failure" in message
        assert "user_id=7" in message
        assert "RuntimeError" in message
        _assert_secret_absent(caplog)

    async def test_cancellation_is_not_swallowed(self):
        with pytest.raises(asyncio.CancelledError), best_effort_audit("login_success"):
            raise asyncio.CancelledError


# ---------------------------------------------------------------------------
# The "remember me" claim read from an expired access cookie
# ---------------------------------------------------------------------------


def _request_with_cookie(value: str) -> Request:
    return Request({"type": "http", "headers": [(b"cookie", f"access_token={value}".encode())]})


class TestRememberCookie:
    def test_an_unreadable_cookie_keeps_the_default(self):
        from specivo.api.v1.auth import _read_remember_from_access_cookie

        assert _read_remember_from_access_cookie(_request_with_cookie("not-a-jwt"), get_settings()) is True

    def test_an_unexpected_error_propagates(self, monkeypatch):
        import jwt

        from specivo.api.v1.auth import _read_remember_from_access_cookie

        monkeypatch.setattr(jwt, "decode", MagicMock(side_effect=RuntimeError("decoder bug")))
        with pytest.raises(RuntimeError, match="decoder bug"):
            _read_remember_from_access_cookie(_request_with_cookie("a.b.c"), get_settings())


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
        assert len(_records_with(caplog, "blocklist write failed")) == 1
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
