"""Throttled audit rows: at most one row per key and window, the next one counting those left out.

For events a caller can repeat without bound, such as an agent that keeps
retrying a call refused on behalf of its person (``on_behalf_of_refused``).
The first event of a key in a window (:data:`WINDOW_SECONDS`) is written;
the others in that window are only counted, and the next row written for the
key carries that count as ``details["suppressed"]`` (absent when nothing was
left out).

The count of the last window of a key is written only when the key comes
back, within :data:`COUNT_TTL_SECONDS`; a key that never does loses that
tail count. Accepted: what the trail is for is kept, since the first event
of every key is always written (who, which key, what, when it started), and
a key that keeps going writes a row with its count every minute; only how
many times it repeated in its final minute can be missing. Writing the tail
without a later event would need a sweep over the expired windows. Likewise,
when the row cannot be stored after its throttle let it through (the
database fails), the row and the count it carried are lost, and the key's
window stays open: like every audit write, this one never fails the action.

The window and the count live in Valkey, like the throttle of refused
credentials (``specivo.core.security.first_auth_failure_in_window``). When
Valkey cannot be asked the row is written: losing the throttle is better
than losing the row.

Inside an HTTP request (:func:`write`) the event is held on the request's
audit context and decided after the response, in
``AuditBatchMiddleware``, whose own session writes the rows that pass
(:func:`admit_held`). So the request neither asks Valkey nor takes a second
database connection, and a refusal that writes a row costs the same before
the response as one that does not. Outside a request (a Celery task, a
command, an MCP call answered on another stream) the event is decided at
once and written in a session of its own on the caller's engine, never in
the caller's transaction, which a refusal rolls back.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from specivo.core.redis import get_redis

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.services.security_audit_service import AuditEvent

logger = logging.getLogger(__name__)

#: At most one row per key in this many seconds.
WINDOW_SECONDS = 60
#: How long a count of left-out events waits for the key's next row.
COUNT_TTL_SECONDS = 7 * 24 * 3600
#: At most this many events are held back per request; more are decided at once.
MAX_HELD = 32
#: How long the throttle waits for Valkey before writing the row anyway.
VALKEY_TIMEOUT_SECONDS = 0.5
#: Valkey key prefix of the windows (``<prefix><key>``) and counts (``<prefix><key>:suppressed``).
KEY_PREFIX = "audit:throttle:"

# KEYS[1] the window, KEYS[2] the count; ARGV[1] the window, ARGV[2] the count's TTL.
# Returns how many were left out since the key's last row when this one is written, -1 when it is left out.
_ADMIT = """
if redis.call('SET', KEYS[1], '1', 'NX', 'EX', ARGV[1]) then
  local n = redis.call('GETDEL', KEYS[2])
  if n then return tonumber(n) end
  return 0
end
redis.call('INCR', KEYS[2])
redis.call('EXPIRE', KEYS[2], ARGV[2])
return -1
"""


async def admit(key: str) -> int | None:
    """None when the event of *key* is left out; else how many were left out since the key's last row.

    Atomic in Valkey, so concurrent requests write one row per window
    between them. 0 when Valkey cannot be asked or does not answer within
    :data:`VALKEY_TIMEOUT_SECONDS` (the row is written).
    """
    try:
        redis = await get_redis()
        window = f"{KEY_PREFIX}{key}"
        answer = redis.eval(_ADMIT, 2, window, f"{window}:suppressed", WINDOW_SECONDS, COUNT_TTL_SECONDS)
        result = int(await asyncio.wait_for(answer, VALKEY_TIMEOUT_SECONDS))
    except Exception:
        logger.debug("Audit throttle unavailable; writing the row", exc_info=True)
        return 0
    return None if result < 0 else result


def _with_count(event: dict[str, Any], suppressed: int) -> dict[str, Any]:
    if not suppressed:
        return event
    return {**event, "details": {**(event.get("details") or {}), "suppressed": suppressed}}


async def admit_held(held: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    """The held events (``(key, event)``) that pass their throttle, with their counts; never raises."""
    admitted: list[dict[str, Any]] = []
    for key, event in held:
        suppressed = await admit(key)
        if suppressed is not None:
            admitted.append(_with_count(event, suppressed))
    return admitted


async def write(session: AsyncSession, key: str, event_type: AuditEvent, **fields: Any) -> None:
    """Write a throttled audit event under *key*; see the module docstring. Never raises.

    *fields* are the event's columns (``user_id``, ``project_id``,
    ``permission``, ``details``). Outside a request the row goes through a
    session of its own on *session*'s engine, committed at once.
    """
    if _hold(key, event_type, fields):
        return
    try:
        suppressed = await admit(key)
        if suppressed is None:
            return
        await _write_apart(session, event_type, _with_count(fields, suppressed))
    except Exception:  # an audit write never breaks the action it records
        logger.warning("Could not write a throttled audit event", exc_info=True)


def _hold(key: str, event_type: AuditEvent, fields: dict[str, Any]) -> bool:
    """Keep the event back on the request's audit context, with where the request came from; False outside one."""
    from specivo.services.security_audit_service import current_request_info, held_throttled_events

    held = held_throttled_events()
    if held is None or len(held) >= MAX_HELD:
        return False
    held.append((key, {"event_type": str(event_type), "details": {}, **fields, **current_request_info()}))
    return True


async def _write_apart(session: AsyncSession, event_type: AuditEvent, fields: dict[str, Any]) -> None:
    from sqlalchemy.ext.asyncio import AsyncConnection
    from sqlalchemy.ext.asyncio import AsyncSession as _Session

    from specivo.services.security_audit_service import SecurityAuditService

    bind = session.bind
    engine = bind.engine if isinstance(bind, AsyncConnection) else bind
    async with _Session(engine) as audit:
        await SecurityAuditService().log_event(audit, event_type, **fields)
        await audit.commit()
