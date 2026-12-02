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
  count waiting: the event and columns of the key's last left-out event,
  ``details["summary"]`` set, and no request columns (address, request id,
  user agent), since it stands only for the events left out. That row
  template is kept in Valkey only while a count waits.

Both take the count in one Valkey script, so it is written once however
many requests and sweeps run at the same time. The sweep finds the keys in
indexes of its own (:data:`DUE_KEY`, and :data:`PER_ADDRESS_DUE_KEY` for
per-address keys; scored by when each window closes), touches only this
module's keys, skips a window still open, drops index entries whose counts
have expired, and leaves a count it cannot attribute (no row template) to
the key's next row.

A caller's :class:`Policy` says what belongs to its keys. By default the
address is not part of the key (forwarded headers can influence it, and the
key must not grow with them), so the addresses are counted apart. Keys built
per client address (:func:`write_per_address`, for refused credentials) hold
the address themselves: they keep ``ip_address`` on their summary rows,
count no address set (except the distinct addresses of an IPv6 /64), and
wait a shorter time (:data:`PER_ADDRESS_COUNT_TTL_SECONDS`) for the sweep.

When the row of an admitted event cannot be stored (the database fails),
:func:`restore` gives back what the admission took: the count it carried
plus the lost event itself, and their addresses, go back to the key, and the
window the admission opened is reopened, so the next event (or the sweep)
writes them. The sweep restores a count whose summary row fails the same
way. Like every audit write, this never fails the action.

The window, the count, the addresses and the row template live in Valkey.
When Valkey cannot be asked the row is written: losing the throttle is
better than losing the row.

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

from specivo.core.client_ip import rate_limit_subject
from specivo.core.redis import get_redis

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.services.security_audit_service import AuditEvent

logger = logging.getLogger(__name__)

#: At most one row per key in this many seconds.
WINDOW_SECONDS = 60
#: How long a count of left-out events (with its addresses and row template) waits to be written,
#: from the key's last left-out event. Also how long the due index lives without a write.
COUNT_TTL_SECONDS = 7 * 24 * 3600
#: The same for keys built per client address (:func:`write_per_address`): there is one per address an
#: attacker can use, so a count they leave expires an hour after its last repeat if no sweep takes it.
PER_ADDRESS_COUNT_TTL_SECONDS = 3600
#: At most this many per-address keys wait for the sweep (:data:`PER_ADDRESS_DUE_KEY`). Past it a key
#: outside the index is still throttled by its window, and its left-out events go to the overflow count
#: of its event type (:data:`OVERFLOW_PREFIX`), which every sweep writes as one row.
MAX_PER_ADDRESS_DUE = 50_000
#: At most this many events are held back per request; more are decided at once.
MAX_HELD = 32
#: How long the throttle waits for Valkey before writing the row anyway.
VALKEY_TIMEOUT_SECONDS = 0.5
#: The same wait for held events, decided after the response, where a longer one delays nobody.
HELD_VALKEY_TIMEOUT_SECONDS = 2.0
#: At most this many distinct client addresses are kept for one count.
MAX_ADDRESSES = 10
#: How often Celery beat runs :func:`sweep`: a stopped key's count is written within about this long
#: after its window closes (so up to about three minutes after its last written row).
SWEEP_INTERVAL_SECONDS = 120
#: At most this many counts are written per sweep; the rest wait for the next one.
SWEEP_LIMIT = 1000
#: Valkey key prefix: ``<prefix><key>`` is the window, the suffixes below the rest of the key's state.
KEY_PREFIX = "audit:throttle:"
COUNT_SUFFIX = ":suppressed"
ADDRESSES_SUFFIX = ":ips"
ROW_SUFFIX = ":row"
_SUFFIXES = (COUNT_SUFFIX, ADDRESSES_SUFFIX, ROW_SUFFIX)
#: Sorted set of the keys with a count waiting, scored by when their window closes (Unix seconds).
#: Outside :data:`KEY_PREFIX` so it is never read as a key's window.
DUE_KEY = "audit:throttle-due"
#: The same for per-address keys, apart, so a spray of addresses never delays the other keys' summaries.
PER_ADDRESS_DUE_KEY = "audit:throttle-due:addr"
#: Each due index and how long its counts wait: what the index lives without a write, and the age past
#: which its entries are dropped (their counts expired).
_DUE_INDEXES = {DUE_KEY: COUNT_TTL_SECONDS, PER_ADDRESS_DUE_KEY: PER_ADDRESS_COUNT_TTL_SECONDS}
#: ``<prefix><event type>`` counts the left-out events of keys a full due index could not take, and
#: ``<prefix><event type>:ips`` their distinct addresses (capped); :data:`OVERFLOW_TYPES` lists the event
#: types with such a count. Bounded by the event types, and drained by every sweep, whatever is due.
OVERFLOW_PREFIX = "audit:throttle-overflow:"
OVERFLOW_TYPES = "audit:throttle-overflow"
#: Member of the address set that says more addresses were left out than it holds.
_OMITTED = "+"
#: Columns that describe the request an event came from, not the event; never in a summary row.
_REQUEST_COLUMNS = ("ip_address", "request_id", "user_agent")
#: What the throttle itself puts in ``details``.
_COUNT_DETAILS = ("suppressed", "ips", "ips_omitted", "summary", "overflow")
_ADDRESS_MAX = 45

