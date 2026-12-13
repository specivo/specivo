"""Throttled audit rows per client address, with the distinct addresses of one caller capped.

Some events are throttled per client address on purpose, so that using a
second address leaves a row of its own (``meeting_media_played``: per user,
API key, recording, address group and hour). A caller with many addresses
(an IPv6 /48 holds about 65,000 /64 groups, and a ``TRUSTED_PROXY_HOPS``
set too high lets a client choose its address) could then write a row per
address. :func:`write_first_addresses` writes the first :data:`MAX_ADDRESS_ROWS`
addresses of a caller's window as rows of their own and folds the rest into
one throttled key per caller (*spread_key*, counted with their addresses as
any throttled key: the first of them a row with ``details["address_cap"]``,
the others ``suppressed`` with ``ips`` on its next row or the sweep's summary).

The distinct addresses are counted in Valkey (:data:`SPREAD_PREFIX`, one
set per caller window of at most :data:`MAX_ADDRESS_ROWS` addresses,
expiring with it). An address is counted once: repeats from it (a player's
range requests, or its window opened again after a failed row) keep its
place. When Valkey cannot be asked, the per-address key's own
fallback decides and the row is written: the cap needs Valkey.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from specivo.services import audit_throttle

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.services.security_audit_service import AuditEvent

#: At most this many distinct addresses of one caller window are written as rows of their own.
MAX_ADDRESS_ROWS = 10
#: Valkey key prefix of the per-caller address sets (outside the throttle's own key space).
SPREAD_PREFIX = "audit:throttle-spread:"

# KEYS: [1] the caller window's set of addresses. ARGV: [1] its TTL, [2] the cap, [3] this address.
# The number of addresses up to this one: its place when already in the set; cap + 1 past the cap (the set
# never holds more than the cap); else its place once added.
_COUNT_ADDRESS = """
if redis.call('SISMEMBER', KEYS[1], ARGV[3]) == 1 then return redis.call('SCARD', KEYS[1]) end
local n = redis.call('SCARD', KEYS[1])
if n >= tonumber(ARGV[2]) then return n + 1 end
redis.call('SADD', KEYS[1], ARGV[3])
if n == 0 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
return n + 1
"""


async def write_first_addresses(
    session: AsyncSession,
    key: str,
    spread_key: str,
    event_type: AuditEvent,
    *,
    policy: audit_throttle.Policy,
    spread_policy: audit_throttle.Policy,
    **fields: Any,
) -> None:
    """Write an event throttled under the per-address *key*, its caller's addresses capped (module docstring).

    *spread_key* names the caller's window (no address in it); its address set
    lives as long as *policy*'s window. *fields* are the event's columns as
    for :func:`audit_throttle.write`. Decided and written now (never held), in
    a session of its own; never raises for Valkey or the database (``ValueError`` for a counted *policy*).
    """
    if policy.count:
        # A counted key's admission carries a count that the cap would drop with its row.
        raise ValueError("write_first_addresses needs an uncounted per-address policy (count=False)")
    event = audit_throttle.event_of(key, event_type, fields)
    admission = await audit_throttle.admit(key, event, policy=policy)
    if admission is None:
        return
    if admission.mark is not None and await _addresses(spread_key, key, policy.window) > MAX_ADDRESS_ROWS:
        # Past the cap: nothing was counted or claimed for this address's key, so the row is not written and
        # the event goes to the caller's own key, which counts it with its address.
        details = {**fields.get("details", {}), "address_cap": MAX_ADDRESS_ROWS}
        await audit_throttle.write(
            session, spread_key, event_type, policy=spread_policy, hold=False, **{**fields, "details": details}
        )
        return
    await audit_throttle.write_admitted(session, admission)


async def _addresses(spread_key: str, address_key: str, ttl: int) -> int:
    """How many addresses of the caller's window come up to this one (*address_key*); 0 when Valkey failed.

    An address already counted keeps its place, so an address whose window opens again (its row failed and
    was given back) never pushes a real address past the cap.
    """
    result = await audit_throttle.run_script(
        _COUNT_ADDRESS,
        [f"{SPREAD_PREFIX}{spread_key}"],
        ttl,
        MAX_ADDRESS_ROWS,
        address_key,
        wait=audit_throttle.VALKEY_TIMEOUT_SECONDS,
    )
    return 0 if result is None else int(result)
