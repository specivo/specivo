"""Throttled audit rows: at most one row per key and window, the rest counted with their addresses.

For events a caller can repeat without bound, such as an agent that keeps
retrying a call refused on behalf of its person (``on_behalf_of_refused``).
The first event of a key in a window (:data:`WINDOW_SECONDS`) is written;
the others in that window are only counted, with the distinct client
addresses they came from (the first ones met, and always the latest; at
most :data:`MAX_ADDRESSES`, ``"+"`` in the set marking that more were left
out) and when they happened (first and last, on Valkey's clock). The count
is written once, by whichever comes first:

- the key's next row, which carries it as ``details["suppressed"]``, the
  addresses as ``details["ips"]`` (``details["ips_omitted"]`` when the cap was
  reached) and the time span as ``details["first_at"]``/``details["last_at"]``;
- :func:`~specivo.services.audit_throttle_sweep.sweep`, run by Celery beat every :data:`SWEEP_INTERVAL_SECONDS`,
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

**Claim and acknowledge.** Taking a count moves it into a *claim*
(:data:`CLAIM_PREFIX`, found through the index :data:`CLAIMS_KEY`, at most
:data:`MAX_CLAIMS`), and its row names the claim (``details["throttle_claim"]``).
Once the row is committed the claim is dropped. A claim still there
:data:`CLAIM_TTL_SECONDS` later (the process was killed between taking and
committing, or Valkey answered after the throttle stopped waiting) is
given back by the sweep, unless a row naming it was committed: then it is
only dropped. So a count of left-out events is never lost to a killed
worker, and a committed row whose claim could not be dropped is not
counted twice. The event being written is not in the claim: like any audit
row buffered by a request, it is lost if the worker dies before the commit
(holding it too would count it twice whenever Valkey answers late).

Where the throttle cannot be exact it errs towards counting twice, never
towards losing a count: a commit that lands more than
:data:`CLAIM_TTL_SECONDS` after its claim, or one that went through but
reported a failure, is given back as well; a Valkey answer that came after
the wait leaves an event out and the row is written anyway. Only when the
claims index is full (:data:`MAX_CLAIMS`, logged) is a count taken without
a claim, and a late answer can then lose it, as before claims existed.

A policy can also set its own window (``window``, seconds) and stop counting
(``count=False``): the events left out after a key's row are then dropped,
not counted, and nothing of the key waits for the sweep. For events whose
repeats say nothing, such as the range requests of one playback
(``meeting_media_played``: one row per caller, recording, address and hour).

When Valkey cannot be asked, an event is written (losing the throttle is
better than losing the row). A policy can ask for a fallback instead
(``local_fallback``): the key's window is then kept in this process
(:data:`LOCAL_WINDOWS`, oldest dropped first), so each worker writes at
most one row per key and window while Valkey is down, and never none.
Events anyone with access can repeat at will need it (a player's range
requests, a loop of one-byte downloads): their repeats are bounded by
nothing but the throttle. A counted policy counts the events it leaves out
in this process too (:data:`LOCAL_COUNTS`, with their addresses and times)
and writes them on the key's next row in this process, whether Valkey or
the local window admits it; a count whose key is dropped from the full
table, or whose worker stops, is lost (logged when dropped). When Valkey
answered too late, the script may have opened the key's window all the
same; an uncounted admission then gives that window back (only if it
still holds its own mark), so a late answer cannot leave the rest of the
window without a row.

A caller's :class:`Policy` says what belongs to its keys. By default the
address is not part of the key (forwarded headers can influence it, and the
key must not grow with them), so the addresses are counted apart. Keys built
per client address (:func:`write_per_address`, for refused credentials) hold
the address themselves: they keep ``ip_address`` on their summary rows,
count no address set (except the distinct addresses of an IPv6 /64), and
wait a shorter time (:data:`PER_ADDRESS_COUNT_TTL_SECONDS`) for the sweep.

When the row of an admitted event cannot be stored (the database fails),
:func:`restore` gives back what the admission took: the count it carried
plus the lost event itself, and their addresses and times, go back to the
key, and the window the admission opened is reopened, so the next event (or
the sweep) writes them. The sweep restores a count whose summary row fails
the same way. Like every audit write, this never fails the action.

The window, the count, the addresses, the span and the row template live
in Valkey (the scripts are in :mod:`specivo.services.audit_throttle_lua`).
When Valkey cannot be asked the row is written: losing the throttle is
better than losing the row.

Inside an HTTP request (:func:`write`) the event is held on the request's
audit context and decided after the response, in
``AuditBatchMiddleware``, whose own session writes the rows that pass
(:func:`admit_held`) and then settles their claims (:func:`settle`). So the
request neither asks Valkey nor takes a second database connection, and a
refusal that writes a row costs the same before the response as one that
does not. Outside a request (a Celery task, a command, an MCP call answered
on another stream) the event is decided at once and written in a session
of its own on the caller's engine, never in the caller's transaction, which
a refusal rolls back.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
import weakref
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from specivo.core.client_ip import rate_limit_subject
from specivo.core.redis import get_redis
from specivo.services import audit_throttle_lua as lua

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
#: At most this many distinct client addresses are kept for one count: the first ones met, and the latest.
MAX_ADDRESSES = 10
#: How often Celery beat runs the sweep (:mod:`specivo.services.audit_throttle_sweep`): a stopped key's count
#: is written within about this long after its window closes (up to about three minutes after its last row).
SWEEP_INTERVAL_SECONDS = 120
#: Valkey key prefix: ``<prefix><key>`` is the window, the suffixes below the rest of the key's state.
KEY_PREFIX = "audit:throttle:"
COUNT_SUFFIX = ":suppressed"
ADDRESSES_SUFFIX = ":ips"
ROW_SUFFIX = ":row"
#: Hash of when the left-out events happened (``first``, ``last``) and the latest address (``ip``).
SPAN_SUFFIX = ":span"
_SUFFIXES = (COUNT_SUFFIX, ADDRESSES_SUFFIX, ROW_SUFFIX, SPAN_SUFFIX)
#: Sorted set of the keys with a count waiting, scored by when their window closes (Unix seconds).
#: Outside :data:`KEY_PREFIX` so it is never read as a key's window.
DUE_KEY = "audit:throttle-due"
#: The same for per-address keys, apart, so a spray of addresses never delays the other keys' summaries.
PER_ADDRESS_DUE_KEY = "audit:throttle-due:addr"
#: Each due index and how long its counts wait: what the index lives without a write, and the age past
#: which its entries are dropped (their counts expired).
DUE_INDEXES = {DUE_KEY: COUNT_TTL_SECONDS, PER_ADDRESS_DUE_KEY: PER_ADDRESS_COUNT_TTL_SECONDS}
#: ``<prefix><event type>`` counts the left-out events of keys a full due index could not take, and
#: ``<prefix><event type>:ips``/``:span`` their addresses (capped) and times; :data:`OVERFLOW_TYPES` lists
#: the event types with such a count. Bounded by the event types, and drained by every sweep.
OVERFLOW_PREFIX = "audit:throttle-overflow:"
OVERFLOW_TYPES = "audit:throttle-overflow"
#: ``<prefix><mark>`` holds what one taking took until its row is committed (a hash).
CLAIM_PREFIX = "audit:throttle-claim:"
#: Sorted set of the claims, scored by when the sweep gives them back (Unix seconds).
CLAIMS_KEY = "audit:throttle-claims"
#: A claim not dropped within this many seconds is given back by the sweep (unless its row is stored).
#: Longer than any live taker holds one: the sweep task's hard limit, a request's flush.
CLAIM_TTL_SECONDS = 600
#: At most this many claims wait; past it a count is taken without one (as if it could not be lost).
MAX_CLAIMS = 10_000
#: How far before a claim the sweep looks for the row that names it (clocks of Valkey and the database).
CLAIM_LOOKBACK_SECONDS = 3600
#: Member of the address set that says more addresses were left out than it holds.
_OMITTED = "+"
#: Columns that describe the request an event came from, not the event; never in a summary row.
_REQUEST_COLUMNS = ("ip_address", "request_id", "user_agent")
#: What the throttle itself puts in ``details``.
_COUNT_DETAILS = ("suppressed", "ips", "ips_omitted", "first_at", "last_at", "summary", "overflow", "throttle_claim")
_ADDRESS_MAX = 45


#: At most this many keys keep a window in this process while Valkey cannot be asked (``local_fallback``).
#: Past it the oldest is dropped: its next event is written again (more rows, never none).
MAX_LOCAL_WINDOWS = 10_000
#: Keys with a window kept in this process: key -> when it closes (monotonic seconds), oldest first.
LOCAL_WINDOWS: OrderedDict[str, float] = OrderedDict()
#: Events of counted keys left out by a window kept in this process: key -> what was left out. Only keys
#: in :data:`LOCAL_WINDOWS` have one, so it is bounded by :data:`MAX_LOCAL_WINDOWS` too.
LOCAL_COUNTS: dict[str, Taken] = {}
#: The unavailable-Valkey warning is logged at most once per this many seconds per process.
_WARN_INTERVAL_SECONDS = 60.0
_last_warning = 0.0
#: Background give-backs still running (kept so they are not collected before they finish).
_BACKGROUND: set[asyncio.Task[Any]] = set()


def _local_admit(key: str, window: int) -> bool:
    """Admit *key* unless this process holds an open window for it; open one when admitted."""
    now = time.monotonic()
    closes = LOCAL_WINDOWS.get(key)
    if closes is not None and closes > now:
        return False
    LOCAL_WINDOWS.pop(key, None)
    LOCAL_WINDOWS[key] = now + window
    while len(LOCAL_WINDOWS) > MAX_LOCAL_WINDOWS:
        dropped, _closes = LOCAL_WINDOWS.popitem(last=False)
        lost = LOCAL_COUNTS.pop(dropped, None)
        if lost is not None:
            logger.warning("Audit throttle: %d left-out event(s) counted in this process were lost", lost.events)
    return True


def _local_count(key: str, address: str) -> None:
    """Count one event *key*'s window in this process left out, from *address* ('' when not counted)."""
    at = f"{time.time():.6f}"
    LOCAL_COUNTS[key] = LOCAL_COUNTS.get(key, Taken()).plus(address, at).capped()


