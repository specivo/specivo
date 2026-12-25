"""Administration → Incoming mail → Messages: the log of every message received.

- ``GET  /admin/incoming-mail/messages/``: newest first, filtered by
  ``status``, ``reason``, ``source``, ``since`` and ``until`` (days, UTC),
  one page at a time with an "Older" link carrying the cursor. The
  notifications link here with ``?status=failed`` and ``?reason=token_invalid``.
- ``GET  /admin/incoming-mail/messages/{id}/``: one message: its headers,
  class, authentication results and trust, the outcome, skipped attachments,
  the comment it became.
- ``GET  /admin/incoming-mail/messages/{id}/raw/``: the raw message while it
  is kept, as a download (``inbound_message_raw_read``).
- ``POST /admin/incoming-mail/messages/{id}/reprocess/``: "Process again",
  only for a failed message no retry waits for (``inbound_message_reprocessed``).

Every header value is the sender's text: the templates render it escaped, as
text only. Recipient addresses show without their reply token. Global
administrators only; the download and "Process again" need a signed-in
browser session, like the API routes.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.api.v1.admin.inbound_mail import message_detail_out, message_out, raw_response
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError, ValidationError
from specivo.models.user import User
from specivo.services.inbound_mail import message_log
from specivo.services.inbound_mail.settings import load_mail_in_settings
from specivo.services.inbound_mail.sources.admin import MailSourceService
from specivo.web.deps import redirect_to
from specivo.web.inbound_mail_labels import mail_size, reason_label
from specivo.web.pages.admin import require_admin, require_admin_session
from specivo.web.pages.admin_inbound_mail import SECTION, render

router = APIRouter(tags=["web-admin"], include_in_schema=False)

MESSAGES = SECTION + "messages/"
_NOTICES = frozenset({"reprocessed", "gone"})


def _filter_query(wanted: message_log.LogFilter) -> list[tuple[str, str]]:
    pairs = [
        ("status", wanted.status or ""),
        ("reason", wanted.reason or ""),
        ("source", str(wanted.source_id) if wanted.source_id is not None else ""),
        ("since", wanted.since.isoformat() if wanted.since else ""),
        ("until", wanted.until.isoformat() if wanted.until else ""),
    ]
    return [(name, value) for name, value in pairs if value]


@router.get(MESSAGES, response_class=HTMLResponse)
async def messages_page(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
    status: str = Query("", max_length=20),
    reason: str = Query("", max_length=40),
    source: int | None = Query(None, ge=1),
    since: date | None = None,
    until: date | None = None,
    cursor: str = Query("", max_length=200),
) -> Response:
    """The log, newest first; an unknown status shows every message, any reason code is accepted."""
    wanted = message_log.LogFilter(
        status=status if status in message_log.STATUSES else None,
        reason=reason.strip() or None,
        source_id=source,
        since=since,
        until=until,
    )
    problem = ""
    try:
        page = await message_log.list_messages(db, wanted, cursor=cursor or None)
    except ValidationError as exc:
        problem = exc.message
        page = message_log.LogPage(rows=[], next_cursor=None)
    query = _filter_query(wanted)
    reasons = list(message_log.KNOWN_REASONS)
    if wanted.reason and wanted.reason not in reasons:
        reasons.append(wanted.reason)
    context: dict[str, Any] = {
        "messages": [message_out(row) for row in page.rows],
        "wanted": wanted,
        "statuses": message_log.STATUSES,
        "reasons": reasons,
        "reason_label": reason_label,
        "sources": await MailSourceService().list_all(db),
        "problem": problem,
        "paged": bool(cursor),
        "filtered": bool(query),
        "first_url": MESSAGES + ("?" + urlencode(query) if query else ""),
        "older_url": MESSAGES + "?" + urlencode([*query, ("cursor", page.next_cursor)]) if page.next_cursor else "",
    }
    status_code = 422 if problem else 200
    return render(request, "pages/admin/inbound_mail_messages.html", user, "messages", context, status_code)


async def _detail(
    request: Request,
    db: AsyncSession,
    user: User,
    message_id: int,
    *,
    notice: str = "",
    problem: str = "",
    status_code: int = 200,
) -> Response:
    row = await message_log.get_message(db, message_id)
    template = (await load_mail_in_settings(db)).reply_address_template
    message = message_detail_out(row, template)
    details = dict(message.details)
    context = {
        "message": message,
        "skipped": [str(item.get("reason") or "") for item in details.pop("skipped_attachments", []) or []],
        "notes": details,
        "notice": notice if notice in _NOTICES else "",
        "problem": problem,
        "crumb": message.subject or f"#{message.id}",
        "reason_label": reason_label,
        "mail_size": mail_size,
    }
    return render(request, "pages/admin/inbound_mail_message.html", user, "messages", context, status_code)


@router.get(MESSAGES + "{message_id}/", response_class=HTMLResponse)
async def message_page(
    message_id: int,
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
    notice: str = Query("", max_length=20),
) -> Response:
    """Everything the log holds about one message."""
    return await _detail(request, db, user, message_id, notice=notice)


@router.get(MESSAGES + "{message_id}/raw/", response_model=None)
async def message_raw(
    message_id: int,
    request: Request,
    user: Annotated[User, Depends(require_admin_session)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """The raw message as a download while it is kept; the download is audited."""
    row = await message_log.get_message(db, message_id)
    try:
        raw = await message_log.open_raw(db, row.message, actor=user, request=request)
    except message_log.RawGoneError:
        return redirect_to(f"{MESSAGES}{message_id}/?notice=gone", 303)
    await db.commit()
    return raw_response(raw, f"inbound-message-{message_id}.eml")


@router.post(MESSAGES + "{message_id}/reprocess/", response_model=None)
async def message_reprocess(
    message_id: int,
    request: Request,
    user: Annotated[User, Depends(require_admin_session)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Process a failed message again from the start; the page with the reason when it cannot be."""
    row = await message_log.get_message(db, message_id)
    try:
        async with db.begin_nested():
            await message_log.reprocess(db, row.message, actor=user, request=request)
    except AppError as exc:
        return await _detail(request, db, user, message_id, problem=exc.message, status_code=422)
    await db.commit()
    return redirect_to(f"{MESSAGES}{message_id}/?notice=reprocessed", 303)
