"""Held MCP audit rows: queued without waiting when a call ends, written by bounded workers, never on the call path.

``specivo.mcp.audit_hold.held_audit`` puts a finished call's rows on a bounded
queue synchronously, so a call with rows takes the same steps as one without;
a full queue hands them to a capped overflow that waits a short, fixed time off
the call path. ``specivo.mcp.call_admission`` caps the calls running at once,
per key and overall, by counting calls, never rows.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
from collections.abc import Coroutine, Iterator
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from specivo.mcp import audit_hold, call_admission
from specivo.mcp.auth import key_principal, mcp_key_owner_var, mcp_raw_key_var
from specivo.services import audit_throttle
from specivo.services.security_audit_service import AuditEvent, record_event

pytestmark = [pytest.mark.unit]

KEY_A = "spv_" + "a" * 40
KEY_B = "spv_" + "b" * 40
KEY_C = "spv_" + "c" * 40


class Writes:
    """Stands in for the database write: records each batch, and can be held until released."""

    def __init__(self) -> None:
        self.batches: list[list[dict[str, Any]]] = []
        self.gate = asyncio.Event()
        self.gate.set()

    async def __call__(self, rows: list[dict[str, Any]]) -> None:
        await self.gate.wait()
        self.batches.append(rows)

    @property
    def types(self) -> list[str]:
        return [row["event_type"] for batch in self.batches for row in batch]


@pytest.fixture
async def writes(monkeypatch: pytest.MonkeyPatch) -> Any:
    stub = Writes()
    monkeypatch.setattr(audit_hold, "_write", stub)
    yield stub
    stub.gate.set()
    await audit_hold.drain()


@pytest.fixture(autouse=True)
async def fresh_flusher() -> Any:
    """Each test gets a queue of its own, built with the limits it patched."""
    loop = asyncio.get_running_loop()
    audit_hold._flushers.pop(loop, None)
    yield
    audit_hold._flushers.pop(loop, None)


@pytest.fixture
def as_key() -> Iterator[None]:
    token = mcp_raw_key_var.set(KEY_A)
    yield
    mcp_raw_key_var.reset(token)


async def _call(*, with_rows: bool) -> None:
    async with audit_hold.held_audit():
        if with_rows:
            assert record_event(AuditEvent.SESSIONS_REVOKED, user_id=1)


def _runs_without_suspending(coro: Coroutine[Any, Any, None]) -> bool:
    """Whether *coro* runs to its end in one step, never giving the loop a turn (it awaits nothing pending)."""
    try:
        coro.send(None)
    except StopIteration:
        return True
    coro.close()
    return False


def _row(event_type: str = "sessions_revoked") -> dict[str, Any]:
    return {"event_type": event_type, "user_id": 1}


# --- the call path ---


@pytest.mark.parametrize("with_rows", [True, False], ids=["with_rows", "without_rows"])
async def test_a_call_ends_without_awaiting_anything_with_or_without_rows(
    writes: Writes, monkeypatch: pytest.MonkeyPatch, with_rows: bool
) -> None:
    """Even with the writer stuck and the queue and overflow full, a call ends in one step: no wait leaks its rows."""
    writes.gate.clear()
    monkeypatch.setattr(audit_hold, "QUEUE_ITEMS", 1)
    monkeypatch.setattr(audit_hold, "OVERFLOW_TASKS", 1)
    for _ in range(3):  # one written (stuck), one queued, one in the overflow
        audit_hold.enqueue([_row()], [])
        await asyncio.sleep(0)
    assert _runs_without_suspending(_call(with_rows=with_rows))


async def test_rows_are_written_after_the_call(writes: Writes) -> None:
    await _call(with_rows=True)
    assert writes.batches == []
    await audit_hold.drain()
    assert writes.types == ["sessions_revoked"]


async def test_a_cancelled_call_still_leaves_its_rows(writes: Writes) -> None:
    started = asyncio.Event()

    async def hangs_after_a_row() -> None:
        async with audit_hold.held_audit():
            record_event(AuditEvent.SESSIONS_REVOKED, user_id=1)
            started.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(hangs_after_a_row())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await audit_hold.drain()
    assert writes.types == ["sessions_revoked"]


async def test_finished_calls_are_written_in_batches_by_few_workers(writes: Writes) -> None:
    writes.gate.clear()
    for _ in range(50):
        audit_hold.enqueue([_row()], [])
    flusher = audit_hold._flusher()
    assert len(flusher.workers) == audit_hold.WORKERS
    writes.gate.set()
    await audit_hold.drain()
    assert len(writes.types) == 50
    assert len(writes.batches) < 50
    assert all(len(batch) <= audit_hold.BATCH_ITEMS for batch in writes.batches)
    assert not flusher.workers  # workers end when the queue is empty


# --- the hard bound ---


async def test_the_queue_and_its_overflow_are_bounded_and_what_does_not_fit_is_dropped_by_type(
    writes: Writes, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(audit_hold, "QUEUE_ITEMS", 1)
    monkeypatch.setattr(audit_hold, "OVERFLOW_TASKS", 1)
    monkeypatch.setattr(audit_hold, "OVERFLOW_WAIT_SECONDS", 0.05)
    writes.gate.clear()
    audit_hold.enqueue([_row("first")], [])
    await asyncio.sleep(0)  # a worker takes it and is stuck writing
    audit_hold.enqueue([_row("queued")], [])
    audit_hold.enqueue([_row("waits")], [])  # queue full: an overflow task waits for room
    flusher = audit_hold._flusher()
    assert flusher.queue.qsize() == 1 and len(flusher.overflow) == 1
    with caplog.at_level(logging.WARNING, logger=audit_hold.__name__):
        audit_hold.enqueue([_row("no_room")], [("k", {"event_type": "held_no_room", "secret": "x"}, None)])  # type: ignore[list-item]
        audit_hold._log_drops(flusher)
        assert "no_room x1" in caplog.text and "held_no_room x1" in caplog.text
        assert "secret" not in caplog.text
        await asyncio.sleep(0.2)  # the overflow task gives up
        audit_hold._log_drops(flusher)
        assert "waits x1" in caplog.text
    assert not flusher.overflow and flusher.queue.qsize() == 1
    writes.gate.set()
    await audit_hold.drain()
    assert writes.types == ["first", "queued"]


async def test_an_overflow_item_gets_in_once_there_is_room(writes: Writes, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audit_hold, "QUEUE_ITEMS", 1)
    writes.gate.clear()
    audit_hold.enqueue([_row("first")], [])
    await asyncio.sleep(0)
    audit_hold.enqueue([_row("queued")], [])
    audit_hold.enqueue([_row("waits")], [])
    writes.gate.set()
    await audit_hold.drain()
    assert sorted(writes.types) == ["first", "queued", "waits"]


# --- the write, its deadline and the throttle's claims ---


class Throttle:
    """Stands in for the throttle: admits every held event, and records how each batch was settled."""

    def __init__(self) -> None:
        self.settled: list[tuple[int, bool]] = []
        self.budgets: list[float | None] = []

    async def admit_held(self, held: list[Any], budget: float | None = None) -> list[Any]:
        self.budgets.append(budget)
        return [audit_throttle.Admission(key=key, row=event) for key, event, _policy in held]

    async def settle(self, admissions: list[Any], *, stored: bool) -> None:
        self.settled.append((len(admissions), stored))


@pytest.fixture
def throttle(monkeypatch: pytest.MonkeyPatch) -> Throttle:
    stub = Throttle()
    monkeypatch.setattr(audit_throttle, "admit_held", stub.admit_held)
    monkeypatch.setattr(audit_throttle, "settle", stub.settle)
    return stub


async def test_a_write_that_times_out_is_settled_as_not_stored(
    monkeypatch: pytest.MonkeyPatch, throttle: Throttle, caplog: pytest.LogCaptureFixture
) -> None:
    async def hangs(rows: list[dict[str, Any]]) -> None:
        async with asyncio.timeout(audit_hold.WRITE_SECONDS):  # the insert's own deadline, before any commit
            await asyncio.Event().wait()

    monkeypatch.setattr(audit_hold, "_write", hangs)
    monkeypatch.setattr(audit_hold, "WRITE_SECONDS", 0.01)
    monkeypatch.setattr(audit_hold, "WRITE_ATTEMPTS", 2)
    monkeypatch.setattr(audit_hold, "RETRY_DELAY_SECONDS", 0)
    with caplog.at_level(logging.WARNING, logger=audit_hold.__name__):
        audit_hold.enqueue([_row()], [("k", {"event_type": "on_behalf_of_refused"}, None)])  # type: ignore[list-item]
        await audit_hold.drain()
    assert throttle.settled == [(1, False)]
    assert "on_behalf_of_refused x1" in caplog.text and "sessions_revoked x1" in caplog.text


async def test_a_failed_write_is_retried_and_then_settled_as_stored(
    monkeypatch: pytest.MonkeyPatch, throttle: Throttle
) -> None:
    tries: list[int] = []

    async def fails_once(rows: list[dict[str, Any]]) -> None:
        tries.append(len(rows))
        if len(tries) == 1:
            raise OSError("connection reset")

    monkeypatch.setattr(audit_hold, "_write", fails_once)
    monkeypatch.setattr(audit_hold, "RETRY_DELAY_SECONDS", 0)
    audit_hold.enqueue([], [("k", {"event_type": "on_behalf_of_refused"}, None)])  # type: ignore[list-item]
    await audit_hold.drain()
    assert tries == [1, 1] and throttle.settled == [(1, True)]


# --- drain ---


async def test_drain_waits_for_queued_and_in_flight_batches(writes: Writes, monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow(rows: list[dict[str, Any]]) -> None:
        await asyncio.sleep(0.02)
        writes.batches.append(rows)

    monkeypatch.setattr(audit_hold, "_write", slow)
    for _ in range(10):
        audit_hold.enqueue([_row()], [])
    await audit_hold.drain()
    assert len(writes.types) == 10 and audit_hold._flusher().queue.qsize() == 0


async def test_drain_gives_up_after_its_seconds(writes: Writes, caplog: pytest.LogCaptureFixture) -> None:
    writes.gate.clear()
    audit_hold.enqueue([_row()], [])
    with caplog.at_level(logging.WARNING, logger=audit_hold.__name__):
        await asyncio.wait_for(audit_hold.drain(seconds=0.05), 1)
    assert "still unwritten" in caplog.text


# --- admission ---


async def test_admission_caps_the_calls_of_one_key_with_the_busy_message(
    monkeypatch: pytest.MonkeyPatch, as_key: None
) -> None:
    monkeypatch.setattr(call_admission, "MAX_CALLS_PER_KEY", 2)
    with call_admission.admitted(), call_admission.admitted():
        with pytest.raises(ToolError) as busy, call_admission.admitted():
            pass
        assert str(busy.value) == call_admission.BUSY_MESSAGE
        other = mcp_raw_key_var.set(KEY_B)
        try:
            with call_admission.admitted():  # another key is not held up
                assert call_admission.running() == 3
        finally:
            mcp_raw_key_var.reset(other)
    assert call_admission.running() == 0 and call_admission.running(f"key:{key_principal(KEY_A)}") == 0


async def test_admission_caps_the_calls_of_the_process_with_the_same_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(call_admission, "MAX_CALLS", 2)
    tokens = []
    try:
        tokens.append(mcp_raw_key_var.set(KEY_A))
        with call_admission.admitted():
            tokens.append(mcp_raw_key_var.set(KEY_B))
            with call_admission.admitted():
                tokens.append(mcp_raw_key_var.set(KEY_C))
                with pytest.raises(ToolError) as busy, call_admission.admitted():
                    pass
                assert str(busy.value) == call_admission.BUSY_MESSAGE
    finally:
        for token in reversed(tokens):
            mcp_raw_key_var.reset(token)
    assert call_admission.running() == 0


async def test_calls_that_wrote_rows_leave_admission_like_any_other(writes: Writes, as_key: None) -> None:
    """With their rows still unwritten, finished calls hold no admission slot: the cap counts calls, not rows."""
    writes.gate.clear()
    for _ in range(call_admission.MAX_CALLS_PER_KEY + 1):
        with call_admission.admitted():
            await _call(with_rows=True)
    assert call_admission.running() == 0
    with call_admission.admitted():
        pass


async def test_a_busy_call_is_refused_before_it_opens_a_session(monkeypatch: pytest.MonkeyPatch, as_key: None) -> None:
    from specivo.mcp import app as mcp_app

    def no_session() -> Any:
        raise AssertionError("a refused call opened a session")

    monkeypatch.setattr(mcp_app, "get_session_factory", no_session)
    monkeypatch.setattr(call_admission, "MAX_CALLS_PER_KEY", 0)
    with pytest.raises(ToolError) as busy:
        async with mcp_app._get_session_and_user():
            pass
    assert str(busy.value) == call_admission.BUSY_MESSAGE


# --- review follow-ups: Valkey budget, queue share, log contents, per-user admission ---


async def test_a_batch_asks_valkey_within_one_overall_budget(throttle: Throttle, writes: Writes) -> None:
    audit_hold.enqueue([], [("k", {"event_type": "on_behalf_of_refused"}, None)])  # type: ignore[list-item]
    await audit_hold.drain()
    assert throttle.budgets == [audit_hold.DECIDE_SECONDS]


class SlowValkey:
    """A Valkey that never answers a script."""

    def __init__(self) -> None:
        self.calls = 0

    def eval(self, *args: Any) -> Any:
        self.calls += 1
        return asyncio.Event().wait()


async def test_once_the_budget_is_spent_the_rest_are_decided_without_valkey(monkeypatch: pytest.MonkeyPatch) -> None:
    valkey = SlowValkey()

    async def get_redis() -> SlowValkey:
        return valkey

    monkeypatch.setattr(audit_throttle, "get_redis", get_redis)
    held = [(f"k{n}", {"event_type": "on_behalf_of_refused"}, audit_throttle.DEFAULT_POLICY) for n in range(20)]
    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        admitted = await audit_throttle.admit_held(held, budget=0.1)
        took = loop.time() - started
        assert took < 1.0  # without the budget: 20 waits of HELD_VALKEY_TIMEOUT_SECONDS
        assert len(admitted) == 20 and all(admission.mark is None for admission in admitted[1:])
    finally:
        # The late first event gives its window back in the background: stop that against the silent Valkey.
        stray = list(audit_throttle._BACKGROUND)
        for task in stray:
            task.cancel()
        await asyncio.gather(*stray, return_exceptions=True)


async def test_a_flooding_key_overflows_its_own_share_not_other_keys_rows(
    writes: Writes, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(audit_hold, "QUEUE_SHARE", 2)
    writes.gate.clear()
    flooder = mcp_raw_key_var.set(KEY_A)
    try:
        audit_hold.enqueue([_row("a1")], [])
        await asyncio.sleep(0)  # a worker takes it: its share is free again
        audit_hold.enqueue([_row("a2")], [])
        audit_hold.enqueue([_row("a3")], [])
        with caplog.at_level(logging.WARNING, logger=audit_hold.__name__):
            audit_hold.enqueue([_row("a4")], [])
            audit_hold._log_drops(audit_hold._flusher())
        assert "share" in caplog.text and "a4 x1" in caplog.text
    finally:
        mcp_raw_key_var.reset(flooder)
    other = mcp_raw_key_var.set(KEY_B)
    try:
        audit_hold.enqueue([_row("b1")], [])
    finally:
        mcp_raw_key_var.reset(other)
    writes.gate.set()
    await audit_hold.drain()
    assert sorted(writes.types) == ["a1", "a2", "a3", "b1"]
    assert not audit_hold._flusher().pending


async def test_many_keys_of_one_user_share_its_queue_share(writes: Writes, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audit_hold, "QUEUE_SHARE", 2)
    writes.gate.clear()
    tokens: list[contextvars.Token[Any]] = [mcp_key_owner_var.set(7)]
    try:
        for key, event in [(KEY_A, "a"), (KEY_B, "b"), (KEY_C, "c")]:
            tokens.append(mcp_raw_key_var.set(key))
            audit_hold.enqueue([_row(event)], [])
    finally:
        for token in reversed(tokens):
            token.var.reset(token)
    writes.gate.set()
    await audit_hold.drain()
    assert sorted(writes.types) == ["a", "b"]


class QuotingError(Exception):
    """A database error whose text quotes the row it failed on, as a driver error does."""

    def __init__(self) -> None:
        super().__init__("INSERT failed: parameters ('secret-row-value',)")
        self.orig = type("Orig", (), {"sqlstate": "23514"})()


async def test_a_failed_write_is_logged_without_the_exception_text(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def fails(rows: list[dict[str, Any]]) -> None:
        raise QuotingError

    monkeypatch.setattr(audit_hold, "_write", fails)
    monkeypatch.setattr(audit_hold, "RETRY_DELAY_SECONDS", 0)
    with caplog.at_level(logging.DEBUG, logger=audit_hold.__name__):
        audit_hold.enqueue([_row()], [])
        await audit_hold.drain()
    assert "QuotingError (SQLSTATE 23514)" in caplog.text and "sessions_revoked x1" in caplog.text
    assert "secret-row-value" not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


async def test_a_worker_failure_is_logged_without_the_exception_text(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def fails(rows: list[dict[str, Any]], held: list[Any]) -> None:
        raise QuotingError

    monkeypatch.setattr(audit_hold, "_decide_and_write", fails)
    with caplog.at_level(logging.DEBUG, logger=audit_hold.__name__):
        audit_hold.enqueue([_row()], [])
        await audit_hold.drain()
    assert "QuotingError (SQLSTATE 23514)" in caplog.text and "secret-row-value" not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


async def test_admission_caps_the_calls_of_one_user_over_all_their_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(call_admission, "MAX_CALLS_PER_USER", 2)
    tokens: list[contextvars.Token[Any]] = [mcp_key_owner_var.set(7)]
    try:
        tokens.append(mcp_raw_key_var.set(KEY_A))
        with call_admission.admitted():
            tokens.append(mcp_raw_key_var.set(KEY_B))
            with call_admission.admitted():
                tokens.append(mcp_raw_key_var.set(KEY_C))
                with pytest.raises(ToolError) as busy, call_admission.admitted():
                    pass
                assert str(busy.value) == call_admission.BUSY_MESSAGE
                tokens.append(mcp_key_owner_var.set(8))
                with call_admission.admitted():  # another user's key is not held up
                    assert call_admission.running("user:8") == 1
                assert call_admission.running("user:7") == 2
    finally:
        for token in reversed(tokens):
            token.var.reset(token)
    assert call_admission.running() == 0


# --- review round two: start delay, worker context, settle bound, commit timeout, split, drop log ---


async def test_admitted_releases_its_counts_when_the_body_raises(as_key: None) -> None:
    with pytest.raises(RuntimeError), call_admission.admitted():
        raise RuntimeError("tool failed")
    assert call_admission.running() == 0 and not call_admission._counts().by_group


async def test_admitted_releases_its_counts_when_the_call_is_cancelled(as_key: None) -> None:
    inside = asyncio.Event()

    async def tool_call() -> None:
        with call_admission.admitted():
            inside.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(tool_call())
    await inside.wait()
    assert call_admission.running() == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert call_admission.running() == 0 and not call_admission._counts().by_group


async def test_the_transport_names_the_keys_owner_also_on_a_cache_hit(monkeypatch: pytest.MonkeyPatch) -> None:
    from specivo.mcp import auth as mcp_auth

    lookups: list[str] = []

    async def resolve(raw_key: str) -> tuple[int, int]:
        lookups.append(raw_key)
        return 11, 7

    monkeypatch.setattr(mcp_auth, "resolve_key_owner", resolve)
    mcp_auth._usable_keys.clear()
    verifier = mcp_auth.SpvTokenVerifier()

    async def one_request() -> list[str]:
        assert await verifier.verify_token(KEY_A) is not None
        assert mcp_key_owner_var.get() == 7
        # A tool call in the request's context counts for the owner.
        with call_admission.admitted():
            return [group for group in call_admission._counts().by_group if group.startswith("user:")]

    try:
        assert await asyncio.create_task(one_request(), context=contextvars.Context()) == ["user:7"]
        assert await asyncio.create_task(one_request(), context=contextvars.Context()) == ["user:7"]
    finally:
        mcp_auth._usable_keys.clear()
    assert lookups == [KEY_A]  # the second request was a cache hit and still named the owner


async def test_no_batch_starts_before_the_start_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = asyncio.get_running_loop()
    started: list[float] = []

    async def flush(batch: list[Any]) -> None:
        started.append(loop.time())

    monkeypatch.setattr(audit_hold, "_flush", flush)
    queued_at = loop.time()
    audit_hold.enqueue([_row()], [])
    for _ in range(20):
        await asyncio.sleep(0)  # the answer is being sent: the worker must not start meanwhile
    assert started == []
    await audit_hold.drain()
    assert len(started) == 1 and started[0] - queued_at >= audit_hold.START_DELAY_SECONDS


async def test_a_worker_does_not_carry_the_callers_context(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str | None] = []

    async def flush(batch: list[Any]) -> None:
        seen.append(mcp_raw_key_var.get())

    monkeypatch.setattr(audit_hold, "_flush", flush)
    token = mcp_raw_key_var.set(KEY_A)
    try:
        audit_hold.enqueue([_row()], [])
    finally:
        mcp_raw_key_var.reset(token)
    await audit_hold.drain()
    assert seen == [None]


async def test_settle_runs_few_restores_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    running = peak = 0

    async def restore(admission: Any) -> None:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1

    monkeypatch.setattr(audit_throttle, "restore", restore)
    admissions = [audit_throttle.Admission(key=f"k{n}", row={}) for n in range(32)]
    await asyncio.gather(
        audit_throttle.settle(admissions, stored=False), audit_throttle.settle(admissions, stored=False)
    )
    assert peak == audit_throttle.RESTORE_CONCURRENCY


class FakeSession:
    """A session whose commit never answers, as when COMMIT was sent and the reply is lost."""

    commits = 0

    def add_all(self, rows: Any) -> None:
        list(rows)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        FakeSession.commits += 1
        await asyncio.Event().wait()

    async def close(self) -> None:
        return None


async def test_a_commit_that_times_out_is_not_retried_and_counts_as_stored(
    monkeypatch: pytest.MonkeyPatch, throttle: Throttle, caplog: pytest.LogCaptureFixture
) -> None:
    from specivo.core import database

    FakeSession.commits = 0
    monkeypatch.setattr(database, "get_session_factory", lambda: FakeSession)
    monkeypatch.setattr(audit_hold, "WRITE_SECONDS", 0.01)
    with caplog.at_level(logging.WARNING, logger=audit_hold.__name__):
        audit_hold.enqueue([], [("k", {"event_type": "on_behalf_of_refused"}, None)])  # type: ignore[list-item]
        await audit_hold.drain()
    assert FakeSession.commits == 1  # no second commit: the first may have landed
    assert throttle.settled == [(1, True)]  # its count is not given back a second time
    assert "outcome unknown" in caplog.text


async def test_a_bad_row_drops_only_itself(
    monkeypatch: pytest.MonkeyPatch, throttle: Throttle, caplog: pytest.LogCaptureFixture
) -> None:
    stored: list[str] = []

    async def write(rows: list[dict[str, Any]]) -> None:
        if any(row["event_type"] == "bad" for row in rows):
            raise QuotingError
        stored.extend(row["event_type"] for row in rows)

    monkeypatch.setattr(audit_hold, "_write", write)
    with caplog.at_level(logging.WARNING, logger=audit_hold.__name__):
        for event in ["a", "b", "bad", "c", "d"]:
            audit_hold.enqueue([_row(event)], [])
        audit_hold.enqueue([], [("k", {"event_type": "held_ok"}, None)])  # type: ignore[list-item]
        await audit_hold.drain()
    assert sorted(stored) == ["a", "b", "c", "d", "held_ok"]
    assert (1, True) in throttle.settled and all(stored_ for count, stored_ in throttle.settled if count)
    assert "Dropped" in caplog.text and "bad x1" in caplog.text
    assert "a x1" not in caplog.text.split("Dropped", 1)[1]


async def test_drops_are_logged_later_and_together_not_on_the_call_path(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, as_key: None
) -> None:
    monkeypatch.setattr(audit_hold, "QUEUE_SHARE", 0)
    monkeypatch.setattr(audit_hold, "DROP_LOG_SECONDS", 0.05)
    with caplog.at_level(logging.WARNING, logger=audit_hold.__name__):
        for _ in range(3):
            audit_hold.enqueue([_row()], [])
        assert caplog.records == []
        await asyncio.sleep(0.2)
    [record] = caplog.records
    assert "sessions_revoked x3" in record.getMessage()


# --- which write failures are retried, which split the batch ---


class DriverError(Exception):
    """A driver error carrying a SQLSTATE, as asyncpg raises."""

    def __init__(self, sqlstate: str) -> None:
        super().__init__("driver error with parameters ('secret-row-value',)")
        self.sqlstate = sqlstate


def _db_error(sqlstate: str | None = None, *, invalidated: bool = False) -> Exception:
    from sqlalchemy.exc import DBAPIError

    orig = DriverError(sqlstate) if sqlstate else Exception("connection reset")
    return DBAPIError("INSERT INTO security_audit_logs ...", {}, orig, connection_invalidated=invalidated)


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(lambda: _db_error(invalidated=True), id="connection_invalidated"),
        pytest.param(lambda: _db_error("40001"), id="serialization_failure"),
        pytest.param(lambda: _db_error("57P01"), id="admin_shutdown"),
        pytest.param(lambda: _db_error("53300"), id="too_many_connections"),
    ],
)
async def test_a_transient_database_failure_is_retried(monkeypatch: pytest.MonkeyPatch, error: Any) -> None:
    tries: list[list[str]] = []

    async def fails_once(rows: list[dict[str, Any]]) -> None:
        tries.append([row["event_type"] for row in rows])
        if len(tries) == 1:
            raise error()

    monkeypatch.setattr(audit_hold, "_write", fails_once)
    monkeypatch.setattr(audit_hold, "RETRY_DELAY_SECONDS", 0)
    for event in ["a", "b"]:
        audit_hold.enqueue([_row(event)], [])
    await audit_hold.drain()
    assert tries == [["a", "b"], ["a", "b"]]  # the whole batch again, not split


@pytest.mark.parametrize("sqlstate", ["23505", "22001"], ids=["unique_violation", "string_too_long"])
async def test_a_row_caused_database_failure_splits_the_batch(monkeypatch: pytest.MonkeyPatch, sqlstate: str) -> None:
    stored: list[str] = []
    tries = 0

    async def write(rows: list[dict[str, Any]]) -> None:
        nonlocal tries
        tries += 1
        if any(row["event_type"] == "bad" for row in rows):
            raise _db_error(sqlstate)
        stored.extend(row["event_type"] for row in rows)

    monkeypatch.setattr(audit_hold, "_write", write)
    for event in ["a", "bad", "c", "d"]:
        audit_hold.enqueue([_row(event)], [])
    await audit_hold.drain()
    assert sorted(stored) == ["a", "c", "d"]
    assert tries == 5  # whole batch, [a, bad] -> [a], [bad]; [c, d]: no retries of a row-caused failure


class LostSession(FakeSession):
    """A session whose connection is lost during the commit."""

    async def commit(self) -> None:
        FakeSession.commits += 1
        raise _db_error(invalidated=True)


async def test_a_commit_that_loses_its_connection_is_not_retried_and_counts_as_stored(
    monkeypatch: pytest.MonkeyPatch, throttle: Throttle, caplog: pytest.LogCaptureFixture
) -> None:
    from specivo.core import database

    FakeSession.commits = 0
    monkeypatch.setattr(database, "get_session_factory", lambda: LostSession)
    with caplog.at_level(logging.WARNING, logger=audit_hold.__name__):
        audit_hold.enqueue([], [("k", {"event_type": "on_behalf_of_refused"}, None)])  # type: ignore[list-item]
        await audit_hold.drain()
    assert FakeSession.commits == 1 and throttle.settled == [(1, True)]
    assert "outcome unknown" in caplog.text and "secret-row-value" not in caplog.text
