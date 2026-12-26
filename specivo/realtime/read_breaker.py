"""When a subscribe's grant read times out, fail later subscribes fast instead of reading.

A read that times out closes its connection with 1013 (see ``Hub.subscribe``).
Reading again at once would only add load to a database that is already slow,
and a client closed only after the full read timeout would count that
connection as one that lasted and reconnect at its shortest backoff. So after
a timeout:

* the same user's subscribes fail fast for :data:`STALL_SECONDS` (one user's
  slow read never closes other users' sockets);
* once timeouts from :data:`OPEN_AFTER_USERS` different users fall within
  :data:`STALL_SECONDS`, every subscribe in the process fails fast: the
  breaker is *open*. When the window ends, one read is let through as a
  probe; a probe that times out opens a new window, any read that succeeds
  closes the breaker.

A fast close counts as a failed attempt in the client, so its backoff grows
and it falls back to polling. Times are ``time.monotonic()``.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)

#: How long a timed-out read makes subscribes fail fast (per user, or for everyone when open).
STALL_SECONDS = 15.0
#: Different users whose reads timed out within STALL_SECONDS before the breaker opens for everyone.
OPEN_AFTER_USERS = 2


class ReadsStalled(TimeoutError):  # noqa: N818 - a timeout, raised without reading
    """The breaker refused the read: fail fast as if it had timed out."""


class ReadBreaker:
    """See the module docstring."""

    def __init__(self) -> None:
        self._user_until: dict[int, float] = {}
        self._recent: deque[tuple[float, int]] = deque()  # (time of the timeout, user id)
        self._open_until: float | None = None  # None: closed
        self._probing = False

    async def guard[T](self, user_id: int, read: Callable[[], Awaitable[T]]) -> T:
        """Run *read* if the breaker admits it and record how it ended; :class:`ReadsStalled` if not."""
        admitted = self.admit(user_id)
        if admitted is False:
            raise ReadsStalled
        probe = admitted is None
        try:
            result = await read()
        except TimeoutError:
            self.timed_out(user_id, probe=probe)
            raise
        except BaseException:
            self.released(probe=probe)
            raise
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
        """The read ended otherwise (an error, a cancel): let another probe through."""
        if probe:
            self._probing = False
