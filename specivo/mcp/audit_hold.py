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
The one path still decided inline is the throttle's own cap: past
``audit_throttle.MAX_HELD`` held events in one call, further throttled events
are decided (and written) during the call, as in an HTTP request.

**The call path.** When the call ends, successfully, with an error or
cancelled, its rows and held events go onto a bounded queue in the
``finally``, synchronously, before any ``await``: a cancelled call still leaves
its rows, and the call path awaits nothing that depends on whether it had
rows. A dropped item is only counted there; the warning is logged later, from
a timer (:data:`DROP_LOG_SECONDS`). How many calls may run at once is limited
before the tool body, by counts of calls, not of rows
(``specivo.mcp.call_admission``).

**The workers.** A few worker tasks per event loop (:data:`WORKERS`, started
when items wait, each in an empty context so none carries a caller's context
vars, and ending when the queue is empty) take up to :data:`BATCH_ITEMS` items
at a time. A batch starts no sooner than :data:`START_DELAY_SECONDS` after its
newest item was queued, so none of its work (JSON, Valkey, ORM) shares the loop
with the answer being serialised and sent. Then it decides the held events
(``audit_throttle.admit_held``, Valkey asked for :data:`DECIDE_SECONDS` at most
over the batch, the rest decided without it), writes all rows in one session,
and settles the throttle's claims (``audit_throttle.settle``, which runs few
restores at once).

**The write.** The insert and the commit each have :data:`WRITE_SECONDS`. A
failure caused by the rows themselves (SQLSTATE class 22 or 23, a data or
integrity error, a parameter that cannot be bound) is not retried; any other
failure before the commit (connection, timeout, serialization, shutdown, too
many connections) is retried (:data:`WRITE_ATTEMPTS` tries). A commit that
times out or loses its connection is not retried, since it may have reached
the server: its outcome is unknown, it is logged, and the rows are settled as
stored (a lost row is less harmful than duplicate rows and counts given back
twice). After a failure caused by the rows, the batch is split in halves, down
to single rows, so one bad row drops only itself. Whatever is finally not
stored is settled with ``stored=False``, which gives the throttle's counts back. A shutdown that
cancels a worker mid-write leaves its claims to the throttle's sweep. Failures
are logged with the exception's class and SQLSTATE and the event types, never
with the exception text (a database error can quote row values).

