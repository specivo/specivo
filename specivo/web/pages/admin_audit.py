"""The admin audit log page: filters, quick filters, rows with who really acted, and an agent session's steps.

Parsing and the row shape are in :mod:`specivo.web.pages.admin_audit_view`; who acted is resolved by
:mod:`specivo.services.audit_actor`, the same rules the export feed uses.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import AUDIT_LOG_DEFAULT_DAYS
from specivo.core.database import DB_SESSION, READ_DB_SESSION
from specivo.models.user import User
from specivo.services.audit_actor import QuickFilter, parse_quick_filter, quick_filter_clause, resolve_actors
from specivo.services.security_audit_service import (
    EVENT_CATEGORIES,
    AuditCategory,
    SecurityAuditService,
    events_in,
    is_audit_event,
    matching_events,
)
from specivo.web.deps import get_templates
from specivo.web.pages.admin import require_admin
from specivo.web.pages.admin_audit_view import (
    AUDIT_FILTER_KEYS,
    audit_category_labels,
    audit_query,
    audit_range,
    audit_row,
    split_bound,
    viewer_zone,
)
from specivo.web.pagination import LIST_PAGING, Paging

router = APIRouter(tags=["web-admin"], include_in_schema=False)
_audit_svc = SecurityAuditService()

#: Rows of an agent session shown under an expanded agent row (the newest ones).
SESSION_STEPS = 10


def quick_filter_labels() -> dict[QuickFilter, str]:
    """The translated label of each quick filter, in the order the page lists them."""
    from specivo.core.i18n import gettext as _

    return {
        QuickFilter.PEOPLE: _("People only"),
        QuickFilter.AGENTS: _("Agents only"),
        QuickFilter.DENIED: _("Denied"),
    }


@router.get("/admin/audit-log/event-types/")
async def admin_audit_event_types(
    user: Annotated[User, Depends(require_admin)],
    q: str = Query("", max_length=100),
    category: str = Query("", max_length=50),
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
) -> list[dict[str, str]]:
    """Search the audit event types for the event type filter: ``[{value, category}]``.

    With a known *category* only its types are suggested.
    """
    labels = audit_category_labels()
    chosen = AuditCategory(category) if category in AuditCategory.__members__.values() else None
    events = matching_events(q, chosen)[offset : offset + limit]
    return [{"value": event.value, "category": labels[EVENT_CATEGORIES[event]]} for event in events]


@dataclass(slots=True)
class _Query:
    """What the filters resolved to: the arguments of ``list_events``, the chips, and what went wrong."""

    filters: dict[str, str]
    paging: Paging
    errors: list[str] = field(default_factory=list)
    field_errors: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    args: dict[str, Any] = field(default_factory=dict)
    chips: dict[str, Any] = field(default_factory=dict)

    def clear_url(self, key: str) -> str:
        return "/admin/audit-log/?" + audit_query(self.filters, self.paging, without=key)


@dataclass(slots=True)
class AuditFilterParams:
    """The filter fields of the audit log's query string, as given (a FastAPI dependency)."""

    who: str = ""
    category: str = ""
    event_type: str = ""
    login: str = ""
    project: str = ""
    date_from: str | None = None
    time_from: str = ""
    date_to: str = ""
    time_to: str = ""
    ip: str = ""

    def resolve(self, today: datetime) -> tuple[dict[str, str], bool]:
        """The filters as the form shows them, and whether the default range applies (no From given)."""
        default_range = self.date_from is None and not self.time_from.strip()
        date_from = self.date_from
        if date_from is None:
            # A From time needs its own date; it never applies to the default day.
            date_from = (
                "" if self.time_from.strip() else (today.date() - timedelta(days=AUDIT_LOG_DEFAULT_DAYS)).isoformat()
            )
        from_day, from_time = split_bound(date_from.strip(), self.time_from.strip())
        to_day, to_time = split_bound(self.date_to.strip(), self.time_to.strip())
        filters = {
            "who": self.who.strip(),
            "category": self.category.strip(),
            "event_type": self.event_type.strip(),
            "login": self.login.strip(),
            "project": self.project.strip(),
            "date_from": from_day,
            "time_from": from_time,
            "date_to": to_day,
            "time_to": to_time,
            "ip": self.ip.strip(),
        }
        return filters, default_range