def _warn_unavailable() -> None:
    global _last_warning
    now = time.monotonic()
    if now - _last_warning >= _WARN_INTERVAL_SECONDS:
        _last_warning = now
        logger.warning("Audit throttle: Valkey unavailable; keeping windows in this process")


def overflow_keys(event_type: str) -> list[str]:
    """The overflow count, its addresses, its span and the list of event types with one, for *event_type*."""
    count = f"{OVERFLOW_PREFIX}{event_type}"
    return [count, f"{count}{ADDRESSES_SUFFIX}", f"{count}{SPAN_SUFFIX}", OVERFLOW_TYPES]


def state_keys(key: str, due_key: str = DUE_KEY) -> list[str]:
    """A key's window, count, addresses, row template, span, and its due index."""
    window = f"{KEY_PREFIX}{key}"
    return [window, *(f"{window}{suffix}" for suffix in _SUFFIXES), due_key]


def claim_key(mark: str) -> str:
    return f"{CLAIM_PREFIX}{mark}"


def warn_unclaimed(events: int) -> None:
    """Log a count taken without a claim (the claims index is full): a killed taker would lose it."""
    logger.warning("Audit throttle: the claims index is full; %d event(s) taken without a claim", events)


def claim_args(count_ttl: int = COUNT_TTL_SECONDS) -> list[Any]:
    """The ARGV of a script that takes a count into a claim: its TTL, the cap, how long the record lives.

    The record lives as long as the count it holds could have waited (*count_ttl*, a per-address count's hour
    rather than a week), and never less than twice the claim TTL, so the sweep always meets it.
    """
    return [CLAIM_TTL_SECONDS, MAX_CLAIMS, max(count_ttl, 2 * CLAIM_TTL_SECONDS)]


