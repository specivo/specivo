"""MCP tool: the caller's notification inbox (list, count, read, done, read_all).

Agents hold no live connection, so they ask "what needs my attention" with a
tool call when they start or resume work. Everything goes through
:class:`~specivo.services.notification_service.NotificationService`, the
service the REST routes and the inbox page use: it keeps every read and write
inside the caller's own rows and the API key's project limit, turns
``project_key`` and ``issue_ref`` into ids (404 for one the caller cannot
see), validates states and kinds, and its store queues ``notification.changed``
after commit. Titles are rendered in the caller's language.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import ValidationError
from specivo.core.i18n import recipient_locale
from specivo.core.utils import utcnow
from specivo.mcp.mirror_lines import marked, outside_issue_ids
from specivo.mcp.tools._common import _log_tool
from specivo.mcp.untrusted import one_line
from specivo.models.issue import Issue
from specivo.models.notification import KINDS
from specivo.models.user import User
from specivo.schemas.notification import MAX_BULK_IDS, MAX_NOTIFICATION_ID
from specivo.services.notification_render import NotificationView
from specivo.services.notification_service import NotificationService
from specivo.services.notification_store import STATES, NotificationFilter
from specivo.services.security_audit_service import AuditEvent

NOTIFICATION_OPS: tuple[str, ...] = ("list", "count", "read", "done", "read_all")
#: Rows ``op='list'`` returns by default, and at most.
DEFAULT_LIST_LIMIT = 10
MAX_LIST_LIMIT = 50

_TOOL = "notifications"
_svc = NotificationService()


def _age(moment: datetime, now: datetime) -> str:
    """A short age such as ``45s``, ``12m``, ``3h`` or ``2d``."""
    seconds = max(0, int((now - moment).total_seconds()))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def _line(view: NotificationView, now: datetime, outside: set[int] | frozenset[int] = frozenset()) -> str:
    """One compact line: id, state, kind and reason, issue key and subject, the title, the age.

    Every stored text goes through ``one_line``: a display name or a status
    name holding a line break would otherwise forge further lines.
    """
    age = _age(view.last_event_at, now)
    state = "done" if view.is_done else ("unread" if view.is_unread else "read")
    kind = one_line(view.kind)
    title = one_line(view.title)
    if not view.accessible:
        # No reason, no issue, no names: the reader may no longer see what it was about.
        return f"#{view.id} [{state}] {kind} (inaccessible): {title} ({age} ago)"
    where = ""
    if view.subject is not None:
        where = f" {one_line(view.subject.ref)} {one_line(view.subject.title)!r}"
    elif view.project is not None:
        where = f" {one_line(view.project.key)}"
    line = f"#{view.id} [{state}] {kind}/{one_line(view.reason)}{where}: {title} ({age} ago)"
    return marked(line, view.issue_id is not None and view.issue_id in outside)


def _kinds(kind: str | Sequence[str] | None) -> tuple[str, ...]:
    if kind is None:
        return ()
    values = [kind] if isinstance(kind, str) else list(kind)
    return tuple(v.strip() for v in values if isinstance(v, str) and v.strip())


def _check_ids(ids: Sequence[int]) -> list[int]:
    if not ids:
        raise ValidationError(message="ids must not be empty", field="ids")
    if len(ids) > MAX_BULK_IDS:
        raise ValidationError(message=f"Give at most {MAX_BULK_IDS} ids in one call", field="ids")
    out: list[int] = []
    for value in ids:
        # bool is an int in Python; a notification id never is one.
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_NOTIFICATION_ID:
            raise ValidationError(message=f"Invalid notification id {value!r}", field="ids")
        out.append(value)
    return list(dict.fromkeys(out))


async def _list(
    session: AsyncSession,
    user: User,
    state: str,
    kinds: tuple[str, ...],
    project_key: str | None,
    issue_ref: str | None,
    limit: int,
    cursor: str | None,
) -> str:
    if not 1 <= limit <= MAX_LIST_LIMIT:
        raise ValidationError(message=f"limit must be between 1 and {MAX_LIST_LIMIT}", field="limit")
    filters = await _svc.build_filter(
        session, user, state=state, kinds=kinds, project_key=project_key, issue_ref=issue_ref
    )
    with recipient_locale(user.language):
        page = await _svc.list_page(session, user, filters, cursor=cursor, limit=limit)
    await _log_tool(
        session,
        user,
        AuditEvent.RESOURCE_ACCESS,
        _TOOL,
        {"op": "list", "state": state, "kinds": list(kinds), "project_key": project_key, "issue_ref": issue_ref},
        project_id=filters.project_ids[0] if filters.project_ids else None,
    )
    scope = [state]
    if kinds:
        scope.append("kind " + ", ".join(kinds))
    if project_key:
        scope.append(f"project {one_line(project_key.upper())}")
    if issue_ref:
        scope.append(f"issue {one_line(issue_ref.upper())}")
    if cursor:
        scope.append("next page")
    header = (
        f"Notifications ({'; '.join(scope)}): {len(page.items)} shown, newest first. "
        f"Unread in all: {page.unread_count}."
    )
    if not page.items:
        return f"{header}\nNothing here."
    now = utcnow()
    outside = await outside_issue_ids(session, [view.issue_id for view in page.items if view.accessible])
    lines = [header, *(_line(view, now, outside) for view in page.items)]
    if page.next_cursor is not None:
        lines.append(f"More rows: call again with the same filters and cursor={page.next_cursor}")
    return "\n".join(lines)


async def _count(session: AsyncSession, user: User, project_key: str | None) -> str:
    filters = await _svc.build_filter(session, user, project_key=project_key) if project_key else None
    project_ids = filters.project_ids if filters is not None else None
    counts = await _svc.counts(session, user, project_ids)
    await _log_tool(
        session,
        user,
        AuditEvent.RESOURCE_ACCESS,
        _TOOL,
        {"op": "count", "project_key": project_key},
        project_id=project_ids[0] if project_ids else None,
    )
    where = f" in {one_line(project_key.upper())}" if project_key else ""
    by_kind = ", ".join(f"{kind} {counts.by_kind.get(kind, 0)}" for kind in KINDS)
    return f"Unread notifications{where}: {counts.total}\nBy kind: {by_kind}"


async def _change(
    session: AsyncSession,
    user: User,
    op: str,
    ids: Sequence[int] | None,
    issue_ref: str | None,
    project_key: str | None,
) -> str:
    action = "done" if op == "done" else "read"
    details: dict[str, object] = {"op": op}
    project_id: int | None = None
    if op == "read_all":
        if ids is not None or issue_ref:
            raise ValidationError(
                message="op='read_all' takes only project_key; use op='read' with ids or issue_ref", field="op"
            )
        filters = await _svc.build_filter(session, user, state="unread", project_key=project_key)
        updated, unread = await _svc.bulk(session, user, action, filters=filters)
        details["project_key"] = project_key
        project_id = filters.project_ids[0] if filters.project_ids else None
    else:
        if project_key:
            raise ValidationError(
                message=f"op='{op}' takes ids or issue_ref; project_key is for list, count and read_all",
                field="project_key",
            )
        if (ids is None) == (not issue_ref):
            raise ValidationError(message=f"op='{op}' needs either ids or issue_ref (not both)", field="ids")
        if ids is not None:
            checked = _check_ids(ids)
            updated, unread = await _svc.bulk(session, user, action, ids=checked)
            details["ids"] = checked
        else:
            filters = await _svc.build_filter(session, user, issue_ref=issue_ref)
            updated, unread = await _svc.bulk(session, user, action, filters=filters)
            details["issue_ref"] = issue_ref
            project_id = await session.scalar(select(Issue.project_id).where(Issue.id == filters.issue_id))
    details["updated"] = updated
    await _log_tool(session, user, AuditEvent.NOTIFICATIONS_UPDATED, _TOOL, details, project_id=project_id)
    noun = "notification" if updated == 1 else "notifications"
    verb = "done" if action == "done" else "read"
    return f"Marked {updated} {noun} {verb}. Unread now: {unread}."


async def _notifications(
    session: AsyncSession,
    user: User,
    op: str = "list",
    state: str = "unread",
    kind: str | Sequence[str] | None = None,
    project_key: str | None = None,
    issue_ref: str | None = None,
    ids: Sequence[int] | None = None,
    limit: int = DEFAULT_LIST_LIMIT,
    cursor: str | None = None,
) -> str:
    """List, count or mark the caller's own notifications.

    Ops: list (``state``, ``kind``, ``project_key``, ``issue_ref``, ``limit``,
    ``cursor`` from the previous page);
    count (unread total and per kind, optionally in ``project_key``); read and
    done (``ids`` or ``issue_ref``); read_all (every unread row, optionally only
    in ``project_key``). Ids that are not the caller's, or outside the API key's
    project limit, are skipped; a project or issue the caller cannot see is
    "not found".
    """
    if op not in NOTIFICATION_OPS:
        raise ValidationError(message=f"Invalid op '{op}'. Must be one of: {', '.join(NOTIFICATION_OPS)}", field="op")
    project_key = project_key.strip() if project_key and project_key.strip() else None
    issue_ref = issue_ref.strip() if issue_ref and issue_ref.strip() else None
    if op == "list":
        if state not in STATES:
            raise ValidationError(
                message=f"Unknown state '{state}'. Must be one of: {', '.join(STATES)}", field="state"
            )
        kinds = _kinds(kind)
        # NotificationFilter refuses an unknown kind; check first so nothing is looked up for nothing.
        NotificationFilter(state=state, kinds=kinds)  # type: ignore[arg-type]
        cursor = cursor.strip() if cursor and cursor.strip() else None
        return await _list(session, user, state, kinds, project_key, issue_ref, limit, cursor)
    if op == "count":
        return await _count(session, user, project_key)
    return await _change(session, user, op, ids, issue_ref, project_key)
