"""Hold an MCP tool call's audit rows back until the call has answered, and write them from a bounded queue.

A meeting write by an agent on a meeting hidden from it only by the person it
acts for answers "not found", exactly as for a meeting that does not exist,
and still writes an ``on_behalf_of_refused`` audit row
(``meeting_access.audit_hidden_write``). In an HTTP request that row is held
on the request's audit context and written after the response
(``AuditBatchMiddleware``), so the answer takes the same time whether a row
is written or not. A tool call is often answered on a stream whose request
has ended (its audit context released), and the row would then be decided
and written before the answer: a timing oracle for the hidden object.

:func:`held_audit` binds an audit context of the call's own around every tool
call (``specivo.mcp.app._get_session_and_user``; the address, user agent and
request id of the enclosing context kept), with throttled events held back and
:func:`~specivo.services.security_audit_service.record_event` rows buffered.

When the call ends, successfully, with an error or cancelled, its rows and held
events go onto a bounded queue in the ``finally``, synchronously, before any
``await``: a cancelled call still leaves its rows, and the call path awaits
nothing that depends on whether it had rows. How many calls may run at once is
limited before the tool body, by counts of calls, not of rows
(``specivo.mcp.call_admission``).

A few worker tasks per event loop (:data:`WORKERS`, started when items wait
and ending when the queue is empty) take up to :data:`BATCH_ITEMS` items at a
time, decide the held events (``audit_throttle.admit_held``), write all rows in
one session, and settle the throttle's claims (``audit_throttle.settle``). Only
the database write has a deadline (:data:`WRITE_SECONDS`, :data:`WRITE_ATTEMPTS`
tries): a timeout or an error still ends in ``settle(stored=False)``, which
gives the counts back. A shutdown that cancels a worker mid-write leaves its
claims to the throttle's sweep.

Hard bound: the queue holds :data:`QUEUE_ITEMS` items. When it is full, the
item goes to one of at most :data:`OVERFLOW_TASKS` tasks that wait up to
:data:`OVERFLOW_WAIT_SECONDS` for room, off the call path; past that deadline,
or with every overflow task taken, the rows are dropped with a warning naming
their event types (never their content). :func:`drain` waits for the queue and
the overflow (the app's shutdown, and tests that read the rows).
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from collections import Counter
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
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

#: Finished calls whose rows may wait at once. An item is a few rows (usually one or two), so this is a few
#: MB at most, and at a few ms per batch the workers clear it in seconds.
QUEUE_ITEMS = 2048
#: Worker tasks per event loop; each holds one pooled connection while it writes (pool 10 + overflow 20).
WORKERS = 4
#: Finished calls one worker writes in one session.
BATCH_ITEMS = 32
#: Tasks waiting for room in a full queue; past this many, a call's rows are dropped at once.
OVERFLOW_TASKS = 64
#: How long such a task waits for room before it drops its rows.
OVERFLOW_WAIT_SECONDS = 2.0
#: How long one database write of a batch may take before it counts as failed.
WRITE_SECONDS = 10.0
#: Tries of a batch's write before its rows are dropped (and the throttle's counts given back).
WRITE_ATTEMPTS = 3
#: Pause before the next try, times the number of the try.
RETRY_DELAY_SECONDS = 0.5


@dataclass(slots=True)
class _Item:
    """The audit rows of one finished tool call: buffered rows, and throttled events not yet decided."""

    rows: list[dict[str, Any]]
    held: list[HeldEvent]


@dataclass(slots=True)
class _Flusher:
    """The queue of one event loop, its workers and its overflow tasks (tasks are kept so none is dropped)."""

    queue: asyncio.Queue[_Item] = field(default_factory=lambda: asyncio.Queue(QUEUE_ITEMS))
    workers: set[asyncio.Task[None]] = field(default_factory=set)
    overflow: set[asyncio.Task[None]] = field(default_factory=set)


#: One flusher per event loop (a queue belongs to the loop it is first used on).
_flushers: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Flusher] = weakref.WeakKeyDictionary()


def _flusher() -> _Flusher:
    loop = asyncio.get_running_loop()
    flusher = _flushers.get(loop)
    if flusher is None:
        flusher = _flushers[loop] = _Flusher()
    return flusher


@asynccontextmanager
async def held_audit() -> AsyncIterator[None]:
    """Run the body with its audit rows held back and queued when it ends; see the module docstring."""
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
            enqueue(buffer, held)  # synchronous: nothing on the call path waits for its rows


def enqueue(rows: list[dict[str, Any]], held: list[HeldEvent]) -> None:
    """Queue a finished call's rows without waiting; a full queue hands them to the overflow (or drops them)."""
    flusher = _flusher()
    item = _Item(rows, held)
    try:
        flusher.queue.put_nowait(item)
    except asyncio.QueueFull:
        _overflow(flusher, item)
        return
    _start_workers(flusher)