def _resolve_kinds(query: _Query) -> None:
    """Quick filter, category and event type."""
    from specivo.core.i18n import gettext as _

    filters = query.filters
    if filters["who"]:
        chosen = parse_quick_filter(filters["who"])
        if chosen is None:
            query.errors.append(_("Unknown quick filter."))
        else:
            query.args["extra_conditions"] = [quick_filter_clause(chosen)]
    if filters["category"]:
        if filters["category"] in AuditCategory.__members__.values():
            query.args["event_types"] = events_in(AuditCategory(filters["category"]))
        else:
            query.errors.append(_("Unknown category."))
    if filters["event_type"]:
        if is_audit_event(filters["event_type"]):
            query.args["event_type"] = filters["event_type"]
            query.chips["event_chip"] = {
                "value": filters["event_type"],
                "label": filters["event_type"],
                "clear_url": query.clear_url("event_type"),
            }
        else:
            query.errors.append(_("Unknown event type."))


async def _resolve_login(db: AsyncSession, query: _Query) -> None:
    """The User filter: a current login, or a login only past events name."""
    from specivo.core.i18n import gettext as _

    login = query.filters["login"]
    if not login:
        return
    chip: dict[str, Any] | None = None
    person = await _audit_svc.user_for_login(db, login)
    if person is not None:
        query.args["user_id"] = person.id
        chip = {
            "value": person.login,
            "label": person.display_name or person.login,
            "login": person.login,
            "display_name": person.display_name,
            "avatar_url": person.avatar_url,
            "avatar_color": str((person.preferences or {}).get("avatar_color") or ""),
        }
    elif await _audit_svc.login_is_named(db, login):
        query.args["names_login"] = login
        query.args["user_ids"] = await _audit_svc.former_user_ids(db, login)
        query.notices.append(_("No user has this login now. Showing the events that name it."))
        chip = {"value": login, "label": login}
    else:
        # Shown under the field (unmatched_login), not as a flash message.
        query.field_errors.append(_("No user has this login."))
        query.chips["unmatched_login"] = login
    if chip is not None:
        chip["clear_url"] = query.clear_url("login")
        query.chips["user_chip"] = chip


async def _resolve_project(db: AsyncSession, query: _Query) -> None:
    """The Project filter: a current key, or a key a deleted or renamed project had."""
    from specivo.core.i18n import gettext as _

    key = query.filters["project"]
    if not key:
        return
    chip: dict[str, Any] | None = None
    found = await _audit_svc.project_for_key(db, key)
    if found is not None:
        query.args["project_id"] = found.id
        chip = {"value": found.key, "label": f"{found.name} ({found.key})"}
    else:
        former = await _audit_svc.former_project_ids(db, key)
        if former:
            query.args["project_ids"] = former
            query.notices.append(_("No project has this key now. Showing the events of the project that had it."))
            chip = {"value": key, "label": key.upper()}
        else:
            query.field_errors.append(_("No project has this key."))
            query.chips["unmatched_project"] = key
    if chip is not None:
        chip["clear_url"] = query.clear_url("project")
        query.chips["project_chip"] = chip


async def _rows(db: AsyncSession, query: _Query) -> tuple[list[dict[str, Any]], int, str]:
    """The page of rows, the (capped) total and its label (``1000+`` past the cap, else empty)."""
    page = await _audit_svc.list_events(db, offset=query.paging.offset, limit=query.paging.limit, **query.args)
    # Past the cap the count is one row over its limit, so the pagination offers the next page; the label says "N+".
    label = f"{page.total - 1}+" if page.total_is_lower_bound else ""
    logins, keys = await _audit_svc.names_for(db, page.items)
    actors = await resolve_actors(db, page.items)
    labels = audit_category_labels()
    rows = [audit_row(item, logins, keys, labels, actor) for item, actor in zip(page.items, actors, strict=True)]
    return rows, page.total, label


