"""HTTP mail source: ``POST /api/v1/mail/inbound/{source_token}/`` with one raw message (``message/rfc822``).

For an operator's own MTA (a Postfix pipe that runs ``curl``). The URL token
names the source and ``Authorization: Bearer <secret>`` proves the caller.
Optional headers: ``X-Specivo-Envelope-From`` and ``X-Specivo-Envelope-To``
(repeatable, or comma-separated) with what the MTA knows of the envelope. In
order:

1. A ``Content-Type`` other than ``message/rfc822`` or
   ``application/octet-stream`` is 415.
2. Requests per minute per client address over
   ``MAIL_IN_HTTP_RATE_LIMIT_PER_MINUTE`` are 429.
3. Incoming mail off, an unknown or inactive source: 404. No or a wrong
   secret: 401. Audited as ``mail_in_source_rejected``, at most once a minute
   per address (``specivo.services.inbound_mail.sources.http``). The body is
   not read before the caller is known, and the database connection is given
   back before it is.
4. The body: 408 when it has not all arrived within
   ``MAIL_IN_HTTP_READ_SECONDS``, 400 when it is empty. A message over
   ``MAIL_IN_MAX_MESSAGE_MB`` (its ``Content-Length``, or what arrived) is 413:
   only its header block is read (with a ``Content-Length`` over the cap, at
   most the header block; else never more than one chunk past the cap) and it
   is recorded in the message log as ``rejected / too_large``, metadata only,
   through the delivery checks below (a refusal there still answers 413).
5. The delivery checks (``specivo.services.inbound_mail.sources.delivery``):
   a secret rotated, or the source switched off, while the body was read is
   401 or 404 as above; the storage quota reached is 503 with
   ``Retry-After``; the source's hourly budget spent is 429 with
   ``Retry-After``.
6. ``accept()``: 202 ``{"status": "accepted"}``, or 200
   ``{"status": "duplicate"}`` for a message already received. A 503 when
   storing failed, so the MTA keeps the mail and retries.

The answer never depends on what the mail says. A 4xx is the caller's own
mistake (a retry would fail the same way, except 408 and 429); a 5xx asks for
a retry. Served with and without the trailing slash (the bare form hidden from
OpenAPI). No secret or mail content is ever logged, and a logged URL keeps
only the token's first 8 characters (``specivo.core.logging``).
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass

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
from specivo.services.inbound_mail.parsing import HEADER_BLOCK_MAX, header_prefix
from specivo.services.inbound_mail.sources import http as http_source
from specivo.services.inbound_mail.sources.delivery import (
    DeliveryRefusedError,
    SourceBudgetError,
    SourceCredentialChangedError,
    deliver,
)
from specivo.services.security_audit_service import SecurityAuditService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/mail/inbound", tags=["mail"])

_DIGITS = re.compile(r"[0-9]{1,15}")
_RETRY_AFTER_SECONDS = 60
_CONTENT_TYPES = frozenset({"message/rfc822", "application/octet-stream"})

_NOT_FOUND = (404, "not_found", "Not found")
_UNAUTHORIZED = (401, "invalid_credentials", "Missing or wrong source secret")
#: How each refusal of :func:`http_source.authenticate` (and a secret changed meanwhile) is answered.
_REFUSALS: dict[str, tuple[int, str, str]] = {
    "disabled": _NOT_FOUND,
    "unknown_source": _NOT_FOUND,
    "inactive_source": _NOT_FOUND,
    "missing_secret": _UNAUTHORIZED,
    "invalid_secret": _UNAUTHORIZED,
    "secret_unreadable": _UNAUTHORIZED,
    "secret_changed": _UNAUTHORIZED,
}


def _too_large() -> AppError:
    return AppError(code="payload_too_large", message="Payload too large", status_code=413)


def _error(status: int, code: str, message: str, retry_after: int | None = None) -> JSONResponse:
    error = {"code": code, "message": message, "field": None, "details": None}
    headers = {"Retry-After": str(retry_after)} if retry_after is not None else None
    return JSONResponse({"errors": [error]}, status_code=status, headers=headers)


def _check_headers(request: Request) -> int | None:
    """The declared ``Content-Length`` (400 when it is not a number); 415 for another content type."""
    declared = request.headers.get("content-length")
    if declared is not None and not _DIGITS.fullmatch(declared):
        raise AppError(code="bad_request", message="Invalid Content-Length", status_code=400)
    content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if content_type not in _CONTENT_TYPES:
        raise AppError(
            code="unsupported_media_type",
            message="Send the raw message as message/rfc822",
            status_code=415,
        )
    return int(declared) if declared is not None else None


@dataclass(frozen=True, slots=True)
class _Body:
    """What was read: the whole message, or, for one over the cap, its start and the size it has at least."""

    raw: bytes
    too_large_size: int | None = None


async def _read_body(request: Request, limit: int, declared: int | None) -> _Body:
    """The body, in one buffer; for a message over *limit* only its start (at most the header block when declared)."""
    if declared is not None and declared > limit:
        return await _read_start(request, declared)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            return _Body(bytes(body), too_large_size=len(body) + len(chunk))
        body += chunk
    return _Body(bytes(body))


async def _read_start(request: Request, declared: int) -> _Body:
    """The first bytes of a message declared over the cap: enough for its header block, no more."""
    wanted = HEADER_BLOCK_MAX + 4
    body = bytearray()
    async for chunk in request.stream():
        body += chunk[: wanted - len(body)]
        if len(body) >= wanted:
            break
    return _Body(bytes(body), too_large_size=declared)


def _refused(exc: DeliveryRefusedError) -> JSONResponse:
    if isinstance(exc, SourceBudgetError):
        return _error(429, "rate_limit_exceeded", "This source delivered too many messages", exc.retry_after)
    if exc.temporary:
        return _error(503, "unavailable", "Cannot take the message now; try again later", _RETRY_AFTER_SECONDS)
    return _error(*_REFUSALS.get(exc.reason, _NOT_FOUND))


@router.post("/{source_token}", status_code=202, response_model=InboundDeliveryOut, include_in_schema=False)
@router.post(
    "/{source_token}/",
    status_code=202,
    response_model=InboundDeliveryOut,
    summary="Deliver one raw message to an HTTP mail source",
    responses={
        200: {"description": "A message already received (duplicate)", "model": InboundDeliveryOut},
        400: {"description": "An empty body or an invalid Content-Length"},
        401: {"description": "Missing or wrong source secret, or a secret rotated while the message was sent"},
        404: {"description": "Incoming mail off, or an unknown or inactive source"},
        408: {"description": "The message did not arrive within MAIL_IN_HTTP_READ_SECONDS"},
        413: {"description": "Message larger than MAIL_IN_MAX_MESSAGE_MB"},
        415: {"description": "Not message/rfc822 (or application/octet-stream)"},
        429: {"description": "Too many requests from this address, or the source's hourly budget is spent"},
        503: {"description": "Cannot store the message now (storage quota, storage or database error); retry"},
    },
)
async def receive_message(source_token: str, request: Request, response: Response, db: DbSession) -> JSONResponse:
    """Store one raw message for processing (see the module docstring)."""
    settings = get_settings()
    limit = max_message_bytes()
    declared = _check_headers(request)
    subject = rate_limit_subject(get_client_ip(request) or "unknown")
    await enforce_rate_limit(
        request, response, "mail_in_http", settings.mail_in_http_rate_limit_per_minute, 60, identifier=subject
    )
    request_info = SecurityAuditService.request_info(request)
    try:
        source = await http_source.authenticate(db, source_token, request.headers.get("authorization"), request_info)
    except http_source.SourceRefusedError as exc:
        return _error(*_REFUSALS[exc.reason])
    source_id = source.id
    # The secret as it was checked: deliver() refuses when it changed while the body was read.
    checked_secret = source.secret
    # Give the connection back while the client sends up to the size cap.
    await db.commit()
    try:
        async with asyncio.timeout(settings.mail_in_http_read_seconds):
            body = await _read_body(request, limit, declared)
    except TimeoutError:
        logger.info("Mail source %d: the message did not arrive in time", source_id)
        return _error(408, "request_timeout", "The message took too long to arrive")
    if body.too_large_size is not None:
        size = max(body.too_large_size, limit + 1)
        await _deliver(db, request, header_prefix(body.raw), source_id, checked_secret, request_info, size=size)
        raise _too_large()
    if not body.raw:
        return _error(400, "empty_body", "The request has no message")
    return await _deliver(db, request, body.raw, source_id, checked_secret, request_info)


async def _deliver(
    db: DbSession,
    request: Request,
    raw: bytes,
    source_id: int,
    checked_secret: str | None,
    request_info: dict[str, str | None],
    *,
    size: int | None = None,
) -> JSONResponse:
    """Run the delivery checks and store *raw* (the header block of a message of *size*); the answer for each."""
    envelope_from, envelope_to = http_source.envelope(
        request.headers.get(http_source.ENVELOPE_FROM_HEADER), request.headers.getlist(http_source.ENVELOPE_TO_HEADER)
    )
    try:
        accepted = await deliver(
            db,
            raw,
            source_id=source_id,
            envelope_from=envelope_from,
            envelope_to=envelope_to,
            expected_secret=checked_secret,
            size=size,
        )
    except SourceCredentialChangedError as exc:
        await db.rollback()
        await http_source.reject(db, exc.reason, source_id, request_info)
        return _refused(exc)
    except DeliveryRefusedError as exc:
        await db.rollback()
        logger.info("Mail source %d delivery refused: %s", source_id, exc.reason)
        return _refused(exc)
    except InactiveSourceError:
        await db.rollback()
        return _error(*_NOT_FOUND)
    except (OSError, SQLAlchemyError) as exc:
        await db.rollback()
        errno = f" (errno {exc.errno})" if isinstance(exc, OSError) and exc.errno else ""
        logger.error("Mail source %d: the message could not be stored: %s%s", source_id, describe_error(exc), errno)
        return _error(503, "storage_failed", "The message could not be stored; try again later", _RETRY_AFTER_SECONDS)
    if accepted.duplicate:
        return JSONResponse(InboundDeliveryOut(status="duplicate").model_dump(), status_code=200)
    return JSONResponse(InboundDeliveryOut(status="accepted").model_dump(), status_code=202)