# Adds ARGV-style address *ip* to the set *set*: at most *cap* real addresses, then the marker '+'.
_ADD_ADDRESS = """
local function add_address(set, ip, cap)
  if redis.call('SISMEMBER', set, ip) == 1 then return end
  local real = redis.call('SCARD', set) - redis.call('SISMEMBER', set, '+')
  if ip ~= '+' and real < cap then
    redis.call('SADD', set, ip)
  else
    redis.call('SADD', set, '+')
  end
end
local function window_end(window)
  return tonumber(redis.call('TIME')[1]) + math.max(redis.call('TTL', window), 0)
end
-- Puts *member* in the due index unless the index is full (cap 0: never); whether it is in.
local function due_add(index, member, score, cap, ttl)
  if cap > 0 and not redis.call('ZSCORE', index, member) and redis.call('ZCARD', index) >= cap then
    return false
  end
  redis.call('ZADD', index, score, member)
  redis.call('EXPIRE', index, ttl)
  return true
end
-- Sets *key* to expire in *ttl* seconds unless it already lives longer (a newer count keeps its own).
local function lengthen(key, ttl)
  if redis.call('TTL', key) < ttl then redis.call('EXPIRE', key, ttl) end
end
-- Adds *n* events of *event_type* and their *ips* to the overflow count (KEYS 6, 7, 8 of the scripts).
local function overflow(keys, event_type, n, ttl, cap, ips)
  redis.call('INCRBY', keys[6], n)
  lengthen(keys[6], ttl)
  redis.call('SADD', keys[8], event_type)
  for _, ip in ipairs(ips) do if ip ~= '' then add_address(keys[7], ip, cap) end end
  if redis.call('EXISTS', keys[7]) == 1 then lengthen(keys[7], ttl) end
end
"""

# KEYS: window, count, addresses, row template, due index, overflow count, overflow addresses, overflow types.
# ARGV: [1] window mark, [2] window seconds, [3] count TTL, [4] address cap, [5] row template, [6] address or '',
#       [7] the key (its member in the due index), [8] due index TTL, [9] due index cap (0: none),
#       [10] event type, [11] the event's address or ''.
# Written: {count, addresses} of the events left out since the key's last row, all taken. Left out: nil.
# The row template is kept only while a count waits in the due index, so a key without one costs its
# window only. A key the full due index cannot take counts its left-out events in the overflow count.
_ADMIT = (
    _ADD_ADDRESS
    + """
if redis.call('SET', KEYS[1], ARGV[1], 'NX', 'EX', ARGV[2]) then
  local n = redis.call('GETDEL', KEYS[2])
  local ips = redis.call('SMEMBERS', KEYS[3])
  redis.call('DEL', KEYS[3], KEYS[4])
  redis.call('ZREM', KEYS[5], ARGV[7])
  return {n and tonumber(n) or 0, ips}
end
if not due_add(KEYS[5], ARGV[7], window_end(KEYS[1]), tonumber(ARGV[9]), ARGV[8]) then
  overflow(KEYS, ARGV[10], 1, tonumber(ARGV[3]), tonumber(ARGV[4]), {ARGV[11]})
  return false
end
redis.call('INCR', KEYS[2])
redis.call('EXPIRE', KEYS[2], ARGV[3])
if ARGV[6] ~= '' then
  add_address(KEYS[3], ARGV[6], tonumber(ARGV[4]))
  redis.call('EXPIRE', KEYS[3], ARGV[3])
end
redis.call('SET', KEYS[4], ARGV[5], 'EX', ARGV[3])
return false
"""
)

