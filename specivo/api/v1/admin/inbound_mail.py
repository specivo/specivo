"""Admin API: the incoming mail settings and the message log.

- ``GET  /admin/inbound-mail/settings/``: the ``mail_in.*`` settings, the
  example reply address and the warnings.
- ``PUT  /admin/inbound-mail/settings/``: save them (422 with a field error
  for each refusal); audited as ``mail_in_settings_changed``.
- ``GET  /admin/inbound-mail/messages/``: the log, newest first, filtered by
  ``status``, ``reason``, ``source_id``, ``since``, ``until`` (days, UTC), with a
  ``cursor``.
- ``GET  /admin/inbound-mail/messages/{message_id}/``: one message (a reply
  token in a recipient address shows as ``***``).
- ``GET  /admin/inbound-mail/messages/{message_id}/raw/``: the raw message
  while it is kept (``inbound_message_raw_read``); 404 once purged.
- ``POST /admin/inbound-mail/messages/{message_id}/reprocess/``: process a
  ``failed`` message again (``inbound_message_reprocessed``); 422 for any other.

Global administrators only. Saving the settings, "Process again" and the raw
download need a signed-in browser session (they turn a way of acting as users
on, put mail through it again, or hand out reply tokens); reading the log
works with an admin API key. The logic is in
``specivo.services.inbound_mail.settings_admin`` and ``.message_log``, shared
with the pages.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, Response

from specivo.api.v1.admin import require_admin_api, require_admin_session_api
from specivo.core.database import DbSession
from specivo.core.exceptions import AppError
from specivo.models.user import User
from specivo.schemas.inbound_mail_admin import (
    InboundMessageDetailOut,
    InboundMessageOut,
    InboundMessagePageOut,
    MailInSettingsIn,
    MailInSettingsOut,
)
from specivo.services.inbound_mail import message_log, settings_admin
from specivo.services.inbound_mail.settings import MailInSettings, load_mail_in_settings

router = APIRouter(prefix="/admin/inbound-mail", tags=["admin"])

_FORBIDDEN: dict[int | str, dict[str, Any]] = {
    403: {"description": "Not a global administrator, or an API key where a signed-in session is needed"}
}
_NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"description": "No such message, or its raw file is gone"}}
#: ``details`` keys that are bookkeeping, not notes for a reader.
_INTERNAL_DETAILS = frozenset({"reply_dedupe_key"})


def settings_out(values: MailInSettings, warnings: list[str]) -> MailInSettingsOut:
    """The answer for *values* (shared with the settings page)."""
    from specivo.core.config import get_settings

    example = settings_admin.example_address(values.reply_address_template)
    return MailInSettingsOut(
        enabled=values.enabled,
        reply_enabled=values.reply_enabled,
        reply_address_template=values.reply_address_template,
        reply_project_default=values.reply_project_default,
        reply_token_ttl_days=values.reply_token_ttl_days,
        from_match=values.from_match,
        auth_results=values.auth_results,
        authserv_ids=list(values.authserv_ids),
        rejection_notices=values.rejection_notices,
        reply_key_generation=values.reply_key_generation,
        reply_key_previous_until=values.reply_key_previous_until,
        example_address=example,
        example_length=len(example) if example else None,
        warnings=warnings,
        log_retention_days=get_settings().mail_in_log_retention_days,
    )


def change_of(body: MailInSettingsIn) -> settings_admin.SettingsChange:
    """The service's view of a request body."""
    return settings_admin.SettingsChange(
        enabled=body.enabled,
        reply_enabled=body.reply_enabled,
        reply_address_template=body.reply_address_template,
        reply_project_default=body.reply_project_default,
        reply_token_ttl_days=body.reply_token_ttl_days,
        from_match=body.from_match,
        auth_results=body.auth_results,
        authserv_ids=tuple(body.authserv_ids),
        rejection_notices=body.rejection_notices,
        reply_key_generation=body.reply_key_generation,
        reply_key_previous_until=body.reply_key_previous_until,
        confirm_generation_jump=body.confirm_generation_jump,
        confirm_previous_key_grace=body.confirm_previous_key_grace,
    )


@router.get("/settings/", response_model=MailInSettingsOut, summary="Incoming mail settings", responses=_FORBIDDEN)
async def read_mail_in_settings(
    admin: Annotated[User, Depends(require_admin_api)],
    db: DbSession,
) -> MailInSettingsOut:
    """The settings in force, the example reply address and the warnings."""
    values = await load_mail_in_settings(db)
    return settings_out(values, settings_admin.warnings_for(values))


@router.put(
    "/settings/",
    response_model=MailInSettingsOut,
    summary="Save the incoming mail settings (signed-in session)",
    responses={**_FORBIDDEN, 422: {"description": "A value refused; the error names its field"}},
)
async def save_mail_in_settings(
    body: MailInSettingsIn,
    request: Request,
    admin: Annotated[User, Depends(require_admin_session_api)],
    db: DbSession,
) -> MailInSettingsOut:
    """Save every setting at once; the next message reads them."""
    result = await settings_admin.save(db, change_of(body), actor=admin, request=request)
    if result.errors:
        field, message = next(iter(sorted(result.errors.items())))
        raise AppError(
            code="validation_error",
            message=message,
            status_code=422,
            field=field,
            details={"errors": result.errors},
        )
    return settings_out(await load_mail_in_settings(db), result.warnings)


