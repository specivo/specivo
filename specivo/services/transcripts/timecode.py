"""Time values: ``[h:]mm:ss[.mmm]`` notations and seconds as numbers, to milliseconds.

Accepted notations: ``hh:mm:ss.mmm``, ``mm:ss.mmm`` (no hours), any number of
hour digits (``123:00:00.000``), a comma or a dot before 1-3 fraction digits,
and no fraction at all. With hours, minutes are below 60; without hours,
minutes may reach 99. Seconds are below 60. Only ASCII digits count. A value
that is negative, malformed or beyond :data:`TRANSCRIPT_MAX_TIME_MS` gives
``None``.
"""

from __future__ import annotations

import math
import re

from specivo.core.constants import TRANSCRIPT_MAX_TIME_MS

_TIMECODE = re.compile(r"(?:([0-9]{1,7}):)?([0-9]{1,2}):([0-9]{2})(?:[.,]([0-9]{1,3}))?", re.ASCII)
_MS_PER_SECOND = 1000
_MINUTES_LIMIT_WITH_HOURS = 59
_SECONDS_LIMIT = 59


def parse_timecode(value: str) -> int | None:
    """Milliseconds for a timecode such as ``01:02:03.450``, or ``None``."""
    match = _TIMECODE.fullmatch(value.strip())
    if match is None:
        return None
    hours_text, minutes_text, seconds_text, fraction = match.groups()
    minutes = int(minutes_text)
    seconds = int(seconds_text)
    if seconds > _SECONDS_LIMIT or (hours_text is not None and minutes > _MINUTES_LIMIT_WITH_HOURS):
        return None
    hours = int(hours_text) if hours_text is not None else 0
    millis = int(fraction.ljust(3, "0")) if fraction else 0
    total = ((hours * 60 + minutes) * 60 + seconds) * _MS_PER_SECOND + millis
    return total if total <= TRANSCRIPT_MAX_TIME_MS else None


def seconds_to_ms(value: float) -> int | None:
    """Milliseconds for a number of seconds (WhisperX ``start``/``end``), or ``None``.

    Range checks come before any arithmetic, so huge integers and floats
    near the float limit give ``None`` instead of an ``OverflowError``.
    """
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value < 0 or value > TRANSCRIPT_MAX_TIME_MS / _MS_PER_SECOND:
        return None
    millis = round(value * _MS_PER_SECOND)
    return millis if millis <= TRANSCRIPT_MAX_TIME_MS else None


def checked_ms(value: int) -> int | None:
    """``value`` if it is a usable millisecond offset, else ``None``."""
    return value if 0 <= value <= TRANSCRIPT_MAX_TIME_MS else None
