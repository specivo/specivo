"""The notifications page (``/my/notifications/``): every notification, filtered, grouped by day.

The server renders the first page with the filters from the query string
(``state``, repeatable ``kind``, ``project_key``, ``issue_ref``), so the page
works without JavaScript and a filtered view can be bookmarked; "load more" is
a link with the next cursor. The ``notificationInbox`` component
(``frontend/js/components/notification-inbox.js``) adds the item and bulk
actions, "Mark all read", appending later pages from
``/partials/notifications/list/`` and the live "new notifications" pill.

The list itself is the fragment template ``pages/notifications/_list.html``,
shared with that partial. An unknown state or kind is a 422 and a project or
issue the reader cannot see a 404, as on the fragment and the REST list.
"""

from __future__ import annotations

import dataclasses
from typing import Any, cast
from urllib.parse import urlencode

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.exceptions import NotFoundError
from specivo.core.i18n import gettext as _
from specivo.core.i18n import ngettext
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services.notification_service import NotificationService
from specivo.services.notification_store import DEFAULT_LIMIT, MAX_LIMIT
from specivo.web.deps import get_current_user_optional, get_templates, login_redirect
from specivo.web.partials.notifications import actor_users, day_groups, list_query

router = APIRouter(tags=["web-notifications"], include_in_schema=False)

_notif_svc = NotificationService()

PAGE_PATH = "/my/notifications/"
#: The longest project key the ``project_key`` parameter takes.
KEY_MAX_LENGTH = 50
#: The kind filter chips, in order. ``system`` is not produced yet, so it has no chip.
CHIP_KINDS = ("mention", "assignment", "new_issue", "comment", "status_change", "issue_change", "conversation")


def _chip_label(kind: str) -> str:
    return {
        "mention": _("Mentions"),
        "assignment": _("Assigned"),
        "new_issue": _("New issues"),
        "comment": _("Comments"),
        "status_change": _("Status"),
        "issue_change": _("Changes"),
        "conversation": _("Client requests"),
    }[kind]


def page_url(*, state: str, kinds: list[str], project_key: str | None, issue_ref: str | None) -> str:
    """The page's URL for a combination of filters (no cursor: a filter change starts at the top)."""
    params: list[tuple[str, str]] = []
    if state != "inbox":
        params.append(("state", state))
    params.extend(("kind", k) for k in kinds)
    if project_key:
        params.append(("project_key", project_key))
    if issue_ref:
        params.append(("issue_ref", issue_ref))
    return PAGE_PATH + ("?" + urlencode(params) if params else "")


def _i18n() -> dict[str, str]:
    """The strings the component needs; counts come in a singular and a plural form (%(num)s filled in)."""

    def forms(key: str, one: str, other: str) -> dict[str, str]:
        return {key + "One": ngettext(one, other, 1), key + "Other": ngettext(one, other, 2)}

    return {
        **forms("pill", "%(num)s new notification, show", "%(num)s new notifications, show"),
        **forms("announceNew", "%(num)s new notification", "%(num)s new notifications"),
        **forms(
            "announceStale",
            "%(num)s notification no longer in this view",
            "%(num)s notifications no longer in this view",
        ),
        **forms("selected", "%(num)s selected", "%(num)s selected"),
        **forms("bulkRead", "%(num)s notification marked read.", "%(num)s notifications marked read."),
        **forms("bulkDone", "%(num)s notification marked done.", "%(num)s notifications marked done."),
        **forms("bulkUndone", "%(num)s notification moved to the inbox.", "%(num)s notifications moved to the inbox."),
        "markedRead": _("Marked read."),
        "markedUnread": _("Marked unread."),
        "markedDone": _("Marked done."),
        "movedToInbox": _("Moved to the inbox."),
        "allRead": _("All notifications in this view are marked read."),
        "unwatched": _("You no longer watch %(ref)s."),
        "actionFailed": _("Could not update the notification."),
        "bulkFailed": _("Could not update the notifications."),
        "loadFailed": _("Could not load the notifications."),
        "unwatchFailed": _("Could not stop watching the issue."),
    }


