"""Hold an MCP tool call's throttled refusal rows back until the call has answered.

A meeting write by an agent on a meeting hidden from it only by the person it
acts for answers "not found", exactly as for a meeting that does not exist,
and still writes an ``on_behalf_of_refused`` audit row
(``meeting_access.audit_hidden_write``). In an HTTP request that row is held
on the request's audit context and written after the response
(``AuditBatchMiddleware``), so the answer takes the same time whether a row
is written or not. A tool call is often answered on a stream whose request
has ended (its audit context released), and the row would then be decided
and written before the answer: a timing oracle for the hidden meeting.

:func:`held_audit` binds an audit context of the call's own around the tool
(the address, user agent and request id of the enclosing context kept),
with throttled events held back and :func:`~specivo.services.security_audit_service.record_event`
rows buffered. When the call ends, successfully or not, a task of its own
decides the held events (``audit_throttle.admit_held``), writes them and the
buffer in one session on the process engine, and settles the claims, as the
middleware does after a response. Past :data:`MAX_PENDING_WRITES` such
tasks waiting, every call (with rows or without, so the delay says nothing
about what it wrote) waits until the backlog is back under the mark before
it answers, so a flood of calls slows down instead of piling up rows that a
shutdown would lose. :func:`drain` waits for those tasks (the app's
shutdown, and tests that read the rows).
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from specivo.services.security_audit_service import (
    bind_audit_context,
    bounded_log,
    current_request_info,
    release_audit_context,
)

if TYPE_CHECKING:
    from specivo.services.audit_throttle import HeldEvent

logger = logging.getLogger(__name__)

#: The tasks writing the held rows of finished tool calls, kept so none is dropped mid-run.
_finishing: set[asyncio.Task[None]] = set()
#: At most this many of those tasks write at once, each with one pooled connection.
MAX_CONCURRENT_WRITES = 4
#: With more than this many still waiting, every finished call (with rows or without) waits until
#: the backlog is under the mark before it answers, so a flood of calls cannot pile up unwritten rows.
MAX_PENDING_WRITES = 256
#: One semaphore per event loop (a semaphore belongs to the loop it first waits on).
_writers: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = weakref.WeakKeyDictionary()


def _writer_slots() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    slots = _writers.get(loop)
    if slots is None:
        slots = _writers[loop] = asyncio.Semaphore(MAX_CONCURRENT_WRITES)
    return slots


@asynccontextmanager
async def held_audit() -> AsyncIterator[None]:
    """Run the body with its throttled audit events held back and written after it; see the module docstring."""
    origin = current_request_info()
    buffer: list[dict[str, Any]] = []
    token = bind_audit_context(
        buffer,
        ip_address=origin["ip_address"],
        user_agent=origin["user_agent"],
        state={"request_id": origin["request_id"]},
        hold_throttled=True,
    )
    try:
        yield
    finally:
        held = release_audit_context(token)
        if buffer or held:
            task = asyncio.create_task(_finish(buffer, held))
            _finishing.add(task)
            task.add_done_callback(_finishing.discard)
        # Backlog: every call waits, with rows or without, so the wait tells nothing about what it
        # wrote. asyncio.wait cancels no write, so a cancelled call still leaves its rows written.
        while len(_finishing) > MAX_PENDING_WRITES:
            await asyncio.wait(set(_finishing), return_when=asyncio.FIRST_COMPLETED)


async def _finish(buffer: list[dict[str, Any]], held: list[HeldEvent]) -> None:
    """Decide the held events, write them with the buffered rows, then settle their claims; never raises."""
    await asyncio.sleep(0)  # let the call's answer go out first
    try:
        async with _writer_slots():
            await _decide_and_write(buffer, held)
    except Exception:  # an audit write never breaks anything else
        logger.warning("Held audit rows of an MCP tool call could not be written", exc_info=True)


async def _decide_and_write(buffer: list[dict[str, Any]], held: list[HeldEvent]) -> None:
    from specivo.services import audit_throttle

    admitted = await audit_throttle.admit_held(held) if held else []
    rows = [*buffer, *(admission.row for admission in admitted)]
    stored = not rows or await _write(rows)
    await audit_throttle.settle(admitted, stored=stored)


async def _write(rows: list[dict[str, Any]]) -> bool:
    from specivo.core.database import get_session_factory

    try:
        async with get_session_factory()() as session:
            session.add_all(bounded_log(row) for row in rows)
            await session.commit()
    except Exception:
        logger.warning("Held audit rows of an MCP tool call could not be written", exc_info=True)
        return False
    return True


async def drain(seconds: float = 3.0) -> None:
    """Wait at most *seconds* for the held rows of finished tool calls still being written."""
    if _finishing:
        _done, pending = await asyncio.wait(set(_finishing), timeout=seconds)
        if pending:
            logger.warning("%d MCP tool calls had held audit rows not yet written after %.0f s", len(pending), seconds)
