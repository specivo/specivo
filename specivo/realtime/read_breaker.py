"""Subscribe grant reads: bounded, capped, and failed fast while they keep timing out.

Every subscribe's grant read goes through :meth:`ReadBreaker.read`:

* it takes one of the process's read slots (each read holds a database
  connection) and at most :data:`PER_USER_READS` at a time per user, so one
  user cannot hold every slot; waiting for a slot is bounded by
  :data:`SLOT_WAIT_SECONDS` (below the client's 5 s mark for a connection that
  lasted, so the close still grows its backoff), and running out of it fails
  fast (:class:`ReadsStalled`) without counting as a stalled read: a queue
  after a restart is contention, not a slow database;
* the read itself is bounded by the read timeout. A read that times out
  closes its connection with 1013 (see ``Hub.subscribe``).

Reading again at once would only add load to a database that is already slow,
and a client closed only after the full read timeout would count that
connection as one that lasted and reconnect at its shortest backoff. So after
a read timed out:

* the same user's subscribes fail fast for :data:`STALL_SECONDS` (one user's
  slow read never closes other users' sockets);
* once reads of :data:`OPEN_AFTER_USERS` different users timed out within
  :data:`STALL_SECONDS` (with no read answering in between), every subscribe
  in the process fails fast: the breaker is *open*. When the window ends, one
  read is let through as a probe; a probe that times out opens a new window,
  any read that answers closes the breaker.

A fast close counts as a failed attempt in the client, so its backoff grows
and it falls back to polling. Times are ``time.monotonic()``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter, deque
from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)

#: How long a timed-out read makes subscribes fail fast (per user, or for everyone when open).
STALL_SECONDS = 15.0
#: Different users whose reads timed out within STALL_SECONDS before the breaker opens for everyone.
OPEN_AFTER_USERS = 2
#: Reads of one user at a time (waiting for a slot included); more fail fast for that user only.
PER_USER_READS = 4
#: The longest wait for a read slot (and never longer than the read timeout).
SLOT_WAIT_SECONDS = 3.0


class ReadsStalled(TimeoutError):  # noqa: N818 - a timeout, raised without reading
    """The read was refused (breaker, per-user cap, no slot in time): fail fast as if it had timed out."""


class ReadBreaker:
    """See the module docstring."""

    def __init__(self, *, read_timeout: float, slots: int) -> None:
        self._read_timeout = read_timeout
        self._slots = asyncio.Semaphore(slots)
        self._in_flight: Counter[int] = Counter()
        self._user_until: dict[int, float] = {}
        self._recent: deque[tuple[float, int]] = deque()  # (time of the timeout, user id)
        self._open_until: float | None = None  # None: closed
        self._probing = False

    async def read[T](self, user_id: int, read: Callable[[], Awaitable[T]], *, first: bool = True) -> T:
        """Run *read* for *user_id* (see the module docstring); :class:`ReadsStalled` when refused.

        *first* is False for the re-reads of one subscribe: the breaker was
        consulted for its first read, so a read that worked is not dropped.
        """
        probe = False
        if first:
            admitted = self.admit(user_id)
            if admitted is False:
                raise ReadsStalled
            probe = admitted is None
        if self._in_flight[user_id] >= PER_USER_READS:
            self.released(probe=probe)
            raise ReadsStalled
        self._in_flight[user_id] += 1
        try:
            return await self._read_in_a_slot(user_id, read, probe=probe)
        finally:
            self._in_flight[user_id] -= 1
            if not self._in_flight[user_id]:
                del self._in_flight[user_id]

    async def _read_in_a_slot[T](self, user_id: int, read: Callable[[], Awaitable[T]], *, probe: bool) -> T:
        try:
            async with asyncio.timeout(min(self._read_timeout, SLOT_WAIT_SECONDS)):
                await self._slots.acquire()
        except BaseException as exc:
            self.released(probe=probe)
            if isinstance(exc, TimeoutError):
                raise ReadsStalled from None
            raise
        try:
            async with asyncio.timeout(self._read_timeout):
                result = await read()
        except TimeoutError:
            self.timed_out(user_id, probe=probe)
            raise
        except BaseException:
            self.released(probe=probe)
            raise
        finally:
            self._slots.release()
        self.succeeded(user_id, probe=probe)
        return result

    @property
    def is_open(self) -> bool:
        return self._open_until is not None

    def admit(self, user_id: int) -> bool | None:
        """May *user_id* read now? True: yes; None: yes, as the probe of an open breaker; False: fail fast."""
        now = time.monotonic()
        if self._user_until.get(user_id, 0.0) > now:
            return False
        if self._open_until is None:
            return True
        if now < self._open_until or self._probing:
            return False
        self._probing = True
        return None

    def timed_out(self, user_id: int, *, probe: bool) -> None:
        now = time.monotonic()
        until = now + STALL_SECONDS
        self._user_until = {uid: t for uid, t in self._user_until.items() if t > now}
        self._user_until[user_id] = until
        self._recent.append((now, user_id))
        while self._recent and self._recent[0][0] <= now - STALL_SECONDS:
            self._recent.popleft()
        if probe:
            self._probing = False
            if self._open_until is not None:  # not closed meanwhile by a read that answered
                self._open_until = until
        elif self._open_until is None and len({uid for _t, uid in self._recent}) >= OPEN_AFTER_USERS:
            self._open_until = until
            logger.warning("Realtime subscribe reads are timing out: failing subscribes fast for %.0f s", STALL_SECONDS)

    def succeeded(self, user_id: int, *, probe: bool) -> None:
        self._user_until.pop(user_id, None)
        if probe:
            self._probing = False
        if self._open_until is not None:
            logger.info("Realtime subscribe reads answer again")
        self._open_until = None
        self._recent.clear()

    def released(self, *, probe: bool) -> None:
        """The read ended otherwise (refused, an error, a cancel): let another probe through."""
        if probe:
            self._probing = False
