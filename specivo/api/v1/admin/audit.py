"""Admin audit log API: read the security audit trail.

Read-only administration, so an admin API key may use it (ADR-0004 §7); a
project-limited key is refused by ``require_admin_api``, as it is no global admin.
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.api.v1.admin import require_admin_api
from specivo.core.constants import AUDIT_LOG_DEFAULT_DAYS
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import ValidationError
from specivo.models.user import User
from specivo.schemas.security_audit import AuditLogListResponse, AuditLogOut
from specivo.services import audit_export
from specivo.services.audit_log_paging import effective_start
from specivo.services.security_audit_service import SecurityAuditService, is_audit_event

router = APIRouter(tags=["admin"])
_service = SecurityAuditService()


@router.get("/admin/audit-logs/", response_model=AuditLogListResponse)
async def list_audit_logs(  # noqa: PLR0913
    event_type: str | None = Query(None, description="Filter by one event type"),
    event_types: list[str] | None = Query(
        None, description="Filter by several event types (repeat the parameter); combines with event_type"
    ),
    user_id: int | None = Query(None, description="Filter by user ID"),
    login: str | None = Query(None, description="Filter by the login of an existing user"),
    project_id: int | None = Query(None, description="Filter by project ID"),
    ip_address: str | None = Query(None, max_length=45, description="Filter by client IP address"),
    after: datetime | None = Query(
        None,
        description=(
            f"Events at or after this datetime. Default: {AUDIT_LOG_DEFAULT_DAYS} days before `before` (or now), "
            "unless user_id, login or ip_address is given (then the whole history) or all_time is true"
        ),
    ),
    all_time: bool = Query(False, description="Read the whole history: no default start (after still applies)"),
    before: datetime | None = Query(None, description="Events before this datetime"),
    offset: int = Query(0, ge=0, description="Pagination offset"),
    limit: int = Query(25, ge=1, le=100, description="Pagination limit"),
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> AuditLogListResponse:
    """List security audit log entries, newest first. Admin-only.

    An unknown event type or login is refused with 422 rather than answered
    with an empty page, so a typo cannot pass for "nothing happened".

    Without ``after`` the last ``AUDIT_LOG_DEFAULT_DAYS`` days up to ``before``
    (or now) are read, unless the query names a person or an address
    (``user_id``, ``login``, ``ip_address``: an investigation wants the whole
    history) or asks for ``all_time``. The response names the range it read in
    ``after`` (null: no lower bound) and ``before``. The count stops past
    ``AUDIT_LOG_COUNT_CAP`` rows (``total_is_lower_bound``; ``has_more`` says
    whether rows follow the page).
    """
    for value in [event_type, *(event_types or [])]:
        if value is not None and not is_audit_event(value):
            raise ValidationError(f"Unknown event type: {value!r}", field="event_type")
    if login is not None:
        found = await _service.user_id_for_login(db, login)
        if found is None:
            raise ValidationError(f"No user with the login {login!r}", field="login")
        if user_id is not None and user_id != found:
            raise ValidationError("login and user_id name different users", field="login")
        user_id = found

    after = effective_start(after, before, all_time=all_time, identities=(user_id, ip_address))
    page = await _service.list_events(
        session=db,
        event_type=event_type,
        event_types=event_types,
        user_id=user_id,
        project_id=project_id,
        ip_address=ip_address,
        after=after,
        before=before,
        offset=offset,
        limit=limit,
    )
    logins, keys = await _service.names_for(db, page.items)
    return AuditLogListResponse(
        total_count=page.total,
        total_is_lower_bound=page.total_is_lower_bound,
        has_more=page.has_more(offset),
        after=after,
        before=before,
        offset=offset,
        limit=limit,
        items=[
            AuditLogOut.model_validate(item).model_copy(
                update={
                    "user_login": logins.get(item.user_id) if item.user_id is not None else None,
                    "project_key": keys.get(item.project_id) if item.project_id is not None else None,
                }
            )
            for item in page.items
        ],
    )


@router.get(
    "/admin/audit/export/",
    response_class=Response,
    responses={
        200: {"content": {audit_export.MEDIA_TYPE: {}}, "description": "One event per line, then a cursor line"}
    },
)
async def export_audit_events(
    request: Request,
    after: str | None = Query(None, max_length=200, description="The next_cursor of the previous answer"),
    since: datetime | None = Query(
        None, description="Without a cursor: start at this time (with a time zone). Neither: the oldest row kept"
    ),
    limit: int = Query(audit_export.DEFAULT_LIMIT, ge=1, le=audit_export.MAX_LIMIT, description="Events per answer"),
    profile: audit_export.Profile = Query(
        audit_export.Profile.SECURITY, description="security leaves out text people wrote; full keeps every key"
    ),
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Audit events after a cursor, oldest first, as NDJSON, for log shippers and SIEM. Admin-only.

    Each line but the last is one event (``event_id``, ``schema_version``, ``type``, ``occurred_at``,
    ``actor``, ``project``, ``resource``, ``agent_session``, ``request_id``, ``details``...). The last
    line is ``{"next_cursor": ..., "count": n, "feed_version": 1, "lag_seconds": 30}``: store the cursor
    and ask again with ``after``. Only rows older than ``lag_seconds`` are served, so a row that commits
    late is never skipped. Contract: guide page ``install/audit-log``, "Export feed".
    """
    page = await audit_export.export(
        db,
        audit_export.ExportRequest(after=after, since=since, limit=limit, profile=profile),
        user_id=current_user.id,
        http_request=request,
    )
    return Response(
        content=page.body(),
        media_type=audit_export.MEDIA_TYPE,
        headers={"Cache-Control": "no-store", "X-Specivo-Audit-Feed": str(audit_export.FEED_VERSION)},
    )