# KEYS: window, count, addresses, row template, due index, overflow count, overflow addresses, overflow types.
# ARGV: [1] window mark to reopen or '', [2] events to give back, [3] count TTL, [4] address cap,
#       [5] row template, [6] the key, [7] due index TTL, [8] due index cap (0: none), [9] event type,
#       [10..] addresses.
# A TTL is only ever lengthened: a newer count of the key keeps its own. When the full due index cannot
# take the key, the events go to the overflow count.
_RESTORE = (
    _ADD_ADDRESS
    + """
if ARGV[1] ~= '' and redis.call('GET', KEYS[1]) == ARGV[1] then redis.call('DEL', KEYS[1]) end
local n = tonumber(ARGV[2])
local ips = {}
for i = 10, #ARGV do ips[#ips + 1] = ARGV[i] end
if n > 0 and not due_add(KEYS[5], ARGV[6], window_end(KEYS[1]), tonumber(ARGV[8]), ARGV[7]) then
  overflow(KEYS, ARGV[9], n, tonumber(ARGV[3]), tonumber(ARGV[4]), ips)
  return 1
end
if n > 0 then
  redis.call('INCRBY', KEYS[2], n)
  lengthen(KEYS[2], tonumber(ARGV[3]))
  if redis.call('EXISTS', KEYS[4]) == 0 then redis.call('SET', KEYS[4], ARGV[5], 'EX', ARGV[3]) end
end
for _, ip in ipairs(ips) do add_address(KEYS[3], ip, tonumber(ARGV[4])) end
if redis.call('EXISTS', KEYS[3]) == 1 then lengthen(KEYS[3], tonumber(ARGV[3])) end
return 1
"""
)

# KEYS: window, count, addresses, row template, due index (the overflow keys are not used). ARGV: [1] the key.
# Closed window with a count and a row template: {count, row template, addresses, the count's TTL}, all taken.
# Else nil.
# A window still open moves the key to its end in the due index; a key with nothing to write leaves it.
_CLAIM_TAIL = (
    _ADD_ADDRESS
    + """
if redis.call('EXISTS', KEYS[1]) == 1 then
  redis.call('ZADD', KEYS[5], window_end(KEYS[1]), ARGV[1])
  return false
end
redis.call('ZREM', KEYS[5], ARGV[1])
local row = redis.call('GET', KEYS[4])
if not row then return false end
local ttl = redis.call('TTL', KEYS[2])
local n = redis.call('GETDEL', KEYS[2])
if not n then return false end
local ips = redis.call('SMEMBERS', KEYS[3])
redis.call('DEL', KEYS[3], KEYS[4])
return {tonumber(n), row, ips, ttl}
"""
)


# KEYS: overflow count, overflow addresses, overflow types. ARGV: [1] the event type.
# {count, addresses}, both taken; nil when there is none. The type leaves the list either way.
_CLAIM_OVERFLOW = """
redis.call('SREM', KEYS[3], ARGV[1])
local n = redis.call('GETDEL', KEYS[1])
local ips = redis.call('SMEMBERS', KEYS[2])
redis.call('DEL', KEYS[2])
if not n then return false end
return {tonumber(n), ips}
"""

# KEYS: as _CLAIM_OVERFLOW. ARGV: [1] event type, [2] events, [3] TTL, [4] address cap, [5..] addresses.
_RESTORE_OVERFLOW = (
    _ADD_ADDRESS
    + """
local ips = {}
for i = 5, #ARGV do ips[#ips + 1] = ARGV[i] end
overflow({'', '', '', '', '', KEYS[1], KEYS[2], KEYS[3]}, ARGV[1], tonumber(ARGV[2]), tonumber(ARGV[3]),
  tonumber(ARGV[4]), ips)
return 1
"""
)


