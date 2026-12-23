"""The speech service's webhook receiver: verify a delivery, drop repeats, hand it off.

``POST /api/v1/integrations/speech/webhook/`` carries no session and no API
key; the proof is the Standard Webhooks signature the service puts on each
request (SPECIVOVOICE ``docs/integrators/webhooks.md``):

- ``webhook-signature`` holds one or more ``v1,<base64>`` entries (two for a
  day after the service rotated the secret), each the HMAC-SHA256 of
  ``"{webhook-id}.{webhook-timestamp}.{raw body}"`` under the secret Specivo
  stored when it registered the endpoint (``whsec_`` prefix, base64);
- ``webhook-timestamp`` (Unix seconds, signed with the body) must lie within
  :data:`TOLERANCE_SECONDS` of the server clock, so a captured delivery cannot
  be replayed later;
- ``webhook-id`` names the event: a repeat within :data:`SEEN_TTL_SECONDS` is
  answered 204 and handed off no more (the service retries for about 21 hours).

The checks run on the raw bytes before anything is parsed, in this order:
connection and secret, headers, signature, time window, body, repeat. A refusal
is audited as ``speech_webhook_rejected`` with its reason only, throttled per
client address (anyone can send these), and returned as a 4xx the service will
retry. A verified event is handed off (:mod:`.handoff`) and answered 204 at
once. When Valkey or the broker cannot be asked, the answer is 503 and nothing
is remembered, so the service's retry goes through: never an event dropped
because the check of repeats was down.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import secret_box
from specivo.core.error_text import describe_error
from specivo.core.redis import REDIS_ERRORS, get_redis
from specivo.core.utils import utcnow
from specivo.models.speech_connection import SPEECH_CONNECTION_ID, SpeechConnection
from specivo.services import audit_throttle
from specivo.services.security_audit_service import AuditEvent
from specivo.services.speech import handoff
from specivo.services.speech.connection import get_connection, read_webhook_secret

logger = logging.getLogger(__name__)

TOLERANCE_SECONDS = 300
SEEN_PREFIX = "speech:webhook-seen:"
SEEN_TTL_SECONDS = 24 * 3600
#: How often the connection row's "last received" / "last rejected" times are written at most.
NOTE_INTERVAL = timedelta(seconds=60)
_SECRET_PREFIX = "whsec_"  # noqa: S105 - the prefix of every secret, not a secret
_MAX_SIGNATURES = 8
_WEBHOOK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


@dataclass(frozen=True, slots=True)
class Rejection:
    """Why a delivery was refused (``reason``, audited) and what the sender is told (``status``, ``code``)."""

    reason: str
    status: int
    code: str
    message: str


REJECTIONS: dict[str, Rejection] = {
    rejection.reason: rejection
    for rejection in (
        Rejection("not_configured", 404, "not_found", "Not found"),
        Rejection("secret_unreadable", 401, "invalid_signature", "Invalid signature"),
        Rejection("missing_headers", 401, "invalid_signature", "Missing webhook headers"),
        Rejection("invalid_signature", 401, "invalid_signature", "Invalid signature"),
        Rejection("stale", 401, "stale", "The webhook timestamp is outside the allowed window"),
        Rejection("invalid_payload", 400, "invalid_payload", "The body is not a webhook event"),
    )
}


class WebhookRejectedError(Exception):
    """A delivery failed a check; ``reason`` is a key of :data:`REJECTIONS`."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ReceiverUnavailableError(Exception):
    """Valkey or the broker could not be asked: answer 503 so the service retries."""


@dataclass(frozen=True, slots=True)
class WebhookResult:
    """What the route answers: 204 with ``outcome``, or ``rejection`` / ``unavailable``."""

    status: int
    outcome: handoff.Outcome | None = None
    rejection: Rejection | None = None


#: Unix seconds in ASCII digits (``str.isdigit`` also takes superscripts, which ``int`` refuses).
_TIMESTAMP_RE = re.compile(r"[0-9]{1,12}")


def decode_secret(secret: str) -> bytes:
    """The HMAC key of a ``whsec_<base64>`` secret; ``ValueError`` for anything else."""
    raw = secret.removeprefix(_SECRET_PREFIX)
    try:
        key = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("not a webhook secret") from exc
    if not key:
        raise ValueError("not a webhook secret")
    return key