def is_window_key(name: str) -> bool:
    """Whether the Valkey key *name* is a throttle window (not a key's count, addresses, span or template)."""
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
    #: At most one row per key in this many seconds.
    window: int = WINDOW_SECONDS
    #: Whether the events left out are counted (and written later, by the key's next row or the sweep). Off
    #: for events whose repeats say nothing, such as the range requests of one playback: the key's one row
    #: per window is all that is written, and nothing waits for the sweep.
    count: bool = True
    #: While Valkey cannot be asked (or does not answer in time), keep the key's window in this process
    #: instead of writing every event; a counted policy counts the events it leaves out there too
    #: (:data:`LOCAL_COUNTS`), written on the key's next row in this process.
    local_fallback: bool = False

    def __post_init__(self) -> None:
        if self.window <= 0:
            raise ValueError("window must be at least one second")
        if self.count and self.window > self.count_ttl:
            # A count would expire before the window that holds it back closes, and be lost.
            raise ValueError("count_ttl must be at least the window when the left-out events are counted")
        if self.due_key not in DUE_INDEXES:
            raise ValueError(f"Unknown due index {self.due_key!r}")
        if not 0 < self.count_ttl <= DUE_INDEXES[self.due_key]:
            raise ValueError(f"count_ttl must be within 1..{DUE_INDEXES[self.due_key]} seconds for {self.due_key}")