def _overflow_keys(event_type: str) -> list[str]:
    """The overflow count, its addresses and the list of event types with one, for *event_type*."""
    return [f"{OVERFLOW_PREFIX}{event_type}", f"{OVERFLOW_PREFIX}{event_type}{ADDRESSES_SUFFIX}", OVERFLOW_TYPES]


def _keys(key: str, due_key: str = DUE_KEY, event_type: str = "") -> list[str]:
    """The Valkey keys a script of *key* touches: its window, count, addresses, row template, due index, overflow."""
    window = f"{KEY_PREFIX}{key}"
    return [window, *(f"{window}{suffix}" for suffix in _SUFFIXES), due_key, *_overflow_keys(event_type)]


def is_window_key(name: str) -> bool:
    """Whether the Valkey key *name* is a throttle window (not a key's count, addresses or row template)."""
    return name.startswith(KEY_PREFIX) and not name.endswith(_SUFFIXES)


@dataclass(frozen=True, slots=True)
class Policy:
    """What belongs to a caller's keys, and how long their counts wait."""

    #: Request columns the key is built from (the same, or of one group, for every event of it):
    #: kept in the row template, so a summary row has them (from the key's last left-out event).
    key_columns: tuple[str, ...] = ()
    #: Whether the distinct addresses of the left-out events are counted (not when the key holds the address).
    addresses: bool = True
    #: How long a count waits to be written, from the key's last left-out event; at most its due index's TTL.
    count_ttl: int = COUNT_TTL_SECONDS
    #: The due index the sweep finds the key's count in (one of :data:`DUE_KEY`, :data:`PER_ADDRESS_DUE_KEY`).
    due_key: str = DUE_KEY
    #: At most this many keys wait in that index (0: no cap); past it a key outside it counts its left-out
    #: events in the overflow count of its event type.
    max_due: int = 0
    #: Whether a row that cannot be stored reopens its window (so the next event writes at once). Not for
    #: keys anyone can repeat: while the database fails, each repeat would wait for it again.
    reopen: bool = True

    def __post_init__(self) -> None:
        if self.due_key not in _DUE_INDEXES:
            raise ValueError(f"Unknown due index {self.due_key!r}")
        if not 0 < self.count_ttl <= _DUE_INDEXES[self.due_key]:
            raise ValueError(f"count_ttl must be within 1..{_DUE_INDEXES[self.due_key]} seconds for {self.due_key}")


#: The policy of keys that name no request column (``on_behalf_of_refused``).
DEFAULT_POLICY = Policy()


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
    policy: Policy = DEFAULT_POLICY


def _address(event: dict[str, Any], policy: Policy = DEFAULT_POLICY) -> str:
    """The event's address for the key's address set; '' when there is none or the policy counts none."""
    value = event.get("ip_address")
    return str(value).replace("\x00", "")[:_ADDRESS_MAX] if value and policy.addresses else ""


def _template(event: dict[str, Any], policy: Policy = DEFAULT_POLICY) -> str:
    """The event without its count and its request columns (but the key's), as JSON: what a summary row is made of."""
    dropped = set(_REQUEST_COLUMNS) - set(policy.key_columns)
    row = {k: v for k, v in event.items() if k not in dropped}
    row["details"] = {k: v for k, v in (event.get("details") or {}).items() if k not in _COUNT_DETAILS}
    return json.dumps(row, default=str)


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


