"""Prepared meetings that fall off a series' rule: which they are, and deleting one from the series page.

Changing a series' rule never moves or cancels a meeting already prepared
(``MeetingSeriesService.update``): the meeting is real and keeps its time.
When the new rule no longer has that time, the meeting is **off the rule**,
and the series page, the REST series response (``off_rule_meetings``) and the
MCP series tool say so, so someone can move it (edit) or delete it by hand.

A meeting of the series is off the rule when all of these hold:

- it is scheduled (a cancelled meeting is a skipped occurrence, a held one is
  history) and starts after *now* (past meetings are never flagged);
- the reader may open it (``visible_meetings_clause``): a hidden meeting is
  neither listed nor counted;
- neither the occurrence it was prepared for (``occurrence_at``) nor its own
  start (``starts_at``) is an occurrence of the current rule. A meeting moved
  to another time while its occurrence is still in the rule was moved on
  purpose; a meeting moved to a time the new rule has fits the rule again.

The rule is the series' rule whether the series is paused or not: pausing
stops new occurrences, it does not change which times the rule has.

Deleting from the series page (:func:`delete_off_rule`) is the meeting delete
(``MeetingService.delete``, ``delete_meetings``), allowed only for a meeting of
this series that is still off the rule, has no transcript and no recording,
checked again under the meeting's row lock.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import select

from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.models.meeting import STATUS_SCHEDULED, TRANSCRIPT_NONE, Meeting
from specivo.services import meeting_series_rule
from specivo.services.meeting_access import lock_meeting, meeting_not_found
from specivo.services.meeting_service import MeetingService
from specivo.services.meeting_visibility import visible_meetings_clause

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting_series import MeetingSeries
    from specivo.models.user import User

_meetings = MeetingService()


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)


def off_rule(holder: meeting_series_rule.RuleHolder, meetings: Sequence[Meeting]) -> list[Meeting]:
    """The meetings of *meetings* whose occurrence and start are both outside *holder*'s rule, in their order.

    *meetings* are already the candidates (scheduled, future, visible); the rule
    is expanded once over the span they cover.
    """
    if not meetings:
        return []
    instants = [_utc(at) for m in meetings for at in (m.occurrence_at, m.starts_at) if at is not None]
    taken = set(meeting_series_rule.expand(holder, min(instants), max(instants)))
    return [m for m in meetings if not any(_utc(at) in taken for at in (m.occurrence_at, m.starts_at) if at)]


async def _candidates(
    session: AsyncSession, series_ids: Iterable[int], reader: User, now: datetime
) -> dict[int, list[Meeting]]:
    """The scheduled meetings of each series starting after *now* that *reader* may open, by start."""
    ids = list(series_ids)
    if not ids:
        return {}
    rows = await session.scalars(
        select(Meeting)
        .where(
            Meeting.series_id.in_(ids),
            Meeting.status == STATUS_SCHEDULED,
            Meeting.starts_at > now,
            await visible_meetings_clause(session, reader),
        )
        .order_by(Meeting.starts_at, Meeting.number)
    )
    out: dict[int, list[Meeting]] = {}
    for meeting in rows:
        if meeting.series_id is not None:
            out.setdefault(meeting.series_id, []).append(meeting)
    return out


async def off_rule_meetings(
    session: AsyncSession, series: Sequence[MeetingSeries], reader: User, now: datetime
) -> dict[int, list[Meeting]]:
    """The meetings off the rule of each series in *series*, as *reader* sees them (one query for all)."""
    candidates = await _candidates(session, [s.id for s in series], reader, now)
    found = {s.id: off_rule(s, candidates.get(s.id, [])) for s in series}
    return {series_id: meetings for series_id, meetings in found.items() if meetings}


def can_delete(meeting: Meeting) -> bool:
    """Whether the series page offers Delete for *meeting*: nothing recorded or imported would go with it."""
    return meeting.transcript_status == TRANSCRIPT_NONE and meeting.media_attachment_id is None


def _not_deletable() -> AppError:
    return AppError(
        code="off_rule_not_deletable",
        message=_(
            "Only a meeting that is off the series' schedule and has no transcript or recording can be deleted here."
        ),
        status_code=422,
    )


async def delete_off_rule(
    session: AsyncSession, series: MeetingSeries, meeting: Meeting, actor: User, now: datetime
) -> None:
    """Delete *meeting*, a meeting of *series* off its rule without transcript or recording; else 404 or 422.

    The caller found *meeting* with ``delete_meetings``; ``MeetingService.delete``
    checks it again under the row lock taken here first.
    """
    if meeting.series_id != series.id:
        raise meeting_not_found()
    await lock_meeting(session, meeting)
    if meeting.series_id != series.id:
        raise meeting_not_found()
    fresh = meeting.status == STATUS_SCHEDULED and _utc(meeting.starts_at) > now
    if not (fresh and can_delete(meeting) and off_rule(series, [meeting])):
        raise _not_deletable()
    await _meetings.delete(session, meeting, actor)