def signature(secret: str, webhook_id: str, timestamp: int, body: bytes) -> str:
    """``v1,<base64 HMAC-SHA256>`` of a delivery: what the service sends and :func:`verify` expects."""
    signed = f"{webhook_id}.{timestamp}.".encode() + body
    digest = hmac.new(decode_secret(secret), signed, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode("ascii")


def verify(secret: str, headers: Mapping[str, str], body: bytes, now: float) -> str:
    """Check a delivery's headers and signature; its ``webhook-id``, or :class:`WebhookRejectedError`."""
    webhook_id = headers.get("webhook-id") or ""
    raw_timestamp = headers.get("webhook-timestamp") or ""
    offered = headers.get("webhook-signature") or ""
    if not (webhook_id and raw_timestamp and offered):
        raise WebhookRejectedError("missing_headers")
    if not _WEBHOOK_ID_RE.fullmatch(webhook_id) or not _TIMESTAMP_RE.fullmatch(raw_timestamp):
        raise WebhookRejectedError("invalid_signature")
    timestamp = int(raw_timestamp)
    expected = signature(secret, webhook_id, timestamp, body)
    entries = offered.split(" ")[:_MAX_SIGNATURES]
    if not any(hmac.compare_digest(expected.encode(), entry.strip().encode()) for entry in entries):
        raise WebhookRejectedError("invalid_signature")
    if abs(now - timestamp) > TOLERANCE_SECONDS:
        raise WebhookRejectedError("stale")
    return webhook_id


def parse_event(webhook_id: str, body: bytes) -> handoff.HandOff:
    """The verified body as a hand-off; :class:`WebhookRejectedError` (``invalid_payload``) for another shape."""
    try:
        payload: Any = json.loads(body)
    except ValueError, UnicodeDecodeError, RecursionError:
        raise WebhookRejectedError("invalid_payload") from None
    if not isinstance(payload, dict):
        raise WebhookRejectedError("invalid_payload")
    event_type = payload.get("type")
    data = payload.get("data", {})
    body_id = payload.get("id", webhook_id)
    if not isinstance(event_type, str) or not event_type or len(event_type) > 64:
        raise WebhookRejectedError("invalid_payload")
    if not isinstance(data, dict) or body_id != webhook_id:
        raise WebhookRejectedError("invalid_payload")
    return handoff.HandOff(event_type=event_type, event_id=webhook_id, source="webhook", data=data)


async def mark_seen(webhook_id: str) -> bool:
    """Whether *webhook_id* is new (and now remembered); :class:`ReceiverUnavailableError` without Valkey."""
    try:
        redis = await get_redis()
        return bool(await redis.set(f"{SEEN_PREFIX}{webhook_id}", "1", nx=True, ex=SEEN_TTL_SECONDS))
    except REDIS_ERRORS as exc:
        raise ReceiverUnavailableError(f"cannot check repeats ({describe_error(exc)})") from None


async def forget_seen(webhook_id: str) -> None:
    try:
        redis = await get_redis()
        await redis.delete(f"{SEEN_PREFIX}{webhook_id}")
    except REDIS_ERRORS as exc:
        logger.warning("Speech webhook %s: could not forget the delivery: %s", webhook_id, describe_error(exc))


async def _note(session: AsyncSession, column: str) -> None:
    """Set the connection's ``webhook_last_<column>_at`` to now, at most once per :data:`NOTE_INTERVAL`."""
    now = utcnow()
    attribute = getattr(SpeechConnection, f"webhook_last_{column}_at")
    # SKIP LOCKED: while an administrator saves the connection (the row is locked during calls to
    # the service) the note is skipped rather than holding the delivery; ``updated_at`` stays the
    # time of the last change by an administrator.
    unlocked = (
        select(SpeechConnection.id)
        .where(SpeechConnection.id == SPEECH_CONNECTION_ID, or_(attribute.is_(None), attribute < now - NOTE_INTERVAL))
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    await session.execute(
        update(SpeechConnection)
        .where(SpeechConnection.id == unlocked)
        .values({attribute: now, SpeechConnection.updated_at: SpeechConnection.updated_at})
        .execution_options(synchronize_session=False)
    )


class SpeechWebhookService:
    """The receiver's work for one request (see the module docstring)."""

    async def receive(
        self,
        session: AsyncSession,
        headers: Mapping[str, str],
        body: bytes,
        request_info: Mapping[str, str | None],
        *,
        now: float | None = None,
    ) -> WebhookResult:
        try:
            event = await self._verified_event(session, headers, body, now)
        except WebhookRejectedError as exc:
            return await self._reject(session, exc.reason, request_info)
        try:
            outcome = await self._hand_off(event)
        except ReceiverUnavailableError as exc:
            logger.warning("Speech webhook %s not taken now: %s", event.event_id, exc)
            return WebhookResult(status=503)
        await _note(session, "received")
        return WebhookResult(status=204, outcome=outcome)

    async def _verified_event(
        self, session: AsyncSession, headers: Mapping[str, str], body: bytes, now: float | None
    ) -> handoff.HandOff:
        row = await get_connection(session)
        if row is None:
            raise WebhookRejectedError("not_configured")
        try:
            secret = read_webhook_secret(row)
        except secret_box.SecretUnreadableError:
            logger.warning("Speech webhook secret unreadable (SECRET_KEY changed?); register the webhook again")
            raise WebhookRejectedError("secret_unreadable") from None
        if secret is None:
            raise WebhookRejectedError("not_configured")
        try:
            decode_secret(secret)
        except ValueError:
            logger.warning("Speech webhook secret is not a whsec_ secret; register the webhook again")
            raise WebhookRejectedError("secret_unreadable") from None
        webhook_id = verify(secret, headers, body, utcnow().timestamp() if now is None else now)
        return parse_event(webhook_id, body)

    async def _hand_off(self, event: handoff.HandOff) -> handoff.Outcome:
        if not await mark_seen(event.event_id):
            logger.debug("Speech webhook %s seen before; dropped", event.event_id)
            return handoff.Outcome.DUPLICATE
        try:
            return await handoff.hand_off(event)
        except handoff.HandOffError as exc:
            await forget_seen(event.event_id)
            raise ReceiverUnavailableError(str(exc)) from None

    async def _reject(
        self, session: AsyncSession, reason: str, request_info: Mapping[str, str | None]
    ) -> WebhookResult:
        rejection = REJECTIONS[reason]
        logger.info("Speech webhook refused: %s", reason)
        try:
            await audit_throttle.write_per_address(
                session,
                AuditEvent.SPEECH_WEBHOOK_REJECTED,
                reason,
                details={"reason": reason},
                resource_type="speech_connection",
                **request_info,
            )
        except Exception as exc:  # noqa: BLE001 - an audit write never changes the refusal
            logger.warning("Speech webhook rejection audit failed: %s", describe_error(exc))
        if reason != "not_configured":
            await _note(session, "rejected")
        return WebhookResult(status=rejection.status, rejection=rejection)
