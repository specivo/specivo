"""Throttled audit rows: the count of a key that stopped, the addresses it came from, and a row that fails.

- **Tail.** A key that stops repeating still gets its count written: the
  sweep writes one summary row per closed window, once however many sweeps
  run, never for a window still open, and only from the throttle's own keys.
- **Addresses.** The row that carries a count lists the distinct client
  addresses of the events it stands for, capped, never as part of the key.
- **A row that cannot be stored** gives its count back (plus itself) and
  reopens its window, both when written at once and when held by a request.
- **Without Valkey** every event is written and nothing fails.

Every audit read is scoped to the rows this test inserted; every Valkey key is unique to the test.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.core.audit_batch import AuditBatchMiddleware
from specivo.core.database import get_db
from specivo.core.redis import get_redis
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import audit_throttle, audit_throttle_sweep
from specivo.services.audit_throttle import ADDRESSES_SUFFIX, COUNT_SUFFIX, DUE_KEY, KEY_PREFIX, ROW_SUFFIX
from specivo.services.security_audit_service import AuditEvent, bind_audit_context, reset_audit_context
from specivo.testing.conftest_base import only_own_audit_rows

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

EVENT = str(AuditEvent.ON_BEHALF_OF_REFUSED)


@pytest.fixture(autouse=True)
def _own_valkey(db_session: AsyncSession) -> None:
    """Every test takes ``db_session``, whose teardown empties this worker's Valkey database.

    The sweep reads every due key of the database, so a test must not leave keys to the next one.
    """


def _key() -> str:
    return f"{EVENT}:tail-test:{uuid.uuid4().hex}"


def _event(key: str, ip: str | None = None) -> dict[str, Any]:
    return {
        "event_type": EVENT,
        "user_id": None,
        "permission": "manage_meetings",
        "details": {"reason": "on_behalf_of_not_permitted", "test_key": key},
        "ip_address": ip,
        "request_id": "req-1" if ip else None,
        "user_agent": "agent/1.0" if ip else None,
    }


def _counted(details: dict) -> dict:
    """*details* of a row that carries a count, without its time span and claim (checked to be there)."""
    assert details["first_at"] <= details["last_at"]
    return {k: v for k, v in details.items() if k not in ("first_at", "last_at", "throttle_claim")}


async def _rows(db: AsyncSession, key: str) -> list[SecurityAuditLog]:
    stmt = only_own_audit_rows(
        select(SecurityAuditLog)
        .where(SecurityAuditLog.event_type == EVENT)
        .order_by(SecurityAuditLog.id)
        .execution_options(populate_existing=True)
    )
    return [row for row in (await db.execute(stmt)).scalars() if row.details.get("test_key") == key]


async def _close_window(key: str) -> None:
    """End the key's window as if its minute had passed (and make it due, if it is waiting)."""
    redis = await get_redis()
    await redis.delete(f"{KEY_PREFIX}{key}")
    now, _ = await redis.time()
    await redis.zadd(DUE_KEY, {key: now}, xx=True)


async def _repeat(key: str, ips: list[str | None]) -> None:
    """The first event opens the window; the others are left out and counted."""
    first, *rest = ips
    assert await audit_throttle.admit(key, _event(key, first)) is not None
    for ip in rest:
        assert await audit_throttle.admit(key, _event(key, ip)) is None


async def _sweep_apart(engine: AsyncEngine) -> int:
    async with AsyncSession(engine, expire_on_commit=False) as session:
        return await audit_throttle_sweep.sweep(session)


# ---------------------------------------------------------------------------
# Tail: the sweep
# ---------------------------------------------------------------------------


