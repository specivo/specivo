"""Single-use tickets that authenticate a WebSocket.

The browser asks for a ticket over HTTP (``POST /api/v1/realtime/ticket/``,
an ordinary authenticated request with its cookie session and CSRF token) and
sends it as the first WebSocket message. A ticket:

* is 32 random bytes, URL-safe base64; only its SHA-256 hash is stored, in
  Redis under ``specivo:rt:ticket:<hash>``, so a Redis dump holds nothing a
  client could present;
* names the user and the login session (the ``sid`` of the access token), so
  the socket is bound to that session and ends with it;
* lives :data:`TICKET_TTL_SECONDS` and is deleted on first use (``GETDEL``),
  so a replayed or late ticket is refused.

Redis being down fails closed: no ticket is issued (the endpoint answers 503)
and none is redeemed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
from dataclasses import dataclass

from specivo.core.error_text import describe_error
from specivo.core.redis import get_redis

logger = logging.getLogger(__name__)

TICKET_TTL_SECONDS = 30
TICKET_KEY_PREFIX = "specivo:rt:ticket:"
#: A ticket is 43 characters; anything much longer is not one and is not hashed.
_MAX_TICKET_LENGTH = 128


class TicketUnavailable(Exception):  # noqa: N818 - reads as a condition
    """Redis could not store the ticket."""


@dataclass(frozen=True, slots=True)
class TicketOwner:
    """Whom a redeemed ticket authenticates."""

    user_id: int
    session_id: str


def ticket_key(raw: str) -> str:
    """The Redis key of a ticket: its SHA-256 hash, never the ticket itself."""
    return TICKET_KEY_PREFIX + hashlib.sha256(raw.encode()).hexdigest()


async def issue_ticket(user_id: int, session_id: str) -> str:
    """Store a new ticket for *user_id* and *session_id*; returns the raw ticket.

    Raises :class:`TicketUnavailable` when Redis refuses the write.
    """
    raw = secrets.token_urlsafe(32)
    value = json.dumps({"user_id": user_id, "session_id": str(session_id)}, separators=(",", ":"))
    try:
        redis = await get_redis()
        await redis.set(ticket_key(raw), value, ex=TICKET_TTL_SECONDS)
    except Exception as exc:
        logger.warning("Realtime ticket could not be stored (%s: %s)", type(exc).__name__, exc)
        raise TicketUnavailable from exc
    return raw


async def redeem_ticket(raw: object) -> TicketOwner | None:
    """Redeem a ticket once; None when it is unknown, used, expired or malformed, or Redis is down."""
    if not isinstance(raw, str) or not raw or len(raw) > _MAX_TICKET_LENGTH:
        return None
    try:
        redis = await get_redis()
        value = await redis.getdel(ticket_key(raw))
    except Exception as exc:  # noqa: BLE001 - fails closed: a ticket that cannot be redeemed signs nobody in
        logger.warning("Realtime ticket could not be redeemed (%s)", describe_error(exc))
        return None
    if value is None:
        return None
    try:
        data = json.loads(value)
        return TicketOwner(user_id=int(data["user_id"]), session_id=str(data["session_id"]))
    except ValueError, TypeError, KeyError:
        logger.warning("Realtime ticket with an unreadable value ignored")
        return None
