"""The audit export feed: security audit events after a cursor, as NDJSON, for log shippers and SIEM.

``GET /api/v1/admin/audit/export/`` (``specivo.api.v1.admin.audit``) is a thin
wrapper around :func:`read_page`. The contract is public (guide page
``install/audit-log``, "Export feed"); change it only with a new
:data:`FEED_VERSION`.

**Order and cursor.** Rows are served in ``(created_at, id)`` order, read by
``ix_security_audit_created_at_id`` from the cursor on: no OFFSET, no count,
one bounded page. The cursor is opaque to the client (base64url of
``v1|<created_at>|<id>``, the last row served); the last line of every answer
carries the next one, also when the page is empty (then it is the cursor
given). Replay is a call with an older cursor, as far back as retention keeps
rows.

**Late rows.** Audit rows are written after the response and in batches, so a
row can commit after a newer one was already served. Only rows older than
``audit_export_lag_seconds`` (30 by default) are served, which covers the
write's own timeout with room to spare.

**Projection.** ``profile=security`` (the default) leaves out the details
keys that can hold personal or business text (:data:`TEXT_KEYS`: search
text, titles, names of files and the like); ids, types, results and reasons
stay. ``profile=full`` serves the details as stored. Secrets and tokens are
never in audit rows (ADR-0004 §18), whatever the profile.

**Who may read it.** Global administrators (an administrator's API key
without a project limit, or a session); the route refuses everyone else, so
every row of the instance is within the reader's reach.

**Its own trail.** A page that served other events writes one
``audit_export_read`` row (who, from which cursor, how many). A page of only
``audit_export_read`` rows writes none, or every poll would feed the next.
"""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from fastapi import Request
from sqlalchemy import select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.exceptions import ValidationError
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.audit_actor import AuditActor, resolve_actors
from specivo.services.security_audit_service import (
    EVENT_CATEGORIES,
    AuditEvent,
    SecurityAuditService,
    is_audit_event,
)

#: The envelope's version: the field set of a line and the cursor format. Each event's ``details``
#: has its own ``schema_version``.
FEED_VERSION = 1
DEFAULT_LIMIT = 500
MAX_LIMIT = 2000
MEDIA_TYPE = "application/x-ndjson"

#: The details keys the ``security`` profile leaves out: text a person or a client wrote.
TEXT_KEYS = frozenset(
    {
        "query",
        "q",
        "search",
        "title",
        "old_title",
        "new_title",
        "subject",
        "old_subject",
        "new_subject",
        "comment",
        "text",
        "message",
        "description",
        "filename",
        "label",
        "note",
        "notes",
        "body",
        "content",
        "snippet",
        "email",
        "old_email",
        "new_email",
        "name",
        "old_name",
        "new_name",
        "display_name",
        "term",
    }
)

_CURSOR_PREFIX = "v1"
_MAX_ID = 2**63 - 1
_MIN_YEAR, _MAX_YEAR = 2, 9998


class Profile(StrEnum):
    """Which details keys leave the instance."""

    SECURITY = "security"
    FULL = "full"


@dataclass(frozen=True, slots=True)
class Cursor:
    """A position in the feed: the last row served."""

    created_at: datetime
    id: int

    def encode(self) -> str:
        raw = f"{_CURSOR_PREFIX}|{self.created_at.astimezone(UTC).isoformat()}|{self.id}".encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    @classmethod
    def decode(cls, value: str) -> Cursor:
        """Parse a client's cursor; anything this module did not make is a 422 "Invalid cursor"."""
        try:
            raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)).decode()
            prefix, moment, row_id = raw.split("|")
            if prefix != _CURSOR_PREFIX:
                raise ValueError("unknown cursor version")
            parsed = datetime.fromisoformat(moment)
            if parsed.tzinfo is None:
                raise ValueError("naive timestamp")
            at = parsed.astimezone(UTC)
            if not _MIN_YEAR <= at.year <= _MAX_YEAR:
                raise ValueError("timestamp out of range")
            ident = int(row_id)
            if not 1 <= ident <= _MAX_ID:
                raise ValueError("id out of range")
            return cls(at, ident)
        except ValueError, OverflowError, UnicodeDecodeError, binascii.Error:
            raise ValidationError("Invalid cursor", field="after") from None


@dataclass(frozen=True, slots=True)
class ExportRequest:
    """What the shipper asked for."""

    after: str | None = None
    since: datetime | None = None
    limit: int = DEFAULT_LIMIT
    profile: Profile = Profile.SECURITY


@dataclass(slots=True)
class ExportPage:
    """One answer of the feed: the NDJSON lines (events, then the cursor line) and the count."""

    lines: list[str]
    count: int
    next_cursor: str | None
    kinds: list[str]

    def body(self) -> str:
        return "".join(line + "\n" for line in self.lines)

    @property
    def needs_trail(self) -> bool:
        """Whether this page gets an ``audit_export_read`` row: it served an event of another type."""
        return any(kind != AuditEvent.AUDIT_EXPORT_READ.value for kind in self.kinds)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def project_details(details: dict[str, Any] | None, profile: Profile) -> dict[str, Any]:
    """*details* as *profile* lets them leave the instance: ``security`` drops :data:`TEXT_KEYS` at any depth.

    A change diff such as ``{"changes": {"title": {"old": ..., "new": ...}}}`` loses its ``title``
    entry the same way as a top-level ``title``.
    """
    data = details if isinstance(details, dict) else {}
    if profile is Profile.FULL:
        return dict(data)
    return _without_text(data)


