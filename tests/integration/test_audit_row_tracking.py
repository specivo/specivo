"""Guard: every way the app writes an audit row is seen by the test's own-row tracker.

Tests read audit rows through ``only_own_audit_rows()`` / ``own_audit_row_ids()``, which see only
rows inserted through the ORM. A writer that switched to a Core or bulk insert would leave its rows
out of the tracker, and a negative check ("no row was written") would pass for the wrong reason.
Each test here writes through one entry point and asserts that the tracker recorded the row; the
last tests fail when a Core or bulk insert on the table appears in ``specivo/``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from starlette.requests import Request

from specivo.core.audit_batch import AuditBatchMiddleware
from specivo.core.database import get_db
from specivo.core.redis import get_redis
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import audit_throttle, audit_throttle_sweep
from specivo.services.audit_throttle import DUE_KEY, KEY_PREFIX, PER_ADDRESS_DUE_KEY
from specivo.services.security_audit_service import (
    AuditEvent,
    SecurityAuditService,
    audit_scope,
    record_event,
)
from specivo.testing.conftest_base import global_engine_on, own_audit_row_ids

pytestmark = pytest.mark.integration

EVENT = AuditEvent.ON_BEHALF_OF_REFUSED


@pytest.fixture(autouse=True)
def _own_valkey(db_session: AsyncSession) -> None:
    """Every test takes ``db_session``, whose teardown empties this worker's Valkey database."""


def _token() -> str:
    return uuid.uuid4().hex


async def _in_table(db: AsyncSession, token: str) -> list[SecurityAuditLog]:
    """Every row of the table whose details carry *token*, whoever inserted it (no tracker filter)."""
    stmt = select(SecurityAuditLog).where(SecurityAuditLog.details["guard"].astext == token)
    stmt = stmt.execution_options(populate_existing=True)
    return list((await db.execute(stmt)).scalars())


async def _assert_tracked(db: AsyncSession, token: str, expected: int = 1) -> list[SecurityAuditLog]:
    """The rows written under *token* exist and the tracker has recorded each of them."""
    rows = await _in_table(db, token)
    assert len(rows) == expected, f"expected {expected} row(s) in the table, found {len(rows)}"
    tracked = set(own_audit_row_ids())
    missing = [row.id for row in rows if row.id not in tracked]
    assert not missing, f"rows {missing} are in the table but not seen by the tracker: a non-ORM insert?"
    return rows


def _request() -> Request:
    return Request({"type": "http", "headers": [], "client": ("198.51.100.9", 50000), "state": {"audit_events": []}})


# ---------------------------------------------------------------------------
# SecurityAuditService
# ---------------------------------------------------------------------------


async def test_log_event_direct_insert_is_tracked(db_session: AsyncSession) -> None:
    token = _token()
    await SecurityAuditService().log_event(db_session, AuditEvent.LOGIN_SUCCESS, details={"guard": token})
    await _assert_tracked(db_session, token)


async def test_a_convenience_log_method_is_tracked(db_session: AsyncSession) -> None:
    token = _token()
    await SecurityAuditService().log_login_success(db_session, 1, details={"guard": token})
    await _assert_tracked(db_session, token)


async def test_persist_in_a_savepoint_is_tracked(db_session: AsyncSession) -> None:
    token = _token()
    await SecurityAuditService._persist(
        db_session, savepoint=True, event_type=AuditEvent.LOGIN_SUCCESS, details={"guard": token}
    )
    await db_session.flush()
    await _assert_tracked(db_session, token)


async def test_the_request_buffer_and_its_batch_flush_are_tracked(db_session: AsyncSession) -> None:
    token = _token()
    request = _request()
    await SecurityAuditService().log_event(
        db_session, AuditEvent.LOGIN_SUCCESS, details={"guard": token}, request=request
    )
    buffered = request.state.audit_events
    assert len(buffered) == 1
    assert await _in_table(db_session, token) == []  # nothing is written until the batch is flushed
    await SecurityAuditService.flush_events(db_session, buffered)
    await _assert_tracked(db_session, token)


async def test_audit_scope_write_is_tracked(db_session: AsyncSession) -> None:
    token = _token()
    async with audit_scope(db_session):
        assert record_event(AuditEvent.LOGIN_SUCCESS, details={"guard": token})
    await db_session.flush()
    await _assert_tracked(db_session, token)


