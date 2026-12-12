"""A tool call's held audit rows: written after the answer, but by the call itself once too many wait.

``specivo.mcp.audit_hold.held_audit`` hands the rows of a finished call to a
task of its own. Past ``MAX_PENDING_WRITES`` waiting tasks the call waits for
its own before it answers, so a flood of calls slows down instead of piling
up rows that a shutdown would lose.
"""

from __future__ import annotations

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


async def test_past_the_backlog_a_call_writes_its_rows_before_it_answers(
    written: list[list[dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(audit_hold, "MAX_PENDING_WRITES", 0)
    await _one_call()
    assert len(written) == 1
    assert not audit_hold._finishing