def message_out(row: message_log.LogRow) -> InboundMessageOut:
    """One log line (shared with the pages)."""
    message = row.message
    return InboundMessageOut(
        id=message.id,
        received_at=message.received_at,
        source_id=message.source_id,
        source_name=row.source_name,
        from_address=message.from_address,
        from_name=message.from_name,
        subject=message.subject,
        classification=message.classification,
        status=message.status,
        reason=message.reason,
        handler=message.handler,
        sender_user_id=message.sender_user_id,
        sender_name=row.sender_name,
        issue_id=message.issue_id,
        issue_key=row.issue_key,
        journal_id=message.journal_id,
        raw_size=message.raw_size,
        raw_kept=message.raw_path is not None,
        can_reprocess=message_log.can_reprocess(message),
    )


def message_detail_out(row: message_log.LogRow, reply_template: str) -> InboundMessageDetailOut:
    """A message with everything the log holds, reply tokens redacted (shared with the pages)."""
    message = row.message
    details = {key: value for key, value in (message.details or {}).items() if key not in _INTERNAL_DETAILS}
    return InboundMessageDetailOut(
        **message_out(row).model_dump(),
        message_id=message.message_id,
        envelope_from=message.envelope_from,
        envelope_to=[settings_admin.redact_address(item, reply_template) for item in message.envelope_to or []],
        auth_results=message.auth_results,
        trust_level=message.trust_level,
        project_id=message.project_id,
        attempts=message.attempts,
        next_attempt_at=message.next_attempt_at,
        processed_at=message.processed_at,
        error=settings_admin.redact_text(message.error),
        details=details,
    )


@router.get(
    "/messages/",
    response_model=InboundMessagePageOut,
    summary="The incoming message log",
    responses={**_FORBIDDEN, 422: {"description": "An invalid filter or cursor"}},
)
async def list_inbound_messages(
    admin: Annotated[User, Depends(require_admin_api)],
    db: DbSession,
    status: Annotated[str | None, Query(max_length=20)] = None,
    reason: Annotated[str | None, Query(max_length=40)] = None,
    source_id: Annotated[int | None, Query(ge=1)] = None,
    since: date | None = None,
    until: date | None = None,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=message_log.PAGE_SIZE_MAX)] = message_log.PAGE_SIZE,
) -> InboundMessagePageOut:
    """Newest first; follow ``next_cursor`` for the next page."""
    wanted = message_log.LogFilter(status=status, reason=reason, source_id=source_id, since=since, until=until)
    page = await message_log.list_messages(db, wanted, cursor=cursor, limit=limit)
    return InboundMessagePageOut(items=[message_out(row) for row in page.rows], next_cursor=page.next_cursor)


@router.get(
    "/messages/{message_id}/",
    response_model=InboundMessageDetailOut,
    summary="One incoming message",
    responses={**_FORBIDDEN, **_NOT_FOUND},
)
async def read_inbound_message(
    message_id: int,
    admin: Annotated[User, Depends(require_admin_api)],
    db: DbSession,
) -> InboundMessageDetailOut:
    """Everything the log holds about the message; a reply token in a recipient shows as ``***``."""
    row = await message_log.get_message(db, message_id)
    return message_detail_out(row, (await load_mail_in_settings(db)).reply_address_template)


def raw_response(raw: bytes, name: str) -> Response:
    """The raw message as a download, never rendered by the browser."""
    return Response(
        content=raw,
        media_type="message/rfc822",
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
        },
    )


@router.get(
    "/messages/{message_id}/raw/",
    summary="Download an incoming message as received (signed-in session)",
    response_class=Response,
    responses={**_FORBIDDEN, **_NOT_FOUND, 200: {"content": {"message/rfc822": {}}}},
)
async def download_inbound_message(
    message_id: int,
    request: Request,
    admin: Annotated[User, Depends(require_admin_session_api)],
    db: DbSession,
) -> Response:
    """The raw message while it is kept; the download is audited. Not with an API key: it holds reply tokens."""
    row = await message_log.get_message(db, message_id)
    raw = await message_log.open_raw(db, row.message, actor=admin, request=request)
    await db.commit()
    return raw_response(raw, f"inbound-message-{message_id}.eml")


@router.post(
    "/messages/{message_id}/reprocess/",
    response_model=InboundMessageDetailOut,
    summary="Process a failed incoming message again (signed-in session)",
    responses={**_FORBIDDEN, **_NOT_FOUND, 422: {"description": "Not a failed message, or its raw file is gone"}},
)
async def reprocess_inbound_message(
    message_id: int,
    request: Request,
    admin: Annotated[User, Depends(require_admin_session_api)],
    db: DbSession,
) -> InboundMessageDetailOut:
    """Back to ``received`` with its attempts reset, and queued; only for a ``failed`` message."""
    row = await message_log.get_message(db, message_id)
    await message_log.reprocess(db, row.message, actor=admin, request=request)
    await db.commit()
    row = await message_log.get_message(db, message_id)
    return message_detail_out(row, (await load_mail_in_settings(db)).reply_address_template)
