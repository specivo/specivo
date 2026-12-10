"""Refused credentials on the shared audit throttle: ``auth_failure`` rows carry a count of the repeats.

- **REST and MCP.** 100 refused credentials from one address in a minute write
  one row; the next row says 99 were left out. The two paths count apart.
- **Per address.** The key holds the address (an IPv6 /64 is one address), so
  no address set is kept for IPv4, the /64's distinct addresses are, and the
  sweep's summary row keeps ``ip_address``.
- **Held.** In a request the row waits on the audit context and is written
  after the response.
- **Without Valkey** every refused credential is written.

Every audit read is scoped to the rows this test inserted; every test uses addresses of its own.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.core.audit_batch import AuditBatchMiddleware
from specivo.core.database import get_db
from specivo.core.redis import get_redis
from specivo.core.refused_credential import audit_refused_credential
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import audit_throttle, audit_throttle_sweep
from specivo.services.audit_throttle import (
    ADDRESSES_SUFFIX,
    COUNT_SUFFIX,
    DUE_KEY,
    KEY_PREFIX,
    PER_ADDRESS_DUE_KEY,
    ROW_SUFFIX,
)
from specivo.services.security_audit_service import (
    AuditEvent,
    bind_audit_context,
    held_throttled_events,
    reset_audit_context,
)
from specivo.testing.conftest_base import global_engine_on, only_own_audit_rows

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture(autouse=True)
def _own_valkey(db_session: AsyncSession) -> None:
    """Every test takes ``db_session``, whose teardown empties this worker's Valkey database."""


def _counted(details: dict) -> dict:
    """*details* of a row that carries a count, without its time span and claim (checked to be there)."""
    assert details["first_at"] <= details["last_at"]
    return {k: v for k, v in details.items() if k not in ("first_at", "last_at", "throttle_claim")}


async def _rows(db: AsyncSession, ip_prefix: str) -> list[SecurityAuditLog]:
    stmt = only_own_audit_rows(
        select(SecurityAuditLog)
        .where(SecurityAuditLog.event_type == AuditEvent.AUTH_FAILURE.value)
        .where(SecurityAuditLog.ip_address.startswith(ip_prefix))
        .order_by(SecurityAuditLog.id)
        .execution_options(populate_existing=True)
    )
    return list((await db.execute(stmt)).scalars())


async def _close_window(key: str) -> None:
    """End the per-address key's window as if its minute had passed (and make it due, if a count waits)."""
    redis = await get_redis()
    await redis.delete(f"{KEY_PREFIX}{key}")
    now, _ = await redis.time()
    await redis.zadd(PER_ADDRESS_DUE_KEY, {key: now}, xx=True)


async def _sweep(engine: AsyncEngine) -> int:
    async with AsyncSession(engine, expire_on_commit=False) as session:
        return await audit_throttle_sweep.sweep(session)


def _from(client: AsyncClient, ip: str) -> AsyncClient:
    """A client on the same app whose requests come from *ip*."""
    app = client._transport.app  # type: ignore[attr-defined]
    return AsyncClient(transport=ASGITransport(app=app, client=(ip, 50000)), base_url="http://test")


def _bad_key() -> dict[str, str]:
    return {"Authorization": "Bearer spv_" + "u" * 40}


# ---------------------------------------------------------------------------
# REST
# ---------------------------------------------------------------------------


