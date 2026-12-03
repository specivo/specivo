"""Throttled audit rows: claims survive a killed taker, rows say when, and the latest address is kept.

- **Claim and acknowledge.** Taking a count moves it into a claim that is
  dropped once its row is committed. A sweep or a request killed between
  taking and committing (or a Valkey answer that came after the throttle
  stopped waiting) loses nothing: the sweep gives the claim back after its
  TTL and the count is written once. A row that was committed but whose
  claim could not be dropped is not counted again. Concurrent sweeps give a
  claim back once.
- **Time span.** Every row that carries a count says when its events
  happened (``first_at``/``last_at``, Valkey's clock): summary rows, overflow
  rows, the key's next row, and after a count was given back.
- **Latest address.** A full address set never crowds out the latest address.

Every audit read is scoped to the rows this test inserted; every Valkey key is unique to the test.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.core.audit_batch import AuditBatchMiddleware
from specivo.core.database import get_db
from specivo.core.redis import get_redis
from specivo.core.refused_credential import audit_refused_credential
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import audit_throttle, audit_throttle_sweep
from specivo.services.audit_throttle import CLAIMS_KEY, COUNT_SUFFIX, DUE_KEY, KEY_PREFIX, PER_ADDRESS_DUE_KEY
from specivo.services.security_audit_service import AuditEvent, bind_audit_context, reset_audit_context
from specivo.testing.conftest_base import only_own_audit_rows

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

EVENT = str(AuditEvent.ON_BEHALF_OF_REFUSED)
#: A claim TTL short enough to wait out in a test.
SHORT_TTL = 1


@pytest.fixture(autouse=True)
def _own_valkey(db_session: AsyncSession) -> None:
    """Every test takes ``db_session``, whose teardown empties this worker's Valkey database."""


@pytest.fixture
def short_claims(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audit_throttle, "CLAIM_TTL_SECONDS", SHORT_TTL)


def _key() -> str:
    return f"{EVENT}:claim-test:{uuid.uuid4().hex}"


def _event(key: str, ip: str | None = None) -> dict[str, Any]:
    return {
        "event_type": EVENT,
        "user_id": None,
        "permission": "manage_meetings",
        "details": {"reason": "on_behalf_of_not_permitted", "test_key": key},
        "ip_address": ip,
    }


def _fields(key: str) -> dict[str, Any]:
    event = _event(key)
    return {k: event[k] for k in ("user_id", "permission", "details")}


async def _rows(db: AsyncSession, key: str) -> list[SecurityAuditLog]:
    stmt = only_own_audit_rows(
        select(SecurityAuditLog)
        .where(SecurityAuditLog.event_type == EVENT)
        .order_by(SecurityAuditLog.id)
        .execution_options(populate_existing=True)
    )
    return [row for row in (await db.execute(stmt)).scalars() if row.details.get("test_key") == key]


async def _overflow_rows(db: AsyncSession) -> list[SecurityAuditLog]:
    stmt = only_own_audit_rows(
        select(SecurityAuditLog)
        .where(SecurityAuditLog.event_type == AuditEvent.AUTH_FAILURE.value)
        .order_by(SecurityAuditLog.id)
        .execution_options(populate_existing=True)
    )
    return [row for row in (await db.execute(stmt)).scalars() if row.details.get("overflow")]


async def _close_window(key: str, due_key: str = DUE_KEY) -> None:
    """End the key's window as if its minute had passed (and make it due, if it is waiting)."""
    redis = await get_redis()
    await redis.delete(f"{KEY_PREFIX}{key}")
    now, _ = await redis.time()
    await redis.zadd(due_key, {key: now}, xx=True)


async def _repeat(key: str, ips: list[str | None]) -> None:
    """The first event opens the window; the others are left out and counted."""
    first, *rest = ips
    assert await audit_throttle.admit(key, _event(key, first)) is not None
    for ip in rest:
        assert await audit_throttle.admit(key, _event(key, ip)) is None


async def _sweep(engine: AsyncEngine) -> int:
    async with AsyncSession(engine, expire_on_commit=False) as session:
        return await audit_throttle_sweep.sweep(session)


