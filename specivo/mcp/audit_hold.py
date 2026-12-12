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
middleware does after a response. :func:`drain` waits for those tasks (the
app's shutdown, and tests that read the rows).

Backpressure: a flood of calls must slow down instead of piling up rows, without
telling a caller anything and without losing a row. So a call's write is
scheduled before anything is awaited (a call cancelled later still leaves its
rows), and then, if its key already has :data:`MAX_PENDING_PER_KEY` writes
pending, or all keys :data:`MAX_PENDING_WRITES`, it waits for that snapshot of
earlier writes, never its own, to fall under the mark, for at most
:data:`BACKLOG_WAIT_SECONDS`. The snapshot is taken before the call's own write
is added, so the wait is the same whether the call wrote rows or not; the per-key
mark makes a flooding key wait on its own backlog, not the others; the deadline
bounds every wait, and :data:`WRITE_SECONDS` bounds every write.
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
#: The same tasks by the API key of their call (its non-reversible principal; "" without a key).
_by_key: dict[str, set[asyncio.Task[None]]] = {}
#: At most this many of those tasks write at once, each with one pooled connection.
MAX_CONCURRENT_WRITES = 4
#: With this many writes pending for all keys, a finished call waits for them (see the module docstring).
MAX_PENDING_WRITES = 256
#: With this many writes pending for its own key, a finished call waits for those.
MAX_PENDING_PER_KEY = 32
#: The longest a call waits out a backlog before it answers anyway.
BACKLOG_WAIT_SECONDS = 5.0
#: The longest one write of held rows may take; past it the rows are given up, with a warning.
WRITE_SECONDS = 30.0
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
        key = _caller_key()
        ahead, mark = _backlog_ahead(key)  # before this call's own write: the wait cannot depend on it
        if buffer or held:
            _schedule(key, buffer, held)
        if ahead:
            await _wait_out(ahead, mark)


def _caller_key() -> str:
    from specivo.mcp.auth import key_principal, mcp_raw_key_var

    raw_key = mcp_raw_key_var.get()
    return key_principal(raw_key) if raw_key else ""


def _backlog_ahead(key: str) -> tuple[set[asyncio.Task[None]], int]:
    """The pending writes a call of *key* must wait on, and how few of them must remain."""
    own = _by_key.get(key, set())
    if len(own) >= MAX_PENDING_PER_KEY:
        return set(own), MAX_PENDING_PER_KEY
    if len(_finishing) >= MAX_PENDING_WRITES:
        return set(_finishing), MAX_PENDING_WRITES
    return set(), 0


def _schedule(key: str, buffer: list[dict[str, Any]], held: list[HeldEvent]) -> None:
    task = asyncio.create_task(_finish(buffer, held))
    _finishing.add(task)
    _by_key.setdefault(key, set()).add(task)
    task.add_done_callback(lambda done: _forget(key, done))


def _forget(key: str, task: asyncio.Task[None]) -> None:
    _finishing.discard(task)
    own = _by_key.get(key)
    if own is not None:
        own.discard(task)
        if not own:
            del _by_key[key]


async def _wait_out(ahead: set[asyncio.Task[None]], mark: int) -> None:
    """Wait until fewer than *mark* of *ahead* are pending, at most ``BACKLOG_WAIT_SECONDS``; cancels no write."""
    try:
        async with asyncio.timeout(BACKLOG_WAIT_SECONDS):
            while len(ahead) >= mark:
                _done, ahead = await asyncio.wait(ahead, return_when=asyncio.FIRST_COMPLETED)
    except TimeoutError:
        logger.info("An MCP tool call answered with %d held audit writes still pending ahead of it", len(ahead))


async def _finish(buffer: list[dict[str, Any]], held: list[HeldEvent]) -> None:
    """Decide the held events, write them with the buffered rows, then settle their claims; never raises."""
    await asyncio.sleep(0)  # let the call's answer go out first
    try:
        async with _writer_slots():
            async with asyncio.timeout(WRITE_SECONDS):  # the write itself, not the wait for a slot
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
