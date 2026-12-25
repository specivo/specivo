"""The HTTP mail source: an MTA posts each raw message to ``/api/v1/mail/inbound/{token}/``.

The URL token names the source; ``Authorization: Bearer <secret>`` proves the
caller. The secret is kept with ``secret_box`` (purpose
:data:`SOURCE_SECRET_PURPOSE`) and compared in constant time. The route
(``specivo.api.v1.inbound_mail``) checks the size and the per-address rate
limit first; :func:`authenticate` then refuses, in order:

1. incoming mail switched off (``disabled``), an unknown token or one of
   another kind of source (``unknown_source``), a switched-off source
   (``inactive_source``): all 404, so the answer does not say which tokens exist;
2. no bearer secret (``missing_secret``), a wrong one (``invalid_secret``), or
   one that can no longer be read after a ``SECRET_KEY`` change
   (``secret_unreadable``): all 401.

Each refusal is audited as ``mail_in_source_rejected``, at most once a minute
per client address, reason and source, the rest counted
(``audit_throttle.write_per_address``). Neither the token nor the secret is
ever logged or audited.
"""

from __future__ import annotations

import hmac
import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import secret_box
from specivo.core.app_url import base_path, public_url
from specivo.core.error_text import describe_error
from specivo.models.inbound_mail import ENVELOPE_TO_MAX, MailSource, MailSourceKind
from specivo.services import audit_throttle
from specivo.services.inbound_mail.settings import mail_in_enabled
from specivo.services.security_audit_service import AuditEvent

logger = logging.getLogger(__name__)

#: ``secret_box`` purpose of an HTTP source's bearer secret.
SOURCE_SECRET_PURPOSE = "mail-in-source-secret"  # noqa: S105 - a purpose label, not a secret

#: The shape of a source token (``secrets.token_urlsafe(32)`` is 43 characters).
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{32,64}")

#: Optional request headers with what the MTA knows of the envelope.
ENVELOPE_FROM_HEADER = "x-specivo-envelope-from"
ENVELOPE_TO_HEADER = "x-specivo-envelope-to"

_BEARER = re.compile(r"Bearer[ \t]+([^\s]+)[ \t]*", re.IGNORECASE)
#: The longest bearer value looked at; a real secret is 43 characters.
_SECRET_MAX = 256


@dataclass(frozen=True, slots=True)
class Refusal:
    """How a refusal is answered."""

    status: int
    code: str
    message: str


_NOT_FOUND = Refusal(404, "not_found", "Not found")
_UNAUTHORIZED = Refusal(401, "invalid_credentials", "Missing or wrong source secret")

REFUSALS: dict[str, Refusal] = {
    "disabled": _NOT_FOUND,
    "unknown_source": _NOT_FOUND,
    "inactive_source": _NOT_FOUND,
    "missing_secret": _UNAUTHORIZED,
    "invalid_secret": _UNAUTHORIZED,
    "secret_unreadable": _UNAUTHORIZED,
}


class SourceRefusedError(Exception):
    """A delivery the HTTP source refused before reading the message (already audited)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.refusal = REFUSALS[reason]


def inbound_path(token: str) -> str:
    """The application path an MTA posts to for source *token*."""
    return f"/api/v1/mail/inbound/{token}/"


def inbound_url(token: str) -> str:
    """The source's address: ``APP_URL`` based when it is set, else the prefixed path alone."""
    return public_url(inbound_path(token)) or base_path() + inbound_path(token)


def bearer_secret(authorization: str | None) -> str | None:
    """The secret of an ``Authorization: Bearer <secret>`` header, else None."""
    if not authorization or len(authorization) > _SECRET_MAX + 16:
        return None
    match = _BEARER.fullmatch(authorization)
    return match.group(1) if match else None


def read_secret(source: MailSource) -> str:
    """The source's secret; raises ``secret_box.SecretUnreadableError`` after a key change."""
    if source.secret is None:
        raise secret_box.SecretUnreadableError("the source has no secret")
    return secret_box.decrypt(source.secret, SOURCE_SECRET_PURPOSE)


def secret_matches(expected: str, given: str) -> bool:
    """Compare in constant time (for strings of equal length)."""
    return hmac.compare_digest(expected.encode("utf-8"), given.encode("utf-8"))


def _header_text(value: str) -> str:
    """A header value as the MTA sent it: Starlette decodes headers as Latin-1, an address may be UTF-8."""
    try:
        return value.encode("latin-1").decode("utf-8")
    except UnicodeError:
        return value


def envelope(from_value: str | None, to_values: Iterable[str]) -> tuple[str | None, list[str]]:
    """The envelope sender and recipients from the request headers (comma-separated or repeated)."""
    sender = _header_text(from_value) if from_value is not None else None
    recipients: list[str] = []
    for value in to_values:
        for part in _header_text(value).split(","):
            if part.strip():
                recipients.append(part.strip())
            if len(recipients) >= ENVELOPE_TO_MAX:
                return sender, recipients
    return sender, recipients


async def find_by_token(session: AsyncSession, token: str) -> MailSource | None:
    """The HTTP source with *token* (active or not), else None; a token of the wrong shape is never looked up."""
    if not TOKEN_PATTERN.fullmatch(token or ""):
        return None
    stmt = select(MailSource).where(MailSource.token == token, MailSource.kind == MailSourceKind.HTTP.value)
    return (await session.execute(stmt)).scalar_one_or_none()


async def _reject(
    session: AsyncSession, reason: str, source: MailSource | None, request_info: Mapping[str, str | None]
) -> SourceRefusedError:
    source_id = source.id if source is not None else None
    logger.info("Mail source delivery refused: %s (source %s)", reason, source_id if source_id is not None else "-")
    details: dict[str, object] = {"reason": reason}
    if source_id is not None:
        details["source_id"] = source_id
    try:
        await audit_throttle.write_per_address(
            session,
            AuditEvent.MAIL_IN_SOURCE_REJECTED,
            f"{reason}:{source_id if source_id is not None else '-'}",
            details=details,
            resource_type="mail_source",
            resource_id=source_id,
            **request_info,
        )
    except Exception as exc:  # noqa: BLE001 - an audit write never changes the refusal
        logger.warning("Mail source rejection audit failed: %s", describe_error(exc))
    return SourceRefusedError(reason)


async def authenticate(
    session: AsyncSession, token: str, authorization: str | None, request_info: Mapping[str, str | None]
) -> MailSource:
    """The active HTTP source *token* names, proven by the bearer secret; else raise :class:`SourceRefusedError`."""
    if not await mail_in_enabled(session):
        raise await _reject(session, "disabled", None, request_info)
    source = await find_by_token(session, token)
    if source is None:
        raise await _reject(session, "unknown_source", None, request_info)
    if not source.is_active:
        raise await _reject(session, "inactive_source", source, request_info)
    given = bearer_secret(authorization)
    if given is None:
        raise await _reject(session, "missing_secret", source, request_info)
    try:
        expected = read_secret(source)
    except secret_box.SecretUnreadableError:
        logger.warning("Mail source %d secret unreadable (SECRET_KEY changed?); rotate the secret", source.id)
        raise await _reject(session, "secret_unreadable", source, request_info) from None
    if not secret_matches(expected, given):
        raise await _reject(session, "invalid_secret", source, request_info)
    return source
