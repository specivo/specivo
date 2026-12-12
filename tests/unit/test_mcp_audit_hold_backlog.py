"""Backpressure of held MCP audit writes: equal for every call, never losing a row, bounded.

``specivo.mcp.audit_hold.held_audit`` schedules a finished call's write before
it awaits anything, then waits, if its key or all keys have too many writes
pending, for that snapshot of earlier writes (never its own) and at most
``BACKLOG_WAIT_SECONDS``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

import pytest

from specivo.mcp import audit_hold
from specivo.mcp.auth import mcp_raw_key_var
from specivo.services.security_audit_service import AuditEvent, record_event

pytestmark = [pytest.mark.unit]

KEY_A = "spv_" + "a" * 40
KEY_B = "spv_" + "b" * 40


class Writes:
    """Stands in for the DB write: records each buffer, and can be held until released."""

    def __init__(self) -> None:
        self.rows: list[list[dict[str, Any]]] = []
        self.gate = asyncio.Event()
        self.gate.set()

    async def __call__(self, buffer: list[dict[str, Any]], held: list[Any]) -> None:
        await self.gate.wait()
        self.rows.append(buffer)


@pytest.fixture
def writes(monkeypatch: pytest.MonkeyPatch) -> Writes:
    stub = Writes()
    monkeypatch.setattr(audit_hold, "_decide_and_write", stub)
    return stub


async def _with_rows(key: str = KEY_A) -> None:
    mcp_raw_key_var.set(key)
    async with audit_hold.held_audit():
        assert record_event(AuditEvent.SESSIONS_REVOKED, user_id=1)


async def _without_rows(key: str = KEY_A) -> None:
    mcp_raw_key_var.set(key)
    async with audit_hold.held_audit():
        pass


async def _stuck_backlog(writes: Writes, key: str = KEY_A) -> None:
    """One write pending and held, made by a call of *key*."""
    writes.gate.clear()
    await asyncio.create_task(_with_rows(key))
    assert len(audit_hold._finishing) == 1


async def _blocked(call: Callable[[], Coroutine[Any, Any, None]]) -> asyncio.Task[None]:
    task = asyncio.create_task(call())
    await asyncio.sleep(0.05)
    return task


async def test_rows_are_written_after_the_call_while_few_wait(writes: Writes) -> None:
    await _with_rows()
    assert writes.rows == []
    await audit_hold.drain()
    assert len(writes.rows) == 1 and writes.rows[0][0]["event_type"] == "sessions_revoked"


@pytest.mark.parametrize("call", [_with_rows, _without_rows], ids=["with_rows", "without_rows"])
async def test_past_the_global_mark_every_call_waits_alike(
    writes: Writes, monkeypatch: pytest.MonkeyPatch, call: Callable[[], Coroutine[Any, Any, None]]
) -> None:
    """With or without rows of its own, a call answers only once the earlier writes are under the mark.

    So the wait cannot tell a call that wrote a refusal from one that wrote nothing.
    """
    await _stuck_backlog(writes, KEY_B)
    monkeypatch.setattr(audit_hold, "MAX_PENDING_WRITES", 1)
    answered = await _blocked(call)
    assert not answered.done()
    writes.gate.set()
    await asyncio.wait_for(answered, 5)
    await audit_hold.drain()
    assert not audit_hold._finishing and not audit_hold._by_key


async def test_a_call_cancelled_while_it_waits_still_leaves_its_rows(
    writes: Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client that goes away during the wait cannot drop its refusal rows: they were scheduled first."""
    await _stuck_backlog(writes)
    monkeypatch.setattr(audit_hold, "MAX_PENDING_WRITES", 1)
    waiting = await _blocked(_with_rows)
    assert len(audit_hold._finishing) == 2
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    writes.gate.set()
    await audit_hold.drain()
    assert len(writes.rows) == 2


async def test_the_wait_is_bounded(writes: Writes, monkeypatch: pytest.MonkeyPatch) -> None:
    """A write that never finishes holds a call back for BACKLOG_WAIT_SECONDS at most."""
    await _stuck_backlog(writes)
    monkeypatch.setattr(audit_hold, "MAX_PENDING_WRITES", 1)
    monkeypatch.setattr(audit_hold, "BACKLOG_WAIT_SECONDS", 0.1)
    await asyncio.wait_for(_without_rows(), 2)
    writes.gate.set()
    await audit_hold.drain()


async def test_a_key_past_its_own_mark_waits_and_another_key_does_not(
    writes: Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _stuck_backlog(writes, KEY_A)
    monkeypatch.setattr(audit_hold, "MAX_PENDING_PER_KEY", 1)
    flooder = await _blocked(lambda: _without_rows(KEY_A))
    assert not flooder.done()
    await asyncio.wait_for(_without_rows(KEY_B), 1)
    writes.gate.set()
    await asyncio.wait_for(flooder, 5)
    await audit_hold.drain()


async def test_a_write_that_hangs_is_given_up(writes: Writes, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audit_hold, "WRITE_SECONDS", 0.05)
    writes.gate.clear()
    await _with_rows()
    await audit_hold.drain(seconds=2)
    assert not audit_hold._finishing and writes.rows == []
