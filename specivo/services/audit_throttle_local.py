"""The audit throttle's fallback while Valkey cannot be asked: windows and counts kept in this process.

A policy with ``local_fallback`` keeps its keys' windows here
(:data:`LOCAL_WINDOWS`, oldest dropped first), so each worker writes at most
one row per key and window while Valkey is down, and never none. A counted
policy also counts the events such a window leaves out (:data:`LOCAL_COUNTS`,
with their addresses and times, and the row template and policy the count
is written with).

A count kept here goes to Valkey as soon as Valkey answers again in this
process (:func:`schedule_flush`, after the first answer): it is given back to
its key (``audit_throttle.give_back``), so the key's next row or the sweep
writes it, whichever worker serves the key next. The key's next row in this
process takes it directly (``audit_throttle.admit``). A count whose key is
dropped from the full table, that cannot be kept because its key has no
window here any more, or that is still here when the worker stops (the app
tries to flush first, :func:`flush_at_shutdown`) is lost, and logged with its
number of events.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from specivo.services.audit_throttle import Policy, Taken

logger = logging.getLogger(__name__)

#: At most this many keys keep a window in this process while Valkey cannot be asked (``local_fallback``).
#: Past it the oldest is dropped: its next event is written again (more rows, never none).
MAX_LOCAL_WINDOWS = 10_000
#: Keys with a window kept in this process: key -> when it closes (monotonic seconds), oldest first.
LOCAL_WINDOWS: OrderedDict[str, float] = OrderedDict()
#: Events of counted keys left out by a window kept in this process. Only keys in :data:`LOCAL_WINDOWS`
#: have one, so it is bounded by :data:`MAX_LOCAL_WINDOWS` too.
LOCAL_COUNTS: dict[str, LocalCount] = {}
#: How long one give-back of a flush may wait for Valkey.
FLUSH_WAIT_SECONDS = 0.5
#: The unavailable-Valkey warning is logged at most once per this many seconds per process.
_WARN_INTERVAL_SECONDS = 60.0
_last_warning = 0.0
#: The flush running now, if any (one at a time).
_flush: asyncio.Task[Any] | None = None


@dataclass(slots=True)
class LocalCount:
    """What a window kept here left out of a key, with what its row is written from."""

    taken: Taken
    template: str
    policy: Policy


def _lost(events: int, why: str) -> None:
    if events:
        logger.warning("Audit throttle: %d left-out event(s) counted in this process were lost (%s)", events, why)


def admit(key: str, window: int) -> bool:
    """Admit *key* unless this process holds an open window for it; open one when admitted."""
    now = time.monotonic()
    closes = LOCAL_WINDOWS.get(key)
    if closes is not None and closes > now:
        return False
    LOCAL_WINDOWS.pop(key, None)
    LOCAL_WINDOWS[key] = now + window
    while len(LOCAL_WINDOWS) > MAX_LOCAL_WINDOWS:
        dropped, _closes = LOCAL_WINDOWS.popitem(last=False)
        local = LOCAL_COUNTS.pop(dropped, None)
        _lost(local.taken.events if local else 0, "the table of local windows was full")
    return True


def count(key: str, address: str, template: str, policy: Policy) -> None:
    """Count one event *key*'s window here left out, from *address* ('' when not counted)."""
    from specivo.services.audit_throttle import Taken

    keep(key, Taken().plus(address, f"{time.time():.6f}"), template, policy)


def keep(key: str, taken: Taken, template: str, policy: Policy) -> None:
    """Add *taken* to *key*'s count here; lost (logged) when *key* has no window here any more."""
    if not taken.events:
        return
    if key not in LOCAL_WINDOWS:
        _lost(taken.events, "its key has no local window any more")
        return
    local = LOCAL_COUNTS.get(key)
    joined = taken.joined(local.taken) if local is not None else taken
    LOCAL_COUNTS[key] = LocalCount(joined.capped(), template, policy)


def pop(key: str) -> Taken:
    """*key*'s count kept here, taken out (empty when there is none)."""
    from specivo.services.audit_throttle import Taken

    local = LOCAL_COUNTS.pop(key, None)
    return local.taken if local is not None else Taken()


def warn_unavailable() -> None:
    global _last_warning
    now = time.monotonic()
    if now - _last_warning >= _WARN_INTERVAL_SECONDS:
        _last_warning = now
        logger.warning("Audit throttle: Valkey unavailable; keeping windows in this process")


def schedule_flush() -> None:
    """Start moving the counts kept here to Valkey, in the background, unless none wait or a flush runs."""
    global _flush
    if not LOCAL_COUNTS or (_flush is not None and not _flush.done()):
        return
    _flush = asyncio.create_task(flush())


async def flush() -> int:
    """Give every count kept here back to its key in Valkey; the events moved. Stops at the first failure."""
    from specivo.services.audit_throttle import give_back

    moved = 0
    for key in list(LOCAL_COUNTS):
        local = LOCAL_COUNTS.pop(key, None)
        if local is None:
            continue
        given = await give_back(key, "", local.taken, local.template, local.policy, wait=FLUSH_WAIT_SECONDS)
        if given is None:  # Valkey failed again: the count waits here for the next answer
            keep(key, local.taken, local.template, local.policy)
            break
        moved += local.taken.events
    return moved


async def flush_at_shutdown() -> None:
    """Try once to move the counts kept here to Valkey; log what is still here (lost with the process)."""
    if _flush is not None and not _flush.done():
        await asyncio.wait({_flush}, timeout=FLUSH_WAIT_SECONDS * 4)
    if LOCAL_COUNTS:
        await flush()
    _lost(sum(local.taken.events for local in LOCAL_COUNTS.values()), "the worker stopped")