def _without_text(data: dict[str, Any]) -> dict[str, Any]:
    return {key: _strip(value) for key, value in data.items() if key not in TEXT_KEYS}


def _strip(value: Any) -> Any:
    if isinstance(value, dict):
        return _without_text(value)
    if isinstance(value, list):
        return [_strip(item) for item in value]
    return value


def envelope(log: SecurityAuditLog, actor: AuditActor, project_key: str | None, profile: Profile) -> dict[str, Any]:
    """One event of the feed (envelope version :data:`FEED_VERSION`)."""
    category = EVENT_CATEGORIES.get(AuditEvent(log.event_type)) if is_audit_event(log.event_type) else None
    return {
        "event_id": str(log.event_id),
        "schema_version": log.schema_version,
        "type": log.event_type,
        "category": category.value if category is not None else None,
        "occurred_at": _iso(log.created_at),
        "actor": actor.as_dict(),
        "project": {"id": log.project_id, "key": project_key} if log.project_id is not None else None,
        "resource": {"type": log.resource_type, "id": log.resource_id} if log.resource_type else None,
        "permission": log.permission,
        "agent_session": {"id": log.agent_session_id} if log.agent_session_id is not None else None,
        "request_id": log.request_id,
        "ip_address": log.ip_address,
        "user_agent": log.user_agent,
        "details": project_details(log.details, profile),
    }


def _start(request: ExportRequest) -> tuple[Cursor | None, datetime | None]:
    if request.after and request.since is not None:
        raise ValidationError("Give either after or since, not both", field="since")
    if request.after:
        return Cursor.decode(request.after), None
    if request.since is not None and request.since.tzinfo is None:
        raise ValidationError("since needs a time zone (for example 2026-12-01T00:00:00Z)", field="since")
    return None, request.since


#: The newest ``created_at`` a page may serve, on the database's clock (the one ``created_at`` uses):
#: the lag before now, and no later than the start of the oldest other open transaction that wrote.
_HORIZON = text(
    "SELECT least(statement_timestamp() - make_interval(secs => :lag),"
    " (SELECT min(xact_start) FROM pg_stat_activity"
    " WHERE datname = current_database() AND backend_xid IS NOT NULL AND pid <> pg_backend_pid()))"
)


async def _horizon(session: AsyncSession) -> datetime:
    """The newest ``created_at`` a page may serve.

    ``created_at`` is the start of the transaction that wrote the row, so a row of a transaction
    still open could later appear behind a cursor already handed out. No row is served from after
    the start of the oldest open writing transaction: a long one holds the feed back until it ends,
    and nothing is skipped. ``least`` ignores the NULL when no other transaction writes.
    """
    horizon = await session.scalar(_HORIZON, {"lag": get_settings().audit_export_lag_seconds})
    if not isinstance(horizon, datetime):  # pragma: no cover - statement_timestamp() is never NULL
        raise TypeError("no export horizon")
    return horizon


async def read_page(session: AsyncSession, request: ExportRequest) -> ExportPage:
    """One page of the feed, oldest first, after the cursor (or from *since*, or from the oldest row kept)."""
    if not 1 <= request.limit <= MAX_LIMIT:
        raise ValidationError(f"limit must be between 1 and {MAX_LIMIT}", field="limit")
    cursor, since = _start(request)
    horizon = await _horizon(session)
    stmt = select(SecurityAuditLog).where(SecurityAuditLog.created_at < horizon)
    if cursor is not None:
        stmt = stmt.where(
            # The plain bound lets the planner skip the months before the cursor; the tuple orders within it.
            SecurityAuditLog.created_at >= cursor.created_at,
            tuple_(SecurityAuditLog.created_at, SecurityAuditLog.id) > tuple_(cursor.created_at, cursor.id),
        )
    elif since is not None:
        stmt = stmt.where(SecurityAuditLog.created_at >= since)
    stmt = stmt.order_by(SecurityAuditLog.created_at, SecurityAuditLog.id).limit(request.limit)
    logs = list((await session.execute(stmt)).scalars().all())

    actors = await resolve_actors(session, logs)
    _, keys = await SecurityAuditService.names_for(session, logs)
    lines = [
        json.dumps(
            envelope(log, actor, keys.get(log.project_id) if log.project_id is not None else None, request.profile),
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
        for log, actor in zip(logs, actors, strict=True)
    ]
    last = Cursor(logs[-1].created_at, logs[-1].id).encode() if logs else request.after
    trailer = {
        "next_cursor": last,
        "count": len(logs),
        "feed_version": FEED_VERSION,
        "lag_seconds": get_settings().audit_export_lag_seconds,
    }
    lines.append(json.dumps(trailer, separators=(",", ":")))
    return ExportPage(lines=lines, count=len(logs), next_cursor=last, kinds=[log.event_type for log in logs])


async def export(
    session: AsyncSession, request: ExportRequest, *, user_id: int, http_request: Request | None = None
) -> ExportPage:
    """:func:`read_page`, and its ``audit_export_read`` row when the page served other events.

    The row goes to the request's audit buffer (written after the response), else straight in.
    """
    page = await read_page(session, request)
    if page.needs_trail:
        details: dict[str, Any] = {
            "count": page.count,
            "next_cursor": page.next_cursor,
            "profile": request.profile.value,
        }
        if request.after:
            details["after"] = request.after
        elif request.since is not None:
            details["since"] = _iso(request.since)
        await SecurityAuditService().log_event(
            session, AuditEvent.AUDIT_EXPORT_READ, user_id=user_id, details=details, request=http_request
        )
    return page