**Hard bound.** The queue holds :data:`QUEUE_ITEMS` items, and one API key, or
one user over all their keys (``call_admission.caller_groups``), at most
:data:`QUEUE_SHARE` of them, waiting in the overflow included: past its share a
flooding caller's rows are dropped, not other callers'. When the queue is
full, the item goes to one of at most :data:`OVERFLOW_TASKS` tasks that wait up
to :data:`OVERFLOW_WAIT_SECONDS` for room, off the call path; past that
deadline, or with every overflow task taken, the rows are dropped. The
overflow is not fair: the overflow tasks are shared by all callers (only the
queue share is per caller), and a call that finds room puts its item at once,
ahead of overflow tasks woken for the same room. :func:`drain` waits for the
queue and the overflow (the app's shutdown, and tests that read the rows).
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import enum
import logging
import weakref
from collections import Counter
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from specivo.mcp import call_admission
from specivo.services.security_audit_service import (
    bind_audit_context,
    bounded_log,
    current_request_info,
    release_audit_context,
)

if TYPE_CHECKING:
    from specivo.services.audit_throttle import Admission, HeldEvent

logger = logging.getLogger(__name__)

#: Finished calls whose rows may wait at once. An item is a few rows (usually one or two), so this is a few
#: MB at most, and at a few ms per batch the workers clear it in seconds.
QUEUE_ITEMS = 2048
#: Items of one key or one user (queued or waiting for room), so a flood cannot crowd out other callers' rows.
QUEUE_SHARE = 256
#: Worker tasks per event loop; each holds one pooled connection while it writes (pool 10 + overflow 20).
WORKERS = 4
#: Finished calls one worker writes in one session.
BATCH_ITEMS = 32
#: The least time between queuing a call's rows and starting the batch that holds them. Serialising and
#: sending an answer takes well under a millisecond to a few on the loop, even for a large one; 100 ms is far
#: past that and still nothing for an audit row.
START_DELAY_SECONDS = 0.1
#: Tasks waiting for room in a full queue; past this many, a call's rows are dropped at once.
OVERFLOW_TASKS = 64
#: How long such a task waits for room before it drops its rows.
OVERFLOW_WAIT_SECONDS = 2.0
#: How long a batch may wait on Valkey to decide its held events (one held Valkey wait); then they are decided
#: without Valkey, so a slow Valkey cannot stall the workers while the queue fills.
DECIDE_SECONDS = 2.0
#: How long the insert, and then the commit, of one write may take.
WRITE_SECONDS = 10.0
#: Tries of a write that failed for a reason other than its rows (connection, timeout before the commit).
WRITE_ATTEMPTS = 3
#: Pause before the next try, times the number of the try.
RETRY_DELAY_SECONDS = 0.5
#: Dropped rows are counted and logged at most once per this many seconds, never on the call path.
DROP_LOG_SECONDS = 1.0


class CommitUncertainError(Exception):
    """The commit timed out: it may or may not have reached the server."""


class _Outcome(enum.Enum):
    STORED = "stored"
    UNKNOWN = "unknown"  # the commit timed out: treated as stored
    FAILED = "failed"  # connection or timeout, tried WRITE_ATTEMPTS times
    BAD_ROWS = "bad_rows"  # caused by the rows: not retried, the batch is split


@dataclass(slots=True)
class _Item:
    """The audit rows of one finished tool call: buffered rows, and throttled events not yet decided."""

    rows: list[dict[str, Any]]
    held: list[HeldEvent]
    #: The call's admission groups (its key, its user), whose share of the queue it takes.
    groups: tuple[str, ...] = ()
    #: The loop time before which no batch holding it starts.
    ready_at: float = 0.0


@dataclass(slots=True)
class _Flusher:
    """The queue of one event loop, its workers and its overflow tasks (tasks are kept so none is dropped)."""

    queue: asyncio.Queue[_Item] = field(default_factory=lambda: asyncio.Queue(QUEUE_ITEMS))
    workers: set[asyncio.Task[None]] = field(default_factory=set)
    overflow: set[asyncio.Task[None]] = field(default_factory=set)
    #: Items per group, queued or waiting for room.
    pending: dict[str, int] = field(default_factory=dict)
    #: Dropped rows not logged yet: event type counts by reason.
    drops: dict[str, Counter[str]] = field(default_factory=dict)
    drop_log: asyncio.TimerHandle | None = None

    def take_share(self, item: _Item) -> bool:
        if any(self.pending.get(group, 0) >= QUEUE_SHARE for group in item.groups):
            return False
        for group in item.groups:
            self.pending[group] = self.pending.get(group, 0) + 1
        return True

    def give_share(self, item: _Item) -> None:
        for group in item.groups:
            left = self.pending.get(group, 1) - 1
            if left > 0:
                self.pending[group] = left
            else:
                self.pending.pop(group, None)


#: One flusher per event loop (a queue belongs to the loop it is first used on).
_flushers: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Flusher] = weakref.WeakKeyDictionary()


def _flusher() -> _Flusher:
    loop = asyncio.get_running_loop()
    flusher = _flushers.get(loop)
    if flusher is None:
        flusher = _flushers[loop] = _Flusher()
    return flusher


def _spawn(coro: Any) -> asyncio.Task[None]:
    """A task in an empty context: it outlives the call that started it and must not carry its context vars."""
    return asyncio.create_task(coro, context=contextvars.Context())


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
    ready_at = asyncio.get_running_loop().time() + START_DELAY_SECONDS
    item = _Item(rows, held, tuple(call_admission.caller_groups()), ready_at)
    if not flusher.take_share(item):
        _note_dropped([item], "the caller's share of the audit queue is full")
        return
    try:
        flusher.queue.put_nowait(item)
    except asyncio.QueueFull:
        _overflow(flusher, item)
        return
    _start_workers(flusher)


def _overflow(flusher: _Flusher, item: _Item) -> None:
    if len(flusher.overflow) >= OVERFLOW_TASKS:
        flusher.give_share(item)
        _note_dropped([item], "the audit queue and its overflow are full")
        return
    task = _spawn(_wait_for_room(flusher, item))
    flusher.overflow.add(task)
    task.add_done_callback(flusher.overflow.discard)


