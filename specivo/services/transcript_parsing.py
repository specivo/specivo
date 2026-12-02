"""Running the transcript parser inside a web process without starving it.

Parsing is pure Python and memory-hungry: a 5 MiB JSON transcript takes about
130 MB while it is parsed. The decision for the web process:

- **Every parse runs in a worker thread** (``asyncio.to_thread``), so the event
  loop keeps serving other requests while a file is parsed.
- **Large files queue**: content over ``TRANSCRIPT_LARGE_PARSE_BYTES`` (1 MiB)
  takes one of ``TRANSCRIPT_LARGE_PARSE_SLOTS`` (1) slots per process and
  event loop, so a process holds at most one large parse in memory at a time.
  A request that cannot get the slot within ``TRANSCRIPT_PARSE_WAIT_SECONDS``
  is answered 503 ``transcript_busy`` with ``Retry-After``; nothing is stored.
- **No Celery job**: preview and import answer with the parse report, the
  file is at most 5 MiB, and the parse takes seconds; a job would add a
  polling protocol for no gain in memory (the worker would parse the same
  file). Peak memory is bounded by the slot count per process instead.
"""

from __future__ import annotations

import asyncio
import weakref

from specivo.core.constants import (
    TRANSCRIPT_LARGE_PARSE_BYTES,
    TRANSCRIPT_LARGE_PARSE_SLOTS,
    TRANSCRIPT_PARSE_WAIT_SECONDS,
)
from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.services import transcripts
from specivo.services.transcripts import ParseResult

CODE_BUSY = "transcript_busy"
RETRY_AFTER_SECONDS = 10

# One semaphore per event loop: an asyncio primitive is bound to the loop that first waits on it.
_slots: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = weakref.WeakKeyDictionary()


def _large_slots() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    slots = _slots.get(loop)
    if slots is None:
        slots = asyncio.Semaphore(TRANSCRIPT_LARGE_PARSE_SLOTS)
        _slots[loop] = slots
    return slots


def busy() -> AppError:
    """503: another large transcript is being parsed by this process."""
    return AppError(
        code=CODE_BUSY,
        message=_("Another large transcript is being read; try again in a moment."),
        status_code=503,
        headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
    )


async def parse(content: bytes, filename: str | None, fmt: str | None) -> ParseResult:
    """``transcripts.parse`` in a worker thread; large files one at a time (see the module docstring)."""
    if len(content) <= TRANSCRIPT_LARGE_PARSE_BYTES:
        return await asyncio.to_thread(transcripts.parse, content, filename, fmt)
    slots = _large_slots()
    try:
        async with asyncio.timeout(TRANSCRIPT_PARSE_WAIT_SECONDS):
            await slots.acquire()
    except TimeoutError as exc:
        raise busy() from exc
    try:
        return await asyncio.to_thread(transcripts.parse, content, filename, fmt)
    finally:
        slots.release()
