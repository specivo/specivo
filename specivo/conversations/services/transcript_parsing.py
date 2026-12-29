"""Running the parsers of transcripts and of chat exports (:func:`run`) without starving the process.

Parsing is pure Python and memory-hungry: a 5 MiB JSON transcript takes about
130 MB while it is parsed. The decision for the web process:

- **Every parse runs in a worker thread** of a dedicated, bounded pool, so the
  event loop keeps serving other requests while a file is parsed and
  abandoned parses can never grow a thread pool.
- **Large files queue**: content over ``TRANSCRIPT_LARGE_PARSE_BYTES`` (1 MiB)
  takes one of ``TRANSCRIPT_LARGE_PARSE_SLOTS`` (1) slots per process, and the
  large pool has exactly that many threads, so a process holds at most one
  large parse in memory at a time. A request that cannot get the slot within
  ``TRANSCRIPT_PARSE_WAIT_SECONDS`` is answered 503 ``transcript_busy`` with
  ``Retry-After``; nothing is stored. Smaller files use a pool of
  ``TRANSCRIPT_SMALL_PARSE_THREADS`` threads.
- **A slot is freed when the thread returns**, not when the request ends: a
  thread cannot be cancelled, so a client that drops the connection mid-parse
  leaves its parse running, and the slot stays taken until it finishes (a
  parse that had not started yet is cancelled and frees the slot at once).
  Dropping connections therefore cannot start more parses than the cap.
- **No Celery job**: preview and import answer with the parse report, the
  file is at most 5 MiB, and the parse takes seconds; a job would add a
  polling protocol for no gain in memory (the worker would parse the same
  file). Peak memory is bounded by the slot count per process instead. The
  messages of a chat export are another matter: a job stores them
  (:mod:`~specivo.conversations.services.history_import`), and reads the file
  through the same pools, some messages at a time.
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from functools import partial
from typing import Any

from specivo.conversations import transcripts
from specivo.conversations.transcripts import ParseResult
from specivo.core.constants import (
    TRANSCRIPT_LARGE_PARSE_BYTES,
    TRANSCRIPT_LARGE_PARSE_SLOTS,
    TRANSCRIPT_PARSE_WAIT_SECONDS,
    TRANSCRIPT_SMALL_PARSE_THREADS,
)
from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _

CODE_BUSY = "transcript_busy"
RETRY_AFTER_SECONDS = 10
LARGE_THREAD_PREFIX = "transcript-parse-large"

logger = logging.getLogger(__name__)

_large_pool = ThreadPoolExecutor(max_workers=TRANSCRIPT_LARGE_PARSE_SLOTS, thread_name_prefix=LARGE_THREAD_PREFIX)
_small_pool = ThreadPoolExecutor(max_workers=TRANSCRIPT_SMALL_PARSE_THREADS, thread_name_prefix="transcript-parse")

# One semaphore per event loop: an asyncio primitive is bound to the loop that first waits on it.
_slots: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = weakref.WeakKeyDictionary()


def large_slots() -> asyncio.Semaphore:
    """The large-parse slots of the running event loop."""
    loop = asyncio.get_running_loop()
    slots = _slots.get(loop)
    if slots is None:
        slots = asyncio.Semaphore(TRANSCRIPT_LARGE_PARSE_SLOTS)
        _slots[loop] = slots
    return slots


def busy() -> AppError:
    """503: another large file is being parsed by this process."""
    return AppError(
        code=CODE_BUSY,
        message=_("Another large file is being read; try again in a moment."),
        status_code=503,
        headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
    )


def _release_when_done(loop: asyncio.AbstractEventLoop, slots: asyncio.Semaphore) -> Callable[[Future[Any]], None]:
    """A done-callback (run in the worker thread) that frees one slot on *loop*."""

    def release(_future: Future[Any]) -> None:
        try:
            loop.call_soon_threadsafe(slots.release)
        except RuntimeError:  # the loop is closed: nobody waits on its slots any more
            logger.debug("Transcript parse finished after its event loop closed")

    return release


async def parse(content: bytes, filename: str | None, fmt: str | None) -> ParseResult:
    """``transcripts.parse`` in a worker thread; large files one at a time (see the module docstring)."""
    return await run(len(content), partial(transcripts.parse, content, filename, fmt))


async def run[T](size: int, read: Callable[[], T]) -> T:
    """*read*, which parses a file of *size* bytes, in the pool for that size; 503 when the large one stays taken."""
    if size <= TRANSCRIPT_LARGE_PARSE_BYTES:
        return await asyncio.wrap_future(_small_pool.submit(read))
    slots = large_slots()
    try:
        async with asyncio.timeout(TRANSCRIPT_PARSE_WAIT_SECONDS):
            await slots.acquire()
    except TimeoutError as exc:
        raise busy() from exc
    try:
        future = _large_pool.submit(read)
    except BaseException:
        slots.release()
        raise
    # Freed when the thread returns (or the parse is cancelled before it starts), never on the request's cancel.
    future.add_done_callback(_release_when_done(asyncio.get_running_loop(), slots))
    return await asyncio.wrap_future(future)