async def _wait_for_room(flusher: _Flusher, item: _Item) -> None:
    try:
        async with asyncio.timeout(OVERFLOW_WAIT_SECONDS):
            await flusher.queue.put(item)
    except TimeoutError:
        flusher.give_share(item)
        _note_dropped([item], f"the audit queue stayed full for {OVERFLOW_WAIT_SECONDS:.0f} s")
        return
    _start_workers(flusher)


def _start_workers(flusher: _Flusher) -> None:
    while len(flusher.workers) < min(WORKERS, flusher.queue.qsize()):
        task = _spawn(_work(flusher))
        flusher.workers.add(task)
        task.add_done_callback(flusher.workers.discard)


def _take_batch(flusher: _Flusher) -> list[_Item]:
    batch: list[_Item] = []
    while len(batch) < BATCH_ITEMS and not flusher.queue.empty():
        batch.append(item := flusher.queue.get_nowait())
        flusher.give_share(item)
    return batch


async def _work(flusher: _Flusher) -> None:
    """Write batches until the queue is empty; never raises."""
    loop = asyncio.get_running_loop()
    while batch := _take_batch(flusher):
        try:
            # Items are queued in order, so the last one is the newest.
            await asyncio.sleep(max(0.0, batch[-1].ready_at - loop.time()))
            await _flush(batch)
        except Exception as exc:  # noqa: BLE001 - an audit write never breaks anything else; logged without its text
            logger.warning("Audit rows of MCP tool calls could not be written: %s", _described(exc))
        finally:
            for _ in batch:
                flusher.queue.task_done()
    # Leave the set before returning (no await since the queue was found empty): an item queued now starts a worker.
    if (me := asyncio.current_task()) is not None:
        flusher.workers.discard(me)


async def _flush(batch: list[_Item]) -> None:
    rows = [row for item in batch for row in item.rows]
    held = [event for item in batch for event in item.held]
    await _decide_and_write(rows, held)


async def _decide_and_write(rows: list[dict[str, Any]], held: list[HeldEvent]) -> None:
    """Decide the held events, write them with *rows*, then settle their claims (stored or given back)."""
    from specivo.services import audit_throttle

    admitted = await audit_throttle.admit_held(held, budget=DECIDE_SECONDS) if held else []
    units: list[tuple[dict[str, Any], Admission | None]] = [(row, None) for row in rows]
    units += [(admission.row, admission) for admission in admitted]
    if units:
        await _store(units)


async def _store(units: list[tuple[dict[str, Any], Admission | None]]) -> None:
    """Write *units* (a row, and the admission it came from if any), split in halves while their rows fail."""
    from specivo.services import audit_throttle

    rows = [row for row, _admission in units]
    outcome = await _write_with_retries(rows)
    if outcome is _Outcome.BAD_ROWS and len(units) > 1:
        half = len(units) // 2
        await _store(units[:half])
        await _store(units[half:])
        return
    stored = outcome in (_Outcome.STORED, _Outcome.UNKNOWN)
    if not stored:
        _note_types(_types(rows), f"the write failed ({outcome.value})")
    await audit_throttle.settle([admission for _row, admission in units if admission], stored=stored)


async def _write_with_retries(rows: list[dict[str, Any]]) -> _Outcome:
    """Write *rows* in one session; retried only when neither the rows nor a sent commit can be the cause."""
    for attempt in range(1, WRITE_ATTEMPTS + 1):
        try:
            # No deadline around the whole write: one that fired during the commit would make it look retryable.
            # _write bounds its own phases (insert, commit, close).
            await _write(rows)
        except CommitUncertainError:
            logger.warning("Audit rows of MCP tool calls: commit timed out, outcome unknown: %s", _listed(_types(rows)))
            return _Outcome.UNKNOWN
        except Exception as exc:  # noqa: BLE001 - TimeoutError included; logged without its text
            logger.warning(
                "Audit rows of MCP tool calls failed to write (try %d, %s): %s",
                attempt,
                _described(exc),
                _listed(_types(rows)),
            )
            if _caused_by_rows(exc):
                return _Outcome.BAD_ROWS
        else:
            return _Outcome.STORED
        if attempt < WRITE_ATTEMPTS:
            await asyncio.sleep(RETRY_DELAY_SECONDS * attempt)
    return _Outcome.FAILED