def _overflow(flusher: _Flusher, item: _Item) -> None:
    if len(flusher.overflow) >= OVERFLOW_TASKS:
        _dropped([item], "the audit queue and its overflow are full")
        return
    task = asyncio.create_task(_wait_for_room(flusher, item))
    flusher.overflow.add(task)
    task.add_done_callback(flusher.overflow.discard)


async def _wait_for_room(flusher: _Flusher, item: _Item) -> None:
    try:
        async with asyncio.timeout(OVERFLOW_WAIT_SECONDS):
            await flusher.queue.put(item)
    except TimeoutError:
        _dropped([item], f"the audit queue stayed full for {OVERFLOW_WAIT_SECONDS:.0f} s")
        return
    _start_workers(flusher)


def _start_workers(flusher: _Flusher) -> None:
    while len(flusher.workers) < min(WORKERS, flusher.queue.qsize()):
        task = asyncio.create_task(_work(flusher))
        flusher.workers.add(task)
        task.add_done_callback(flusher.workers.discard)


async def _work(flusher: _Flusher) -> None:
    """Write batches until the queue is empty; never raises."""
    queue = flusher.queue
    while True:
        batch: list[_Item] = []
        while len(batch) < BATCH_ITEMS and not queue.empty():
            batch.append(queue.get_nowait())
        if not batch:
            # Leave the set before returning (no await in between), so an item queued now starts a new worker.
            if (me := asyncio.current_task()) is not None:
                flusher.workers.discard(me)
            return
        try:
            await _flush(batch)
        except Exception:  # an audit write never breaks anything else
            logger.warning("Audit rows of MCP tool calls could not be written", exc_info=True)
        finally:
            for _ in batch:
                queue.task_done()


async def _flush(batch: list[_Item]) -> None:
    rows = [row for item in batch for row in item.rows]
    held = [event for item in batch for event in item.held]
    await _decide_and_write(rows, held)


async def _decide_and_write(rows: list[dict[str, Any]], held: list[HeldEvent]) -> None:
    """Decide the held events, write them with *rows*, then settle their claims (stored or given back)."""
    from specivo.services import audit_throttle

    admitted = await audit_throttle.admit_held(held) if held else []
    written = [*rows, *(admission.row for admission in admitted)]
    stored = not written or await _write_with_retries(written)
    await audit_throttle.settle(admitted, stored=stored)


async def _write_with_retries(rows: list[dict[str, Any]]) -> bool:
    """Write *rows* in one session, retried; the deadline is on each write, so the caller always settles."""
    for attempt in range(1, WRITE_ATTEMPTS + 1):
        try:
            async with asyncio.timeout(WRITE_SECONDS):
                await _write(rows)
        except Exception:  # TimeoutError included
            logger.warning("Audit rows of MCP tool calls failed to write (try %d)", attempt, exc_info=True)
        else:
            return True
        if attempt < WRITE_ATTEMPTS:
            await asyncio.sleep(RETRY_DELAY_SECONDS * attempt)
    _dropped_types(_types(rows), f"the write failed {WRITE_ATTEMPTS} times")
    return False


async def _write(rows: list[dict[str, Any]]) -> None:
    from specivo.core.database import get_session_factory

    async with get_session_factory()() as session:
        session.add_all(bounded_log(row) for row in rows)
        await session.commit()


def _types(rows: Iterable[dict[str, Any]]) -> Counter[str]:
    return Counter(str(row.get("event_type", "?")) for row in rows)


def _dropped(items: list[_Item], why: str) -> None:
    rows = [row for item in items for row in item.rows]
    events = [event for item in items for _key, event, _policy in item.held]
    _dropped_types(_types(rows) + _types(events), why)


def _dropped_types(types: Counter[str], why: str) -> None:
    listed = ", ".join(f"{name} x{count}" for name, count in sorted(types.items()))
    logger.warning("Dropped MCP tool call audit rows (%s): %s", why, listed)


async def drain(seconds: float = 3.0) -> None:
    """Wait at most *seconds* until every queued, waiting and in-flight row of finished tool calls is written."""
    flusher = _flushers.get(asyncio.get_running_loop())
    if flusher is None:
        return
    try:
        async with asyncio.timeout(seconds):
            while flusher.overflow:
                await asyncio.wait(set(flusher.overflow))
            await flusher.queue.join()
    except TimeoutError:
        logger.warning(
            "MCP tool call audit rows still unwritten after %.0f s: %d queued, %d waiting for room",
            seconds,
            flusher.queue.qsize(),
            len(flusher.overflow),
        )
