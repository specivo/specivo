"""MCP tool: the agenda, what is scheduled between two dates (``specivo.services.calendar_service``).

Text output groups the items by day, in the reader's time zone, and ends
with the ``Overdue`` block (open issues due before the window)::

    Agenda (me) 2026-12-03..2026-12-10, Asia/Bangkok, today 2026-12-03: 4 items
    2026-12-03 Thu
      10:00-10:45 meeting:ACME/12 Weekly sync (Asia/Bangkok)
      due   ACME-41 Export invoices as CSV [In Progress] !due_after_version(1.4.0: 2026-12-01)
      start ACME-44 Payment retries [New]
    2026-12-07 Mon
      recur ACME Weekly report (pattern, Asia/Bangkok)
    Overdue (2): ACME-17 (due 2026-11-28), ACME-23 (due 2026-11-30)

Meeting lines start with their start and end time in the reader's zone,
and end with that zone; a meeting planned in another zone adds its own
times there: ``03:00-03:45 meeting:ACME/12 Weekly sync (UTC; 10:00-10:45
Asia/Bangkok)``. An end on a later day than the start (in that zone) has its
date: ``10:00-2026-12-11T16:00``. An occurrence of a meeting series that has no meeting yet
has no ref and shows the project key instead.

Titles, statuses, version and sprint names (and the refs built from them)
are text people wrote: one line each (``one_line``); the JSON form cleans every string the same way.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import date, datetime, tzinfo

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import ValidationError
from specivo.core.i18n import recipient_timezone
from specivo.core.time_span import ends_on_later_day
from specivo.core.time_window import parse_window
from specivo.mcp.mirror_lines import OUTSIDE_KEY, marked, outside_issue_ids
from specivo.mcp.tools._common import _log_tool
from specivo.mcp.untrusted import one_line, one_line_strings
from specivo.models.user import User
from specivo.services.calendar_model import (
    ISSUE_DUE,
    ISSUE_SPAN,
    ISSUE_START,
    MAX_ITEMS,
    MEETING,
    RECURRING,
    SPRINT,
    VERSION,
    CalendarItem,
    CalendarResult,
    CalendarWindow,
    Marker,
)
from specivo.services.calendar_service import CalendarService
from specivo.services.security_audit_service import AuditEvent

AGENDA_FORMATS = ("text", "json")

#: The word each kind's line starts with (timed items start with their times instead).
_LABELS = {
    ISSUE_DUE: "due",
    ISSUE_START: "start",
    ISSUE_SPAN: "span",
    VERSION: "version",
    SPRINT: "sprint",
    RECURRING: "recur",
}
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_ISSUE_KINDS = frozenset({ISSUE_DUE, ISSUE_START, ISSUE_SPAN})

_calendar = CalendarService()


async def _agenda(
    session: AsyncSession,
    user: User,
    since: str | None,
    until: str | None,
    scope: str,
    kinds: Sequence[str] | str | None,
    format: str = "text",
) -> str:
    if format not in AGENDA_FORMATS:
        raise ValidationError(f"format must be one of: {', '.join(AGENDA_FORMATS)}", field="format")
    window = parse_window(since, until, tz=user.timezone, allow_as_of=False)
    result = await _calendar.items(session, user, scope, window, kinds)
    details: dict[str, object] = {"scope": result.scope.text, "items": len(result.items)}
    if result.project_key is not None:
        details["project_key"] = result.project_key
    await _log_tool(session, user, AuditEvent.RESOURCE_ACCESS, "agenda", details, project_id=result.project_id)
    outside = await outside_issue_ids(
        session, [item.source_id for item in (*result.items, *result.overdue) if item.kind in _ISSUE_KINDS]
    )
    if format == "json":
        data = one_line_strings(result.as_dict())
        for key, items in (("items", result.items), ("overdue", result.overdue)):
            for entry, item in zip(data[key], items, strict=True):
                if _is_outside(item, outside):
                    entry[OUTSIDE_KEY] = True
        return json.dumps(data, ensure_ascii=False, indent=1)
    return agenda_text(result, outside)


def _is_outside(item: CalendarItem, outside: set[int] | frozenset[int]) -> bool:
    """Whether *item* is a mirrored issue: its subject was written by an outside user."""
    return item.kind in _ISSUE_KINDS and item.source_id is not None and item.source_id in outside


def agenda_text(result: CalendarResult, outside: set[int] | frozenset[int] = frozenset()) -> str:
    """The agenda as text: a header, the days with their items, then the ``Overdue`` block.

    Mirrored issues (*outside*) carry the outside-user mark.
    """
    window = result.window
    lines = [_header(result)]
    if result.truncated:
        lines.append(f"Truncated: more than {MAX_ITEMS} items; narrow the window, the scope or the kinds.")
    for day, items in result.by_day():
        lines.append(day_heading(day))
        lines += [marked(f"  {item_line(item, window)}", _is_outside(item, outside)) for item in items]
    if result.overdue:
        more = "+" if result.overdue_truncated else ""
        listed = ", ".join(
            marked(f"{one_line(item.ref or '')} (due {_iso(item.start)})", _is_outside(item, outside))
            for item in result.overdue
        )
        lines.append(f"Overdue ({len(result.overdue)}{more}): {listed}")
    return "\n".join(lines)


def _header(result: CalendarResult) -> str:
    window = result.window
    span = "empty window" if window.empty else f"{window.first_day.isoformat()}..{window.last_day.isoformat()}"
    count = len(result.items)
    noun = "item" if count == 1 else "items"
    return f"Agenda ({one_line(result.scope.text)}) {span}, {window.zone_name}, today {window.today}: {count} {noun}"


def day_heading(day: date) -> str:
    """``2026-12-03 Thu``."""
    return f"{day.isoformat()} {_WEEKDAYS[day.weekday()]}"


def item_line(item: CalendarItem, window: CalendarWindow) -> str:
    """One item: its label (or its times), ref or project, title, range, status and markers."""
    parts = [_lead(item, window), one_line(item.ref or item.project_key), one_line(item.title), _detail(item, window)]
    if item.status:
        parts.append(f"[{one_line(item.status)}]")
    parts += [marker_text(marker) for marker in item.markers]
    return " ".join(part for part in parts if part)


def _detail(item: CalendarItem, window: CalendarWindow) -> str:
    """What follows the title: a pattern's zone, a meeting's zones, or a span's dates."""
    if item.kind == RECURRING:
        return f"(pattern, {one_line(item.timezone or '')})"
    if item.kind == MEETING:
        return _zone_note(item, window)
    if item.all_day and item.end is not None:
        return f"{_iso(item.start)}..{_iso(item.end)}"
    return ""


