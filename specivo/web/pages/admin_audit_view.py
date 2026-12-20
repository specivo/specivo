"""The admin audit log page's parsing and rows: the From/To range in the viewer's timezone, one table row.

Kept apart from :mod:`specivo.web.pages.admin_audit`, which holds the routes, so the user pages of
:mod:`specivo.web.pages.admin` can build audit log links without importing the routes.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, time, timedelta
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from specivo.core.app_url import prefixed
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.audit_actor import ActorType, AuditActor, Channel
from specivo.services.security_audit_service import EVENT_CATEGORIES, AuditCategory, AuditEvent, is_audit_event
from specivo.web.pagination import Paging

#: The audit log filter parameters, in the order the form and its links list them.
AUDIT_FILTER_KEYS = (
    "who",
    "category",
    "event_type",
    "login",
    "project",
    "date_from",
    "time_from",
    "date_to",
    "time_to",
    "ip",
)


def audit_category_labels() -> dict[AuditCategory, str]:
    """The translated label of each audit category, in the order the filter lists them."""
    from specivo.core.i18n import gettext as _

    return {
        AuditCategory.SIGN_IN: _("Sign-in"),
        AuditCategory.ACCESS: _("Access"),
        AuditCategory.AGENTS: _("Agents"),
        AuditCategory.ISSUES_AND_WIKI: _("Issues and wiki"),
        AuditCategory.ADMINISTRATION: _("Administration"),
        AuditCategory.SSO: _("Single sign-on"),
        AuditCategory.PROVISIONING: _("Provisioning"),
        AuditCategory.SESSIONS: _("Sessions"),
        AuditCategory.AI_USAGE: _("AI usage"),
        AuditCategory.API_REQUESTS: _("API requests"),
    }


def viewer_zone(user: User) -> ZoneInfo:
    """The viewer's timezone, UTC when unset or unknown."""
    try:
        return ZoneInfo(user.timezone or "UTC")
    except ZoneInfoNotFoundError, ValueError:
        return ZoneInfo("UTC")


def audit_query(filters: dict[str, str], paging: Paging, *, without: str = "") -> str:
    """The query string of the audit log with *filters*, leaving out *without*.

    An empty ``date_from`` is kept: it means "no lower bound", unlike a missing one.
    """
    params = {k: filters[k] for k in AUDIT_FILTER_KEYS if k != without and (filters.get(k) or k == "date_from")}
    if paging.per_page != paging.default_per_page:
        params["per_page"] = str(paging.per_page)
    return urlencode(params)


def user_audit_link(target: User, at: datetime, viewer: User, *, category: AuditCategory | None) -> str:
    """The audit log link of an account's last sign-in or API call.

    Filtered by the account's login and *category* (none: every event of the account), from an
    hour before *at* in the viewer's timezone, so the entry is in view when the page opens.
    Built from ``AUDIT_FILTER_KEYS`` like every link of the viewer.
    """
    # Subtract in UTC, then show in the viewer's zone: a DST change must not shift the hour.
    start = (at - timedelta(hours=1)).astimezone(viewer_zone(viewer))
    filters = dict.fromkeys(AUDIT_FILTER_KEYS, "") | {
        "login": target.login,
        "category": category.value if category is not None else "",
        "date_from": start.date().isoformat(),
        "time_from": start.strftime("%H:%M:%S"),
    }
    return prefixed("/admin/audit-log/?" + audit_query(filters, Paging()))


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


def channel_labels() -> dict[Channel, str]:
    """The translated name of each channel, as the expanded row shows it."""
    from specivo.core.i18n import gettext as _

    return {
        Channel.WEB: _("Web"),
        Channel.MCP: "MCP",
        Channel.API: "API",
        Channel.SCIM: "SCIM",
        Channel.SSO: _("Single sign-on"),
        Channel.SYSTEM: _("System"),
    }


def actor_view(actor: AuditActor) -> dict[str, Any]:
    """The actor of a row as the template reads it (escaped text only, no markup)."""
    provider = actor.provider
    return {
        "type": actor.type.value,
        "is_agent": actor.type is ActorType.AGENT,
        "is_provider": actor.type is ActorType.IDENTITY_PROVIDER,
        "is_system": actor.type is ActorType.SYSTEM,
        "provider_label": (provider.name or provider.slug) if provider else None,
        "channel": actor.channel.value,
        "channel_label": channel_labels()[actor.channel],
        "client": actor.client,
        "service_account": actor.is_service_account,
        "works_for_id": actor.works_for.id if actor.works_for else None,
        "works_for_login": actor.works_for.login if actor.works_for else None,
        "subject_id": actor.subject.id if actor.subject else None,
        "subject_login": actor.subject.login if actor.subject else None,
    }


def audit_row(
    item: SecurityAuditLog,
    logins: dict[int, str],
    keys: dict[int, str],
    labels: dict[AuditCategory, str],
    actor: AuditActor,
) -> dict[str, Any]:
    """One row of the audit log table."""
    event = AuditEvent(item.event_type) if is_audit_event(item.event_type) else None
    return {
        "actor": actor_view(actor),
        "agent_session_id": item.agent_session_id,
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
