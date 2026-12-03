"""The audit throttle under load: the sweep drains in batches, and a cancelled request keeps its held rows.

- **Batches.** A backlog of due keys (and of claims) larger than one batch
  is written in one run, from both due indexes; the time budget stops the
  run between rows and leaves the rest for the next one; concurrent sweeps
  still write each count once; a batch that makes no progress ends the run.
- **Cancellation.** A request cancelled (server shutdown) while it runs, or
  while its audit rows are written, still writes them, within a short
  grace that never holds up the shutdown.

Every audit read is scoped to the rows this test inserted; every Valkey key is unique to the test.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

import anyio
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.core import audit_batch
from specivo.core.audit_batch import AuditBatchMiddleware
from specivo.core.database import get_db
from specivo.core.redis import get_redis
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import audit_throttle, audit_throttle_sweep
from specivo.services.audit_throttle import (
    CLAIMS_KEY,
    COUNT_SUFFIX,
    DUE_KEY,
    KEY_PREFIX,
    PER_ADDRESS_COUNT_TTL_SECONDS,
    PER_ADDRESS_DUE_KEY,
    Policy,
)
from specivo.services.security_audit_service import AuditEvent
from specivo.testing.conftest_base import only_own_audit_rows

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

EVENT = str(AuditEvent.ON_BEHALF_OF_REFUSED)
PER_ADDRESS = Policy(
    key_columns=("ip_address",),
    addresses=False,
    count_ttl=PER_ADDRESS_COUNT_TTL_SECONDS,
    due_key=PER_ADDRESS_DUE_KEY,
    reopen=False,
)


@pytest.fixture(autouse=True)
def _own_valkey(db_session: AsyncSession) -> None:
    """Every test takes ``db_session``, whose teardown empties this worker's Valkey database."""


@pytest.fixture
def small_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audit_throttle_sweep, "SWEEP_LIMIT", 2)
    monkeypatch.setattr(audit_throttle_sweep, "CLAIMS_LIMIT", 2)


def _key() -> str:
    return f"{EVENT}:load-test:{uuid.uuid4().hex}"


def _event(key: str, ip: str | None = None) -> dict[str, Any]:
    return {
        "event_type": EVENT,
        "user_id": None,
        "permission": "manage_meetings",
        "details": {"reason": "on_behalf_of_not_permitted", "test_key": key},
        "ip_address": ip,
    }


async def _rows(db: AsyncSession, key: str) -> list[SecurityAuditLog]:
    stmt = only_own_audit_rows(
        select(SecurityAuditLog)
        .where(SecurityAuditLog.event_type == EVENT)
        .order_by(SecurityAuditLog.id)
        .execution_options(populate_existing=True)
    )
    return [row for row in (await db.execute(stmt)).scalars() if row.details.get("test_key") == key]


async def _stopped(n: int, *, repeats: int = 2, policy: Policy = audit_throttle.DEFAULT_POLICY) -> list[str]:
    """*n* keys that each left *repeats* events out and stopped: their windows closed, their counts due."""
    redis = await get_redis()
    keys = [_key() for _ in range(n)]
    for key in keys:
        assert await audit_throttle.admit(key, _event(key, "198.51.100.1"), policy=policy) is not None
        for _ in range(repeats):
            assert await audit_throttle.admit(key, _event(key, "198.51.100.1"), policy=policy) is None
        await redis.delete(f"{KEY_PREFIX}{key}")
    now, _ = await redis.time()
    await redis.zadd(policy.due_key, dict.fromkeys(keys, now), xx=True)
    return keys


async def _sweep(engine: AsyncEngine) -> int:
    async with AsyncSession(engine, expire_on_commit=False) as session:
        return await audit_throttle_sweep.sweep(session)


async def _summaries(db: AsyncSession, keys: list[str]) -> list[int]:
    """The ``suppressed`` of each key's summary rows, all keys together."""
    counts: list[int] = []
    for key in keys:
        counts += [row.details["suppressed"] for row in await _rows(db, key) if row.details.get("summary")]
    return counts