def _lead(item: CalendarItem, window: CalendarWindow) -> str:
    if not item.all_day and isinstance(item.start, datetime):
        return _times(item, window.zone)
    return f"{_LABELS.get(item.kind, item.kind):<5}"


def _times(item: CalendarItem, zone: tzinfo) -> str:
    """``10:00-10:45``: a timed item's start and end as wall-clock times in *zone* (the start alone without an end).

    An end on a later local day than the start carries its date: ``10:00-2026-12-11T16:00`` (an end at
    the next midnight does not: ``23:30-00:00``).
    """
    if not isinstance(item.start, datetime):
        return ""
    start = item.start.astimezone(zone)
    if not isinstance(item.end, datetime):
        return start.strftime("%H:%M")
    end = item.end.astimezone(zone)
    end_text = end.strftime("%Y-%m-%dT%H:%M") if ends_on_later_day(start, end) else end.strftime("%H:%M")
    return f"{start.strftime('%H:%M')}-{end_text}"


def _zone_note(item: CalendarItem, window: CalendarWindow) -> str:
    """``(Asia/Bangkok)``: the zone of the times shown, plus the meeting's own times when it was planned elsewhere."""
    own = item.timezone or window.zone_name
    if own == window.zone_name:
        return f"({one_line(window.zone_name)})"
    local = _times(item, recipient_timezone(own))
    return f"({one_line(window.zone_name)}; {local} {one_line(own)})"


def marker_text(marker: Marker) -> str:
    """``!due_after_version(1.4.0: 2026-12-01)``; the name is one line."""
    reason = one_line(marker.reason)
    return f"!{marker.code}({reason})" if reason else f"!{marker.code}"


def _iso(value: date | datetime | None) -> str:
    return value.isoformat() if value is not None else ""
