"""How fast a meeting media upload must arrive: a minimum rate over a sliding window, and a deadline.

A client that sends quickly at first and then trickles would hold an upload
slot and its ``.part`` file for hours if only the average rate counted. So:

- **window rule**: once the first ``MEETING_MEDIA_RATE_WINDOW_SECONDS`` have
  passed, the bytes received since the latest point at least one window ago
  must average ``MEETING_MEDIA_MIN_BYTES_PER_SECOND`` or more;
- **deadline**: the whole body must arrive within :func:`deadline_seconds`,
  derived from the file limit (or a smaller declared ``Content-Length``).

The idle timeout between two chunks stays in ``meeting_media_upload``.
Times are seconds on a monotonic clock, passed in by the caller.
"""

from __future__ import annotations

from collections import deque
from datetime import timedelta

from specivo.core.constants import (
    MEETING_MEDIA_DEADLINE_BYTES_PER_SECOND,
    MEETING_MEDIA_DEADLINE_MIN_SECONDS,
    MEETING_MEDIA_MAX_SIZE_MB_CEILING,
    MEETING_MEDIA_MIN_BYTES_PER_SECOND,
    MEETING_MEDIA_RATE_WINDOW_SECONDS,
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


class UploadPace:
    """Checks one body's arrival against the window rule and its deadline.

    Keeps ``(time, bytes received by then)`` samples back to the latest one
    at least a window old. A new sample within :data:`SAMPLE_SPACING_SECONDS`
    of the one before the newest replaces the newest, so every other sample is
    at least that far apart: at most about two entries per second of the
    window, however many chunks arrive, and amortised O(1) work per chunk.
    """

    def __init__(self, started: float, deadline: float) -> None:
        self.started = started
        self.deadline_at = started + deadline
        self.received = 0
        self._samples: deque[tuple[float, int]] = deque([(started, 0)])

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
        self.received += size
        self._record(now)
        self.remaining(now)
        cutoff = now - MEETING_MEDIA_RATE_WINDOW_SECONDS
        samples = self._samples
        # Keep as the base the latest sample at least one window old.
        while len(samples) > 1 and samples[1][0] <= cutoff:
            samples.popleft()
        base_time, base_bytes = samples[0]
        if base_time > cutoff:
            return  # the first window has not passed yet
        if self.received - base_bytes < (now - base_time) * MEETING_MEDIA_MIN_BYTES_PER_SECOND:
            raise timed_out(_("The upload is too slow; try again on a faster connection."))

    def _record(self, now: float) -> None:
        samples = self._samples
        if len(samples) > 1 and now - samples[-2][0] < SAMPLE_SPACING_SECONDS:
            samples[-1] = (now, self.received)  # merged with the newest sample
        else:
            samples.append((now, self.received))
