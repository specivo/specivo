"""The admin audit log page's parsing and rows: the From/To range in the viewer's timezone, one table row.

Kept apart from :mod:`specivo.web.pages.admin`, which holds the route.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from specivo.models.security_audit import SecurityAuditLog
from specivo.services.security_audit_service import EVENT_CATEGORIES, AuditCategory, AuditEvent, is_audit_event


def _api_route_label(details: dict) -> str | None:
    """``METHOD /route/template`` of a REST request row, shown in the Resource column."""
    route = details.get("route")
    if not isinstance(route, str) or not route:
        return None
    method = details.get("method")
    return f"{method} {route}" if isinstance(method, str) and method else route


_TIME_OF_DAY = re.compile(r"\d{2}:\d{2}(:\d{2})?")


def parse_day(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _parse_time(value: str) -> tuple[time, timedelta] | None:
    """A time of day (``HH:MM`` or ``HH:MM:SS``) and the span it names, or ``None`` if malformed.

    The span is a minute without seconds and a second with them: To includes it whole.
    """
    match = _TIME_OF_DAY.fullmatch(value)
    if match is None:
        return None
    try:
        at = time.fromisoformat(value)
    except ValueError:
        return None
    return at, timedelta(seconds=1) if match.group(1) else timedelta(minutes=1)


def split_bound(day_text: str, time_text: str) -> tuple[str, str]:
    """The day and time fields of a bound given as ``date_from=YYYY-MM-DDTHH:MM:SS``."""
    if "T" in day_text:
        day_text, _, embedded = day_text.partition("T")
        return day_text, embedded
    return day_text, time_text


def audit_range(filters: dict[str, str], zone: ZoneInfo, errors: list[str]) -> tuple[datetime | None, datetime | None]:
    """The audit log's From (inclusive) and To (exclusive) in *zone*; each malformed part adds to *errors*."""
    return _audit_from(filters, zone, errors), _audit_to(filters, zone, errors)


def _audit_from(filters: dict[str, str], zone: ZoneInfo, errors: list[str]) -> datetime | None:
    """The start of the audit log's range: the From day at 00:00:00, or at the From time."""
    from specivo.core.i18n import gettext as _

    from_at = _parse_time(filters["time_from"]) if filters["time_from"] else None
    if filters["time_from"] and from_at is None:
        errors.append(_("The from time is not a valid time."))
    if not filters["date_from"]:
        if filters["time_from"]:
            errors.append(_("Enter a from date for the from time."))
        return None
    day = parse_day(filters["date_from"])
    if day is None:
        errors.append(_("The from date is not a valid date."))
        return None
    return datetime.combine(day, from_at[0] if from_at else time.min, tzinfo=zone)


def _audit_to(filters: dict[str, str], zone: ZoneInfo, errors: list[str]) -> datetime | None:
    """The exclusive end of the audit log's range: after the whole To day, or the whole To second (or minute)."""
    from specivo.core.i18n import gettext as _

    to_at = _parse_time(filters["time_to"]) if filters["time_to"] else None
    if filters["time_to"] and to_at is None:
        errors.append(_("The to time is not a valid time."))
    if not filters["date_to"]:
        if filters["time_to"]:
            errors.append(_("Enter a to date for the to time."))
        return None
    day = parse_day(filters["date_to"])
    if day is None:
        errors.append(_("The to date is not a valid date."))
        return None
    if to_at is None:
        return datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone)
    return datetime.combine(day, to_at[0], tzinfo=zone) + to_at[1]


def audit_row(
    item: SecurityAuditLog, logins: dict[int, str], keys: dict[int, str], labels: dict[AuditCategory, str]
) -> dict[str, Any]:
    """One row of the audit log table."""
    event = AuditEvent(item.event_type) if is_audit_event(item.event_type) else None
    return {
        "created_at": item.created_at,
        "event_type": item.event_type,
        "category": labels[EVENT_CATEGORIES[event]] if event is not None else "",
        "user_id": item.user_id,
        "user_login": logins.get(item.user_id) if item.user_id is not None else None,
        "project_id": item.project_id,
        "project_key": keys.get(item.project_id) if item.project_id is not None else None,
        "resource_type": item.resource_type,
        "resource_id": item.resource_id,
        "permission": item.permission,
        "ip_address": item.ip_address,
        "user_agent": item.user_agent,
        "request_id": item.request_id,
        "from_agent": (item.details or {}).get("source") == "mcp",
        "from_api": item.event_type in (AuditEvent.API_REQUEST, AuditEvent.API_KEY_USED),
        "api_route": _api_route_label(item.details or {}) if item.event_type == AuditEvent.API_REQUEST else None,
        # Rendered escaped in a <pre>, never as Markdown or HTML.
        "details_json": json.dumps(item.details or {}, indent=2, ensure_ascii=False, sort_keys=True),
    }