@router.get(PAGE_PATH, response_class=HTMLResponse)
async def notifications_page(
    request: Request,
    db: AsyncSession = DB_SESSION,
    state: str = Query("inbox"),
    kind: list[str] = Query(default_factory=list),
    project_key: str | None = Query(None, max_length=50),
    project: str | None = Query(None, max_length=200),
    issue_ref: str | None = Query(None, max_length=80),
    cursor: str | None = Query(None, max_length=200),
    per_page: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
) -> Response:
    """Render the notifications page: heading, state tabs, filters and the first page of the list.

    ``project`` is the project field's text, sent when the form is submitted
    without JavaScript (no suggestion picked); it is read as a project key.
    Being typed, it is forgiving: text that names no project the reader can
    see (a name, part of a key, anything too long for a key) shows the empty
    "no match" list with the text kept in the field, where ``project_key``
    (the canonical parameter) is a 404 or 422 as on the fragment.
    """
    user_obj = await get_current_user_optional(request, db)
    if not user_obj:
        return login_redirect(request)
    user = cast("User", user_obj)

    typed = (project or "").strip() if not (project_key or "").strip() else ""
    project_key = (project_key or "").strip() or None
    issue_ref = (issue_ref or "").strip() or None
    unmatched_project: str | None = None
    if typed and len(typed) <= KEY_MAX_LENGTH:
        try:
            filters = await _notif_svc.build_filter(
                db, user, state=state, kinds=kind, project_key=typed, issue_ref=issue_ref
            )
            project_key = typed
        except NotFoundError as exc:
            if exc.field != "project_key":
                raise
            unmatched_project = typed
    elif typed:
        unmatched_project = typed
    if not typed or unmatched_project is not None:
        filters = await _notif_svc.build_filter(
            db, user, state=state, kinds=kind, project_key=project_key, issue_ref=issue_ref
        )
    if unmatched_project is not None:
        # An empty tuple matches no project: the list, the counts and the tab are empty.
        filters = dataclasses.replace(filters, project_ids=())
    kinds = list(filters.kinds)
    the_project = await db.get(Project, filters.project_ids[0]) if filters.project_ids else None
    if the_project is not None:
        project_key = the_project.key
    state = filters.state

    page = await _notif_svc.list_page(db, user, filters, cursor=cursor, limit=per_page)
    counts = await _notif_svc.counts(db, user, filters.project_ids)

    def url(**changes: Any) -> str:
        values: dict[str, Any] = {"state": state, "kinds": kinds, "project_key": project_key, "issue_ref": issue_ref}
        values.update(changes)
        return page_url(**values)

    tabs = [
        {"state": "inbox", "label": _("Inbox"), "url": url(state="inbox"), "count": None},
        {"state": "unread", "label": _("Unread"), "url": url(state="unread"), "count": counts.total},
        {"state": "done", "label": _("Done"), "url": url(state="done"), "count": None},
    ]
    chips = [
        {
            "kind": k,
            "label": _chip_label(k),
            "count": counts.by_kind.get(k, 0),
            "active": k in kinds,
            "url": url(kinds=[x for x in kinds if x != k] if k in kinds else [*kinds, k]),
        }
        for k in CHIP_KINDS
    ]
    project_chip = None
    if the_project is not None:
        project_chip = {"value": the_project.key, "label": the_project.name, "clear_url": url(project_key=None)}

    next_query = None
    if page.next_cursor:
        next_query = list_query(
            state=state,
            kinds=kinds,
            project_key=project_key,
            issue_ref=issue_ref,
            per_page=per_page,
            cursor=page.next_cursor,
        )
    bulk_filter: dict[str, Any] = {"kind": kinds}
    if project_key:
        bulk_filter["project_key"] = project_key
    if issue_ref:
        bulk_filter["issue_ref"] = issue_ref

    return get_templates().TemplateResponse(
        request,
        "pages/notifications.html",
        context={
            "user": user,
            "active_page": "notifications",
            "state": state,
            "kinds": kinds,
            "project_key": project_key,
            "issue_ref": issue_ref,
            "cursor": cursor,
            "tabs": tabs,
            "kind_chips": chips,
            "clear_kinds_url": url(kinds=[]) if kinds else None,
            "clear_issue_url": url(issue_ref=None) if issue_ref else None,
            "first_page_url": url(),
            "project_chip": project_chip,
            "notifications": page.items,
            "notification_days": day_groups(page.items, user.timezone),
            "notification_actors": await actor_users(db, page.items),
            "unread_count": page.unread_count,
            "next_cursor": page.next_cursor,
            "next_query": next_query,
            "first_page": cursor is None,
            "filtered": bool(kinds or project_key or issue_ref or unmatched_project),
            "unmatched_project": unmatched_project,
            "filter_query": list_query(
                state=state, kinds=kinds, project_key=project_key, issue_ref=issue_ref, per_page=per_page
            ),
            "counts_query": urlencode({"project_key": project_key}) if project_key else "",
            "bulk_filter": bulk_filter,
            "inbox_i18n": _i18n(),
        },
    )
