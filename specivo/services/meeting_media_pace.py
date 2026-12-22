"""How fast a meeting recording must move: a minimum rate over a sliding window, and a time limit.

Both directions use the same **window rule** (:class:`RateWindow`): once the
first ``MEETING_MEDIA_RATE_WINDOW_SECONDS`` have passed, the bytes moved since
the latest point at least one window ago must average
``MEETING_MEDIA_MIN_BYTES_PER_SECOND`` or more. A client that is fast at first
and then trickles cannot hold a slot for hours, as it could if only the
average counted.

- **uploads** (:class:`UploadPace`): the window rule on the bytes received,
  and a **deadline**: the whole body must arrive within
  :func:`deadline_seconds`, derived from the file limit (or a smaller
  declared ``Content-Length``). The idle timeout between two chunks stays in
  ``meeting_media_upload``.
- **stream and download responses** (:class:`SendPace`): the window rule on
  the bytes handed to the server (which stops taking them while the reader
  does not read), and a **maximum lifetime** of
  ``MEETING_MEDIA_SEND_MAX_SECONDS``. A response that breaks either is ended
  by ``api.file_responses``: the connection is closed and the reader's stream
  slot is given back. A small range request ends long before the first
  window has passed, so it is never affected.

Times are seconds on a monotonic clock: passed in by the upload's caller,
read from the pace's own *clock* for a response.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from datetime import timedelta
from typing import Literal

from specivo.core.constants import (
    MEETING_MEDIA_DEADLINE_BYTES_PER_SECOND,
    MEETING_MEDIA_DEADLINE_MIN_SECONDS,
    MEETING_MEDIA_MAX_SIZE_MB_CEILING,
    MEETING_MEDIA_MIN_BYTES_PER_SECOND,
    MEETING_MEDIA_RATE_WINDOW_SECONDS,
    MEETING_MEDIA_SEND_MAX_SECONDS,
    MEETING_MEDIA_STALE_PART_MARGIN_SECONDS,
    MEETING_MEDIA_UPLOAD_OVERHEAD_BYTES,
)
from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _

#: Samples closer together than this are merged, so a body of many tiny chunks keeps the ring short.
SAMPLE_SPACING_SECONDS = 1.0
#: The refusal of a slow or late upload (the same as a paused one).
CODE_TIMEOUT = "request_timeout"


def deadline_seconds(limit_bytes: int, declared: int | None = None) -> float:
    """The longest an upload of at most *limit_bytes* (or a *declared* smaller body) may take."""
    basis = limit_bytes if declared is None else min(limit_bytes, declared)
    return max(MEETING_MEDIA_DEADLINE_MIN_SECONDS, basis / MEETING_MEDIA_DEADLINE_BYTES_PER_SECOND)


def longest_deadline_seconds() -> float:
    """The deadline of the largest upload any configuration accepts (the file limit at its ceiling)."""
    return deadline_seconds(MEETING_MEDIA_MAX_SIZE_MB_CEILING * 1024 * 1024 + MEETING_MEDIA_UPLOAD_OVERHEAD_BYTES)


def stale_part_age() -> timedelta:
    """How long a ``.part`` file goes unwritten before it is swept: longer than any upload may run."""
    return timedelta(seconds=longest_deadline_seconds() + MEETING_MEDIA_STALE_PART_MARGIN_SECONDS)


def timed_out(message: str) -> AppError:
    return AppError(code=CODE_TIMEOUT, message=message, status_code=408)


class RateWindow:
    """The window rule over one transfer: at least *min_rate* bytes a second over every *window* after the first.

    Keeps ``(time, bytes moved by then)`` samples back to the latest one at
    least a window old. A new sample within :data:`SAMPLE_SPACING_SECONDS` of
    the one before the newest replaces the newest, so every other sample is at
    least that far apart: at most about two entries per second of the window,
    however many chunks move, and amortised O(1) work per chunk.
    """

    def __init__(
        self,
        started: float,
        *,
        min_rate: float = MEETING_MEDIA_MIN_BYTES_PER_SECOND,
        window: float = MEETING_MEDIA_RATE_WINDOW_SECONDS,
    ) -> None:
        self.min_rate = min_rate
        self.window = window
        self.moved = 0
        self._samples: deque[tuple[float, int]] = deque([(started, 0)])

    def add(self, now: float, size: int) -> None:
        """Count *size* bytes moved at *now*."""
        self.moved += size
        samples = self._samples
        if len(samples) > 1 and now - samples[-2][0] < SAMPLE_SPACING_SECONDS:
            samples[-1] = (now, self.moved)  # merged with the newest sample
        else:
            samples.append((now, self.moved))

    def too_slow(self, now: float) -> bool:
        """Whether less than the minimum moved over the last window (never within the first one).

        Asked with nothing new moved, it still judges: a transfer that stalls
        is too slow once its last window is short, without waiting for a byte.
        """
        cutoff = now - self.window
        samples = self._samples
        # Keep as the base the latest sample at least one window old.
        while len(samples) > 1 and samples[1][0] <= cutoff:
            samples.popleft()
        base_time, base_bytes = samples[0]
        if base_time > cutoff:
            return False  # the first window has not passed yet
        return self.moved - base_bytes < (now - base_time) * self.min_rate


class UploadPace:
    """Checks one upload body's arrival against the window rule and its deadline."""

    def __init__(self, started: float, deadline: float) -> None:
        self.started = started
        self.deadline_at = started + deadline
        self._window = RateWindow(started)

    @property
    def received(self) -> int:
        return self._window.moved

    def remaining(self, now: float) -> float:
        """Seconds left before the deadline; 408 once it has passed."""
        left = self.deadline_at - now
        if left <= 0:
            raise self.late()
        return left

    def late(self) -> AppError:
        return timed_out(_("The upload took too long; try again on a faster connection."))

    def arrived(self, now: float, size: int) -> None:
        """Count *size* bytes that arrived at *now*; 408 if the body is too slow or past its deadline."""
        self._window.add(now, size)
        self.remaining(now)
        if self._window.too_slow(now):
            raise timed_out(_("The upload is too slow; try again on a faster connection."))


#: Why a recording response was ended (:meth:`SendPace.ended`).
SendEnd = Literal["too_slow", "too_long"]


class SendPace:
    """One recording response's pace: the window rule on the bytes sent, and its maximum lifetime.

    The response calls :meth:`sent` for every chunk it hands over and asks
    :meth:`ended` then and every few seconds while a send waits (a reader
    that stops reading makes the send wait, not fail).
    """

    def __init__(
        self, clock: Callable[[], float] = time.monotonic, *, max_seconds: float = MEETING_MEDIA_SEND_MAX_SECONDS
    ) -> None:
        self._clock = clock
        self.started = clock()
        self.max_seconds = max_seconds
        self._window = RateWindow(self.started)

    @property
    def sent_bytes(self) -> int:
        return self._window.moved

    def sent(self, size: int) -> None:
        """Count *size* bytes handed over now."""
        self._window.add(self._clock(), size)

    def ended(self) -> SendEnd | None:
        """Why the response must end now: past its lifetime, or too slow over the last window; else None."""
        now = self._clock()
        if now - self.started >= self.max_seconds:
            return "too_long"
        if self._window.too_slow(now):
            return "too_slow"
        return None