#: The policy of keys that name no request column (``on_behalf_of_refused``).
DEFAULT_POLICY = Policy()


def index_policy(due_key: str) -> Policy:
    """The policy the sweep gives counts back to *due_key* with."""
    return Policy(
        due_key=due_key,
        count_ttl=DUE_INDEXES[due_key],
        max_due=MAX_PER_ADDRESS_DUE if due_key == PER_ADDRESS_DUE_KEY else 0,
    )


def _iso(stamp: str) -> str | None:
    return datetime.fromtimestamp(float(stamp), UTC).isoformat(timespec="seconds") if stamp else None


def _earliest(*stamps: str) -> str:
    """The earliest of the known *stamps* (Unix seconds as text); '' when none is known."""
    known = [stamp for stamp in stamps if stamp]
    return min(known, key=float) if known else ""


@dataclass(frozen=True, slots=True)
class Taken:
    """Left-out events taken at once: how many, their addresses, and when they happened."""

    events: int = 0
    #: The address set: the first addresses met, and ``"+"`` when some were left out.
    members: tuple[str, ...] = ()
    #: The latest address ('' when none was counted).
    latest: str = ""
    #: When the first and the last of them happened (Unix seconds on Valkey's clock; '' when not known).
    first: str = ""
    last: str = ""

    @classmethod
    def read(cls, events: Any, members: Any, latest: Any, first: Any, last: Any) -> Taken:
        """From a script's answer (members as a list, or as JSON when read from a claim)."""
        found = (json.loads(members) or ()) if isinstance(members, str) else members
        return cls(int(events), tuple(found), latest or "", first or "", last or "")

    def plus(self, address: str, at: str) -> Taken:
        """These events and one more after them, from *address* ('' when not counted) at *at*."""
        members = self.members
        if address and self.latest and self.latest != address:
            members = (*members, self.latest)
        return Taken(self.events + 1, members, address or self.latest, self.first or at, at)

    def capped(self) -> Taken:
        """The same with at most ``MAX_ADDRESSES - 1`` addresses in the set, then ``"+"`` (as the scripts keep it)."""
        real = [m for m in dict.fromkeys(self.members) if m and m != _OMITTED]
        if len(real) < MAX_ADDRESSES and _OMITTED not in self.members:
            return self
        return Taken(self.events, (*real[: MAX_ADDRESSES - 1], _OMITTED), self.latest, self.first, self.last)

    def joined(self, other: Taken) -> Taken:
        """These events and *other*'s together; the latest address is that of whichever happened last."""
        if not self.events:
            return other
        if not other.events:
            return self
        older, newer = sorted((self, other), key=lambda taken: float(taken.last or 0))
        latest = newer.latest or older.latest
        members = tuple(m for m in (*older.members, older.latest, *newer.members) if m and m != latest)
        first = _earliest(self.first, other.first)
        return Taken(self.events + other.events, members, latest, first, newer.last or older.last).capped()

    def args(self) -> list[Any]:
        """Latest address, first, last, as a script takes them."""
        return [self.latest, self.first, self.last]

    def details(self) -> dict[str, Any]:
        """What a row that carries these events adds to its ``details``."""
        found = set(self.members) | ({self.latest} if self.latest else set())
        details: dict[str, Any] = {"suppressed": self.events}
        if found - {_OMITTED}:
            details["ips"] = sorted(found - {_OMITTED})
        if _OMITTED in found:
            details["ips_omitted"] = True
        for name, stamp in (("first_at", self.first), ("last_at", self.last)):
            if stamp:
                details[name] = _iso(stamp)
        return details