async def _write(rows: list[dict[str, Any]]) -> None:
    """Insert *rows*, then commit, each within ``WRITE_SECONDS``; a late commit raises :class:`CommitUncertainError`."""
    from specivo.core.database import get_session_factory

    session = get_session_factory()()
    try:
        async with asyncio.timeout(WRITE_SECONDS):
            session.add_all(bounded_log(row) for row in rows)
            await session.flush()
        try:
            async with asyncio.timeout(WRITE_SECONDS):
                await session.commit()
        except Exception as exc:
            if _connection_lost(exc):  # the commit may have reached the server before the answer was lost
                raise CommitUncertainError from exc
            raise
    finally:
        with contextlib.suppress(Exception):
            async with asyncio.timeout(WRITE_SECONDS):
                await session.close()


#: SQLSTATE classes of errors the rows themselves cause: data exceptions and integrity violations.
_ROW_SQLSTATE_CLASSES = ("22", "23")
#: SQLSTATE class of a lost or refused connection.
_CONNECTION_SQLSTATE_CLASS = "08"


def _sqlstate(exc: BaseException) -> str | None:
    """The SQLSTATE of *exc*: on the driver error SQLAlchemy wraps (``orig``), its cause (asyncpg), or *exc* itself."""
    orig = getattr(exc, "orig", None)
    for candidate in (orig, getattr(orig, "__cause__", None), exc):
        sqlstate = getattr(candidate, "sqlstate", None)
        if sqlstate:
            return str(sqlstate)
    return None


def _caused_by_rows(exc: BaseException) -> bool:
    """Whether *exc* is a known failure of the rows themselves, which a retry cannot fix; anything else is retried."""
    from sqlalchemy.exc import DataError, DBAPIError, IntegrityError, StatementError

    if getattr(exc, "connection_invalidated", False):
        return False
    sqlstate = _sqlstate(exc)
    if sqlstate:
        return sqlstate[:2] in _ROW_SQLSTATE_CLASSES
    if isinstance(exc, DataError | IntegrityError):
        return True
    if isinstance(exc, DBAPIError):
        return False
    if isinstance(exc, StatementError):  # raised while preparing the rows' parameters, before the database
        return exc.orig is None or _caused_by_rows(exc.orig)
    return isinstance(exc, ValueError | TypeError)


def _connection_lost(exc: BaseException) -> bool:
    """Whether *exc* is a timeout or a lost connection, after which a commit's outcome is unknown."""
    from sqlalchemy.exc import InterfaceError

    if getattr(exc, "connection_invalidated", False):
        return True
    if isinstance(exc, TimeoutError | OSError | InterfaceError):
        return True
    sqlstate = _sqlstate(exc)
    return sqlstate is not None and sqlstate.startswith(_CONNECTION_SQLSTATE_CLASS)


def _described(exc: BaseException) -> str:
    """The exception's class and SQLSTATE: never its text, which for a database error quotes the row values."""
    sqlstate = _sqlstate(exc)
    return f"{type(exc).__name__} (SQLSTATE {sqlstate})" if sqlstate else type(exc).__name__


def _types(rows: Iterable[dict[str, Any]]) -> Counter[str]:
    return Counter(str(row.get("event_type", "?")) for row in rows)


def _listed(types: Counter[str]) -> str:
    return ", ".join(f"{name} x{count}" for name, count in sorted(types.items()))


def _note_dropped(items: list[_Item], why: str) -> None:
    rows = [row for item in items for row in item.rows]
    events = [event for item in items for _key, event, _policy in item.held]
    _note_types(_types(rows) + _types(events), why)


def _note_types(types: Counter[str], why: str) -> None:
    """Count dropped rows; they are logged by a timer, so a flood of drops costs the call path no log write."""
    flusher = _flusher()
    flusher.drops.setdefault(why, Counter()).update(types)
    if flusher.drop_log is None:
        loop = asyncio.get_running_loop()
        flusher.drop_log = loop.call_later(DROP_LOG_SECONDS, _log_drops, flusher, context=contextvars.Context())


def _log_drops(flusher: _Flusher) -> None:
    if flusher.drop_log is not None:
        flusher.drop_log.cancel()
        flusher.drop_log = None
    drops, flusher.drops = flusher.drops, {}
    for why, types in drops.items():
        logger.warning("Dropped MCP tool call audit rows (%s): %s", why, _listed(types))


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
    _log_drops(flusher)