# ---------------------------------------------------------------------------
# Batches
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("small_batches")
async def test_a_backlog_larger_than_a_batch_is_written_in_one_run(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    keys = await _stopped(7)
    per_address = await _stopped(5, policy=PER_ADDRESS)

    assert await _sweep(db_engine) == 12

    assert await _summaries(db_session, keys + per_address) == [2] * 12
    redis = await get_redis()
    assert await redis.zcard(DUE_KEY) == await redis.zcard(PER_ADDRESS_DUE_KEY) == 0
    assert await redis.zcard(CLAIMS_KEY) == 0
    [row] = await _rows(db_session, per_address[0])
    assert row.ip_address == "198.51.100.1"  # the per-address key keeps its address


@pytest.mark.usefixtures("small_batches")
async def test_the_time_budget_stops_the_run_and_leaves_the_rest_for_the_next(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = await _stopped(5)
    clock = [0.0]
    store = audit_throttle_sweep._store

    async def slow_store(session: AsyncSession, row: dict) -> bool:
        clock[0] += 1  # each row takes a second of the budget
        return await store(session, row)

    monkeypatch.setattr(audit_throttle_sweep, "_clock", lambda: clock[0])
    monkeypatch.setattr(audit_throttle_sweep, "_store", slow_store)
    monkeypatch.setattr(audit_throttle_sweep, "SWEEP_BUDGET_SECONDS", 3)

    assert await _sweep(db_engine) == 3
    assert await (await get_redis()).zcard(DUE_KEY) == 2  # the rest still waits, its counts intact

    clock[0] = 0.0
    assert await _sweep(db_engine) == 2
    assert await _summaries(db_session, keys) == [2] * 5


async def test_a_run_out_of_time_takes_nothing(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = await _stopped(2)
    monkeypatch.setattr(audit_throttle_sweep, "SWEEP_BUDGET_SECONDS", 0)
    assert await _sweep(db_engine) == 0
    redis = await get_redis()
    assert await redis.zcard(DUE_KEY) == 2 and await redis.zcard(CLAIMS_KEY) == 0
    assert all([await redis.get(f"{KEY_PREFIX}{key}{COUNT_SUFFIX}") == "2" for key in keys])


@pytest.mark.usefixtures("small_batches")
async def test_concurrent_sweeps_in_batches_write_each_count_once(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    keys = await _stopped(9)
    per_address = await _stopped(4, policy=PER_ADDRESS)

    written = await asyncio.gather(*(_sweep(db_engine) for _ in range(4)))

    assert sum(written) == 13
    assert await _summaries(db_session, keys + per_address) == [2] * 13
    assert await (await get_redis()).zcard(CLAIMS_KEY) == 0


@pytest.mark.usefixtures("small_batches")
async def test_a_batch_that_makes_no_progress_ends_the_run(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key whose count cannot be taken stays in its index; the run ends instead of reading it forever."""
    [stuck] = await _stopped(1)
    others = await _stopped(3)
    redis = await get_redis()
    now, _ = await redis.time()
    await redis.zadd(DUE_KEY, {stuck: now - 10})  # read first in every batch
    claim_tail = audit_throttle_sweep._claim_tail
    tries: list[str] = []

    async def failing(redis: Any, key: str, due_key: str = DUE_KEY) -> Any:
        if key == stuck:
            tries.append(key)
            raise ConnectionError("Valkey failed")
        return await claim_tail(redis, key, due_key)

    monkeypatch.setattr(audit_throttle_sweep, "_claim_tail", failing)
    assert await asyncio.wait_for(_sweep(db_engine), 10) == 3
    assert await _summaries(db_session, others) == [2] * 3
    assert len(tries) == 4  # in each of the four batches ([stuck, other] three times, then [stuck]), once
    assert await (await get_redis()).zrange(DUE_KEY, 0, -1) == [stuck]

    tries.clear()
    await _stopped(2)  # a full batch of keys that all fail: read again, seen to be the same, and the run ends
    monkeypatch.setattr(audit_throttle_sweep, "_claim_tail", lambda *_a, **_k: failing(None, stuck))
    assert await asyncio.wait_for(_sweep(db_engine), 10) == 0
    assert len(tries) == 2  # one batch of two tried; the second read found the same keys and stopped


@pytest.mark.usefixtures("small_batches")
async def test_a_backlog_of_claims_larger_than_a_batch_is_settled_in_one_run(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """Five claims nobody dropped (a killed request each): all go back to their keys, two at a time."""
    keys = await _stopped(5)
    for key in keys:
        admission = await audit_throttle.admit(key, _event(key, "198.51.100.9"))
        assert admission is not None and admission.claimed  # its row is never stored, its claim never dropped
    redis = await get_redis()
    names = await redis.zrange(CLAIMS_KEY, 0, -1)
    await redis.zadd(CLAIMS_KEY, dict.fromkeys(names, 0), xx=True)  # their TTL has passed

    assert await _sweep(db_engine) == 0  # given back, not written: their keys' windows are open again

    assert await redis.zcard(CLAIMS_KEY) == 0
    assert [await redis.get(f"{KEY_PREFIX}{key}{COUNT_SUFFIX}") for key in keys] == ["2"] * 5


async def test_a_window_in_its_last_second_is_moved_past_the_current_second(db_session: AsyncSession) -> None:
    """Else a full batch of such keys would read the same again and end the index for the run."""
    [key] = await _stopped(1)
    redis = await get_redis()
    await redis.set(f"{KEY_PREFIX}{key}", "open", px=300)  # open again, closing within the second
    assert await audit_throttle_sweep._claim_tail(redis, key) is None
    now, _ = await redis.time()
    assert await redis.zscore(DUE_KEY, key) > now


async def test_counts_that_expired_unwritten_are_logged(
    db_engine: AsyncEngine, db_session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    redis = await get_redis()
    now, _ = await redis.time()
    await redis.zadd(PER_ADDRESS_DUE_KEY, {_key(): now - PER_ADDRESS_COUNT_TTL_SECONDS - 5})
    with caplog.at_level("WARNING", "specivo.services.audit_throttle_sweep"):
        assert await _sweep(db_engine) == 0
    assert f"1 count(s) in {PER_ADDRESS_DUE_KEY} expired before they were written" in caplog.text


# ---------------------------------------------------------------------------
# Cancellation: held rows survive a request cancelled during shutdown
# ---------------------------------------------------------------------------


class _Session:
    def __init__(self, added: list[SecurityAuditLog]) -> None:
        self.added = added

    def add_all(self, rows: Any) -> None:
        self.added.extend(rows)


def _app(written: list[SecurityAuditLog], *, delay: float = 0.0, hang: bool = False) -> Any:
    async def provider() -> Any:
        if hang:
            await asyncio.Event().wait()
        await asyncio.sleep(delay)
        yield _Session(written)

    class App:
        dependency_overrides = {get_db: provider}

    return App()


async def _held_request(key: str, app: Any, *, block: bool) -> asyncio.Task[None]:
    """A request that holds a refusal under *key* and then (with *block*) waits, as if still answering."""
    started = asyncio.Event()

    async def handler(_scope: Any, _receive: Any, _send: Any) -> None:
        await audit_throttle.write(None, key, AuditEvent.ON_BEHALF_OF_REFUSED, **_fields(key))  # type: ignore[arg-type]
        started.set()
        if block:
            await asyncio.Event().wait()

    scope = {"type": "http", "headers": [], "client": ("203.0.113.70", 50000), "app": app}
    task = asyncio.create_task(AuditBatchMiddleware(handler)(scope, None, None))  # type: ignore[arg-type]
    await started.wait()
    return task


def _fields(key: str) -> dict[str, Any]:
    event = _event(key)
    return {k: event[k] for k in ("user_id", "permission", "details")}


async def _cancelled(task: asyncio.Task[None], *, delay: float = 0.0) -> float:
    """Cancel *task* (after *delay*), wait for it to end; how long that took."""
    await asyncio.sleep(delay)
    task.cancel()
    started = time.monotonic()
    with pytest.raises(asyncio.CancelledError):
        await task
    return time.monotonic() - started


async def test_a_held_refusal_survives_a_request_cancelled_while_it_runs(db_session: AsyncSession) -> None:
    [key] = await _stopped(1)
    written: list[SecurityAuditLog] = []

    await _cancelled(await _held_request(key, _app(written), block=True))

    [row] = written
    assert row.details["suppressed"] == 2 and row.ip_address == "203.0.113.70"
    assert await (await get_redis()).zcard(CLAIMS_KEY) == 0  # stored, so its claim was dropped


async def test_rows_being_written_when_the_request_is_cancelled_are_still_written(db_session: AsyncSession) -> None:
    [key] = await _stopped(1)
    written: list[SecurityAuditLog] = []

    task = await _held_request(key, _app(written, delay=0.3), block=False)
    await _cancelled(task, delay=0.1)  # the response is out; the flush is under way

    [row] = written
    assert row.details["suppressed"] == 2


async def test_the_grace_is_short_and_the_count_waits_in_its_claim(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A database that never answers holds the shutdown only for the grace; the claim keeps the count."""
    monkeypatch.setattr(audit_batch, "FINISH_GRACE_SECONDS", 0.3)
    [key] = await _stopped(1)
    written: list[SecurityAuditLog] = []

    took = await _cancelled(await _held_request(key, _app(written, hang=True), block=True))

    assert took < 2 and written == []
    assert await (await get_redis()).zcard(CLAIMS_KEY) == 1  # the sweep gives it back after its TTL


async def test_a_second_cancellation_ends_the_grace_at_once(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(audit_batch, "FINISH_GRACE_SECONDS", 30)
    in_grace = asyncio.Event()
    grace = audit_batch._grace

    async def entered(task: asyncio.Task[None]) -> None:
        in_grace.set()
        await grace(task)

    monkeypatch.setattr(audit_batch, "_grace", entered)
    [key] = await _stopped(1)
    task = await _held_request(key, _app([], hang=True), block=True)
    task.cancel()
    await asyncio.wait_for(in_grace.wait(), 5)
    started = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert time.monotonic() - started < 2


async def test_a_cancel_scope_above_the_request_does_not_cut_the_grace_short(db_session: AsyncSession) -> None:
    """Starlette cancels through anyio cancel scopes, which cancel again and again: the shield holds."""
    [key] = await _stopped(1)
    written: list[SecurityAuditLog] = []
    started = time.monotonic()
    async with anyio.create_task_group() as group:
        group.start_soon(_held_request_in_scope, key, _app(written, delay=0.3))
        await asyncio.sleep(0.1)
        group.cancel_scope.cancel()
    [row] = written
    assert row.details["suppressed"] == 2
    assert time.monotonic() - started < 2


async def _held_request_in_scope(key: str, app: Any) -> None:
    async def handler(_scope: Any, _receive: Any, _send: Any) -> None:
        await audit_throttle.write(None, key, AuditEvent.ON_BEHALF_OF_REFUSED, **_fields(key))  # type: ignore[arg-type]
        await asyncio.Event().wait()

    scope = {"type": "http", "headers": [], "client": ("203.0.113.71", 50000), "app": app}
    await AuditBatchMiddleware(handler)(scope, None, None)  # type: ignore[arg-type]


async def test_shutdown_waits_for_rows_still_being_written(db_session: AsyncSession) -> None:
    """The app's lifespan drains the writes of cancelled requests before it closes Valkey and the database."""
    [key] = await _stopped(1)
    written: list[SecurityAuditLog] = []
    task = await _held_request(key, _app(written, delay=0.3), block=True)
    task.cancel()  # uvicorn cancels it and goes on to the lifespan shutdown without waiting
    await asyncio.sleep(0.05)
    await audit_batch.drain()
    [row] = written
    assert row.details["suppressed"] == 2
    with pytest.raises(asyncio.CancelledError):
        await task