@dataclass(frozen=True, slots=True)
class Admission:
    """An event let through its throttle: the row to write, and what to give back if it cannot be stored."""

    key: str
    #: The event as it is written, with the count, addresses and times of the events left out before it.
    row: dict[str, Any]
    #: The mark of the window this admission opened; None when Valkey was not asked (nothing to give back).
    mark: str | None = None
    taken: Taken = field(default_factory=Taken)
    #: When the event was admitted (Valkey's clock).
    at: str = ""
    #: Whether what it took is held in its claim (named by the mark) until the row is stored.
    claimed: bool = False
    policy: Policy = DEFAULT_POLICY

    @property
    def suppressed(self) -> int:
        return self.taken.events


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


def with_count(event: dict[str, Any], taken: Taken, claim: str | None = None) -> dict[str, Any]:
    if not taken.events:
        return event
    details = {**(event.get("details") or {}), **taken.details()}
    if claim:
        details["throttle_claim"] = claim
    return {**event, "details": details}


async def admit(
    key: str, event: dict[str, Any], wait: float = VALKEY_TIMEOUT_SECONDS, policy: Policy = DEFAULT_POLICY
) -> Admission | None:
    """None when *event* is left out under *key*; else its :class:`Admission`.

    *event* is the full row (``event_type``, columns, ``details``, request
    columns). Atomic in Valkey, so concurrent requests write one row per
    window between them. When Valkey cannot be asked or does not answer
    within *wait* seconds the event is admitted as it is (left out, logged,
    when the policy does not fail open). A script that ran
    all the same, after the wait was given up, took its count into a claim
    that nothing drops, so the sweep gives it back later.
    """
    mark = secrets.token_hex(8)
    event_type = str(event.get("event_type", ""))
    try:
        redis = await get_redis()
        answer = redis.eval(
            lua.ADMIT,
            12,
            *state_keys(key, policy.due_key),
            *overflow_keys(event_type),
            claim_key(mark),
            CLAIMS_KEY,
            mark,
            policy.window,
            policy.count_ttl,
            MAX_ADDRESSES,
            _template(event, policy),
            _address(event, policy),
            key,
            DUE_INDEXES[policy.due_key],
            policy.max_due,
            event_type,
            _address(event),
            *claim_args(policy.count_ttl),
            "1" if policy.count else "0",
        )
        result = await asyncio.wait_for(answer, wait)
    except Exception as exc:
        logger.debug("Audit throttle: no answer from Valkey", exc_info=True)
        return await _without_valkey(key, mark, event, policy, late=isinstance(exc, TimeoutError))
    if result is None:
        return None
    taken, at, claimed = Taken.read(*result[:5]), str(result[5]), bool(result[6])
    if taken.events and not claimed:
        warn_unclaimed(taken.events)
    # Events this process left out while Valkey could not be asked go on the key's next row too.
    taken = taken.joined(LOCAL_COUNTS.pop(key, Taken()))
    return Admission(
        key=key,
        row=with_count(event, taken, mark if claimed else None),
        mark=mark,
        taken=taken,
        at=at,
        claimed=claimed,
        policy=policy,
    )


async def _without_valkey(
    key: str, mark: str, event: dict[str, Any], policy: Policy, *, late: bool
) -> Admission | None:
    """The admission of an event Valkey could not decide: written, or by this process's window (``local_fallback``).

    *late*: the wait ran out, so the script may still have run and opened the
    key's window; an uncounted key gives it back (if it still holds *mark*),
    so the rest of the window is not left without a row.
    """
    if late and not policy.count:
        # In the background, with the short wait: a slow Valkey must not stall the request further.
        task = asyncio.create_task(
            give_back(key, mark, Taken(), _template(event, policy), policy, wait=VALKEY_TIMEOUT_SECONDS)
        )
        _BACKGROUND.add(task)
        task.add_done_callback(_BACKGROUND.discard)
    if policy.local_fallback:
        _warn_unavailable()
        if not _local_admit(key, policy.window):
            if policy.count:
                _local_count(key, _address(event, policy))
            return None
        taken = LOCAL_COUNTS.pop(key, Taken())
        return Admission(key=key, row=with_count(event, taken), taken=taken, at=f"{time.time():.6f}", policy=policy)
    return Admission(key=key, row=event, policy=policy)