async def test_concurrent_sweeps_write_a_stopped_keys_count_exactly_once(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    keys = [_key() for _ in range(3)]
    for n, key in enumerate(keys):
        await _repeat(key, ["198.51.100.1", *["198.51.100.2"] * (n + 2)])
        await _close_window(key)

    written = await asyncio.gather(*(_sweep_apart(db_engine) for _ in range(4)))
    assert sum(written) == 3  # this worker's Valkey database is flushed per test: no other keys

    for n, key in enumerate(keys):
        [row] = await _rows(db_session, key)
        assert _counted(row.details) == {
            "reason": "on_behalf_of_not_permitted",
            "test_key": key,
            "suppressed": n + 2,
            "ips": ["198.51.100.2"],
            "summary": True,
        }
        assert row.permission == "manage_meetings"
        assert (row.ip_address, row.request_id, row.user_agent) == (None, None, None)

    # Taken once: a later sweep and the key's next row find nothing left.
    assert await _sweep_apart(db_engine) == 0
    admission = await audit_throttle.admit(keys[0], _event(keys[0], "198.51.100.1"))
    assert admission is not None and admission.suppressed == 0
    assert len(await _rows(db_session, keys[0])) == 1


async def test_the_sweep_skips_a_window_that_is_still_open(db_engine: AsyncEngine, db_session: AsyncSession) -> None:
    key = _key()
    await _repeat(key, ["198.51.100.1", "198.51.100.1", "198.51.100.1"])

    assert await _sweep_apart(db_engine) == 0
    assert await _rows(db_session, key) == []
    assert await (await get_redis()).get(f"{KEY_PREFIX}{key}{COUNT_SUFFIX}") == "2"

    await _close_window(key)
    assert await _sweep_apart(db_engine) == 1
    [row] = await _rows(db_session, key)
    assert row.details["suppressed"] == 2 and row.details["summary"] is True


async def test_the_sweep_leaves_other_keys_alone(db_engine: AsyncEngine) -> None:
    redis = await get_redis()
    other = f"audit:api_win:{uuid.uuid4().hex}{COUNT_SUFFIX}"
    no_template = f"{KEY_PREFIX}{_key()}{COUNT_SUFFIX}"  # a count without a row template (written before it)
    await redis.set(other, "5")
    await redis.set(no_template, "7")

    assert await _sweep_apart(db_engine) == 0
    assert await redis.get(other) == "5"
    assert await redis.get(no_template) == "7"


async def test_a_summary_row_that_fails_gives_its_count_back(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = _key()
    await _repeat(key, ["198.51.100.1", "198.51.100.3", "198.51.100.4"])
    await _close_window(key)

    async def broken(_session: AsyncSession, _row: dict) -> bool:
        return False

    with monkeypatch.context() as patched:
        patched.setattr(audit_throttle_sweep, "_store", broken)
        assert await _sweep_apart(db_engine) == 0

    assert await _sweep_apart(db_engine) == 1
    [row] = await _rows(db_session, key)
    assert row.details["suppressed"] == 2 and row.details["ips"] == ["198.51.100.3", "198.51.100.4"]


async def test_the_sweep_stops_at_the_first_row_the_database_refuses(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = [_key() for _ in range(3)]
    for key in keys:
        await _repeat(key, ["198.51.100.1", "198.51.100.2"])
        await _close_window(key)
    attempts: list[dict] = []

    async def broken(_session: AsyncSession, row: dict) -> bool:
        attempts.append(row)
        return False

    monkeypatch.setattr(audit_throttle_sweep, "_store", broken)
    assert await _sweep_apart(db_engine) == 0
    assert len(attempts) == 1
    redis = await get_redis()
    assert [await redis.get(f"{KEY_PREFIX}{key}{COUNT_SUFFIX}") for key in keys] == ["1", "1", "1"]
    assert await redis.zcard(DUE_KEY) == 3


async def test_keys_that_keep_going_do_not_hold_back_one_that_stopped(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key whose window is open again is moved to the window's end, so the next batch reaches the others."""
    busy, stopped = _key(), _key()
    await _repeat(busy, ["198.51.100.1", "198.51.100.1"])
    await _repeat(stopped, ["198.51.100.2", "198.51.100.2"])
    await _close_window(stopped)
    redis = await get_redis()
    now, _ = await redis.time()
    await redis.zadd(DUE_KEY, {busy: now - 2, stopped: now - 1})  # busy is met first, while its window is open
    monkeypatch.setattr(audit_throttle_sweep, "SWEEP_LIMIT", 1)

    assert await _sweep_apart(db_engine) == 1  # batch one meets busy only; batch two writes stopped
    now, _ = await redis.time()
    assert await redis.zscore(DUE_KEY, busy) > now
    [row] = await _rows(db_session, stopped)
    assert row.details["summary"] is True
    assert await _rows(db_session, busy) == []


# ---------------------------------------------------------------------------
# Addresses
# ---------------------------------------------------------------------------


async def test_the_next_row_carries_the_distinct_addresses_capped(db_session: AsyncSession) -> None:
    key = _key()
    addresses = [f"203.0.113.{n}" for n in range(1, 13)]  # 12 distinct, past the cap of 10
    await _repeat(key, ["198.51.100.1", *addresses, *addresses[:3], None])

    redis = await get_redis()
    names = [name async for name in redis.scan_iter(f"{KEY_PREFIX}*")]
    assert all(ip not in name for name in names for ip in addresses)  # the address is never part of a key
    assert 0 < await redis.ttl(f"{KEY_PREFIX}{key}{ADDRESSES_SUFFIX}") <= audit_throttle.COUNT_TTL_SECONDS
    # The row template a summary is made from holds no request columns.
    template = json.loads(await redis.get(f"{KEY_PREFIX}{key}{ROW_SUFFIX}"))
    assert not {"ip_address", "request_id", "user_agent"} & template.keys()

    await _close_window(key)
    admission = await audit_throttle.admit(key, _event(key, "198.51.100.9"))
    assert admission is not None
    details = admission.row["details"]
    assert details["suppressed"] == 16
    # The first addresses met, and the latest (addresses[2], already among them).
    assert details["ips"] == sorted(addresses[: audit_throttle.MAX_ADDRESSES - 1])
    assert details["ips_omitted"] is True
    # The window's addresses are taken with its count: the next window starts with none.
    assert not await redis.exists(f"{KEY_PREFIX}{key}{ADDRESSES_SUFFIX}", f"{KEY_PREFIX}{key}{ROW_SUFFIX}")


async def test_the_omitted_marker_never_takes_an_address_slot() -> None:
    key = _key()
    addresses = [f"203.0.113.{n}" for n in range(1, 13)]
    # Given back in an order that puts the marker first, as a set read back from Valkey may.
    await audit_throttle.give_back(
        key, "", audit_throttle.Taken(13, ("+", *addresses)), audit_throttle._template(_event(key))
    )
    members = await (await get_redis()).smembers(f"{KEY_PREFIX}{key}{ADDRESSES_SUFFIX}")
    assert members == {"+", *addresses[: audit_throttle.MAX_ADDRESSES - 1]}  # the latest is kept apart


async def test_a_row_with_nothing_left_out_carries_no_addresses() -> None:
    key = _key()
    admission = await audit_throttle.admit(key, _event(key, "198.51.100.1"))
    assert admission is not None
    assert admission.row["details"] == {"reason": "on_behalf_of_not_permitted", "test_key": key}


# ---------------------------------------------------------------------------
# A row that cannot be stored: written at once
# ---------------------------------------------------------------------------


async def test_a_failed_insert_outside_a_request_keeps_the_count(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = _key()
    redis = await get_redis()

    async def write(ip: str) -> None:
        token = bind_audit_context([], ip_address=ip)  # a context without held events: decided at once
        try:
            await audit_throttle.write(db_session, key, AuditEvent.ON_BEHALF_OF_REFUSED, **_fields(key))
        finally:
            reset_audit_context(token)

    await write("198.51.100.1")  # written
    await write("198.51.100.2")  # left out
    await write("198.51.100.2")  # left out
    await _close_window(key)

    async def database_down(_session: Any, _row: dict) -> None:
        raise ConnectionError("database down")

    with monkeypatch.context() as patched:
        patched.setattr(audit_throttle, "_write_apart", database_down)
        await write("198.51.100.3")  # admitted, took the count of 2, and could not be stored

    # The count is back with the lost row, and its window reopened: the next event is written at once.
    assert await redis.get(f"{KEY_PREFIX}{key}{COUNT_SUFFIX}") == "3"
    assert not await redis.exists(f"{KEY_PREFIX}{key}")
    await write("198.51.100.4")
    rows = await _rows(db_session, key)
    assert [row.details.get("suppressed") for row in rows] == [None, 3]
    assert rows[1].details["ips"] == ["198.51.100.2", "198.51.100.3"]
    assert rows[1].ip_address == "198.51.100.4"


async def test_a_failed_insert_with_nothing_after_it_is_written_by_the_sweep(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = _key()

    async def database_down(_session: Any, _row: dict) -> None:
        raise ConnectionError("database down")

    token = bind_audit_context([], ip_address="198.51.100.7")
    try:
        with monkeypatch.context() as patched:
            patched.setattr(audit_throttle, "_write_apart", database_down)
            await audit_throttle.write(db_session, key, AuditEvent.ON_BEHALF_OF_REFUSED, **_fields(key))
    finally:
        reset_audit_context(token)

    assert await _sweep_apart(db_engine) == 1
    [row] = await _rows(db_session, key)
    assert row.details["suppressed"] == 1 and row.details["ips"] == ["198.51.100.7"]
    assert row.details["summary"] is True and row.ip_address is None


async def test_request_columns_given_by_the_caller_win(db_session: AsyncSession) -> None:
    key = _key()
    await audit_throttle.write(
        db_session, key, AuditEvent.ON_BEHALF_OF_REFUSED, ip_address="198.51.100.20", **_fields(key)
    )
    [row] = await _rows(db_session, key)
    assert row.ip_address == "198.51.100.20"


async def test_an_unknown_event_type_is_refused(db_session: AsyncSession) -> None:
    with pytest.raises(ValueError, match="Unknown audit event type"):
        await audit_throttle.write(db_session, _key(), "not_an_event", **_fields("x"))  # type: ignore[arg-type]


def _fields(key: str) -> dict[str, Any]:
    event = _event(key)
    return {k: event[k] for k in ("user_id", "permission", "details")}


async def test_restoring_leaves_a_window_another_event_opened_since() -> None:
    """Only the window the failed admission opened is reopened, never a newer one."""
    key = _key()
    admission = await audit_throttle.admit(key, _event(key, "198.51.100.1"))
    assert admission is not None
    redis = await get_redis()
    await redis.set(f"{KEY_PREFIX}{key}", "someone-else", ex=60)
    await audit_throttle.restore(admission)
    assert await redis.get(f"{KEY_PREFIX}{key}") == "someone-else"
    assert await redis.get(f"{KEY_PREFIX}{key}{COUNT_SUFFIX}") == "1"


# ---------------------------------------------------------------------------
# A row that cannot be stored: held by a request
# ---------------------------------------------------------------------------


class _App:
    """What ``AuditBatchMiddleware`` reads of the app: its dependency overrides."""

    def __init__(self, provider: Any) -> None:
        self.dependency_overrides = {get_db: provider}


class _Session:
    def __init__(self, added: list[SecurityAuditLog]) -> None:
        self.added = added

    def add_all(self, rows: Any) -> None:
        self.added.extend(rows)


async def _request(key: str, provider: Any) -> None:
    """One request through ``AuditBatchMiddleware`` whose handler records a throttled event under *key*."""

    async def handler(_scope: Any, _receive: Any, _send: Any) -> None:
        await audit_throttle.write(
            None,  # type: ignore[arg-type]
            key,
            AuditEvent.ON_BEHALF_OF_REFUSED,
            **_fields(key),
        )

    scope = {"type": "http", "headers": [], "client": ("203.0.113.50", 50000), "app": _App(provider)}
    await AuditBatchMiddleware(handler)(scope, None, None)  # type: ignore[arg-type]


async def test_the_flush_reports_a_failed_write() -> None:
    async def database_down() -> AsyncIterator[_Session]:
        yield _Session([])
        raise ConnectionError("database down")

    middleware = AuditBatchMiddleware(None)  # type: ignore[arg-type]
    assert await middleware._flush_events([_event("x")], _App(database_down)) is False


async def test_a_failed_flush_gives_the_held_rows_count_back() -> None:
    key = _key()
    await _repeat(key, ["198.51.100.1", "198.51.100.2", "198.51.100.2"])
    await _close_window(key)

    async def database_down() -> AsyncIterator[_Session]:
        yield _Session([])
        raise ConnectionError("database down")

    await _request(key, database_down)  # admitted with the count of 2; its row is lost
    redis = await get_redis()
    assert await redis.get(f"{KEY_PREFIX}{key}{COUNT_SUFFIX}") == "3"
    assert not await redis.exists(f"{KEY_PREFIX}{key}")

    written: list[SecurityAuditLog] = []

    async def database_up() -> AsyncIterator[_Session]:
        yield _Session(written)

    await _request(key, database_up)
    [row] = written
    assert row.details["suppressed"] == 3
    assert row.details["ips"] == ["198.51.100.2", "203.0.113.50"]
    assert row.ip_address == "203.0.113.50"


# ---------------------------------------------------------------------------
# Without Valkey
# ---------------------------------------------------------------------------


async def test_without_valkey_every_event_is_written_and_nothing_fails(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unavailable() -> Any:
        raise ConnectionError("Valkey is down")

    key = _key()
    monkeypatch.setattr(audit_throttle, "get_redis", unavailable)
    for _ in range(3):
        await audit_throttle.write(db_session, key, AuditEvent.ON_BEHALF_OF_REFUSED, **_fields(key))
    rows = await _rows(db_session, key)
    assert len(rows) == 3
    assert all("suppressed" not in row.details for row in rows)

    assert await _sweep_apart(db_engine) == 0
    admission = audit_throttle.Admission(key=key, row=_event(key), mark="m", taken=audit_throttle.Taken(2))
    await audit_throttle.restore(admission)  # logged, not raised


# ---------------------------------------------------------------------------
# Policies with a window of their own, uncounted policies (meeting_media_played)
# ---------------------------------------------------------------------------

UNCOUNTED = audit_throttle.Policy(window=3600, count=False)
UNCOUNTED_LOCAL = audit_throttle.Policy(window=3600, count=False, local_fallback=True)


async def test_an_uncounted_key_leaves_nothing_for_the_sweep(db_engine: AsyncEngine) -> None:
    key = _key()
    redis = await get_redis()
    assert await audit_throttle.admit(key, _event(key, "198.51.100.1"), policy=UNCOUNTED) is not None
    for _ in range(5):
        assert await audit_throttle.admit(key, _event(key, "198.51.100.2"), policy=UNCOUNTED) is None
    # The window lasts the policy's hour; no count, addresses, template or due entry wait.
    assert 3590 <= await redis.ttl(f"{KEY_PREFIX}{key}") <= 3600
    for suffix in (COUNT_SUFFIX, ADDRESSES_SUFFIX, ROW_SUFFIX):
        assert not await redis.exists(f"{KEY_PREFIX}{key}{suffix}")
    assert await redis.zscore(DUE_KEY, key) is None
    await _close_window(key)
    assert await _sweep_apart(db_engine) == 0
    # The next window's row carries no count.
    admission = await audit_throttle.admit(key, _event(key, "198.51.100.3"), policy=UNCOUNTED)
    assert admission is not None and "suppressed" not in admission.row["details"]


async def test_an_uncounted_row_that_cannot_be_stored_only_reopens_its_window(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = _key()
    redis = await get_redis()

    async def database_down(_session: Any, _row: dict) -> None:
        raise ConnectionError("database down")

    with monkeypatch.context() as patched:
        patched.setattr(audit_throttle, "_write_apart", database_down)
        await audit_throttle.write(db_session, key, AuditEvent.ON_BEHALF_OF_REFUSED, policy=UNCOUNTED, **_fields(key))
    assert not await redis.exists(f"{KEY_PREFIX}{key}")
    assert not await redis.exists(f"{KEY_PREFIX}{key}{COUNT_SUFFIX}")
    await audit_throttle.write(db_session, key, AuditEvent.ON_BEHALF_OF_REFUSED, policy=UNCOUNTED, **_fields(key))
    rows = await _rows(db_session, key)
    assert len(rows) == 1 and "suppressed" not in rows[0].details


async def test_a_local_fallback_keeps_one_row_per_key_and_window_without_valkey(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, other = _key(), _key()
    monkeypatch.setattr(audit_throttle, "LOCAL_WINDOWS", audit_throttle.OrderedDict())

    async def valkey_down() -> None:
        raise ConnectionError("Valkey is down")

    monkeypatch.setattr(audit_throttle, "get_redis", valkey_down)
    for _ in range(5):
        await audit_throttle.write(
            db_session, key, AuditEvent.ON_BEHALF_OF_REFUSED, policy=UNCOUNTED_LOCAL, **_fields(key)
        )
        await audit_throttle.write(
            db_session, other, AuditEvent.ON_BEHALF_OF_REFUSED, policy=UNCOUNTED_LOCAL, **_fields(other)
        )
    assert len(await _rows(db_session, key)) == 1
    assert len(await _rows(db_session, other)) == 1
    # A full table drops its oldest keys when a new one comes: those write again (more rows, never none).
    monkeypatch.setattr(audit_throttle, "MAX_LOCAL_WINDOWS", 1)
    third = _key()
    await audit_throttle.write(
        db_session, third, AuditEvent.ON_BEHALF_OF_REFUSED, policy=UNCOUNTED_LOCAL, **_fields(third)
    )
    assert len(await _rows(db_session, third)) == 1
    await audit_throttle.write(db_session, key, AuditEvent.ON_BEHALF_OF_REFUSED, policy=UNCOUNTED_LOCAL, **_fields(key))
    assert len(await _rows(db_session, key)) == 2
    # Without the fallback, every event is written while Valkey is down.
    for _ in range(2):
        await audit_throttle.write(db_session, key, AuditEvent.ON_BEHALF_OF_REFUSED, policy=UNCOUNTED, **_fields(key))
    assert len(await _rows(db_session, key)) == 4


async def test_a_late_valkey_answer_does_not_leave_an_uncounted_window_without_a_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The script ran (the window is open) but the answer came after the wait: the window is given back."""
    key = _key()
    redis = await get_redis()
    real_wait_for = asyncio.wait_for

    async def too_late(awaitable: Any, _wait: float) -> Any:
        await awaitable  # the script runs and opens the window...
        raise TimeoutError  # ...but the throttle stopped waiting

    monkeypatch.setattr(audit_throttle.asyncio, "wait_for", too_late)
    monkeypatch.setattr(audit_throttle, "LOCAL_WINDOWS", audit_throttle.OrderedDict())
    assert await audit_throttle.admit(key, _event(key), policy=UNCOUNTED_LOCAL) is not None
    await asyncio.gather(*audit_throttle._BACKGROUND)  # the give-back runs in the background
    monkeypatch.setattr(audit_throttle.asyncio, "wait_for", real_wait_for)
    assert not await redis.exists(f"{KEY_PREFIX}{key}")
    # So the next event, with Valkey answering, is admitted rather than left out for the hour.
    assert await audit_throttle.admit(key, _event(key), policy=UNCOUNTED_LOCAL) is not None


async def test_a_counted_policy_with_its_own_window_counts_into_the_next_row(db_session: AsyncSession) -> None:
    policy = audit_throttle.Policy(window=300, count_ttl=600)
    key = _key()
    redis = await get_redis()
    assert await audit_throttle.admit(key, _event(key, "198.51.100.1"), policy=policy) is not None
    assert 290 <= await redis.ttl(f"{KEY_PREFIX}{key}") <= 300
    for _ in range(3):
        assert await audit_throttle.admit(key, _event(key, "198.51.100.2"), policy=policy) is None
    assert await redis.get(f"{KEY_PREFIX}{key}{COUNT_SUFFIX}") == "3"
    await _close_window(key)
    admission = await audit_throttle.admit(key, _event(key, "198.51.100.3"), policy=policy)
    assert admission is not None
    assert _counted(admission.row["details"])["suppressed"] == 3
    await audit_throttle.ack(admission.mark or "")


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"window": 0}, "window"),
        ({"window": 3600, "count_ttl": 1800}, "count_ttl must be at least the window"),
        ({"local_fallback": True}, "local_fallback is for uncounted events"),
    ],
)
async def test_a_policy_refuses_settings_that_would_lose_or_flood_rows(fields: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        audit_throttle.Policy(**fields)
    # An uncounted window longer than its count TTL is fine: nothing is counted.
    audit_throttle.Policy(window=3600, count_ttl=60, count=False)
