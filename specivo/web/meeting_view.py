"""How the meeting pages show a meeting's time and its transcript: formatting only, no reads.

- **Times** are shown in the reader's time zone. When the meeting was
  planned in another zone, its own local time follows with that zone named,
  so 10:00 in ``Asia/Bangkok`` reads "03:00" with "10:00 Asia/Bangkok" to a
  reader in UTC, and just "10:00" to a reader in Bangkok. When the end falls
  on another local day than the start (in that zone), its day is named too:
  "10:00 – Fri, Dec 11, 16:00" (``specivo.core.time_span``).
- **Passages** become rows: the speaker is shown at the start of a turn (a
  change of speaker) and kept for screen readers on the others; each row has
  its time as text and the second the recording should seek to (the
  passage's start plus the meeting's ``media_offset_ms``).
"""

from __future__ import annotations

import zlib
from dataclasses import dataclass, replace
from datetime import UTC, datetime, tzinfo
from typing import TYPE_CHECKING

from specivo.core.config import get_settings
from specivo.core.constants import (
    TRANSCRIPT_MAX_PASSAGE_CHARS,
    TRANSCRIPT_MAX_PASSAGES,
    TRANSCRIPT_MAX_SPEAKER_CHARS,
)
from specivo.core.i18n import format_date, join_date_time, recipient_timezone
from specivo.core.time_span import end_day
from specivo.services.meeting_media_access import download_only
from specivo.services.meeting_pages import speaker_key

if TYPE_CHECKING:
    from specivo.conversations.schemas.transcript import PassageOut
    from specivo.models.meeting import Meeting
    from specivo.services.meeting_pages import TranscriptPage

#: How many speaker colours the transcript cycles through (``.sp-transcript-hue-1`` to ``-8``).
SPEAKER_HUES = 8


def zone_name(zone: tzinfo) -> str:
    return getattr(zone, "key", None) or "UTC"


@dataclass(frozen=True, slots=True)
class When:
    """A meeting's date and times for one reader; ``planned_*`` set only when the meeting's zone is another one.

    ``end_at`` (and ``planned_end_at``) is the end's day and time when the end falls on another local
    day than the start, else ""; ``planned_start_at`` is then the planned start's day and time.
    ``end_iso`` is the end instant in UTC (ISO 8601), "" without an end.
    """

    day: str
    start: str
    end: str
    zone: str
    iso: str
    planned_day: str = ""
    planned_start: str = ""
    planned_end: str = ""
    planned_zone: str = ""
    end_at: str = ""
    end_iso: str = ""
    planned_start_at: str = ""
    planned_end_at: str = ""

    @property
    def other_zone(self) -> bool:
        return bool(self.planned_zone)


def _clock(value: datetime | None, zone: tzinfo) -> str:
    return value.astimezone(zone).strftime("%H:%M") if value is not None else ""


def _end_at(starts: datetime, ends: datetime | None, zone: tzinfo, skeleton: str) -> str:
    """The end's day and time in *zone* when it is not on the start's local day, else ""."""
    day = end_day(starts, ends, zone, skeleton)
    return join_date_time(day, _clock(ends, zone)) if day else ""


def when(meeting: Meeting, reader_zone: str | None, *, skeleton: str = "yMMMEd") -> When:
    """*meeting*'s day and times in *reader_zone*, with its own local times when it was planned elsewhere."""
    return when_at(meeting.starts_at, meeting.ends_at, meeting.timezone, reader_zone, skeleton=skeleton)


def when_at(
    starts: datetime, ends: datetime | None, planned_zone: str, reader_zone: str | None, *, skeleton: str = "yMMMEd"
) -> When:
    """A start and an end (instants; naive is UTC) in *reader_zone*, with *planned_zone*'s times when it is another."""
    zone = recipient_timezone(reader_zone)
    starts = starts if starts.tzinfo else starts.replace(tzinfo=UTC)
    if ends is not None and ends.tzinfo is None:
        ends = ends.replace(tzinfo=UTC)
    out = When(
        day=format_date(starts.astimezone(zone), skeleton),
        start=_clock(starts, zone),
        end=_clock(ends, zone),
        zone=zone_name(zone),
        iso=starts.astimezone(UTC).isoformat(),
        end_at=_end_at(starts, ends, zone, skeleton),
        end_iso=ends.astimezone(UTC).isoformat() if ends is not None else "",
    )
    planned = recipient_timezone(planned_zone)
    if zone_name(planned) == out.zone:
        return out
    planned_day = format_date(starts.astimezone(planned), skeleton)
    planned_end_at = _end_at(starts, ends, planned, skeleton)
    return replace(
        out,
        planned_day=planned_day,
        planned_start=_clock(starts, planned),
        planned_end=_clock(ends, planned),
        planned_zone=zone_name(planned),
        planned_start_at=join_date_time(planned_day, _clock(starts, planned)) if planned_end_at else "",
        planned_end_at=planned_end_at,
    )