async def _killed_sweep(engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    """A sweep killed after it took a count, before its row was committed."""

    async def killed(_session: AsyncSession, _row: dict) -> bool:
        raise asyncio.CancelledError

    with monkeypatch.context() as patched:
        patched.setattr(audit_throttle_sweep, "_store", killed)
        with pytest.raises(asyncio.CancelledError):
            await _sweep(engine)


async def _valkey_now() -> datetime:
    seconds, _ = await (await get_redis()).time()
    return datetime.fromtimestamp(seconds, UTC)


def _span(row: SecurityAuditLog) -> tuple[datetime, datetime]:
    return datetime.fromisoformat(row.details["first_at"]), datetime.fromisoformat(row.details["last_at"])


async def _let_claims_expire() -> None:
    """Wait out :data:`SHORT_TTL` (the claims were taken with it)."""
    await asyncio.sleep(SHORT_TTL + 0.2)


async def _make_claims_due() -> None:
    """Move every claim to now, as if its TTL had passed (deterministic, unlike a wait under load)."""
    redis = await get_redis()
    names = await redis.zrange(CLAIMS_KEY, 0, -1)
    if names:
        await redis.zadd(CLAIMS_KEY, dict.fromkeys(names, 0), xx=True)


# ---------------------------------------------------------------------------
# Claim and acknowledge
# ---------------------------------------------------------------------------


async def test_a_sweep_killed_after_claiming_loses_no_count(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = _key()
    await _repeat(key, ["198.51.100.1", "198.51.100.2", "198.51.100.3", "198.51.100.3"])
    await _close_window(key)

    await _killed_sweep(db_engine, monkeypatch)
    redis = await get_redis()
    assert not await redis.exists(f"{KEY_PREFIX}{key}{COUNT_SUFFIX}")  # taken, held only by the claim
    assert await redis.zcard(CLAIMS_KEY) == 1

    assert await _sweep(db_engine) == 0  # the claim's TTL has not passed: it may still be committing
    assert await _rows(db_session, key) == []

    await _make_claims_due()
    assert await _sweep(db_engine) == 1
    [row] = await _rows(db_session, key)
    assert row.details["suppressed"] == 3 and row.details["summary"] is True
    assert row.details["ips"] == ["198.51.100.2", "198.51.100.3"]
    assert await redis.zcard(CLAIMS_KEY) == 0

    # Written once: nothing is left for a later sweep or for the key's next row.
    assert await _sweep(db_engine) == 0
    admission = await audit_throttle.admit(key, _event(key, "198.51.100.1"))
    assert admission is not None and admission.suppressed == 0
    assert len(await _rows(db_session, key)) == 1


async def test_an_overflow_count_survives_a_killed_sweep(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(audit_throttle, "MAX_PER_ADDRESS_DUE", 1)
    for ip in ("198.51.100.141", "198.51.100.142"):
        for _ in range(4):
            await audit_refused_credential(db_session, "invalid_jwt", ip_address=ip)

    await _killed_sweep(db_engine, monkeypatch)  # killed on the overflow row, the first it writes
    assert not await (await get_redis()).exists(f"{audit_throttle.OVERFLOW_PREFIX}auth_failure")

    await _make_claims_due()
    await _close_window("auth_failure:198.51.100.141:invalid_jwt", PER_ADDRESS_DUE_KEY)
    assert await _sweep(db_engine) == 2  # the overflow row and the indexed key's summary
    [overflow] = await _overflow_rows(db_session)
    assert overflow.details["suppressed"] == 3
    assert overflow.details["ips"] == ["198.51.100.142"]


async def test_a_valkey_answer_after_the_wait_loses_no_count(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The script ran, took the count, and answered after ``admit`` stopped waiting: the row has no count."""
    key = _key()
    await _repeat(key, ["198.51.100.1", "198.51.100.4", "198.51.100.4"])
    await _close_window(key)
    real = await get_redis()

    class Late:
        async def eval(self, *args: Any) -> Any:
            answer = await real.eval(*args)
            await asyncio.sleep(1)
            return answer

    async def late() -> Late:
        return Late()

    with monkeypatch.context() as patched:
        patched.setattr(audit_throttle, "get_redis", late)
        patched.setattr(audit_throttle, "VALKEY_TIMEOUT_SECONDS", 0.2)
        token = bind_audit_context([], ip_address="198.51.100.5")
        try:
            await audit_throttle.write(db_session, key, AuditEvent.ON_BEHALF_OF_REFUSED, **_fields(key))
        finally:
            reset_audit_context(token)
    [written] = await _rows(db_session, key)
    assert "suppressed" not in written.details  # written as it is, without the count the script took

    await _make_claims_due()
    await _close_window(key)  # the late script opened a window: let it pass
    assert await _sweep(db_engine) == 1
    summary = (await _rows(db_session, key))[-1]
    assert summary.details["suppressed"] == 2 and summary.details["summary"] is True


async def test_a_committed_summary_whose_claim_was_not_dropped_is_not_counted_again(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = _key()
    await _repeat(key, ["198.51.100.1", "198.51.100.6", "198.51.100.6"])
    await _close_window(key)

    async def ack_lost(*_claims: str, wait: float = 0) -> None:
        """Valkey failed after the commit: the claim stays."""

    with monkeypatch.context() as patched:
        patched.setattr(audit_throttle, "ack", ack_lost)
        assert await _sweep(db_engine) == 1
    redis = await get_redis()
    assert await redis.zcard(CLAIMS_KEY) == 1
    [row] = await _rows(db_session, key)
    assert row.details["throttle_claim"]

    await _make_claims_due()
    assert await _sweep(db_engine) == 0  # its row names the claim: only dropped
    assert await redis.zcard(CLAIMS_KEY) == 0
    assert not await redis.exists(f"{KEY_PREFIX}{key}{COUNT_SUFFIX}")
    admission = await audit_throttle.admit(key, _event(key, "198.51.100.1"))
    assert admission is not None and admission.suppressed == 0
    assert len(await _rows(db_session, key)) == 1


async def test_a_committed_row_whose_claim_was_not_dropped_is_not_counted_again(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same on the key's next row, written at once outside a request."""
    key = _key()
    await _repeat(key, ["198.51.100.1", "198.51.100.7"])
    await _close_window(key)

    async def ack_lost(*_claims: str, wait: float = 0) -> None:
        """Valkey failed after the commit: the claim stays."""

    with monkeypatch.context() as patched:
        patched.setattr(audit_throttle, "ack", ack_lost)
        await audit_throttle.write(db_session, key, AuditEvent.ON_BEHALF_OF_REFUSED, **_fields(key))
    [row] = await _rows(db_session, key)
    assert row.details["suppressed"] == 1

    await _make_claims_due()
    await _close_window(key)
    assert await _sweep(db_engine) == 0
    assert await (await get_redis()).zcard(CLAIMS_KEY) == 0
    assert len(await _rows(db_session, key)) == 1


async def test_concurrent_sweeps_give_a_claim_back_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = [_key() for _ in range(3)]
    for n, key in enumerate(keys):
        await _repeat(key, ["198.51.100.1", *["198.51.100.8"] * (n + 2)])
        await _close_window(key)
    for _ in keys:  # each killed sweep takes one count and dies
        with monkeypatch.context() as patched:
            patched.setattr(audit_throttle_sweep, "SWEEP_LIMIT", 1)
            await _killed_sweep(db_engine, monkeypatch)
    assert await (await get_redis()).zcard(CLAIMS_KEY) == 3

    await _make_claims_due()
    written = await asyncio.gather(*(_sweep(db_engine) for _ in range(4)))
    assert sum(written) == 3
    for n, key in enumerate(keys):
        [row] = await _rows(db_session, key)
        assert row.details["suppressed"] == n + 2
    assert await _sweep(db_engine) == 0


async def test_the_claims_index_is_capped(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """Past :data:`MAX_CLAIMS` a count is taken without a claim: rows still carry it, the index stays bounded."""
    monkeypatch.setattr(audit_throttle, "MAX_CLAIMS", 1)
    first, second = _key(), _key()
    for key in (first, second):
        await _repeat(key, ["198.51.100.1", "198.51.100.9"])
        await _close_window(key)
    held = await audit_throttle.admit(first, _event(first, "198.51.100.1"))
    unheld = await audit_throttle.admit(second, _event(second, "198.51.100.1"))
    assert held is not None and held.claimed and held.row["details"]["throttle_claim"] == held.mark
    assert unheld is not None and not unheld.claimed and "throttle_claim" not in unheld.row["details"]
    assert unheld.suppressed == 1
    assert await (await get_redis()).zcard(CLAIMS_KEY) == 1


async def test_a_stored_row_drops_its_claim(db_session: AsyncSession) -> None:
    key = _key()
    await _repeat(key, ["198.51.100.1", "198.51.100.10"])
    await _close_window(key)
    await audit_throttle.write(db_session, key, AuditEvent.ON_BEHALF_OF_REFUSED, **_fields(key))
    redis = await get_redis()
    assert await redis.zcard(CLAIMS_KEY) == 0
    assert [name async for name in redis.scan_iter(f"{audit_throttle.CLAIM_PREFIX}*")] == []


# ---------------------------------------------------------------------------
# Time span
# ---------------------------------------------------------------------------


async def test_a_summary_row_says_when_its_events_happened(db_engine: AsyncEngine, db_session: AsyncSession) -> None:
    key = _key()
    before = await _valkey_now()
    await _repeat(key, ["198.51.100.1", "198.51.100.11"])
    await asyncio.sleep(1.1)  # the span is written to the second
    await _repeat_left_out(key, "198.51.100.11")
    after = await _valkey_now()
    await _close_window(key)

    assert await _sweep(db_engine) == 1
    [row] = await _rows(db_session, key)
    first, last = _span(row)
    assert before <= first < last <= after


async def _repeat_left_out(key: str, ip: str) -> None:
    assert await audit_throttle.admit(key, _event(key, ip)) is None


async def test_the_next_row_says_when_its_left_out_events_happened(db_session: AsyncSession) -> None:
    key = _key()
    before = await _valkey_now()
    await _repeat(key, ["198.51.100.1", "198.51.100.12", "198.51.100.12"])
    after = await _valkey_now()
    await _close_window(key)
    admission = await audit_throttle.admit(key, _event(key, "198.51.100.1"))
    assert admission is not None
    first, last = (datetime.fromisoformat(admission.row["details"][name]) for name in ("first_at", "last_at"))
    assert before <= first <= last <= after


async def test_a_row_with_nothing_left_out_has_no_span(db_session: AsyncSession) -> None:
    key = _key()
    admission = await audit_throttle.admit(key, _event(key, "198.51.100.1"))
    assert admission is not None
    assert not {"first_at", "last_at", "throttle_claim"} & admission.row["details"].keys()


async def test_the_span_survives_a_failed_summary_row(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = _key()
    await _repeat(key, ["198.51.100.1", "198.51.100.13"])
    await asyncio.sleep(1.1)
    await _repeat_left_out(key, "198.51.100.13")
    await _close_window(key)

    async def broken(_session: AsyncSession, row: dict) -> bool:
        spans.append((row["details"]["first_at"], row["details"]["last_at"]))
        return False

    spans: list[tuple[str, str]] = []
    with monkeypatch.context() as patched:
        patched.setattr(audit_throttle_sweep, "_store", broken)
        assert await _sweep(db_engine) == 0

    assert await _sweep(db_engine) == 1
    [row] = await _rows(db_session, key)
    assert (row.details["first_at"], row.details["last_at"]) == spans[0]
    assert row.details["first_at"] < row.details["last_at"]


async def test_the_span_survives_a_killed_sweep(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = _key()
    before = await _valkey_now()
    await _repeat(key, ["198.51.100.1", "198.51.100.14", "198.51.100.14"])
    after = await _valkey_now()
    await _close_window(key)
    await _killed_sweep(db_engine, monkeypatch)
    await _make_claims_due()

    assert await _sweep(db_engine) == 1
    [row] = await _rows(db_session, key)
    first, last = _span(row)
    assert before <= first <= last <= after


async def test_a_failed_insert_gives_back_the_span_with_the_lost_event(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The count goes back with the lost event itself: the span then ends at that event."""
    key = _key()
    before = await _valkey_now()
    await _repeat(key, ["198.51.100.1", "198.51.100.15"])
    await _close_window(key)
    await asyncio.sleep(1.1)

    async def database_down(_session: Any, _row: dict) -> None:
        raise ConnectionError("database down")

    with monkeypatch.context() as patched:
        patched.setattr(audit_throttle, "_write_apart", database_down)
        token = bind_audit_context([], ip_address="198.51.100.16")
        try:
            await audit_throttle.write(db_session, key, AuditEvent.ON_BEHALF_OF_REFUSED, **_fields(key))
        finally:
            reset_audit_context(token)
    after = await _valkey_now()
    assert await (await get_redis()).zcard(CLAIMS_KEY) == 0  # given back with the claim, in one step

    assert await _sweep(db_engine) == 1
    [row] = await _rows(db_session, key)
    assert row.details["suppressed"] == 2
    assert row.details["ips"] == ["198.51.100.15", "198.51.100.16"]
    first, last = _span(row)
    assert before <= first < last <= after


async def test_an_overflow_row_says_when_its_events_happened(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(audit_throttle, "MAX_PER_ADDRESS_DUE", 1)
    before = await _valkey_now()
    for ip in ("198.51.100.151", "198.51.100.152"):
        for _ in range(3):
            await audit_refused_credential(db_session, "invalid_jwt", ip_address=ip)
    after = await _valkey_now()

    assert await _sweep(db_engine) == 1
    [overflow] = await _overflow_rows(db_session)
    first, last = _span(overflow)
    assert before <= first <= last <= after


# ---------------------------------------------------------------------------
# Latest address
# ---------------------------------------------------------------------------


async def test_the_latest_address_is_kept_when_the_set_is_full(db_session: AsyncSession) -> None:
    key = _key()
    decoys = [f"203.0.113.{n}" for n in range(1, 16)]
    await _repeat(key, ["198.51.100.1", *decoys, "198.51.100.17"])
    await _close_window(key)

    admission = await audit_throttle.admit(key, _event(key, "198.51.100.1"))
    assert admission is not None
    details = admission.row["details"]
    assert details["suppressed"] == len(decoys) + 1
    assert "198.51.100.17" in details["ips"]
    assert len(details["ips"]) == audit_throttle.MAX_ADDRESSES
    assert details["ips"] == sorted([*decoys[: audit_throttle.MAX_ADDRESSES - 1], "198.51.100.17"])
    assert details["ips_omitted"] is True


async def test_a_latest_address_given_back_never_replaces_a_newer_one(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A summary row that fails gives its addresses back after newer events came: the newer address stays latest."""
    key = _key()
    decoys = [f"203.0.113.{n}" for n in range(20, 30)]
    await _repeat(key, ["198.51.100.1", *decoys, "198.51.100.18"])
    await _close_window(key)
    tail = await audit_throttle_sweep._claim_tail(await get_redis(), key)
    assert tail is not None
    await _repeat(key, ["198.51.100.1", "198.51.100.19"])  # newer events, in a window of their own
    await audit_throttle.give_back(key, "", tail.taken, json.dumps({"event_type": EVENT}), claim=tail.claim)
    await _close_window(key)

    admission = await audit_throttle.admit(key, _event(key, "198.51.100.1"))
    assert admission is not None
    details = admission.row["details"]
    assert details["suppressed"] == len(decoys) + 2
    assert "198.51.100.19" in details["ips"] and details["ips_omitted"] is True
    assert len(details["ips"]) == audit_throttle.MAX_ADDRESSES


@pytest.mark.usefixtures("short_claims")
async def test_a_claim_comes_back_once_its_short_ttl_has_passed(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real wait: a claim taken with a TTL of one second is given back by a sweep after it."""
    key = _key()
    await _repeat(key, ["198.51.100.1", "198.51.100.20", "198.51.100.20"])
    await _close_window(key)
    await _killed_sweep(db_engine, monkeypatch)

    await _let_claims_expire()
    assert await _sweep(db_engine) == 1
    [row] = await _rows(db_session, key)
    assert row.details["suppressed"] == 2
    assert await (await get_redis()).zcard(CLAIMS_KEY) == 0


async def test_a_request_drops_the_claims_of_the_rows_it_stored(db_session: AsyncSession) -> None:
    key = _key()
    await _repeat(key, ["198.51.100.1", "198.51.100.21"])
    await _close_window(key)
    written: list[SecurityAuditLog] = []

    class Session:
        def add_all(self, rows: Any) -> None:
            written.extend(rows)

    async def database_up() -> Any:
        yield Session()

    class App:
        dependency_overrides = {get_db: database_up}

    async def handler(_scope: Any, _receive: Any, _send: Any) -> None:
        await audit_throttle.write(None, key, AuditEvent.ON_BEHALF_OF_REFUSED, **_fields(key))  # type: ignore[arg-type]

    scope = {"type": "http", "headers": [], "client": ("203.0.113.60", 50000), "app": App()}
    await AuditBatchMiddleware(handler)(scope, None, None)  # type: ignore[arg-type]

    [row] = written
    assert row.details["suppressed"] == 1 and row.details["throttle_claim"]
    assert await (await get_redis()).zcard(CLAIMS_KEY) == 0


async def test_a_restore_after_the_sweep_gave_the_claim_back_adds_only_the_lost_event(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """A write that failed after the claim's TTL: the sweep gave the count back already, so it is not given twice."""
    key = _key()
    await _repeat(key, ["198.51.100.1", "198.51.100.22", "198.51.100.22"])
    await _close_window(key)
    admission = await audit_throttle.admit(key, _event(key, "198.51.100.23"))
    assert admission is not None and admission.claimed and admission.suppressed == 2

    await _make_claims_due()
    assert await _sweep(db_engine) == 0  # given back; the admission's window is still open
    redis = await get_redis()
    assert await redis.get(f"{KEY_PREFIX}{key}{COUNT_SUFFIX}") == "2"

    await audit_throttle.restore(admission)  # its row could not be stored after all
    assert await redis.get(f"{KEY_PREFIX}{key}{COUNT_SUFFIX}") == "3"


async def test_an_unreadable_claim_never_blocks_the_others(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    redis = await get_redis()
    bad = f"{audit_throttle.CLAIM_PREFIX}unreadable"
    await redis.hset(bad, mapping={"kind": "key"})  # no count, no time
    key = _key()
    await _repeat(key, ["198.51.100.1", "198.51.100.24"])
    await _close_window(key)
    await _killed_sweep(db_engine, monkeypatch)
    await redis.zadd(CLAIMS_KEY, {bad: 0})
    await _make_claims_due()

    assert await _sweep(db_engine) == 1
    [row] = await _rows(db_session, key)
    assert row.details["suppressed"] == 1
    now, _ = await redis.time()
    assert await redis.zscore(CLAIMS_KEY, bad) > now  # put back, not dropped and not in the way


async def test_a_failed_claim_check_does_not_stop_the_sweep(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    killed, stopped = _key(), _key()
    await _repeat(killed, ["198.51.100.1", "198.51.100.25"])
    await _close_window(killed)
    await _killed_sweep(db_engine, monkeypatch)
    await _make_claims_due()
    await _repeat(stopped, ["198.51.100.1", "198.51.100.26"])
    await _close_window(stopped)

    async def unreachable(_session: AsyncSession, _claims: list) -> set[str]:
        raise ConnectionError("statement timeout")

    with monkeypatch.context() as patched:
        patched.setattr(audit_throttle_sweep, "_stored_claims", unreachable)
        assert await _sweep(db_engine) == 1  # the stopped key's summary; the claim waits
    assert [row.details["suppressed"] for row in await _rows(db_session, stopped)] == [1]
    assert await (await get_redis()).zcard(CLAIMS_KEY) == 1

    assert await _sweep(db_engine) == 1
    assert [row.details["suppressed"] for row in await _rows(db_session, killed)] == [1]
