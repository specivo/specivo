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

Only meetings up to :data:`HORIZON` ahead are checked (two years): the rule
is expanded up to the latest of their times, never up to a far date someone
typed. A series the engine cannot expand there (an overflow) is skipped and
logged, so it cannot break the page or the list it is on.

Deleting from the series page (:func:`delete_off_rule`) is the meeting delete
(``MeetingService.delete``, ``delete_meetings``), allowed only for a meeting of
this series that is still off the rule, has no transcript and no recording,
checked again under the series' and the meeting's row locks.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select

from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.models.meeting import STATUS_SCHEDULED, TRANSCRIPT_NONE, Meeting
from specivo.schemas.meeting_series import MAX_WINDOW_DAYS
from specivo.services import meeting_series_rule
from specivo.services.meeting_access import meeting_not_found
from specivo.services.meeting_access import recheck_under_lock as recheck_meeting
from specivo.services.meeting_series_access import recheck_under_lock as recheck_series
from specivo.services.meeting_service import MeetingService
from specivo.services.meeting_visibility import visible_meetings_clause
from specivo.services.permission_service import Permission

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting_series import MeetingSeries
    from specivo.models.user import User

logger = logging.getLogger(__name__)

_meetings = MeetingService()
#: How far ahead a prepared meeting is checked against the rule; one further away is never flagged,
#: so a meeting put in a far year cannot make the rule's expansion long (two of the longest windows).
HORIZON = timedelta(days=2 * MAX_WINDOW_DAYS)


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _instants(meeting: Meeting) -> list[datetime]:
    """The times a meeting may fit the rule at: the occurrence it was prepared for, and its own start."""
    return [_utc(at) for at in (meeting.occurrence_at, meeting.starts_at) if at is not None]


def off_rule(holder: meeting_series_rule.RuleHolder, meetings: Sequence[Meeting], now: datetime) -> list[Meeting]:
    """The meetings of *meetings* whose occurrence and start are both outside *holder*'s rule, in their order.

    *meetings* are already the candidates (scheduled, future, visible). Only a
    meeting whose times all fall before ``now + HORIZON`` is checked; one with a
    time past it is never flagged, so the rule is expanded at most up to the
    horizon, however far away a meeting was put. The expansion runs once, over
    the span of the checked times. ``OverflowError`` / ``ValueError`` from the
    engine reach the caller.
    """
    cutoff = _utc(now) + HORIZON
    checked = [m for m in meetings if all(at <= cutoff for at in _instants(m))]
    instants = [at for m in checked for at in _instants(m)]
    if not instants:
        return []
    taken = set(meeting_series_rule.expand(holder, min(instants), max(instants)))
    return [m for m in checked if not any(at in taken for at in _instants(m))]


async def _candidates(
    session: AsyncSession, series_ids: Iterable[int], reader: User, now: datetime
) -> dict[int, list[Meeting]]:
    """The scheduled meetings of each series starting after *now* that *reader* may open, by start."""
    ids = list(series_ids)
    if not ids:
        return {}
    now = _utc(now)
    rows = await session.scalars(
        select(Meeting)
        .where(
            Meeting.series_id.in_(ids),
            Meeting.status == STATUS_SCHEDULED,
            Meeting.starts_at > now,
            Meeting.starts_at <= now + HORIZON,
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
    return flag_each(series, await _candidates(session, [s.id for s in series], reader, now), now)


def flag_each(
    series: Sequence[MeetingSeries], candidates: dict[int, list[Meeting]], now: datetime
) -> dict[int, list[Meeting]]:
    """:func:`off_rule` for each series over its candidates; a series the engine fails on is skipped (logged)."""
    found: dict[int, list[Meeting]] = {}
    for one in series:
        if not (mine := candidates.get(one.id)):
            continue
        try:
            flagged = off_rule(one, mine, now)
        except OverflowError, ValueError:
            # One series whose rule the engine cannot expand here must not break a page or a list.
            logger.warning("meeting_series_off_rule_skipped", extra={"series_id": one.id}, exc_info=True)
            continue
        if flagged:
            found[one.id] = flagged
    return found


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
    """Delete *meeting*, a meeting of *series* off its rule without transcript or recording.

    Locks in the order the series writes take them: the series row (so its rule
    cannot change meanwhile), then the meeting row. Access to both is checked
    again under the locks before the meeting's state is looked at, so an actor
    who lost visibility gets the route's 404. Losing only delete permission
    gives 403. A meeting that cannot be deleted gives 422.
    ``MeetingService.delete`` checks the meeting once more.
    """
    if meeting.series_id != series.id:
        raise meeting_not_found()
    await recheck_series(session, actor, Permission.DELETE_MEETINGS, series)
    await recheck_meeting(session, actor, Permission.DELETE_MEETINGS, meeting)
    if meeting.series_id != series.id:
        raise meeting_not_found()
    now = _utc(now)
    fresh = meeting.status == STATUS_SCHEDULED and _utc(meeting.starts_at) > now
    try:
        flagged = fresh and can_delete(meeting) and bool(off_rule(series, [meeting], now))
    except OverflowError, ValueError:
        flagged = False
    if not flagged:
        raise _not_deletable()
    await _meetings.delete(session, meeting, actor)