async def run_script(script: str, keys: list[str], *args: Any, wait: float = HELD_VALKEY_TIMEOUT_SECONDS) -> Any:
    """Run *script* with a bounded wait; None when Valkey failed (logged)."""
    try:
        redis = await get_redis()
        return await asyncio.wait_for(redis.eval(script, len(keys), *keys, *args), wait)
    except Exception:
        logger.warning("Audit throttle: Valkey failed", exc_info=True)
        return None


async def give_back(
    key: str,
    mark: str,
    taken: Taken,
    template: str,
    policy: Policy = DEFAULT_POLICY,
    count_ttl: int | None = None,
    claim: str = "",
    wait: float = HELD_VALKEY_TIMEOUT_SECONDS,
) -> int | None:
    """Give *taken* back to *key*'s count and reopen its window if it still holds *mark*.

    With *claim*, only while that claim is there (it is dropped in the same
    step): 0 when it was already gone. The count waits *count_ttl* seconds
    (the policy's when None), or longer if it already does. When the key's
    full due index cannot take it, the events go to the overflow count of
    the template's event type. 1 when given back; None when Valkey failed.
    """
    event_type = str(json.loads(template).get("event_type", ""))
    result = await run_script(
        lua.RESTORE,
        [*state_keys(key, policy.due_key), *overflow_keys(event_type), claim_key(claim) if claim else "", CLAIMS_KEY],
        mark,
        taken.events,
        policy.count_ttl if count_ttl is None else count_ttl,
        MAX_ADDRESSES,
        template,
        key,
        DUE_INDEXES[policy.due_key],
        policy.max_due,
        event_type,
        *taken.args(),
        "1" if claim else "",
        *dict.fromkeys(taken.members),
        wait=wait,
    )
    return None if result is None else int(result)


async def restore(admission: Admission) -> None:
    """Give back what *admission* took, its row not being stored; never raises.

    Its count goes back to the key with one more for the lost event itself,
    their addresses and times with it, and the window the admission opened
    is reopened (unless the policy says not to), so the key's next event
    (or the sweep) writes them.
    """
    if admission.mark is None:
        # Valkey was not asked: only a count kept in this process can have been taken; it waits there again.
        if admission.taken.events:
            own = _address(admission.row, admission.policy)
            kept = admission.taken.plus(own, admission.at).joined(LOCAL_COUNTS.get(admission.key, Taken()))
            LOCAL_COUNTS[admission.key] = kept.capped()
        return
    policy = admission.policy
    own = _address(admission.row, policy)
    template = _template(admission.row, policy)
    mark = admission.mark if policy.reopen else ""
    if not policy.count:  # nothing was counted or claimed: only the window is reopened
        await give_back(admission.key, mark, Taken(), template, policy)
        return
    claim = admission.mark if admission.claimed else ""
    given = await give_back(admission.key, mark, admission.taken.plus(own, admission.at), template, policy, claim=claim)
    if given == 0:  # the sweep gave the claim back already (its TTL passed): only the lost event is left
        await give_back(admission.key, mark, Taken().plus(own, admission.at), template, policy)


async def ack(*claims: str, wait: float = VALKEY_TIMEOUT_SECONDS) -> None:
    """Drop *claims* in one call: their rows are stored. A claim left behind is dropped by the sweep, not counted."""
    if claims:
        await run_script(lua.ACK, [CLAIMS_KEY, *(claim_key(claim) for claim in claims)], wait=wait)


#: At most this many restores run at once in the process (each one or two Valkey scripts): a failed write of
#: many rows must not use up the Valkey pool (``get_redis``: 20 connections, refused past that, not queued).
RESTORE_CONCURRENCY = 4
#: One semaphore per event loop (a semaphore belongs to the loop it first waits on).
_restore_slots: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = weakref.WeakKeyDictionary()


