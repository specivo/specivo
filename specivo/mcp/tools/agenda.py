"""MCP tool: the agenda, what is scheduled between two dates (``specivo.services.calendar_service``).

Text output groups the items by day, in the reader's time zone, and ends
with the ``Overdue`` block (open issues due before the window)::

    Agenda (me) 2026-12-03..2026-12-10, Asia/Bangkok, today 2026-12-03: 3 items
    2026-12-03 Thu
      due   ACME-41 Export invoices as CSV [In Progress] !due_after_version(1.4.0: 2026-12-01)
      start ACME-44 Payment retries [New]
    2026-12-07 Mon
      recur ACME Weekly report (pattern, Asia/Bangkok)
    Overdue (2): ACME-17 (due 2026-11-28), ACME-23 (due 2026-11-30)

Titles, statuses, version and sprint names are text people wrote: one line
each (``one_line``); the JSON form cleans every string the same way.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import date, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import ValidationError
from specivo.core.time_window import parse_window
from specivo.mcp.tools._common import _log_tool
from specivo.mcp.untrusted import one_line, one_line_strings
from specivo.models.user import User
from specivo.services.calendar_model import (
    ISSUE_DUE,
    ISSUE_SPAN,
    ISSUE_START,
    MAX_ITEMS,
    RECURRING,
    SCOPE_PROJECT,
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

_calendar = CalendarService()


async def _agenda(
    session: AsyncSession,
    user: User,
    since: str | None,
    until: str | None,
    scope: str,
    kinds: Sequence[str] | None,
    format: str = "text",
) -> str:
    if format not in AGENDA_FORMATS:
        raise ValidationError(f"format must be one of: {', '.join(AGENDA_FORMATS)}", field="format")
    window = parse_window(since, until, tz=user.timezone, allow_as_of=False)
    result = await _calendar.items(session, user, scope, window, kinds)
    details: dict[str, object] = {"scope": result.scope.text, "items": len(result.items)}
    if result.scope.kind == SCOPE_PROJECT and result.scope.value:
        details["project_key"] = result.scope.value
    await _log_tool(session, user, AuditEvent.RESOURCE_ACCESS, "agenda", details)
    if format == "json":
        return json.dumps(one_line_strings(result.as_dict()), ensure_ascii=False, indent=1)
    return agenda_text(result)


def agenda_text(result: CalendarResult) -> str:
    """The agenda as text: a header, the days with their items, then the ``Overdue`` block."""
    window = result.window
    lines = [_header(result)]
    if result.truncated:
        lines.append(f"Truncated: more than {MAX_ITEMS} items; narrow the window, the scope or the kinds.")
    for day, items in result.by_day():
        lines.append(day_heading(day))
        lines += [f"  {item_line(item, window)}" for item in items]
    if result.overdue:
        more = "+" if result.overdue_truncated else ""
        listed = ", ".join(f"{item.ref} (due {_iso(item.start)})" for item in result.overdue)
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
    parts = [_lead(item, window), item.ref or one_line(item.project_key), one_line(item.title)]
    if item.kind == RECURRING:
        parts.append(f"(pattern, {item.timezone})")
    elif item.all_day and item.end is not None:
        parts.append(f"{_iso(item.start)}..{_iso(item.end)}")
    if item.status:
        parts.append(f"[{one_line(item.status)}]")
    parts += [marker_text(marker) for marker in item.markers]
    return " ".join(part for part in parts if part)


def _lead(item: CalendarItem, window: CalendarWindow) -> str:
    if not item.all_day and isinstance(item.start, datetime):
        start = item.start.astimezone(window.zone).strftime("%H:%M")
        end = item.end.astimezone(window.zone).strftime("%H:%M") if isinstance(item.end, datetime) else ""
        return f"{start}-{end}" if end else start
    return f"{_LABELS.get(item.kind, item.kind):<5}"


def marker_text(marker: Marker) -> str:
    """``!due_after_version(1.4.0: 2026-12-01)``; the name is one line."""
    reason = one_line(marker.reason)
    return f"!{marker.code}({reason})" if reason else f"!{marker.code}"


def _iso(value: date | datetime | None) -> str:
    return value.isoformat() if value is not None else ""
