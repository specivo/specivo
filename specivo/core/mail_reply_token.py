"""Stateless reply-by-email capabilities. Parsing alone establishes no trust."""

from __future__ import annotations

import base64
import hmac
import re
import struct
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from enum import StrEnum

from specivo.core.config import is_mail_domain
from specivo.core.secret_box import derive_key

_ORIGIN = date(2026, 1, 1)
_PAYLOAD = struct.Struct(">BBIIIH")
_MAC_BYTES = 12
_KIND = 1
_FLAGS = 0
_LABEL = b"specivo-reply-token"
_PLACEHOLDER = "{token}"
_BASE32_PATTERN = r"[a-z2-7]{45}"
_TOKEN_RE = re.compile(_BASE32_PATTERN, re.IGNORECASE | re.ASCII)
_REFERENCE_RE = re.compile(
    rf"(?:^|(?<=[>,)\s]))<specivo-reply\.({_BASE32_PATTERN})@([a-z0-9.-]{{1,253}})>(?=$|[<,(\s])",
    re.IGNORECASE | re.ASCII,
)
_LOCAL_PART_RE = re.compile(r"[a-z0-9!#$%&'*+/=?^_`|~.-]{1,64}", re.IGNORECASE | re.ASCII)


@dataclass(frozen=True)
class ReplyTokenPayload:
    user_id: int
    issue_id: int
    journal_id: int
    issued_day: int


@dataclass(frozen=True)
class ReplyTokenKeys:
    secret_key: str = field(repr=False)
    generation: int = 1
    previous_until: datetime | None = None

    def verification_generations(self, now: datetime) -> tuple[int, ...]:
        """Only the immediately previous generation gets grace. A jump skips all older keys."""
        if self.generation > 1 and self.previous_until is not None and now < self.previous_until:
            return self.generation, self.generation - 1
        return (self.generation,)


class Verdict(StrEnum):
    OK = "ok"
    BAD_MAC = "bad_mac"
    EXPIRED = "expired"
    FUTURE = "future"
    MALFORMED = "malformed"


def _mac(payload: bytes, epoch: bytes, secret_key: str, generation: int) -> bytes:
    if type(generation) is not int or not 1 <= generation <= 2**31 - 1:
        raise ValueError("Invalid reply key generation")
    raw_key = base64.urlsafe_b64decode(derive_key(secret_key, f"mail-reply-token-g{generation}"))
    return hmac.digest(raw_key, _LABEL + payload + epoch, "sha256")[:_MAC_BYTES]


def _utc_datetime(today: date) -> datetime:
    if isinstance(today, datetime):
        if today.utcoffset() is None:
            raise ValueError("A reply token clock must be timezone aware")
        return today.astimezone(UTC)
    return datetime.combine(today, datetime.min.time(), tzinfo=UTC)


def _encode(raw: bytes) -> str:
    return base64.b32encode(raw).decode("ascii").lower().rstrip("=")


def issue(
    user_id: int, issue_id: int, journal_id: int, user_epoch: int, today: date, keys: ReplyTokenKeys
) -> str | None:
    """Issue a capability under the current generation, or return None for invalid input."""
    try:
        day = (_utc_datetime(today).date() - _ORIGIN).days
        payload = _PAYLOAD.pack(_KIND, _FLAGS, user_id, issue_id, journal_id, day)
        epoch = struct.pack(">I", user_epoch)
        return _encode(payload + _mac(payload, epoch, keys.secret_key, keys.generation))
    except AttributeError, TypeError, ValueError, OverflowError, struct.error:
        return None


def _decode(token: object) -> tuple[ReplyTokenPayload, bytes] | None:
    if not isinstance(token, str) or not _TOKEN_RE.fullmatch(token):
        return None
    raw = base64.b32decode(token.upper() + "===")
    if _encode(raw) != token.lower():
        return None
    kind, flags, user, issue_id, journal, day = _PAYLOAD.unpack_from(raw)
    if (kind, flags) != (_KIND, _FLAGS):
        return None
    return ReplyTokenPayload(user, issue_id, journal, day), raw


