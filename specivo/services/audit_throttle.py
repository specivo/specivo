"""Throttled audit rows: at most one row per key and window, the rest counted with their addresses.

For events a caller can repeat without bound, such as an agent that keeps
retrying a call refused on behalf of its person (``on_behalf_of_refused``).
The first event of a key in a window (:data:`WINDOW_SECONDS`) is written;
the others in that window are only counted, with the distinct client
addresses they came from (at most :data:`MAX_ADDRESSES`; ``"+"`` in the set
marks that more were left out). The count is written once, by whichever
comes first:

- the key's next row, which carries it as ``details["suppressed"]`` and the
  addresses as ``details["ips"]`` (``details["ips_omitted"]`` when the cap was
  reached);
- :func:`sweep`, run by Celery beat every :data:`SWEEP_INTERVAL_SECONDS`,
  which writes a *summary* row for each key whose window has closed with a
  count waiting: the same event and columns as the key's last written row,
  ``details["summary"]`` set, and no request columns (address, request id,
  user agent), since it stands only for the events left out.

Both take the count in one Valkey script, so it is written once however
many requests and sweeps run at the same time. The sweep reads only this
module's keys (:data:`KEY_PREFIX`), skips a window still open, and leaves a
count it cannot attribute (no row template) to the key's next row.

The address is never part of the key: forwarded headers can influence it,
and the key must not grow with them.

When the row of an admitted event cannot be stored (the database fails),
:func:`restore` gives back what the admission took: the count it carried
plus the lost event itself, and their addresses, go back to the key, and the
window the admission opened is reopened, so the next event (or the sweep)
writes them. The sweep restores a count whose summary row fails the same
way. Like every audit write, this never fails the action.

The window, the count, the addresses and the row template live in Valkey,
like the throttle of refused credentials
(``specivo.core.security.first_auth_failure_in_window``). When Valkey cannot
be asked the row is written: losing the throttle is better than losing the
row.

Inside an HTTP request (:func:`write`) the event is held on the request's
audit context and decided after the response, in
``AuditBatchMiddleware``, whose own session writes the rows that pass
(:func:`admit_held`) and gives their counts back (:func:`restore`) when that
write fails. So the request neither asks Valkey nor takes a second database
connection, and a refusal that writes a row costs the same before the
response as one that does not. Outside a request (a Celery task, a command,
an MCP call answered on another stream) the event is decided at once and
written in a session of its own on the caller's engine, never in the
caller's transaction, which a refusal rolls back.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from specivo.core.redis import get_redis

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.services.security_audit_service import AuditEvent

logger = logging.getLogger(__name__)

#: At most one row per key in this many seconds.
WINDOW_SECONDS = 60
#: How long a count of left-out events (with its addresses and row template) waits to be written.
COUNT_TTL_SECONDS = 7 * 24 * 3600
#: At most this many events are held back per request; more are decided at once.
MAX_HELD = 32
#: How long the throttle waits for Valkey before writing the row anyway.
VALKEY_TIMEOUT_SECONDS = 0.5
#: At most this many distinct client addresses are kept for one count.
MAX_ADDRESSES = 10
#: How often Celery beat runs :func:`sweep`; a stopped key's count is written within about this long.
SWEEP_INTERVAL_SECONDS = 120
#: At most this many counts are written per sweep; the rest wait for the next one.
SWEEP_LIMIT = 1000
#: Valkey key prefix: ``<prefix><key>`` is the window, the suffixes below the rest of the key's state.
KEY_PREFIX = "audit:throttle:"
COUNT_SUFFIX = ":suppressed"
ADDRESSES_SUFFIX = ":ips"
ROW_SUFFIX = ":row"
_SUFFIXES = (COUNT_SUFFIX, ADDRESSES_SUFFIX, ROW_SUFFIX)
#: Member of the address set that says more addresses were left out than it holds.
_OMITTED = "+"
#: Columns that describe the request an event came from, not the event; never in a summary row.
_REQUEST_COLUMNS = ("ip_address", "request_id", "user_agent")
_ADDRESS_MAX = 45

# KEYS: window, count, addresses, row template.
# ARGV: [1] window mark, [2] window seconds, [3] count TTL, [4] address cap, [5] row template, [6] address or ''.
# Written: {count, addresses} of the events left out since the key's last row. Left out: nil.
_ADMIT = """
if redis.call('SET', KEYS[1], ARGV[1], 'NX', 'EX', ARGV[2]) then
  redis.call('SET', KEYS[4], ARGV[5], 'EX', ARGV[3])
  local n = redis.call('GETDEL', KEYS[2])
  local ips = redis.call('SMEMBERS', KEYS[3])
  redis.call('DEL', KEYS[3])
  return {n and tonumber(n) or 0, ips}