async def admit(
    key: str, event: dict[str, Any], wait: float = VALKEY_TIMEOUT_SECONDS, policy: Policy = DEFAULT_POLICY
) -> Admission | None:
    """None when *event* is left out under *key*; else its :class:`Admission`.

    *event* is the full row (``event_type``, columns, ``details``, request
    columns). Atomic in Valkey, so concurrent requests write one row per
    window between them. When Valkey cannot be asked or does not answer
    within *wait* seconds the event is admitted as it is. (A script that
    ran all the same, after the wait was given up, may have taken a count
    that is then not written: the one case where a count can be lost.)
    """
    mark = secrets.token_hex(8)
    try:
        redis = await get_redis()
        answer = redis.eval(
            _ADMIT,
            8,
            *_keys(key, policy.due_key, str(event.get("event_type", ""))),
            mark,
            WINDOW_SECONDS,
            policy.count_ttl,
            MAX_ADDRESSES,
            _template(event, policy),
            _address(event, policy),
            key,
            _DUE_INDEXES[policy.due_key],
            policy.max_due,
            str(event.get("event_type", "")),
            _address(event),
        )
        result = await asyncio.wait_for(answer, wait)
    except Exception:
        logger.debug("Audit throttle unavailable; writing the row", exc_info=True)
        return Admission(key=key, row=event, policy=policy)
    if result is None:
        return None
    suppressed, addresses = int(result[0]), tuple(result[1])
    return Admission(
        key=key,
        row=_with_count(event, suppressed, addresses),
        mark=mark,
        suppressed=suppressed,
        addresses=addresses,
        policy=policy,
    )


async def _give_back(
    key: str,
    mark: str,
    events: int,
    template: str,
    addresses: Iterable[str],
    policy: Policy = DEFAULT_POLICY,
    count_ttl: int | None = None,
) -> None:
    """Add *events* and their *addresses* to *key*'s count and reopen its window if it still holds *mark*.

    The count waits *count_ttl* seconds (the policy's when None), or longer if it already does. When the
    key's full due index cannot take it, the events go to the overflow count of the template's event type.
    """
    event_type = str(json.loads(template).get("event_type", ""))
    try:
        redis = await get_redis()
        answer = redis.eval(
            _RESTORE,
            8,
            *_keys(key, policy.due_key, event_type),
            mark,
            events,
            policy.count_ttl if count_ttl is None else count_ttl,
            MAX_ADDRESSES,
            template,
            key,
            _DUE_INDEXES[policy.due_key],
            policy.max_due,
            event_type,
            *dict.fromkeys(addresses),
        )
        await asyncio.wait_for(answer, HELD_VALKEY_TIMEOUT_SECONDS)
    except Exception:
        logger.warning("Audit throttle: could not give back %d event(s) of an unwritten row", events, exc_info=True)


async def restore(admission: Admission) -> None:
    """Give back what *admission* took, its row not being stored; never raises.

    Its count goes back to the key with one more for the lost event itself,
    their addresses with it, and the window the admission opened is
    reopened (unless the policy says not to), so the key's next event (or
    :func:`sweep`) writes them.
    """
    if admission.mark is None:
        return  # Valkey was not asked: it took nothing
    policy = admission.policy
    own = _address(admission.row, policy)
    addresses = (*admission.addresses, own) if own else admission.addresses
    template = _template(admission.row, policy)
    mark = admission.mark if policy.reopen else ""
    await _give_back(admission.key, mark, admission.suppressed + 1, template, addresses, policy)


async def restore_all(admissions: Iterable[Admission]) -> None:
    """:func:`restore` each of *admissions* (the rows of a failed batch write), all at once."""
    await asyncio.gather(*(restore(admission) for admission in admissions))


#: A throttled event held back by a request: its key, the event, and its key's policy.
type HeldEvent = tuple[str, dict[str, Any], Policy]


async def admit_held(held: list[HeldEvent]) -> list[Admission]:
    """The held events that pass their throttle; never raises."""
    admitted: list[Admission] = []
    for key, event, policy in held:
        admission = await admit(key, event, HELD_VALKEY_TIMEOUT_SECONDS, policy)
        if admission is not None:
            admitted.append(admission)
    return admitted


