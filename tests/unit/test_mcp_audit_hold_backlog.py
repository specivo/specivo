"""A tool call's held audit rows: written after the answer, but by the call itself once too many wait.

``specivo.mcp.audit_hold.held_audit`` hands the rows of a finished call to a
task of its own. Past ``MAX_PENDING_WRITES`` waiting tasks the call waits for
its own before it answers, so a flood of calls slows down instead of piling
up rows that a shutdown would lose.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from specivo.mcp import audit_hold
from specivo.services.security_audit_service import AuditEvent, record_event

pytestmark = [pytest.mark.unit]


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> list[list[dict[str, Any]]]:
    rows: list[list[dict[str, Any]]] = []

    async def write(buffer: list[dict[str, Any]], held: list[Any]) -> None:
        rows.append(buffer)

    monkeypatch.setattr(audit_hold, "_decide_and_write", write)
    return rows


async def _one_call() -> None:
    async with audit_hold.held_audit():
        assert record_event(AuditEvent.SESSIONS_REVOKED, user_id=1)


async def test_rows_are_written_after_the_call_while_few_wait(written: list[list[dict[str, Any]]]) -> None:
    await _one_call()
    assert written == []
    await audit_hold.drain()
    assert len(written) == 1 and written[0][0]["event_type"] == "sessions_revoked"


async def _quiet_call() -> None:
    async with audit_hold.held_audit():
        pass


@pytest.mark.parametrize("call", [_one_call, _quiet_call], ids=["with_rows", "without_rows"])
async def test_past_the_backlog_every_call_waits_until_the_writes_are_done(
    written: list[list[dict[str, Any]]], monkeypatch: pytest.MonkeyPatch, call: Any
) -> None:
    """With or without rows of its own, a call answers only once the backlog is under the mark.

    So the wait cannot tell a call that wrote a refusal from one that wrote nothing.
    """
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(buffer: list[dict[str, Any]], held: list[Any]) -> None:
        started.set()
        await release.wait()
        written.append(buffer)

    monkeypatch.setattr(audit_hold, "_decide_and_write", slow)
    await _one_call()  # one write pending, stuck
    await started.wait()
    monkeypatch.setattr(audit_hold, "MAX_PENDING_WRITES", 1)

    answered = asyncio.create_task(call())
    await asyncio.sleep(0.05)
    assert not answered.done()
    release.set()
    await asyncio.wait_for(answered, 5)
    await audit_hold.drain()
    assert not audit_hold._finishing
