"""Speech service webhook receiver: ``POST /api/v1/integrations/speech/webhook/``.

Called server to server by the Specivo Speech service, never with a session
or an API key: the Standard Webhooks signature over the raw body is the proof
(``specivo.services.speech.webhook``). In order:

1. A body over ``SPEECH_WEBHOOK_MAX_BODY_BYTES`` (by ``Content-Length``, then
   while reading) is 413.
2. Requests per minute per client address over
   ``SPEECH_WEBHOOK_RATE_LIMIT_PER_MINUTE`` are 429.
3. No connection, or none with a webhook secret, is 404; missing headers, a
   wrong signature or a timestamp more than five minutes off is 401; a body
   that is not an event is 400. Each refusal is audited as
   ``speech_webhook_rejected`` (throttled per address).
4. A repeated ``webhook-id`` is 204 and handed off no more; a new one is
   handed off and answered 204 at once.
5. When Valkey or the broker cannot be asked: 503, so the service retries.

Served with and without the trailing slash (the bare form hidden from
OpenAPI): the service follows no redirects. Nothing of the body is logged.
"""

from __future__ import annotations

import re

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from specivo.core.client_ip import get_client_ip, rate_limit_subject
from specivo.core.config import get_settings
from specivo.core.database import DbSession
from specivo.core.exceptions import AppError
from specivo.core.rate_limit import enforce_rate_limit
from specivo.services.security_audit_service import SecurityAuditService
from specivo.services.speech.webhook import SpeechWebhookService

router = APIRouter(prefix="/integrations/speech", tags=["integrations"])
_receiver = SpeechWebhookService()

_HEADERS = ("webhook-id", "webhook-timestamp", "webhook-signature")


_DIGITS = re.compile(r"[0-9]{1,15}")


def _too_large() -> AppError:
    return AppError(code="payload_too_large", message="Payload too large", status_code=413)


async def _read_body(request: Request, limit: int) -> bytes:
    declared = request.headers.get("content-length")
    if declared is not None and not _DIGITS.fullmatch(declared):
        raise AppError(code="bad_request", message="Invalid Content-Length", status_code=400)
    if declared is not None and int(declared) > limit:
        raise _too_large()
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise _too_large()
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/webhook", status_code=204, include_in_schema=False)
@router.post(
    "/webhook/",
    status_code=204,
    summary="Receive a Specivo Speech webhook",
    responses={
        400: {"description": "The body is not a webhook event"},
        401: {"description": "Missing headers, wrong signature or a timestamp outside five minutes"},
        404: {"description": "No speech connection with a webhook"},
        413: {"description": "Body too large"},
        429: {"description": "Too many requests from this address"},
        503: {"description": "Cannot take the event now; the service retries"},
    },
)
async def receive_speech_webhook(request: Request, response: Response, db: DbSession) -> Response:
    """Verify one event of the speech service and hand it off (see the module docstring)."""
    settings = get_settings()
    declared = request.headers.get("content-length")
    if declared is not None and _DIGITS.fullmatch(declared) and int(declared) > settings.speech_webhook_max_body_bytes:
        raise _too_large()
    subject = rate_limit_subject(get_client_ip(request) or "unknown")
    await enforce_rate_limit(
        request, response, "speech_webhook", settings.speech_webhook_rate_limit_per_minute, 60, identifier=subject
    )
    body = await _read_body(request, settings.speech_webhook_max_body_bytes)
    headers = {name: request.headers.get(name, "") for name in _HEADERS}
    result = await _receiver.receive(db, headers, body, SecurityAuditService.request_info(request))
    if result.rejection is not None:
        error = {"code": result.rejection.code, "message": result.rejection.message, "field": None, "details": None}
        return JSONResponse({"errors": [error]}, status_code=result.status)
    if result.status == 503:
        error = {"code": "unavailable", "message": "Try again later", "field": None, "details": None}
        return JSONResponse({"errors": [error]}, status_code=503, headers={"Retry-After": "30"})
    return Response(status_code=204)