def _restore_slot() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    slots = _restore_slots.get(loop)
    if slots is None:
        slots = _restore_slots[loop] = asyncio.Semaphore(RESTORE_CONCURRENCY)
    return slots


async def _restore_in_turn(admission: Admission) -> None:
    async with _restore_slot():
        await restore(admission)


async def settle(admissions: Iterable[Admission], *, stored: bool) -> None:
    """After writing the rows of *admissions*: drop their claims when *stored*, else give back what they took.

    Giving back runs at most :data:`RESTORE_CONCURRENCY` restores at once over the whole process.
    """
    if stored:
        await ack(*(a.mark for a in admissions if a.claimed and a.mark))
    else:
        await asyncio.gather(*(_restore_in_turn(admission) for admission in admissions))


#: A throttled event held back by a request: its key, the event, and its key's policy.
type HeldEvent = tuple[str, dict[str, Any], Policy]


async def admit_held(held: list[HeldEvent], budget: float | None = None) -> list[Admission]:
    """The held events that pass their throttle; never raises.

    With *budget*, Valkey is asked for at most that many seconds over all
    the events: once it is spent (a slow Valkey), the rest are decided
    without Valkey, as when it does not answer.
    """
    loop = asyncio.get_running_loop()
    end = None if budget is None else loop.time() + budget
    admitted: list[Admission] = []
    for key, event, policy in held:
        wait = HELD_VALKEY_TIMEOUT_SECONDS if end is None else min(HELD_VALKEY_TIMEOUT_SECONDS, end - loop.time())
        if wait > 0:
            admission = await admit(key, event, wait, policy)
        else:
            admission = await _without_valkey(key, secrets.token_hex(8), event, policy, late=False)
        if admission is not None:
            admitted.append(admission)
    return admitted


async def write(
    session: AsyncSession,
    key: str,
    event_type: AuditEvent,
    *,
    policy: Policy = DEFAULT_POLICY,
    hold: bool = True,
    **fields: Any,
) -> None:
    """Write a throttled audit event under *key*; see the module docstring.

    *fields* are the event's columns (``user_id``, ``project_id``,
    ``permission``, ``details``; request columns given here win over the
    bound audit context's). Outside a request the row goes through a
    session of its own on *session*'s engine, committed at once. A failure
    of Valkey or the database never raises; an unknown *event_type*, or a
    *key* ending like a key's own state (``:suppressed``, ``:ips``,
    ``:row``, ``:span``), does (``ValueError``). While the database fails,
    each repeat tries again, since a row that is not stored reopens its window.

    *hold* False decides and writes the row now even inside a request, before
    the response: for an event whose response may take long (a file sent),
    whose row must not wait for the transfer to end or be lost with a
    worker killed during it.
    """
    event = event_of(key, event_type, fields)
    if hold and _hold(key, event, policy):
        return
    admission = await admit(key, event, policy=policy)
    if admission is not None:
        await write_admitted(session, admission)


def event_of(key: str, event_type: AuditEvent, fields: dict[str, Any]) -> dict[str, Any]:
    """The row of an event under *key*: *fields* over the bound request columns; ``ValueError`` as :func:`write`."""
    from specivo.services.security_audit_service import _VALID_EVENTS, current_request_info

    if str(event_type) not in _VALID_EVENTS:
        raise ValueError(f"Unknown audit event type: {event_type!r}. Use AuditEvent enum.")
    if key.endswith(_SUFFIXES):
        raise ValueError(f"Audit throttle key {key!r} ends like a key's own state ({', '.join(_SUFFIXES)})")
    return {"event_type": str(event_type), "details": {}, **current_request_info(), **fields}


async def write_admitted(session: AsyncSession, admission: Admission) -> None:
    """Write *admission*'s row in a session of its own, then settle what it took; never raises."""
    try:
        await _write_apart(session, admission.row)
    except Exception:  # an audit write never breaks the action it records
        logger.warning("Could not write a throttled audit event", exc_info=True)
        await settle([admission], stored=False)
        return
    await settle([admission], stored=True)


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
