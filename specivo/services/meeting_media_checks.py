"""What a recording's metadata tells about its meeting: transcript length warnings, playability, a date hint.

Computed when a meeting is read, from the stored probe data and the
transcript as it is then, so an import, an edit or a new recording is
reflected at once and nothing is stored twice. Informational only: nothing
here blocks anything.

- **Transcript longer than the media** (``transcript_longer_than_media``):
  the transcript's end in recording time (the latest passage end, else start,
  plus ``media_offset_ms``) is more than the larger of 5 s or 2 % of the
  recording past the recording's end.
- **Transcript much shorter** (``transcript_much_shorter_than_media``): it
  ends before half of the recording.
- No duration, or a transcript without times: no warning.
- **Not playable**: when ``media_playable`` is ``no``, the reason (codec,
  stream type and container), e.g. "HEVC video in MP4 is not playable in most
  browsers".
- **Download only**: a recording whose probe crashed ffprobe is never
  played (``meeting_media_access.download_only``); its reason says so, and
  it counts as not playable.
- **Date hint**: the recording's creation time, when it has one and it
  differs from the meeting's start by a minute or more, as
  ``suggested_starts_at``. Never applied by itself.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.i18n import gettext as _
from specivo.models.meeting import Meeting
from specivo.schemas.media_probe import MediaProbeOut
from specivo.schemas.meeting import MediaWarningOut
from specivo.services.media_probe import unplayable_reason
from specivo.services.meeting_media_access import download_only, download_only_reason

LONGER = "transcript_longer_than_media"
MUCH_SHORTER = "transcript_much_shorter_than_media"
#: The transcript may run this far past the recording's end without a warning: the larger of the two.
LONGER_TOLERANCE_MS = 5000
LONGER_TOLERANCE_RATIO = 0.02
#: A transcript ending before this share of the recording is much shorter.
SHORTER_RATIO = 0.5
#: The recording's creation time is offered as the start when it differs by this much.
DATE_HINT_MIN_DIFFERENCE = timedelta(minutes=1)


@dataclass
class MediaChecks:
    """What :func:`media_checks` found for one meeting."""

    warnings: list[MediaWarningOut] = field(default_factory=list)
    unplayable_reason: str | None = None
    suggested_starts_at: datetime | None = None
    #: Never played, only downloaded (its probe crashed ffprobe).
    download_only: bool = False


async def transcript_ends(session: AsyncSession, meeting_ids: Iterable[int]) -> dict[int, int]:
    """The latest passage time (end, else start) of each meeting's transcript, by meeting id; two queries."""
    ids = sorted(set(meeting_ids))
    if not ids:
        return {}
    by_conversation = {
        conversation_id: meeting_id
        for meeting_id, conversation_id in await session.execute(
            select(Meeting.id, Meeting.conversation_id).where(Meeting.id.in_(ids))
        )
    }
    ends = await conversations.last_passage_ms(session, conversations.KIND_MEETING, by_conversation)
    return {by_conversation[cid]: end for cid, end in ends.items()}


def length_warnings(transcript_end_ms: int | None, duration_ms: int | None) -> list[MediaWarningOut]:
    """The transcript length warnings for a transcript ending at *transcript_end_ms* (recording time)."""
    if transcript_end_ms is None or not duration_ms:
        return []
    tolerance = max(LONGER_TOLERANCE_MS, duration_ms * LONGER_TOLERANCE_RATIO)
    if transcript_end_ms - duration_ms > tolerance:
        message = _("The transcript ends after the recording does.")
        return [_warning(LONGER, message, transcript_end_ms, duration_ms)]
    if transcript_end_ms < duration_ms * SHORTER_RATIO:
        message = _("The transcript ends before half of the recording.")
        return [_warning(MUCH_SHORTER, message, transcript_end_ms, duration_ms)]
    return []


def _warning(code: str, message: str, transcript_end_ms: int, duration_ms: int) -> MediaWarningOut:
    return MediaWarningOut(
        code=code,
        message=message,
        transcript_end_ms=transcript_end_ms,
        media_duration_ms=duration_ms,
    )


def _reason(probe: MediaProbeOut | None) -> str | None:
    labels = unplayable_reason(probe)
    if labels is None:
        return None
    kind = _("video") if labels["type"] == "video" else _("audio")
    return _("%(codec)s %(kind)s in %(container)s is not playable in most browsers.") % {**labels, "kind": kind}


def _date_hint(meeting: Meeting, probe: MediaProbeOut | None) -> datetime | None:
    if probe is None or probe.creation_time is None:
        return None
    try:
        recorded = datetime.fromisoformat(probe.creation_time)
    except ValueError:
        return None
    return recorded if abs(recorded - meeting.starts_at) >= DATE_HINT_MIN_DIFFERENCE else None


def stored_probe(meeting: Meeting) -> MediaProbeOut | None:
    """The meeting's stored probe data when its status is ``ok``; None otherwise (or if it does not validate)."""
    if meeting.media_probe_status != "ok" or not meeting.media_probe:
        return None
    try:
        return MediaProbeOut.model_validate(meeting.media_probe)
    except ValueError:
        return None


def probe_error(meeting: Meeting) -> str | None:
    """Why the recording's probe failed or is unavailable, as stored; None otherwise."""
    if meeting.media_probe_status not in ("failed", "unavailable") or not isinstance(meeting.media_probe, dict):
        return None
    error = meeting.media_probe.get("error")
    return error if isinstance(error, str) and error else None


def media_checks(meeting: Meeting, transcript_end_ms: int | None) -> MediaChecks:
    """The warnings, the reason it is not playable and the date hint of *meeting*'s recording."""
    probe = stored_probe(meeting)
    end = transcript_end_ms + (meeting.media_offset_ms or 0) if transcript_end_ms is not None else None
    blocked = download_only(meeting)
    if blocked:
        reason: str | None = download_only_reason()
    else:
        reason = _reason(probe) if meeting.media_playable == "no" else None
    return MediaChecks(
        warnings=length_warnings(end, meeting.media_duration_ms),
        unplayable_reason=reason,
        suggested_starts_at=_date_hint(meeting, probe),
        download_only=blocked,
    )