end
redis.call('INCR', KEYS[2])
redis.call('EXPIRE', KEYS[2], ARGV[3])
redis.call('EXPIRE', KEYS[4], ARGV[3])
if ARGV[6] ~= '' and redis.call('SISMEMBER', KEYS[3], ARGV[6]) == 0 then
  if redis.call('SCARD', KEYS[3]) < tonumber(ARGV[4]) then
    redis.call('SADD', KEYS[3], ARGV[6])
  else
    redis.call('SADD', KEYS[3], '+')
  end
end
if redis.call('EXISTS', KEYS[3]) == 1 then redis.call('EXPIRE', KEYS[3], ARGV[3]) end
return false
"""

# KEYS: window, count, addresses, row template.
# ARGV: [1] window mark to reopen or '', [2] events to give back, [3] count TTL, [4] address cap, [5..] addresses.
_RESTORE = """
if ARGV[1] ~= '' and redis.call('GET', KEYS[1]) == ARGV[1] then redis.call('DEL', KEYS[1]) end
local n = tonumber(ARGV[2])
if n > 0 then
  redis.call('INCRBY', KEYS[2], n)
  redis.call('EXPIRE', KEYS[2], ARGV[3])
end
for i = 5, #ARGV do
  local ip = ARGV[i]
  if redis.call('SISMEMBER', KEYS[3], ip) == 0 then
    if ip ~= '+' and redis.call('SCARD', KEYS[3]) < tonumber(ARGV[4]) then
      redis.call('SADD', KEYS[3], ip)
    else
      redis.call('SADD', KEYS[3], '+')
    end
  end
