"""The audit throttle without Valkey for counted policies, claim records per policy, the claim index, the address cap.

- **Local counts.** A counted policy with ``local_fallback`` keeps its window
  and its count in the process while Valkey is down: one row per window, the
  repeats it left out carried by the key's next row (in this process, with
  Valkey back or not); a dropped key's count is lost and logged.
- **Claim records** of a per-address count live its hour, not a week; the
  claims index is never cut shorter by them.
- **The claim lookup** reads committed rows naming a claim through the
  partial expression index and still finds them.
- **The address cap**: the first addresses of a caller window are rows of
  their own, the rest one counted key with their addresses.

Every audit read is scoped to this test's rows; every Valkey key is unique to the test.
"""

from __future__ import annotations

import logging
import uuid
from collections import OrderedDict
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.redis import get_redis
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import audit_address_cap, audit_throttle, audit_throttle_local, audit_throttle_sweep
from specivo.services.audit_throttle import CLAIMS_KEY, KEY_PREFIX, Taken
from specivo.services.security_audit_service import AuditEvent, bounded_log
from specivo.testing.conftest_base import only_own_audit_rows

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

EVENT = AuditEvent.ON_BEHALF_OF_REFUSED
COUNTED_LOCAL = audit_throttle.Policy(window=60, local_fallback=True)


