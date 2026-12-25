"""HTTP mail source: ``POST /api/v1/mail/inbound/{source_token}/`` with one raw message (``message/rfc822``).

For an operator's own MTA (a Postfix pipe that runs ``curl``) or a provider's
"forward to URL" feature. The URL token names the source and
``Authorization: Bearer <secret>`` proves the caller. Optional headers:
``X-Specivo-Envelope-From`` and ``X-Specivo-Envelope-To`` (repeatable, or
comma-separated) with what the MTA knows of the envelope. In order:

1. A ``Content-Length`` over ``MAIL_IN_MAX_MESSAGE_MB`` is 413.
2. Requests per minute per client address over
   ``MAIL_IN_HTTP_RATE_LIMIT_PER_MINUTE`` are 429.
3. Incoming mail off, an unknown or inactive source: 404. No or a wrong
   secret: 401. Audited as ``mail_in_source_rejected``, at most once a minute
   per address (``specivo.services.inbound_mail.sources.http``). The body is
   not read before the caller is known, and the database connection is given
   back before it is.
4. A body over the size cap while reading is 413 (read up to one byte past
   the cap, never more).
5. The delivery checks (``specivo.services.inbound_mail.sources.delivery``):
   the source's hourly budget spent is 429 with ``Retry-After``; the storage
   quota reached is 503 with ``Retry-After``.
6. ``accept()``: 202 ``{"status": "accepted"}``, or 200
   ``{"status": "duplicate"}`` for a message already received. A 503 when
   storing failed, so the MTA keeps the mail and retries.

The answer never depends on the mail's content. A 4xx is the caller's own
mistake (a retry would fail the same way, except 429); a 5xx asks for a
retry. Served with and without the trailing slash (the bare form hidden from
OpenAPI). No token, secret or mail content is ever logged.
"""

from __future__ import annotations

import logging
import re

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from specivo.core.client_ip import get_client_ip, rate_limit_subject
from specivo.core.config import get_settings
from specivo.core.database import DbSession
from specivo.core.error_text import describe_error
from specivo.core.exceptions import AppError
from specivo.core.rate_limit import enforce_rate_limit
from specivo.schemas.inbound_mail import InboundDeliveryOut
from specivo.services.inbound_mail.intake import InactiveSourceError, max_message_bytes
from specivo.services.inbound_mail.sources import http as http_source
from specivo.services.inbound_mail.sources.delivery import (
    DeliveryRefusedError,
    SourceBudgetError,
    deliver,
)
from specivo.services.security_audit_service import SecurityAuditService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/mail/inbound", tags=["mail"])

_DIGITS = re.compile(r"[0-9]{1,15}")
_RETRY_AFTER_SECONDS = 60


def _too_large() -> AppError:
    return AppError(code="payload_too_large", message="Payload too large", status_code=413)


def _error(status: int, code: str, message: str, retry_after: int | None = None) -> JSONResponse:
    error = {"code": code, "message": message, "field": None, "details": None}
    headers = {"Retry-After": str(retry_after)} if retry_after is not None else None
    return JSONResponse({"errors": [error]}, status_code=status, headers=headers)


def _check_declared_size(request: Request, limit: int) -> None:
    declared = request.headers.get("content-length")
    if declared is None:
        return
    if not _DIGITS.fullmatch(declared):
        raise AppError(code="bad_request", message="Invalid Content-Length", status_code=400)
    if int(declared) > limit:
        raise _too_large()


async def _read_body(request: Request, limit: int) -> bytes:
    """The body, read up to one byte past *limit*: 413 as soon as it is over."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise _too_large()
        chunks.append(chunk)
    return b"".join(chunks)


def _refused(exc: DeliveryRefusedError) -> JSONResponse:
    if isinstance(exc, SourceBudgetError):
        return _error(429, "rate_limit_exceeded", "This source delivered too many messages", exc.retry_after)
    if exc.temporary:
        return _error(503, "unavailable", "Cannot take the message now; try again later", _RETRY_AFTER_SECONDS)
    return _error(404, "not_found", "Not found")


@router.post("/{source_token}", status_code=202, response_model=InboundDeliveryOut, include_in_schema=False)
@router.post(
    "/{source_token}/",
    status_code=202,
    response_model=InboundDeliveryOut,
    summary="Deliver one raw message to an HTTP mail source",
    responses={
        200: {"description": "A message already received (duplicate)", "model": InboundDeliveryOut},
        401: {"description": "Missing or wrong source secret"},
        404: {"description": "Incoming mail off, or an unknown or inactive source"},
        413: {"description": "Message larger than MAIL_IN_MAX_MESSAGE_MB"},
        429: {"description": "Too many requests from this address, or the source's hourly budget is spent"},
        503: {"description": "Cannot store the message now (storage quota, storage or database error); retry"},
    },
)
async def receive_message(source_token: str, request: Request, response: Response, db: DbSession) -> JSONResponse:
    """Store one raw message for processing (see the module docstring)."""
    settings = get_settings()
    limit = max_message_bytes()
    _check_declared_size(request, limit)
    subject = rate_limit_subject(get_client_ip(request) or "unknown")
    await enforce_rate_limit(
        request, response, "mail_in_http", settings.mail_in_http_rate_limit_per_minute, 60, identifier=subject
    )
    request_info = SecurityAuditService.request_info(request)
    try:
        source = await http_source.authenticate(db, source_token, request.headers.get("authorization"), request_info)
    except http_source.SourceRefusedError as exc:
        return _error(exc.refusal.status, exc.refusal.code, exc.refusal.message)
    source_id = source.id  # read before a rollback expires the row
    # Give the connection back while a slow client sends up to the size cap.
    await db.commit()
    raw = await _read_body(request, limit)
    envelope_from, envelope_to = http_source.envelope(
        request.headers.get(http_source.ENVELOPE_FROM_HEADER), request.headers.getlist(http_source.ENVELOPE_TO_HEADER)
    )
    try:
        accepted = await deliver(db, raw, source=source, envelope_from=envelope_from, envelope_to=envelope_to)
    except DeliveryRefusedError as exc:
        logger.info("Mail source %d delivery refused: %s", source_id, exc.reason)
        return _refused(exc)
    except InactiveSourceError:
        return _error(404, "not_found", "Not found")
    except (OSError, SQLAlchemyError) as exc:
        await db.rollback()
        errno = f" (errno {exc.errno})" if isinstance(exc, OSError) and exc.errno else ""
        logger.error("Mail source %d: the message could not be stored: %s%s", source_id, describe_error(exc), errno)
        return _error(503, "storage_failed", "The message could not be stored; try again later", _RETRY_AFTER_SECONDS)
    if accepted.duplicate:
        return JSONResponse(InboundDeliveryOut(status="duplicate").model_dump(), status_code=200)
    return JSONResponse(InboundDeliveryOut(status="accepted").model_dump(), status_code=202)