def parse(token: object) -> ReplyTokenPayload | None:
    """Read unauthenticated fields to identify which owner's epoch to load."""
    decoded = _decode(token)
    return decoded[0] if decoded else None


def _valid_mac(raw: bytes, user_epoch: int, keys: ReplyTokenKeys, now: datetime) -> bool:
    epoch = struct.pack(">I", user_epoch)
    payload, signature = raw[: _PAYLOAD.size], raw[_PAYLOAD.size :]
    return any(
        hmac.compare_digest(signature, _mac(payload, epoch, keys.secret_key, generation))
        for generation in keys.verification_generations(now)
    )


def verify(token: object, user_epoch: int, today: datetime, ttl_days: int, generations: ReplyTokenKeys) -> Verdict:
    """Authenticate before checking age in UTC days. Allow one day of clock skew.

    A positive TTL includes its final day. A naive verification clock is invalid.
    """
    if not isinstance(today, datetime) or type(ttl_days) is not int or ttl_days < 0:
        return Verdict.MALFORMED
    decoded = _decode(token)
    if decoded is None:
        return Verdict.MALFORMED
    payload, raw = decoded
    try:
        now = _utc_datetime(today)
        if not _valid_mac(raw, user_epoch, generations, now):
            return Verdict.BAD_MAC
        age = (now.date() - _ORIGIN).days - payload.issued_day
        if age < -1:
            return Verdict.FUTURE
        return Verdict.EXPIRED if ttl_days and age > ttl_days else Verdict.OK
    except AttributeError, TypeError, ValueError, OverflowError, struct.error:
        return Verdict.MALFORMED


def validate_template(template: object) -> bool:
    """Accept an ASCII mailbox with one token placeholder in its local part.

    The settings UI checks whether the address equals SMTP_FROM or belongs to a user.
    """
    if (
        not isinstance(template, str)
        or len(template) > 254
        or not template.isascii()
        or template.count(_PLACEHOLDER) != 1
        or _PLACEHOLDER not in template.rpartition("@")[0]
    ):
        return False
    address = template.replace(_PLACEHOLDER, "a" * 45)
    local, _, domain = address.rpartition("@")
    return (
        len(address) <= 254
        and bool(_LOCAL_PART_RE.fullmatch(local))
        and not (local.startswith(".") or local.endswith(".") or ".." in local)
        and "\n" not in domain
        and is_mail_domain(domain.lower())
    )


def address_for(token: object, template: str) -> str | None:
    """Render a configured Reply-To address, or return None if it cannot be rendered."""
    if not isinstance(token, str) or parse(token) is None or not validate_template(template):
        return None
    return template.replace(_PLACEHOLDER, token.lower())


def _address_tokens(addresses: Iterable[str], template: str) -> Iterable[str]:
    prefix, _, suffix = template.partition(_PLACEHOLDER)
    pattern = re.compile(rf"{re.escape(prefix)}({_BASE32_PATTERN}){re.escape(suffix)}", re.IGNORECASE | re.ASCII)
    for address in addresses:
        if isinstance(address, str) and (match := pattern.fullmatch(address)):
            yield match[1]


class TokenSource(StrEnum):
    ADDRESS = "address"
    REFERENCES = "references"


def find_tokens(addresses: Iterable[str], references: str, template: str) -> list[tuple[str, TokenSource]]:
    """Collect canonical, unverified candidates and their sources in priority order.

    The handler uses only the first candidate. Recipient addresses win over the
    combined In-Reply-To and References headers, even if the first token fails verification.
    """
    if not validate_template(template):
        return []
    tokens: dict[str, TokenSource] = {}
    if isinstance(addresses, Iterable):
        for token in _address_tokens(addresses, template):
            if parse(token) is not None:
                tokens[token.lower()] = TokenSource.ADDRESS
    if isinstance(references, str):
        for match in _REFERENCE_RE.finditer(references):
            token, domain = match.groups()
            if is_mail_domain(domain.lower()) and parse(token) is not None:
                tokens.setdefault(token.lower(), TokenSource.REFERENCES)
    return list(tokens.items())