def date_tile(meeting: Meeting, reader_zone: str | None) -> tuple[str, str]:
    """The day of the month and the short month of *meeting*'s start in *reader_zone*, for the list's date tile."""
    return date_tile_at(meeting.starts_at, reader_zone)


def date_tile_at(starts: datetime, reader_zone: str | None) -> tuple[str, str]:
    """The day of the month and the short month of the instant *starts* in *reader_zone*."""
    local = starts.astimezone(recipient_timezone(reader_zone))
    return format_date(local, "d"), format_date(local, "MMM")


def clock(ms: int | None) -> str:
    """A passage time as text: ``4:05`` under an hour, ``1:04:05`` from an hour on; "" without one."""
    if ms is None:
        return ""
    seconds = max(ms, 0) // 1000
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def speaker_hue(key: int | str | None) -> int:
    """The colour (1 to :data:`SPEAKER_HUES`) of a speaker: the same speaker always gets the same one."""
    if key is None:
        return 0
    number = key if isinstance(key, int) else zlib.crc32(key.encode("utf-8"))
    return number % SPEAKER_HUES + 1


@dataclass(frozen=True, slots=True)
class PassageRow:
    """One passage as the transcript list shows it."""

    number: int
    text: str
    speaker: str
    turn_start: bool
    hue: int
    time: str
    seek: str
    #: For review mode: what makes a turn (speaker id or label, as text), the speaker row, the times, the version.
    speaker_key: str = ""
    speaker_id: int | None = None
    start_ms: int | None = None
    end_ms: int | None = None
    lock_version: int = 0
    #: The passage's reading position: where the excerpts that cite it are placed (``meeting_citations``).
    position: int | None = None


def seek_of(passage: PassageOut, offset_ms: int) -> str:
    if passage.start_ms is None:
        return ""
    return f"{max(passage.start_ms + offset_ms, 0) / 1000:.3f}"


def passage_rows(page: TranscriptPage, offset_ms: int | None) -> list[PassageRow]:
    """The rows of *page*; a turn starts where the speaker changes (search results: at every match)."""
    rows: list[PassageRow] = []
    previous = page.previous_speaker
    for passage in page.passages:
        key = speaker_key(passage)
        rows.append(
            PassageRow(
                number=passage.number,
                text=passage.text,
                speaker=passage.speaker_name or passage.speaker or "",
                turn_start=bool(page.query) or not rows and page.offset == 0 or key != previous,
                hue=speaker_hue(key),
                time=clock(passage.start_ms),
                seek=seek_of(passage, offset_ms or 0),
                speaker_key="" if key is None else f"{'s' if isinstance(key, int) else 'l'}:{key}",
                speaker_id=passage.speaker_id,
                start_ms=passage.start_ms,
                end_ms=passage.end_ms,
                lock_version=passage.lock_version,
                position=passage.position,
            )
        )
        previous = key
    return rows


def plays(meeting: Meeting) -> bool:
    """Whether the meeting page shows a player: an uploaded recording that browsers are not known to refuse.

    Never for a download-only recording (its probe crashed ffprobe).
    """
    return meeting.media_attachment_id is not None and meeting.media_playable != "no" and not download_only(meeting)


#: The guide page on meetings: importing a transcript, its formats and limits, speakers, recordings.
MEETINGS_GUIDE_URL = "https://specivo.io/docs/specivo/projects/meetings/"


def import_limits() -> dict[str, int | str]:
    """The limits the import dialog, the review editor and the recording control state, and the guide they link to."""
    settings = get_settings()
    return {
        "transcript_limit_mb": settings.meeting_transcript_max_size_mb,
        "transcript_max_passages": TRANSCRIPT_MAX_PASSAGES,
        "transcript_max_passage_chars": TRANSCRIPT_MAX_PASSAGE_CHARS,
        "transcript_max_speaker_chars": TRANSCRIPT_MAX_SPEAKER_CHARS,
        "media_limit_mb": settings.meeting_media_max_size_mb,
        "meetings_guide_url": MEETINGS_GUIDE_URL,
    }