async def write(
    session: AsyncSession, key: str, event_type: AuditEvent, *, policy: Policy = DEFAULT_POLICY, **fields: Any
) -> None:
    """Write a throttled audit event under *key*; see the module docstring.

    *fields* are the event's columns (``user_id``, ``project_id``,
    ``permission``, ``details``; request columns given here win over the
    bound audit context's). Outside a request the row goes through a
    session of its own on *session*'s engine, committed at once. A failure
    of Valkey or the database never raises; an unknown *event_type*, or a
    *key* ending like a key's own state (``:suppressed``, ``:ips``,
    ``:row``), does (``ValueError``). While the database fails, each repeat
    tries again, since a row that is not stored reopens its window.
    """
    from specivo.services.security_audit_service import _VALID_EVENTS, current_request_info

    if str(event_type) not in _VALID_EVENTS:
        raise ValueError(f"Unknown audit event type: {event_type!r}. Use AuditEvent enum.")
    if key.endswith(_SUFFIXES):
        raise ValueError(f"Audit throttle key {key!r} ends like a key's own state ({', '.join(_SUFFIXES)})")
    event = {"event_type": str(event_type), "details": {}, **current_request_info(), **fields}
    if _hold(key, event, policy):
        return
    admission = await admit(key, event, policy=policy)
    if admission is None:
        return
    try:
        await _write_apart(session, admission.row)
    except Exception:  # an audit write never breaks the action it records
        logger.warning("Could not write a throttled audit event", exc_info=True)
        await restore(admission)


async def write_per_address(
    session: AsyncSession, event_type: AuditEvent, name: str, *, details: dict[str, Any], **fields: Any
) -> None:
    """:func:`write` an event throttled per client address and *name*: key ``<event_type>:<address>:<name>``.

    For events anyone can repeat without an account, such as a refused
    credential: one row a minute per address and *name*. *fields* are the
    other columns, as for :func:`write`. The address is the ``ip_address``
    given in *fields*, else the bound audit context's, grouped by :func:`~specivo.core.client_ip.rate_limit_subject`
    (an IPv6 /64 is one key, so a host cannot rotate through its addresses;
    the distinct addresses of a /64 are counted). Summary rows keep
    ``ip_address``. *details* must be the same for every event of a key:
    whatever varies goes into *name*, or is left out. The keys wait in a due
    index of their own, capped (:data:`MAX_PER_ADDRESS_DUE`; when it is full,
    a key outside it is still throttled by its window, and its left-out
    events go to the overflow count of the event type, which every sweep
    writes as one row), and a row that cannot be stored gives its count
    back without reopening its window.
    Clients behind one address (a NAT, a /64, a proxy that gives no peer
    address: ``-``) share a key, so a row's count can stand for several.
    """
    from specivo.services.security_audit_service import current_request_info

    ip = fields.get("ip_address", current_request_info()["ip_address"])
    subject = rate_limit_subject(ip) if ip else "-"
    policy = Policy(
        key_columns=("ip_address",),
        addresses=subject != ip and ip is not None,
        count_ttl=PER_ADDRESS_COUNT_TTL_SECONDS,
        due_key=PER_ADDRESS_DUE_KEY,
        max_due=MAX_PER_ADDRESS_DUE,
        reopen=False,
    )
    key = f"{event_type}:{subject}:{name}"
    await write(session, key, event_type, policy=policy, details=details, **fields)


def _hold(key: str, event: dict[str, Any], policy: Policy) -> bool:
    """Keep the event back on the request's audit context; False outside one."""
    from specivo.services.security_audit_service import held_throttled_events

    held = held_throttled_events()
    if held is None or len(held) >= MAX_HELD:
        return False
    held.append((key, event, policy))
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
    #: How long the count had left to wait when it was taken; a count given back waits no longer.
    count_ttl: int

    def summary(self) -> dict[str, Any]:
        row = _with_count(self.template, self.suppressed, self.addresses)
        return {**row, "details": {**row["details"], "summary": True}}


async def _claim_tail(redis: Any, key: str, due_key: str = DUE_KEY) -> _Tail | None:
    result = await redis.eval(_CLAIM_TAIL, 5, *_keys(key, due_key)[:5], key)
    if result is None:
        return None
    suppressed, template, addresses, ttl = result
    return _Tail(
        key=key,
        suppressed=int(suppressed),
        template=json.loads(template),
        addresses=tuple(addresses),
        count_ttl=min(max(int(ttl), 1), _DUE_INDEXES[due_key]),
    )