async def test_the_rest_request_audit_write_is_tracked(db_engine: AsyncEngine, db_session: AsyncSession) -> None:
    from specivo.core.api_audit import _write_rows

    token = _token()

    async def database() -> AsyncIterator[AsyncSession]:
        async with AsyncSession(db_engine) as session:
            yield session
            await session.commit()

    class _App:
        dependency_overrides = {get_db: database}

    await _write_rows(_App(), [{"event_type": str(AuditEvent.API_REQUEST), "details": {"guard": token}}])
    await _assert_tracked(db_session, token)


async def test_the_mcp_tool_audit_write_is_tracked(db_session: AsyncSession) -> None:
    from specivo.mcp.tools._common import _log_tool
    from tests.factories.user import UserFactory

    token = _token()
    user = UserFactory.build()
    db_session.add(user)
    await db_session.flush()
    await _log_tool(db_session, user, AuditEvent.API_REQUEST, "guard_tool", details={"guard": token})
    await _assert_tracked(db_session, token)


# ---------------------------------------------------------------------------
# audit_throttle
# ---------------------------------------------------------------------------


async def test_throttle_write_is_tracked(db_session: AsyncSession) -> None:
    token = _token()
    await audit_throttle.write(db_session, f"{EVENT}:guard:{token}", EVENT, details={"guard": token})
    await _assert_tracked(db_session, token)


async def test_throttle_write_per_address_is_tracked(db_session: AsyncSession) -> None:
    token = _token()
    await audit_throttle.write_per_address(
        db_session, AuditEvent.AUTH_FAILURE, f"guard-{token}", details={"guard": token}, ip_address="198.51.100.10"
    )
    await _assert_tracked(db_session, token)


async def test_a_held_throttled_event_and_a_buffered_event_written_by_the_middleware_are_tracked(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    held_token, buffered_token = _token(), _token()
    key = f"{EVENT}:guard:{held_token}"

    async def handler(_scope: Any, _receive: Any, _send: Any) -> None:
        await audit_throttle.write(db_session, key, EVENT, details={"guard": held_token})
        assert record_event(AuditEvent.LOGIN_SUCCESS, details={"guard": buffered_token})

    async def database() -> AsyncIterator[AsyncSession]:
        async with AsyncSession(db_engine) as session:
            yield session
            await session.commit()

    class _App:
        dependency_overrides = {get_db: database}

    scope = {"type": "http", "headers": [], "client": ("198.51.100.11", 50000), "app": _App()}
    with global_engine_on(db_engine):
        await AuditBatchMiddleware(handler)(scope, None, None)  # type: ignore[arg-type]

    await _assert_tracked(db_session, held_token)
    await _assert_tracked(db_session, buffered_token)


async def _close_window(key: str, due_key: str) -> None:
    redis = await get_redis()
    await redis.delete(f"{KEY_PREFIX}{key}")
    now, _ = await redis.time()
    await redis.zadd(due_key, {key: now}, xx=True)


async def _sweep(engine: AsyncEngine) -> int:
    async with AsyncSession(engine, expire_on_commit=False) as session:
        return await audit_throttle_sweep.sweep(session)


async def test_the_sweeps_summary_row_is_tracked(db_engine: AsyncEngine, db_session: AsyncSession) -> None:
    token = _token()
    key = f"{EVENT}:guard:{token}"
    for _ in range(3):  # the first is written, the other two are counted
        await audit_throttle.write(db_session, key, EVENT, details={"guard": token})
    await _close_window(key, DUE_KEY)

    assert await _sweep(db_engine) == 1
    rows = await _assert_tracked(db_session, token, expected=2)
    assert sorted(bool(row.details.get("summary")) for row in rows) == [False, True]


async def test_the_sweeps_overflow_row_is_tracked(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(audit_throttle, "MAX_PER_ADDRESS_DUE", 1)
    token = _token()
    # Two addresses, the index takes the first; the second's repeats go to the overflow count.
    for ip in ("198.51.100.20", "198.51.100.21"):
        for _ in range(3):
            await audit_throttle.write_per_address(
                db_session, AuditEvent.AUTH_FAILURE, f"guard-{token}", details={"guard": token}, ip_address=ip
            )
    await _close_window(f"{AuditEvent.AUTH_FAILURE}:198.51.100.20:guard-{token}", PER_ADDRESS_DUE_KEY)
    before = set(own_audit_row_ids())

    assert await _sweep(db_engine) == 2  # the per-address summary and the overflow row
    new_ids = set(own_audit_row_ids()) - before
    assert len(new_ids) == 2, "the sweep wrote rows the tracker did not see: a non-ORM insert?"
    rows = (await db_session.execute(select(SecurityAuditLog).where(SecurityAuditLog.id.in_(new_ids)))).scalars()
    assert sorted(bool(row.details.get("overflow")) for row in rows) == [False, True]