@router.get("/admin/audit-log/", response_class=HTMLResponse)
async def admin_audit_log(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    params: Annotated[AuditFilterParams, Depends()],
    paging: Paging = Depends(LIST_PAGING),
    db: AsyncSession = READ_DB_SESSION,
) -> Response:
    """Render the security audit log with its filters (a plain GET form).

    From and To are a day with an optional time of day (seconds included) in
    the viewer's timezone, given as ``date_from`` plus ``time_from`` or as one
    ``date_from=YYYY-MM-DDTHH:MM:SS``. A day alone runs from 00:00:00 (From)
    to the end of the day (To); a time is exact, and To includes its whole
    second. Without ``date_from`` in the query the last ``AUDIT_LOG_DEFAULT_DAYS``
    days are shown (the From date is prefilled); an empty ``date_from`` (the
    field cleared) means no lower bound. The count stops past
    ``AUDIT_LOG_COUNT_CAP`` rows and then reads ``1000+``.

    ``who`` is a quick filter: ``people``, ``agents`` or ``denied``
    (``specivo.services.audit_actor.quick_filter_clause``).

    ``login`` and ``project`` are the readable login and key, so links stay
    shareable. A login no user has any more finds the rows that name it; a
    key no project has any more finds the rows of the projects that had it
    before they were deleted or renamed.
    """
    from specivo.core.i18n import gettext as _

    zone = viewer_zone(user)
    filters, default_range = params.resolve(datetime.now(zone))
    query = _Query(filters, paging)
    _resolve_kinds(query)
    await _resolve_login(db, query)
    await _resolve_project(db, query)
    query.args["after"], query.args["before"] = audit_range(filters, zone, query.errors)
    if len(filters["ip"]) > 45:
        query.errors.append(_("The IP address is too long."))
    elif filters["ip"]:
        query.args["ip_address"] = filters["ip"]

    rows: list[dict[str, Any]] = []
    total, total_label = 0, ""
    if not query.errors and not query.field_errors:
        rows, total, total_label = await _rows(db, query)

    without_who = {k: v for k, v in filters.items() if k != "who"}
    quick_links = [
        {
            "value": value.value,
            "label": label,
            "active": filters["who"] == value.value,
            "url": "/admin/audit-log/?" + audit_query({**without_who, "who": value.value}, paging),
        }
        for value, label in quick_filter_labels().items()
    ]
    return get_templates().TemplateResponse(
        request,
        "pages/admin/audit_log.html",
        context={
            "user": user,
            "active_page": "admin",
            "filters": filters,
            "errors": query.errors,
            "field_errors": query.field_errors,
            "notices": query.notices,
            "categories": list(audit_category_labels().items()),
            "quick_links": quick_links,
            "quick_all_url": "/admin/audit-log/?" + audit_query(filters, paging, without="who"),
            "event_chip": query.chips.get("event_chip"),
            "user_chip": query.chips.get("user_chip"),
            "project_chip": query.chips.get("project_chip"),
            "unmatched_project": query.chips.get("unmatched_project", ""),
            "unmatched_login": query.chips.get("unmatched_login", ""),
            "rows": rows,
            "total": total,
            "total_label": total_label or None,
            "default_days": AUDIT_LOG_DEFAULT_DAYS if default_range else None,
            "paging": paging,
            "zone": zone.key,
            "page_query": urlencode({k: filters[k] for k in AUDIT_FILTER_KEYS if filters[k] or k == "date_from"}),
        },
    )


@router.get("/admin/audit-log/sessions/{session_id}/", response_class=HTMLResponse)
async def admin_audit_session_steps(
    request: Request,
    session_id: int,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
    project: str = Query("", max_length=100),
) -> Response:
    """The newest audit rows of agent session *session_id*, under an expanded agent row (an HTMX fragment).

    Administrators only, like the page. *project* is the key of the row the fragment opens under:
    it builds the link to the full session page of that project (``.../by-connection/{id}/``),
    which applies its own access rule.
    """
    page = await _audit_svc.list_events(db, agent_session_id=session_id, offset=0, limit=SESSION_STEPS)
    logins, keys = await _audit_svc.names_for(db, page.items)
    actors = await resolve_actors(db, page.items)
    labels = audit_category_labels()
    steps = [audit_row(item, logins, keys, labels, actor) for item, actor in zip(page.items, actors, strict=True)]
    found = await _audit_svc.project_for_key(db, project) if project.strip() else None
    return get_templates().TemplateResponse(
        request,
        "pages/admin/_audit_session_steps.html",
        context={
            "user": user,
            "session_id": session_id,
            "steps": steps,
            "more": page.has_more(0),
            "session_url": f"/projects/{found.key}/agent-sessions/by-connection/{session_id}/" if found else None,
        },
    )