async def _due(redis: Any, due_key: str = DUE_KEY) -> list[str]:
    """The keys whose window has closed with a count waiting, oldest first, at most :data:`SWEEP_LIMIT`.

    Read from the due index, not by scanning Valkey: a key that keeps going
    is moved to its window's end when the sweep meets it, so it never holds
    back the keys that stopped. Entries older than their counts can live
    are dropped first: nothing is left to write for them.
    """
    now, _ = await redis.time()
    await redis.zremrangebyscore(due_key, "-inf", f"({now - _DUE_INDEXES[due_key]}")
    return list(await redis.zrangebyscore(due_key, "-inf", now, start=0, num=SWEEP_LIMIT))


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

    The overflow counts (events of keys a full due index could not take)
    are written first, one row per event type, every run. Then each due
    index is read apart (at most :data:`SWEEP_LIMIT` keys each), so
    per-address keys never hold back the others. Each count is taken
    atomically (a window still open, or a count already taken by the key's
    next row or by another sweep, is skipped) and its row committed on its
    own. When a row fails, its count goes back and the sweep stops: the
    database is not asked again until the next run. Never raises.
    """
    try:
        redis = await get_redis()
    except Exception:
        logger.warning("Audit throttle sweep: Valkey unavailable", exc_info=True)
        return 0
    written, stored = await _sweep_overflow(session, redis)
    for due_key in _DUE_INDEXES:
        if not stored:
            break
        count, stored = await _sweep_index(session, redis, due_key)
        written += count
    return written


async def _sweep_overflow(session: AsyncSession, redis: Any) -> tuple[int, bool]:
    """Write each overflow count as one row of its event type: how many, and False when the database refused one.

    The row has ``details["overflow"]`` and ``details["summary"]`` set, the
    count and the addresses (capped), and nothing else: it stands for
    events of many keys (addresses, reasons) a full due index turned away.
    """
    try:
        event_types = sorted(await redis.smembers(OVERFLOW_TYPES))
    except Exception:
        logger.warning("Audit throttle sweep: Valkey unavailable", exc_info=True)
        return 0, True
    written = 0
    for event_type in event_types:
        try:
            result = await redis.eval(_CLAIM_OVERFLOW, 3, *_overflow_keys(event_type), event_type)
        except Exception:
            logger.warning("Audit throttle sweep: could not take an overflow count", exc_info=True)
            continue
        if result is None:
            continue
        suppressed, addresses = int(result[0]), tuple(result[1])
        logger.warning(
            "Audit throttle: a full due index turned away %d %s event(s); written as one overflow row",
            suppressed,
            event_type,
        )
        row = _with_count({"event_type": event_type, "details": {"overflow": True}}, suppressed, addresses)
        row["details"]["summary"] = True
        if not await _store(session, row):
            await _give_back_overflow(redis, event_type, suppressed, addresses)
            return written, False
        written += 1
    return written, True


async def _give_back_overflow(redis: Any, event_type: str, events: int, addresses: tuple[str, ...]) -> None:
    try:
        await redis.eval(
            _RESTORE_OVERFLOW,
            3,
            *_overflow_keys(event_type),
            event_type,
            events,
            PER_ADDRESS_COUNT_TTL_SECONDS,
            MAX_ADDRESSES,
            *addresses,
        )
    except Exception:
        logger.warning("Audit throttle sweep: could not give back %d overflow event(s)", events, exc_info=True)


async def _sweep_index(session: AsyncSession, redis: Any, due_key: str) -> tuple[int, bool]:
    """:func:`sweep` one due index: how many rows were written, and False when the database refused one."""
    try:
        keys = await _due(redis, due_key)
    except Exception:
        logger.warning("Audit throttle sweep: Valkey unavailable", exc_info=True)
        return 0, True
    policy = Policy(
        due_key=due_key,
        count_ttl=_DUE_INDEXES[due_key],
        max_due=MAX_PER_ADDRESS_DUE if due_key == PER_ADDRESS_DUE_KEY else 0,
    )
    written = 0
    for key in keys:
        try:
            tail = await _claim_tail(redis, key, due_key)
        except Exception:
            logger.warning("Audit throttle sweep: could not take a count", exc_info=True)
            continue
        if tail is None:
            continue
        if not await _store(session, tail.summary()):
            template = json.dumps(tail.template)
            await _give_back(key, "", tail.suppressed, template, tail.addresses, policy, tail.count_ttl)
            return written, False
        written += 1
    return written, True