async def test_rest_hundred_bad_keys_write_one_row_and_the_next_says_99_were_left_out(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    ip = "198.51.100.71"
    async with _from(client, ip) as http:
        for _ in range(100):
            assert (await http.get("/api/v1/my/api-keys/", headers=_bad_key())).status_code == 401
        [first] = await _rows(db_session, ip)
        assert first.details == {"reason": "api_key_invalid"}
        assert first.ip_address == ip

        key = f"auth_failure:{ip}:api_key_invalid"
        redis = await get_redis()
        assert await redis.get(f"{KEY_PREFIX}{key}{COUNT_SUFFIX}") == "99"
        # The key holds the address: no address set, and the count waits at most an hour.
        assert not await redis.exists(f"{KEY_PREFIX}{key}{ADDRESSES_SUFFIX}")
        assert 0 < await redis.ttl(f"{KEY_PREFIX}{key}{COUNT_SUFFIX}") <= audit_throttle.PER_ADDRESS_COUNT_TTL_SECONDS

        await _close_window(key)
        assert (await http.get("/api/v1/my/api-keys/", headers=_bad_key())).status_code == 401

    first_row, second = await _rows(db_session, ip)
    assert _counted(second.details) == {"reason": "api_key_invalid", "suppressed": 99}
    assert second.ip_address == ip and second.request_id is not None


async def test_rest_reasons_and_addresses_are_counted_apart(client: AsyncClient, db_session: AsyncSession) -> None:
    for ip in ("198.51.100.72", "198.51.100.73"):
        async with _from(client, ip) as http:
            for _ in range(3):
                assert (await http.get("/api/v1/my/api-keys/", headers=_bad_key())).status_code == 401
                bad_jwt = {"Authorization": "Bearer not-a-jwt"}
                assert (await http.get("/api/v1/my/api-keys/", headers=bad_jwt)).status_code == 401

    rows = [r for r in await _rows(db_session, "198.51.100.7") if r.ip_address in ("198.51.100.72", "198.51.100.73")]
    assert sorted((r.ip_address, r.details["reason"]) for r in rows) == [
        ("198.51.100.72", "api_key_invalid"),
        ("198.51.100.72", "invalid_jwt"),
        ("198.51.100.73", "api_key_invalid"),
        ("198.51.100.73", "invalid_jwt"),
    ]


async def test_rest_without_valkey_every_refusal_is_written(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unavailable() -> Any:
        raise ConnectionError("Valkey is down")

    monkeypatch.setattr(audit_throttle, "get_redis", unavailable)
    ip = "198.51.100.74"
    async with _from(client, ip) as http:
        for _ in range(3):
            assert (await http.get("/api/v1/my/api-keys/", headers=_bad_key())).status_code == 401

    rows = await _rows(db_session, ip)
    assert [r.details for r in rows] == [{"reason": "api_key_invalid"}] * 3


# ---------------------------------------------------------------------------
# MCP
# ---------------------------------------------------------------------------


async def _refuse_mcp(ip: str, times: int) -> None:
    """Refused MCP keys answered outside a request (decided at once, written in a session of their own)."""
    from specivo.mcp.auth import _audit_refused_key

    token = bind_audit_context([], ip_address=ip, user_agent="refused-agent/1")
    try:
        for _ in range(times):
            await _audit_refused_key("api_key_invalid")
    finally:
        reset_audit_context(token)


async def test_mcp_hundred_refused_keys_write_one_row_and_the_next_says_99_were_left_out(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    ip = "198.51.100.81"
    with global_engine_on(db_engine):
        await _refuse_mcp(ip, 100)
        [first] = await _rows(db_session, ip)
        assert first.details == {"reason": "api_key_invalid", "source": "mcp"}
        assert (first.ip_address, first.user_agent) == (ip, "refused-agent/1")

        key = f"auth_failure:{ip}:mcp:api_key_invalid"
        await _close_window(key)
        await _refuse_mcp(ip, 1)

    _first, second = await _rows(db_session, ip)
    assert _counted(second.details) == {"reason": "api_key_invalid", "source": "mcp", "suppressed": 99}


async def test_an_mcp_refusal_does_not_hide_a_rest_refusal(db_engine: AsyncEngine, db_session: AsyncSession) -> None:
    ip = "198.51.100.82"
    with global_engine_on(db_engine):
        await _refuse_mcp(ip, 1)
    await audit_refused_credential(db_session, "api_key_invalid", ip_address=ip)

    rows = await _rows(db_session, ip)
    assert [r.details for r in rows] == [{"reason": "api_key_invalid", "source": "mcp"}, {"reason": "api_key_invalid"}]


# ---------------------------------------------------------------------------
# Per address: IPv6 /64, the sweep
# ---------------------------------------------------------------------------


async def test_an_ipv6_64_is_one_key_and_its_addresses_are_listed(db_session: AsyncSession) -> None:
    prefix = "2001:db8:750:1:"
    for host in ("a", "b", "b"):
        await audit_refused_credential(db_session, "invalid_jwt", ip_address=f"{prefix}:{host}")
    await audit_refused_credential(db_session, "invalid_jwt", ip_address="2001:db8:750:2::a")  # another /64

    rows = await _rows(db_session, "2001:db8:750:")
    assert [r.ip_address for r in rows] == [f"{prefix}:a", "2001:db8:750:2::a"]

    key = "auth_failure:2001:db8:750:1::/64:invalid_jwt"
    await _close_window(key)
    await audit_refused_credential(db_session, "invalid_jwt", ip_address=f"{prefix}:c")
    last = (await _rows(db_session, prefix))[-1]
    assert last.ip_address == f"{prefix}:c"
    assert _counted(last.details) == {"reason": "invalid_jwt", "suppressed": 2, "ips": [f"{prefix}:b"]}


async def test_the_sweep_writes_the_tail_count_with_the_address(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    ip = "198.51.100.91"
    for _ in range(5):
        await audit_refused_credential(
            db_session, "api_key_expired", ip_address=ip, request_id="req-750", user_agent="probe/1"
        )
    key = f"auth_failure:{ip}:api_key_expired"
    redis = await get_redis()
    template = await redis.get(f"{KEY_PREFIX}{key}{ROW_SUFFIX}")
    assert '"ip_address"' in template and "req-750" not in template and "probe/1" not in template

    await _close_window(key)
    assert await _sweep(db_engine) == 1

    first, summary = await _rows(db_session, ip)
    assert first.details == {"reason": "api_key_expired"}
    assert _counted(summary.details) == {"reason": "api_key_expired", "suppressed": 4, "summary": True}
    assert (summary.ip_address, summary.request_id, summary.user_agent) == (ip, None, None)


async def test_a_summary_row_that_fails_gives_its_count_back_with_its_own_ttl(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    ip = "198.51.100.92"
    for _ in range(3):
        await audit_refused_credential(db_session, "invalid_jwt", ip_address=ip)
    key = f"auth_failure:{ip}:invalid_jwt"
    await _close_window(key)

    async def broken(_session: AsyncSession, _row: dict) -> bool:
        return False

    with monkeypatch.context() as patched:
        patched.setattr(audit_throttle_sweep, "_store", broken)
        assert await _sweep(db_engine) == 0

    redis = await get_redis()
    assert await redis.get(f"{KEY_PREFIX}{key}{COUNT_SUFFIX}") == "2"
    assert 0 < await redis.ttl(f"{KEY_PREFIX}{key}{COUNT_SUFFIX}") <= audit_throttle.PER_ADDRESS_COUNT_TTL_SECONDS
    assert await _sweep(db_engine) == 1
    summary = (await _rows(db_session, ip))[-1]
    assert summary.details["suppressed"] == 2 and summary.ip_address == ip


async def test_per_address_keys_wait_in_an_index_of_their_own(db_session: AsyncSession) -> None:
    """A spray of addresses never touches the index (and the sweep budget) of the other keys."""
    for _ in range(2):
        await audit_refused_credential(db_session, "invalid_jwt", ip_address="198.51.100.93")
    redis = await get_redis()
    assert not await redis.exists(DUE_KEY)
    assert await redis.zrange(PER_ADDRESS_DUE_KEY, 0, -1) == ["auth_failure:198.51.100.93:invalid_jwt"]
    assert 0 < await redis.ttl(PER_ADDRESS_DUE_KEY) <= audit_throttle.PER_ADDRESS_COUNT_TTL_SECONDS


async def test_a_full_per_address_index_stays_bounded_and_loses_no_count(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the cap, keys outside the index are still throttled by their window; their repeats go to one
    overflow count per event type, which the sweep writes as one row."""
    monkeypatch.setattr(audit_throttle, "MAX_PER_ADDRESS_DUE", 1)
    sprayed = [f"198.51.100.{n}" for n in range(110, 130)]  # 20 addresses, the index takes the first only
    for ip in sprayed:
        for _ in range(10):
            await audit_refused_credential(db_session, "invalid_jwt", ip_address=ip)
    redis = await get_redis()
    assert await redis.zcard(PER_ADDRESS_DUE_KEY) == 1

    # One row per address and window, whatever the spray: the throttle holds past the cap.
    rows = [r for r in await _rows(db_session, "198.51.100.") if r.ip_address in sprayed]
    assert len(rows) == len(sprayed)
    assert all(r.details == {"reason": "invalid_jwt"} for r in rows)
    # Nothing waits per key outside the index; the overflow count holds their repeats.
    outside = f"auth_failure:{sprayed[1]}:invalid_jwt"
    assert not await redis.exists(f"{KEY_PREFIX}{outside}{COUNT_SUFFIX}", f"{KEY_PREFIX}{outside}{ROW_SUFFIX}")
    assert await redis.get(f"{audit_throttle.OVERFLOW_PREFIX}auth_failure") == str(19 * 9)

    await _close_window(f"auth_failure:{sprayed[0]}:invalid_jwt")
    assert await _sweep(db_engine) == 2
    summaries = [
        r
        for r in await _rows_of_any_address(db_session)
        if r.details.get("summary") and (r.ip_address in sprayed or r.details.get("overflow"))
    ]
    by_kind = {bool(r.details.get("overflow")): r for r in summaries}
    assert _counted(by_kind[False].details) == {"reason": "invalid_jwt", "suppressed": 9, "summary": True}
    overflow = by_kind[True]
    assert overflow.details["suppressed"] == 19 * 9  # left out in the spray, none lost
    assert overflow.details["ips_omitted"] is True and len(overflow.details["ips"]) == audit_throttle.MAX_ADDRESSES
    assert overflow.ip_address is None
    # Drained: the next sweep finds nothing.
    assert not await redis.exists(f"{audit_throttle.OVERFLOW_PREFIX}auth_failure", audit_throttle.OVERFLOW_TYPES)
    assert await _sweep(db_engine) == 0


async def test_an_overflow_row_that_fails_gives_its_count_back(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(audit_throttle, "MAX_PER_ADDRESS_DUE", 1)
    for ip in ("198.51.100.131", "198.51.100.132"):
        for _ in range(3):
            await audit_refused_credential(db_session, "invalid_jwt", ip_address=ip)

    async def broken(_session: AsyncSession, _row: dict) -> bool:
        return False

    with monkeypatch.context() as patched:
        patched.setattr(audit_throttle_sweep, "_store", broken)
        assert await _sweep(db_engine) == 0
    redis = await get_redis()
    assert await redis.get(f"{audit_throttle.OVERFLOW_PREFIX}auth_failure") == "2"

    assert await _sweep(db_engine) == 1
    [overflow] = [r for r in await _rows_of_any_address(db_session) if r.details.get("overflow")]
    assert _counted(overflow.details) == {"overflow": True, "suppressed": 2, "ips": ["198.51.100.132"], "summary": True}


async def _rows_of_any_address(db: AsyncSession) -> list[SecurityAuditLog]:
    stmt = only_own_audit_rows(
        select(SecurityAuditLog)
        .where(SecurityAuditLog.event_type == AuditEvent.AUTH_FAILURE.value)
        .order_by(SecurityAuditLog.id)
        .execution_options(populate_existing=True)
    )
    return list((await db.execute(stmt)).scalars())


async def test_the_sweep_drops_index_entries_whose_counts_expired(db_engine: AsyncEngine) -> None:
    redis = await get_redis()
    now, _ = await redis.time()
    old = now - audit_throttle.PER_ADDRESS_COUNT_TTL_SECONDS - 5
    await redis.zadd(PER_ADDRESS_DUE_KEY, {"auth_failure:198.51.100.103:invalid_jwt": old})
    await redis.zadd(DUE_KEY, {"on_behalf_of_refused:kept": old})  # within the 7 days of its own index

    assert await _sweep(db_engine) == 0
    assert await redis.zcard(PER_ADDRESS_DUE_KEY) == 0
    assert await redis.zcard(DUE_KEY) == 0  # met by the claim (nothing to write), not pruned unread


async def test_a_failed_per_address_row_gives_its_count_back_without_reopening_the_window(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the database fails, repeats from the address do not each wait for it again."""
    ip = "198.51.100.104"
    key = f"auth_failure:{ip}:invalid_jwt"

    async def database_down(_session: Any, _row: dict) -> None:
        raise ConnectionError("database down")

    with monkeypatch.context() as patched:
        patched.setattr(audit_throttle, "_write_apart", database_down)
        await audit_refused_credential(db_session, "invalid_jwt", ip_address=ip)
        await audit_refused_credential(db_session, "invalid_jwt", ip_address=ip)  # left out: window still open

    redis = await get_redis()
    assert await redis.exists(f"{KEY_PREFIX}{key}")
    assert await redis.get(f"{KEY_PREFIX}{key}{COUNT_SUFFIX}") == "2"
    await _close_window(key)
    assert await _sweep(db_engine) == 1
    [summary] = await _rows(db_session, ip)
    assert _counted(summary.details) == {"reason": "invalid_jwt", "suppressed": 2, "summary": True}
    assert summary.ip_address == ip


async def test_a_count_given_back_never_shortens_a_newer_counts_ttl() -> None:
    redis = await get_redis()
    key = "auth_failure:198.51.100.105:invalid_jwt"
    count = f"{KEY_PREFIX}{key}{COUNT_SUFFIX}"
    await redis.set(count, "3", ex=3000)
    await audit_throttle.give_back(key, "", audit_throttle.Taken(2), "{}", count_ttl=10)
    assert await redis.get(count) == "5"
    assert await redis.ttl(count) > 10


# ---------------------------------------------------------------------------
# Held by a request
# ---------------------------------------------------------------------------


class _App:
    def __init__(self, provider: Any) -> None:
        self.dependency_overrides = {get_db: provider}


class _Session:
    def __init__(self, added: list[SecurityAuditLog]) -> None:
        self.added = added

    def add_all(self, rows: Any) -> None:
        self.added.extend(rows)


async def test_in_a_request_the_row_is_held_and_written_after_the_response(db_engine: AsyncEngine) -> None:
    ip = "198.51.100.95"
    key = f"auth_failure:{ip}:mcp:api_key_invalid"
    seen: list[int] = []

    async def handler(_scope: Any, _receive: Any, _send: Any) -> None:
        from specivo.mcp.auth import _audit_refused_key

        await _audit_refused_key("api_key_invalid")
        held = held_throttled_events()
        assert held is not None
        if not seen:  # Valkey is not asked before the response: the first request has opened no window yet
            assert not await (await get_redis()).exists(f"{KEY_PREFIX}{key}")
        seen.append(len(held))

    written: list[SecurityAuditLog] = []

    async def database() -> AsyncIterator[_Session]:
        yield _Session(written)

    scope = {"type": "http", "headers": [], "client": (ip, 50000), "app": _App(database)}
    with global_engine_on(db_engine):
        for _ in range(3):
            await AuditBatchMiddleware(handler)(scope, None, None)  # type: ignore[arg-type]

    assert seen == [1, 1, 1]
    [row] = written
    assert row.details == {"reason": "api_key_invalid", "source": "mcp"}
    assert row.ip_address == ip
    assert await (await get_redis()).get(f"{KEY_PREFIX}{key}{COUNT_SUFFIX}") == "2"


# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("suffix", [COUNT_SUFFIX, ADDRESSES_SUFFIX, ROW_SUFFIX])
async def test_a_key_ending_like_a_keys_own_state_is_refused(db_session: AsyncSession, suffix: str) -> None:
    with pytest.raises(ValueError, match="ends like a key's own state"):
        await audit_throttle.write(db_session, f"auth_failure:-:x{suffix}", AuditEvent.AUTH_FAILURE)


async def test_a_policy_cannot_outwait_the_due_index() -> None:
    with pytest.raises(ValueError, match="count_ttl"):
        audit_throttle.Policy(count_ttl=audit_throttle.COUNT_TTL_SECONDS + 1)