@pytest.fixture(autouse=True)
def _fresh_local_state(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """Empty in-process windows and counts; ``db_session`` empties this worker's Valkey database at teardown."""
    monkeypatch.setattr(audit_throttle_local, "LOCAL_WINDOWS", OrderedDict())
    monkeypatch.setattr(audit_throttle_local, "LOCAL_COUNTS", {})
    monkeypatch.setattr(audit_throttle_local, "_flush", None)


def _key() -> str:
    return f"{EVENT}:local-test:{uuid.uuid4().hex}"


def _fields(key: str, ip: str = "198.51.100.1") -> dict[str, Any]:
    return {"details": {"test_key": key}, "ip_address": ip}


async def _rows(db: AsyncSession, key: str) -> list[SecurityAuditLog]:
    stmt = only_own_audit_rows(
        select(SecurityAuditLog)
        .where(SecurityAuditLog.event_type == str(EVENT))
        .order_by(SecurityAuditLog.id)
        .execution_options(populate_existing=True)
    )
    return [row for row in (await db.execute(stmt)).scalars() if row.details.get("test_key") == key]


def _valkey_down(monkeypatch: pytest.MonkeyPatch) -> None:
    async def down() -> None:
        raise ConnectionError("Valkey is down")

    monkeypatch.setattr(audit_throttle, "get_redis", down)


def _expire_local_window(key: str) -> None:
    audit_throttle_local.LOCAL_WINDOWS[key] = 0.0


# ---------------------------------------------------------------------------
# Local counts
# ---------------------------------------------------------------------------


async def test_a_counted_local_fallback_writes_one_row_and_counts_the_rest(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = _key()
    _valkey_down(monkeypatch)
    for n in range(50):
        await audit_throttle.write(db_session, key, EVENT, policy=COUNTED_LOCAL, **_fields(key, f"198.51.100.{n}"))
    rows = await _rows(db_session, key)
    assert len(rows) == 1 and "suppressed" not in rows[0].details
    kept = audit_throttle_local.LOCAL_COUNTS[key].taken
    assert kept.events == 49
    # Addresses are capped as in Valkey: the first nine, the marker, and the latest apart.
    assert len(kept.members) == audit_throttle.MAX_ADDRESSES and "+" in kept.members
    assert kept.latest == "198.51.100.49"

    _expire_local_window(key)
    await audit_throttle.write(db_session, key, EVENT, policy=COUNTED_LOCAL, **_fields(key))
    rows = await _rows(db_session, key)
    assert len(rows) == 2
    details = rows[1].details
    assert details["suppressed"] == 49 and details["ips_omitted"] is True
    assert "198.51.100.49" in details["ips"] and details["first_at"] <= details["last_at"]
    assert key not in audit_throttle_local.LOCAL_COUNTS


async def test_a_local_count_rides_on_the_next_row_once_valkey_is_back(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = _key()
    with monkeypatch.context() as patched:
        _valkey_down(patched)
        for _ in range(4):
            await audit_throttle.write(db_session, key, EVENT, policy=COUNTED_LOCAL, **_fields(key))
    assert audit_throttle_local.LOCAL_COUNTS[key].taken.events == 3
    await audit_throttle.write(db_session, key, EVENT, policy=COUNTED_LOCAL, **_fields(key, "198.51.100.7"))
    rows = await _rows(db_session, key)
    assert [row.details.get("suppressed") for row in rows] == [None, 3]
    assert rows[1].details["ips"] == ["198.51.100.1"]
    assert key not in audit_throttle_local.LOCAL_COUNTS


async def test_a_local_row_that_cannot_be_stored_keeps_its_count_in_the_process(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = _key()
    _valkey_down(monkeypatch)
    for _ in range(3):
        await audit_throttle.write(db_session, key, EVENT, policy=COUNTED_LOCAL, **_fields(key))
    _expire_local_window(key)

    async def database_down(_session: Any, _row: dict) -> None:
        raise ConnectionError("database down")

    with monkeypatch.context() as patched:
        patched.setattr(audit_throttle, "_write_apart", database_down)
        await audit_throttle.write(db_session, key, EVENT, policy=COUNTED_LOCAL, **_fields(key))
    # The two counted events and the lost one wait for the key's next row.
    assert audit_throttle_local.LOCAL_COUNTS[key].taken.events == 3


async def test_a_dropped_local_key_loses_its_count_with_a_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    key, other = _key(), _key()
    monkeypatch.setattr(audit_throttle_local, "MAX_LOCAL_WINDOWS", 1)
    assert audit_throttle_local.admit(key, 60)
    audit_throttle_local.count(key, "198.51.100.1", "{}", COUNTED_LOCAL)
    with caplog.at_level(logging.WARNING, logger=audit_throttle_local.__name__):
        assert audit_throttle_local.admit(other, 60)
    assert key not in audit_throttle_local.LOCAL_COUNTS
    assert "1 left-out event(s) counted in this process were lost" in caplog.text


async def test_counts_of_a_worker_go_to_valkey_once_it_answers_and_the_sweep_writes_them(
    db_engine: Any, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Worker A counted while Valkey was down; A's next answer for any key moves the count; the sweep writes it."""
    key, other = _key(), _key()
    with monkeypatch.context() as patched:
        _valkey_down(patched)
        for n in range(4):
            await audit_throttle.write(db_session, key, EVENT, policy=COUNTED_LOCAL, **_fields(key, f"198.51.100.{n}"))
    assert audit_throttle_local.LOCAL_COUNTS[key].taken.events == 3
    # Valkey is back: a row of another key is the first answer in this process.
    await audit_throttle.write(db_session, other, EVENT, policy=COUNTED_LOCAL, **_fields(other))
    flush = audit_throttle_local._flush
    assert flush is not None
    assert await flush == 3
    assert audit_throttle_local.LOCAL_COUNTS == {}

    # No other event of the key: its window ends and the sweep writes the count.
    redis = await get_redis()
    await redis.delete(f"{KEY_PREFIX}{key}")
    now, _ = await redis.time()
    await redis.zadd(audit_throttle.DUE_KEY, {key: now}, xx=True)
    async with AsyncSession(db_engine, expire_on_commit=False) as session:
        assert await audit_throttle_sweep.sweep(session) >= 1
    summary = (await _rows(db_session, key))[-1]
    assert summary.details["suppressed"] == 3 and summary.details["summary"] is True
    assert set(summary.details["ips"]) == {"198.51.100.1", "198.51.100.2", "198.51.100.3"}


async def test_a_count_still_here_at_shutdown_is_moved_or_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    key = _key()
    assert audit_throttle_local.admit(key, 60)
    audit_throttle_local.count(key, "198.51.100.1", "{}", COUNTED_LOCAL)
    _valkey_down(monkeypatch)
    with caplog.at_level(logging.WARNING, logger=audit_throttle_local.__name__):
        await audit_throttle_local.flush_at_shutdown()
    assert "1 left-out event(s) counted in this process were lost (the worker stopped)" in caplog.text


async def test_a_restore_for_a_key_with_no_local_window_keeps_nothing(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The table stays bounded: a count with no window to wait in is lost, with the lost event, and logged."""
    key = _key()
    admission = audit_throttle.Admission(
        key=key,
        row=audit_throttle.event_of(key, EVENT, _fields(key)),
        taken=Taken().plus("198.51.100.4", "100.000000"),
        at="101.000000",
        policy=COUNTED_LOCAL,
    )
    with caplog.at_level(logging.WARNING, logger=audit_throttle_local.__name__):
        await audit_throttle.restore(admission)
    assert key not in audit_throttle_local.LOCAL_COUNTS
    assert "2 left-out event(s) counted in this process were lost" in caplog.text


def test_taken_joined_keeps_the_latest_address_of_the_later_events() -> None:
    older = Taken(2, ("198.51.100.1",), "198.51.100.2", "100.000000", "110.000000")
    newer = Taken(3, (), "198.51.100.9", "120.000000", "130.000000")
    joined = older.joined(newer)
    assert joined.events == 5 and joined.latest == "198.51.100.9"
    assert set(joined.members) == {"198.51.100.1", "198.51.100.2"}
    assert (joined.first, joined.last) == ("100.000000", "130.000000")
    assert newer.joined(older) == joined
    assert older.joined(Taken()) is older and Taken().joined(newer) is newer


# ---------------------------------------------------------------------------
# Claim records and the claim index
# ---------------------------------------------------------------------------


async def test_a_per_address_claim_lives_its_hour_and_never_shortens_the_index(db_session: AsyncSession) -> None:
    redis = await get_redis()
    long_key, short_key = _key(), _key()
    per_address = audit_throttle.Policy(
        key_columns=("ip_address",),
        addresses=False,
        count_ttl=audit_throttle.PER_ADDRESS_COUNT_TTL_SECONDS,
        due_key=audit_throttle.PER_ADDRESS_DUE_KEY,
    )
    marks = []
    for key, policy in ((long_key, audit_throttle.DEFAULT_POLICY), (short_key, per_address)):
        event = audit_throttle.event_of(key, EVENT, _fields(key))
        assert await audit_throttle.admit(key, event, policy=policy) is not None
        assert await audit_throttle.admit(key, event, policy=policy) is None
        await redis.delete(f"{KEY_PREFIX}{key}")
        admission = await audit_throttle.admit(key, event, policy=policy)
        assert admission is not None and admission.claimed
        marks.append(admission.mark)
    long_ttl = await redis.ttl(audit_throttle.claim_key(marks[0]))
    short_ttl = await redis.ttl(audit_throttle.claim_key(marks[1]))
    assert audit_throttle.COUNT_TTL_SECONDS - 10 <= long_ttl <= audit_throttle.COUNT_TTL_SECONDS
    assert (
        audit_throttle.PER_ADDRESS_COUNT_TTL_SECONDS - 10 <= short_ttl <= audit_throttle.PER_ADDRESS_COUNT_TTL_SECONDS
    )
    assert await redis.ttl(CLAIMS_KEY) >= audit_throttle.COUNT_TTL_SECONDS - 10
    await audit_throttle.ack(*(mark for mark in marks if mark))


async def test_the_claim_lookup_finds_committed_rows_through_the_partial_index(db_session: AsyncSession) -> None:
    mark, other = uuid.uuid4().hex[:16], uuid.uuid4().hex[:16]
    db_session.add(bounded_log({"event_type": str(EVENT), "details": {"throttle_claim": mark}}))
    await db_session.flush()
    now = (await db_session.execute(text("SELECT extract(epoch FROM now())"))).scalar_one()
    claims = [audit_throttle_sweep._Claim(m, "key", "k", "", 60, Taken(1), "", float(now)) for m in (mark, other)]
    assert await audit_throttle_sweep._stored_claims(db_session, claims) == {mark}
    indexdef = (
        await db_session.execute(
            text(
                "SELECT indexdef FROM pg_indexes WHERE tablename = 'security_audit_logs'"
                " AND indexname = 'ix_security_audit_throttle_claim'"
            )
        )
    ).scalar_one()
    assert "(details ->> 'throttle_claim'::text)" in indexdef and "WHERE (details ? 'throttle_claim'::text)" in indexdef


async def test_the_generic_plan_of_the_claim_lookup_uses_the_partial_index(db_session: AsyncSession) -> None:
    """asyncpg prepares the lookup; a generic plan (no parameter values) must still match the index."""
    from sqlalchemy.dialects.postgresql.asyncpg import dialect as asyncpg_dialect

    now = (await db_session.execute(text("SELECT extract(epoch FROM now())"))).scalar_one()
    claims = [audit_throttle_sweep._Claim(m, "key", "k", "", 60, Taken(1), "", float(now)) for m in ("a1", "b2")]
    compiled = audit_throttle_sweep.claims_lookup(claims).compile(
        dialect=asyncpg_dialect(), compile_kwargs={"render_postcompile": True}
    )
    values = [compiled.params[name] for name in compiled.positiontup or []]
    args = ", ".join(f"'{value.isoformat() if hasattr(value, 'isoformat') else value}'" for value in values)
    await db_session.execute(text("SET LOCAL plan_cache_mode = force_generic_plan"))
    # A small test table is cheaper to scan: with scans priced out, only a usable index changes the plan.
    await db_session.execute(text("SET LOCAL enable_seqscan = off"))
    await db_session.execute(text(f"PREPARE claim_lookup AS {compiled}"))
    try:
        plan = "\n".join((await db_session.execute(text(f"EXPLAIN EXECUTE claim_lookup({args})"))).scalars())
    finally:
        await db_session.execute(text("DEALLOCATE claim_lookup"))
    # The partitions' indexes are attached to the parent's: the plan names one of them.
    attached = set(
        (
            await db_session.execute(
                text(
                    "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid"
                    " WHERE i.inhparent = 'ix_security_audit_throttle_claim'::regclass"
                )
            )
        ).scalars()
    )
    assert any(name in plan for name in attached), plan


# ---------------------------------------------------------------------------
# The address cap
# ---------------------------------------------------------------------------

PER_ADDRESS = audit_throttle.Policy(window=3600, count=False, local_fallback=True)
SPREAD = audit_throttle.Policy(window=3600, count_ttl=6 * 3600)


async def _played(db: AsyncSession, caller: str, ip: str) -> None:
    await audit_address_cap.write_first_addresses(
        db, f"{caller}:{ip}", f"{caller}:spread", EVENT, policy=PER_ADDRESS, spread_policy=SPREAD, **_fields(caller, ip)
    )


async def test_the_first_addresses_of_a_caller_are_rows_and_the_rest_one_counted_key(db_session: AsyncSession) -> None:
    caller = _key()
    cap = audit_address_cap.MAX_ADDRESS_ROWS
    for n in range(cap + 5):
        for _ in range(3):  # repeats of one address never count twice
            await _played(db_session, caller, f"2001:db8:{n:x}::1")
    rows = await _rows(db_session, caller)
    own = [row for row in rows if "address_cap" not in row.details]
    capped = [row for row in rows if "address_cap" in row.details]
    assert len(own) == cap
    # The first address past the cap is a row of the caller's key; the four after it wait in its count.
    assert len(capped) == 1 and capped[0].details["address_cap"] == cap
    redis = await get_redis()
    assert await redis.get(f"{KEY_PREFIX}{caller}:spread:suppressed") == "4"
    assert len(await redis.smembers(f"{KEY_PREFIX}{caller}:spread:ips")) >= 3


async def test_an_address_whose_window_opens_again_keeps_its_place(db_session: AsyncSession) -> None:
    """A failed row gives its window back; the address's next event must not take a second place."""
    caller = _key()
    cap = audit_address_cap.MAX_ADDRESS_ROWS
    redis = await get_redis()
    for _ in range(cap + 3):  # the same address, its window closed each time (as after a failed row)
        await _played(db_session, caller, "2001:db8:1::1")
        await redis.delete(f"{KEY_PREFIX}{caller}:2001:db8:1::1")
    for n in range(2, cap + 1):  # the other cap - 1 addresses
        await _played(db_session, caller, f"2001:db8:{n:x}::1")
    rows = await _rows(db_session, caller)
    assert not [row for row in rows if "address_cap" in row.details]
    assert await redis.scard(f"{audit_address_cap.SPREAD_PREFIX}{caller}:spread") == cap


async def test_the_address_cap_refuses_a_counted_per_address_policy(db_session: AsyncSession) -> None:
    with pytest.raises(ValueError, match="uncounted"):
        await audit_address_cap.write_first_addresses(
            db_session, "k", "s", EVENT, policy=audit_throttle.DEFAULT_POLICY, spread_policy=SPREAD
        )