end
if redis.call('EXISTS', KEYS[3]) == 1 then redis.call('EXPIRE', KEYS[3], ARGV[3]) end
if redis.call('EXISTS', KEYS[4]) == 1 then redis.call('EXPIRE', KEYS[4], ARGV[3]) end
return 1
"""

# KEYS: window, count, addresses, row template.
# Closed window with a count and a row template: {count, row template, addresses}, all taken. Else nil.
_CLAIM_TAIL = """
if redis.call('EXISTS', KEYS[1]) == 1 then return false end
local row = redis.call('GET', KEYS[4])
if not row then return false end
local n = redis.call('GETDEL', KEYS[2])
if not n then return false end
local ips = redis.call('SMEMBERS', KEYS[3])
redis.call('DEL', KEYS[3])
return {tonumber(n), row, ips}
"""


def _keys(key: str) -> list[str]:
    window = f"{KEY_PREFIX}{key}"
    return [window, *(f"{window}{suffix}" for suffix in _SUFFIXES)]


def is_window_key(name: str) -> bool:
    """Whether the Valkey key *name* is a throttle window (not a key's count, addresses or row template)."""
    return name.startswith(KEY_PREFIX) and not name.endswith(_SUFFIXES)


@dataclass(frozen=True, slots=True)
class Admission:
    """An event let through its throttle: the row to write, and what to give back if it cannot be stored."""

    key: str
    #: The event as it is written, with the count and addresses of the events left out before it.
    row: dict[str, Any]
    #: The mark of the window this admission opened; None when Valkey was not asked (nothing to give back).
    mark: str | None = None
    suppressed: int = 0
    addresses: tuple[str, ...] = field(default_factory=tuple)


def _address(event: dict[str, Any]) -> str:
    value = event.get("ip_address")
    return str(value).replace("\x00", "")[:_ADDRESS_MAX] if value else ""


def _template(event: dict[str, Any]) -> str:
    """The event without its request columns, as JSON: what a summary row of the key is made from."""
    return json.dumps({k: v for k, v in event.items() if k not in _REQUEST_COLUMNS}, default=str)


def _with_count(event: dict[str, Any], suppressed: int, addresses: Iterable[str]) -> dict[str, Any]:
    if not suppressed:
        return event
    found = set(addresses)
    details: dict[str, Any] = {**(event.get("details") or {}), "suppressed": suppressed}
    if found - {_OMITTED}:
        details["ips"] = sorted(found - {_OMITTED})
    if _OMITTED in found:
        details["ips_omitted"] = True
    return {**event, "details": details}


async def admit(key: str, event: dict[str, Any]) -> Admission | None:
    """None when *event* is left out under *key*; else its :class:`Admission`.

    *event* is the full row (``event_type``, columns, ``details``, request
    columns). Atomic in Valkey, so concurrent requests write one row per
    window between them. When Valkey cannot be asked or does not answer
    within :data:`VALKEY_TIMEOUT_SECONDS` the event is admitted as it is.
    """
    mark = secrets.token_hex(8)
    try:
        redis = await get_redis()
        answer = redis.eval(
            _ADMIT,
            4,
            *_keys(key),
            mark,
            WINDOW_SECONDS,
            COUNT_TTL_SECONDS,
            MAX_ADDRESSES,
            _template(event),
            _address(event),
        )
        result = await asyncio.wait_for(answer, VALKEY_TIMEOUT_SECONDS)
    except Exception:
        logger.debug("Audit throttle unavailable; writing the row", exc_info=True)
        return Admission(key=key, row=event)
    if result is None:
        return None
    suppressed, addresses = int(result[0]), tuple(result[1])
    return Admission(
        key=key,
        row=_with_count(event, suppressed, addresses),
        mark=mark,
        suppressed=suppressed,
        addresses=addresses,
    )


async def _give_back(key: str, mark: str, events: int, addresses: Iterable[str]) -> None:
    """Add *events* and their *addresses* to *key*'s count and reopen its window if it still holds *mark*."""
    try:
        redis = await get_redis()
        answer = redis.eval(
            _RESTORE, 4, *_keys(key), mark, events, COUNT_TTL_SECONDS, MAX_ADDRESSES, *dict.fromkeys(addresses)
        )
        await asyncio.wait_for(answer, VALKEY_TIMEOUT_SECONDS)
    except Exception:
        logger.warning("Audit throttle: could not give back %d event(s) of an unwritten row", events, exc_info=True)


async def restore(admission: Admission) -> None:
    """Give back what *admission* took, its row not being stored; never raises.

    Its count goes back to the key with one more for the lost event itself,
    their addresses with it, and the window the admission opened is
    reopened, so the key's next event (or :func:`sweep`) writes them.
    """
    if admission.mark is None:
        return  # Valkey was not asked: it took nothing
    own = _address(admission.row)
    addresses = (*admission.addresses, own) if own else admission.addresses
    await _give_back(admission.key, admission.mark, admission.suppressed + 1, addresses)


async def restore_all(admissions: Iterable[Admission]) -> None:
    """:func:`restore` each of *admissions* (the rows of a failed batch write)."""
    for admission in admissions:
        await restore(admission)


async def admit_held(held: list[tuple[str, dict[str, Any]]]) -> list[Admission]:
    """The held events (``(key, event)``) that pass their throttle; never raises."""
    admitted: list[Admission] = []
    for key, event in held:
        admission = await admit(key, event)
        if admission is not None:
            admitted.append(admission)
    return admitted


async def write(session: AsyncSession, key: str, event_type: AuditEvent, **fields: Any) -> None:
    """Write a throttled audit event under *key*; see the module docstring. Never raises.

    *fields* are the event's columns (``user_id``, ``project_id``,
    ``permission``, ``details``). Outside a request the row goes through a
    session of its own on *session*'s engine, committed at once.
    """
    from specivo.services.security_audit_service import current_request_info

    event = {"event_type": str(event_type), "details": {}, **fields, **current_request_info()}
    if _hold(key, event):
        return
    admission = await admit(key, event)
    if admission is None:
        return
    try:
        await _write_apart(session, admission.row)
    except Exception:  # an audit write never breaks the action it records
        logger.warning("Could not write a throttled audit event", exc_info=True)
        await restore(admission)


def _hold(key: str, event: dict[str, Any]) -> bool:
    """Keep the event back on the request's audit context; False outside one."""
    from specivo.services.security_audit_service import held_throttled_events

    held = held_throttled_events()
    if held is None or len(held) >= MAX_HELD:
        return False
    held.append((key, event))
    return True


async def _write_apart(session: AsyncSession, row: dict[str, Any]) -> None:
    from sqlalchemy.ext.asyncio import AsyncConnection
    from sqlalchemy.ext.asyncio import AsyncSession as _Session

    from specivo.services.security_audit_service import bounded_log

    bind = session.bind
    engine = bind.engine if isinstance(bind, AsyncConnection) else bind
    async with _Session(engine) as audit:
        audit.add(bounded_log(row))
        await audit.commit()


# ---------------------------------------------------------------------------
# Sweep: the counts of keys that stopped
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Tail:
    key: str
    suppressed: int
    template: dict[str, Any]
    addresses: tuple[str, ...]

    def summary(self) -> dict[str, Any]:
        row = _with_count(self.template, self.suppressed, self.addresses)
        return {**row, "details": {**row["details"], "summary": True}}


async def _claim_tail(redis: Any, key: str) -> _Tail | None:
    result = await redis.eval(_CLAIM_TAIL, 4, *_keys(key))
    if result is None:
        return None
    suppressed, template, addresses = result
    return _Tail(key=key, suppressed=int(suppressed), template=json.loads(template), addresses=tuple(addresses))


async def _waiting_counts(redis: Any) -> list[str]:
    """The keys (without the prefix) that have a count waiting, at most :data:`SWEEP_LIMIT`."""
    found: list[str] = []
    async for name in redis.scan_iter(match=f"{KEY_PREFIX}*{COUNT_SUFFIX}", count=500):
        found.append(name[len(KEY_PREFIX) : -len(COUNT_SUFFIX)])
        if len(found) >= SWEEP_LIMIT:
            break
    return found


async def _store(session: AsyncSession, row: dict[str, Any]) -> bool:
    from specivo.services.security_audit_service import bounded_log

    try:
        session.add(bounded_log(row))
        await session.commit()
    except Exception:
        logger.warning("Audit throttle sweep: could not write a summary row", exc_info=True)
        await session.rollback()
        return False
    return True


async def sweep(session: AsyncSession) -> int:
    """Write a summary row for every key whose window closed with a count waiting; how many were written.

    Each count is taken atomically (a window still open, or a count already
    taken by the key's next row or by another sweep, is skipped) and its
    row committed on its own; when the row fails, the count goes back.
    Never raises.
    """
    try:
        redis = await get_redis()
        keys = await _waiting_counts(redis)
    except Exception:
        logger.warning("Audit throttle sweep: Valkey unavailable", exc_info=True)
        return 0
    written = 0
    for key in keys:
        try:
            tail = await _claim_tail(redis, key)
        except Exception:
            logger.warning("Audit throttle sweep: could not take a count", exc_info=True)
            continue
        if tail is None:
            continue
        if await _store(session, tail.summary()):
            written += 1
        else:
            await _give_back(key, "", tail.suppressed, tail.addresses)
    return written
