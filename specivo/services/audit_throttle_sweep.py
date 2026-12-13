"""The sweep of the audit throttle (:mod:`specivo.services.audit_throttle`): counts of keys that stopped.

Run by Celery beat every :data:`~specivo.services.audit_throttle.SWEEP_INTERVAL_SECONDS`
(``sweep-audit-throttle``). It settles the claims nobody dropped in time,
then writes the overflow counts, then one summary row per key whose window
closed with a count waiting. Claims and due keys are read in batches
(:data:`CLAIMS_LIMIT`, :data:`SWEEP_LIMIT`) until nothing is due, a batch
makes no progress, or :data:`SWEEP_BUDGET_SECONDS` have passed; the rest
waits for the next run. Stopping at any row is safe: a count taken into a
claim and not committed is given back by a later sweep. Every name of the
throttle is read through its module at call time, so a test that patches
one there patches it here too.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from specivo.services import audit_throttle as throttle
from specivo.services import audit_throttle_lua as lua

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from sqlalchemy import Select
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: At most this many due keys are read from an index at a time; the sweep reads batches until none is due.
SWEEP_LIMIT = 1000
#: At most this many claims are settled at a time (one audit log lookup per batch).
CLAIMS_LIMIT = 500
#: The sweep starts no new batch or row after this many seconds (under the task's soft time limit of 90 s);
#: what is left waits for the next run.
SWEEP_BUDGET_SECONDS = 60
#: The ``details`` key a row names its claim under (indexed by ``ix_security_audit_throttle_claim``).
CLAIM_DETAIL = "throttle_claim"


#: The clock the budget is kept on (a test can patch it here without touching the event loop's).
_clock = time.monotonic


def _in_time(deadline: float) -> bool:
    return _clock() < deadline


async def _bounded[T](call: Awaitable[T]) -> T:
    """Await a Valkey call for at most the held wait, so a Valkey that hangs cannot outlast the budget."""
    return await asyncio.wait_for(call, throttle.HELD_VALKEY_TIMEOUT_SECONDS)


@dataclass(frozen=True, slots=True)
class _Tail:
    key: str
    taken: throttle.Taken
    template: dict[str, Any]
    #: How long the count had left to wait when it was taken; a count given back waits no longer.
    count_ttl: int
    #: The claim holding it, or '' when the claims index was full.
    claim: str = ""

    def summary(self) -> dict[str, Any]:
        row = throttle.with_count(self.template, self.taken, self.claim)
        return {**row, "details": {**row["details"], "summary": True}}


async def _claim_tail(redis: Any, key: str, due_key: str = throttle.DUE_KEY) -> _Tail | None:
    mark = secrets.token_hex(8)
    result = await _bounded(
        redis.eval(
            lua.CLAIM_TAIL,
            8,
            *throttle.state_keys(key, due_key),
            throttle.claim_key(mark),
            throttle.CLAIMS_KEY,
            key,
            *throttle.claim_args(throttle.DUE_INDEXES[due_key]),
        )
    )
    if result is None:
        return None
    events, template, members, ttl, latest, first, last, claimed = result
    tail = _Tail(
        key=key,
        taken=throttle.Taken.read(events, members, latest, first, last),
        template=json.loads(template),
        count_ttl=min(max(int(ttl), 1), throttle.DUE_INDEXES[due_key]),
        claim=mark if claimed else "",
    )
    if not claimed:
        throttle.warn_unclaimed(tail.taken.events)
    return tail


async def _due(redis: Any, due_key: str = throttle.DUE_KEY) -> list[str]:
    """The keys whose window has closed with a count waiting, oldest first: one batch, at most :data:`SWEEP_LIMIT`.

    Read from the due index, not by scanning Valkey: a key that keeps going
    is moved to its window's end when the sweep meets it, so it never holds
    back the keys that stopped. Entries older than their counts can live
    are dropped first: nothing is left to write for them.
    """
    now, _ = await _bounded(redis.time())
    expired = await _bounded(redis.zremrangebyscore(due_key, "-inf", f"({now - throttle.DUE_INDEXES[due_key]}"))
    if expired:
        logger.warning("Audit throttle sweep: %d count(s) in %s expired before they were written", expired, due_key)
    return list(await _bounded(redis.zrangebyscore(due_key, "-inf", now, start=0, num=SWEEP_LIMIT)))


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

    First the claims nobody dropped in time are settled (:func:`_reclaim`;
    when that fails the rest of the run goes on).
    Then the overflow counts (events of keys a full due index could not
    take) are written, one row per event type, every run. Then the due
    indexes are read a batch each in turn (:func:`_sweep_indexes`), so
    per-address keys never hold back the others. Each count is taken
    atomically (a window still open, or a count already taken by the key's
    next row or by another sweep, is skipped) and its row committed on its
    own. When the database fails, a count goes back and the sweep stops:
    the database is not asked again until the next run. After
    :data:`SWEEP_BUDGET_SECONDS` no new row is started. Never raises.
    """
    try:
        redis = await throttle.get_redis()
    except Exception:
        logger.warning("Audit throttle sweep: Valkey unavailable", exc_info=True)
        return 0
    deadline = _clock() + SWEEP_BUDGET_SECONDS
    await _reclaim(session, redis, deadline)
    written, stored = await _sweep_overflow(session, redis, deadline)
    if stored:
        written += await _sweep_indexes(session, redis, deadline)
    if not _in_time(deadline):
        logger.warning("Audit throttle sweep: out of time after %d row(s); the rest waits for the next run", written)
    return written


@dataclass(frozen=True, slots=True)
class _Claim:
    """A claim the sweep met past its TTL, as recorded in Valkey."""

    mark: str
    #: ``key`` (a key's count) or ``overflow`` (an event type's overflow count).
    kind: str
    #: The throttle key, or the event type of an overflow count.
    key: str
    due: str
    count_ttl: int
    taken: throttle.Taken
    template: str
    at: float

    @classmethod
    def read(cls, mark: str, record: dict[str, str]) -> _Claim:
        return cls(
            mark=mark,
            kind=record["kind"],
            key=record["key"],
            due=record.get("due", ""),
            count_ttl=max(int(record.get("ttl") or 1), 1),
            taken=throttle.Taken.read(
                record["n"], record.get("ips") or "[]", record.get("ip"), record.get("first"), record.get("last")
            ),
            template=record.get("row", ""),
            at=float(record["at"]),
        )

    async def give_back(self) -> None:
        """Give what the claim holds back to its key (or its overflow count), dropping the claim."""
        if self.kind == "overflow":
            given = await _give_back_overflow(self.key, self.taken, claim=self.mark)
        elif self.due in throttle.DUE_INDEXES and self.template:
            policy = throttle.index_policy(self.due)
            ttl = min(self.count_ttl, throttle.DUE_INDEXES[self.due])
            given = await throttle.give_back(self.key, "", self.taken, self.template, policy, ttl, claim=self.mark)
        else:
            logger.warning("Audit throttle: dropping a claim of %d event(s) with nowhere to go", self.taken.events)
            await throttle.ack(self.mark, wait=throttle.HELD_VALKEY_TIMEOUT_SECONDS)
            return
        if given:
            logger.warning("Audit throttle: gave back %d event(s) of an unfinished claim", self.taken.events)


async def _due_claims(redis: Any) -> tuple[list[str], list[_Claim]]:
    """One batch of the claims past their TTL (at most :data:`CLAIMS_LIMIT`): their names, and those that can be read.

    Entries whose record expired are dropped. A record that cannot be read
    is logged and put back by one claim TTL, so it never blocks the others.
    """
    seconds, micro = await _bounded(redis.time())
    now = seconds + micro / 1_000_000
    names = list(await _bounded(redis.zrangebyscore(throttle.CLAIMS_KEY, "-inf", now, start=0, num=CLAIMS_LIMIT)))
    async with redis.pipeline(transaction=False) as pipe:
        for name in names:
            pipe.hgetall(name)
        records = await _bounded(pipe.execute()) if names else []
    claims: list[_Claim] = []
    for name, record in zip(names, records, strict=True):
        if not record:
            await _bounded(redis.zrem(throttle.CLAIMS_KEY, name))
            continue
        try:
            claims.append(_Claim.read(name.removeprefix(throttle.CLAIM_PREFIX), record))
        except KeyError, TypeError, ValueError:
            logger.warning("Audit throttle sweep: unreadable claim %s; trying again later", name, exc_info=True)
            await _bounded(redis.zadd(throttle.CLAIMS_KEY, {name: now + throttle.CLAIM_TTL_SECONDS}))
    return names, claims


async def _stored_claims(session: AsyncSession, claims: list[_Claim]) -> set[str]:
    """The marks among *claims* that a committed audit row names (:func:`claims_lookup`)."""
    found = set((await session.execute(claims_lookup(claims))).scalars())
    await session.commit()
    return found


def claims_lookup(claims: list[_Claim]) -> Select[str]:
    """The statement finding the committed rows that name one of *claims*.

    Read through the partial expression index ``ix_security_audit_throttle_claim``
    (``(details->>'throttle_claim') WHERE details ? 'throttle_claim'``): the
    key is written as a literal, not a parameter, so the planner matches the
    index expression and its predicate in a generic plan too.
    """
    from sqlalchemy import Text, literal_column, select

    from specivo.models.security_audit import SecurityAuditLog

    name = literal_column(f"'{CLAIM_DETAIL}'", Text)
    mark = SecurityAuditLog.details.op("->>", return_type=Text)(name)
    # A row is committed after its claim and, short of the late commit counted twice by design, within
    # the claim's TTL: the lookup reads only that stretch of the log (with a margin for the clocks).
    margin = throttle.CLAIM_LOOKBACK_SECONDS
    since = datetime.fromtimestamp(min(claim.at for claim in claims) - margin, UTC)
    until = datetime.fromtimestamp(max(claim.at for claim in claims) + throttle.CLAIM_TTL_SECONDS + margin, UTC)
    return select(mark).where(
        SecurityAuditLog.details.op("?", is_comparison=True)(name),
        mark.in_([claim.mark for claim in claims]),
        SecurityAuditLog.created_at.between(since, until),
    )


async def _reclaim(session: AsyncSession, redis: Any, deadline: float) -> None:
    """Settle the claims nobody dropped in time, a batch at a time; never raises.

    A claim whose row was committed is dropped (its taker could not drop
    it); any other is given back to its key, which writes it later. Two
    sweeps at once give a claim back once: the give-back drops it in the
    same step and does nothing when it is gone. When the database cannot
    be asked nothing more is settled: the claims wait for the next run.
    Batches are read until none is full, one reads the same claims as the
    last (every give-back of it failed), or *deadline* has passed.
    """
    previous: list[str] = []
    while _in_time(deadline):
        try:
            names, claims = await _due_claims(redis)
        except Exception:
            logger.warning("Audit throttle sweep: could not read the claims", exc_info=True)
            return
        if not names or names == previous:
            return
        if claims and not await _settle(session, claims, deadline):
            return
        if len(names) < CLAIMS_LIMIT:
            return
        previous = names


async def _settle(session: AsyncSession, claims: list[_Claim], deadline: float) -> bool:
    """Drop the claims whose rows were committed, give back the others; False when the log cannot be asked."""
    try:
        stored = await _stored_claims(session, claims)
    except Exception:
        logger.warning("Audit throttle sweep: could not check claims against the audit log", exc_info=True)
        await session.rollback()
        return False
    await throttle.ack(
        *(claim.mark for claim in claims if claim.mark in stored), wait=throttle.HELD_VALKEY_TIMEOUT_SECONDS
    )
    for claim in claims:
        if not _in_time(deadline):
            break
        if claim.mark in stored:
            continue
        try:
            await claim.give_back()
        except Exception:
            logger.warning("Audit throttle sweep: could not give back claim %s", claim.mark, exc_info=True)
    return True


async def _sweep_overflow(session: AsyncSession, redis: Any, deadline: float) -> tuple[int, bool]:
    """Write each overflow count as one row of its event type: how many, and False when the database refused one.

    The row has ``details["overflow"]`` and ``details["summary"]`` set, the
    count, the addresses (capped) and the time span, and nothing else: it
    stands for events of many keys (addresses, reasons) a full due index
    turned away.
    """
    try:
        event_types = sorted(await _bounded(redis.smembers(throttle.OVERFLOW_TYPES)))
    except Exception:
        logger.warning("Audit throttle sweep: Valkey unavailable", exc_info=True)
        return 0, True
    written = 0
    for event_type in event_types:
        if not _in_time(deadline):
            break
        mark = secrets.token_hex(8)
        keys = [*throttle.overflow_keys(event_type), throttle.claim_key(mark), throttle.CLAIMS_KEY]
        try:
            result = await _bounded(
                redis.eval(
                    lua.CLAIM_OVERFLOW,
                    6,
                    *keys,
                    event_type,
                    *throttle.claim_args(throttle.PER_ADDRESS_COUNT_TTL_SECONDS),
                    throttle.PER_ADDRESS_COUNT_TTL_SECONDS,
                )
            )
        except Exception:
            logger.warning("Audit throttle sweep: could not take an overflow count", exc_info=True)
            continue
        if result is None:
            continue
        taken, claim = throttle.Taken.read(*result[:5]), mark if result[5] else ""
        if not claim:
            throttle.warn_unclaimed(taken.events)
        logger.warning(
            "Audit throttle: a full due index turned away %d %s event(s); written as one overflow row",
            taken.events,
            event_type,
        )
        row = throttle.with_count({"event_type": event_type, "details": {"overflow": True}}, taken, claim)
        row["details"]["summary"] = True
        if not await _store(session, row):
            await _give_back_overflow(event_type, taken, claim=claim)
            return written, False
        await _ack(claim)
        written += 1
    return written, True


async def _ack(claim: str) -> None:
    if claim:
        await throttle.ack(claim, wait=throttle.HELD_VALKEY_TIMEOUT_SECONDS)


async def _give_back_overflow(event_type: str, taken: throttle.Taken, claim: str = "") -> int | None:
    """Give *taken* back to *event_type*'s overflow count; as :func:`~specivo.services.audit_throttle.give_back`."""
    result = await throttle.run_script(
        lua.RESTORE_OVERFLOW,
        [*throttle.overflow_keys(event_type), throttle.claim_key(claim) if claim else "", throttle.CLAIMS_KEY],
        event_type,
        taken.events,
        throttle.PER_ADDRESS_COUNT_TTL_SECONDS,
        throttle.MAX_ADDRESSES,
        *taken.args(),
        "1" if claim else "",
        *dict.fromkeys(taken.members),
    )
    return None if result is None else int(result)


async def _sweep_indexes(session: AsyncSession, redis: Any, deadline: float) -> int:
    """Read the due indexes a batch each in turn until none has keys left to write; how many rows were written.

    An index is done when its batch was not full (everything due was read),
    when it reads the same keys as its last batch (no progress: each of them
    failed to be taken, and stays in the index for the next run), or when
    Valkey fails. The sweep stops when the database refuses a row or
    *deadline* has passed.
    """
    last: dict[str, list[str]] = {due_key: [] for due_key in throttle.DUE_INDEXES}
    written = 0
    while last and _in_time(deadline):
        for due_key in list(last):
            keys = await _next_batch(redis, due_key, last[due_key])
            if not keys:
                del last[due_key]
                continue
            count, stored = await _sweep_batch(session, redis, due_key, keys, deadline)
            written += count
            if not stored or not _in_time(deadline):
                return written
            if len(keys) < SWEEP_LIMIT:
                del last[due_key]
            else:
                last[due_key] = keys
    return written


async def _next_batch(redis: Any, due_key: str, last: list[str]) -> list[str]:
    """The next batch of *due_key*; empty when nothing is due, it holds the same keys as *last*, or Valkey failed."""
    try:
        keys = await _due(redis, due_key)
    except Exception:
        logger.warning("Audit throttle sweep: Valkey unavailable", exc_info=True)
        return []
    return [] if keys == last else keys


async def _sweep_batch(
    session: AsyncSession, redis: Any, due_key: str, keys: list[str], deadline: float
) -> tuple[int, bool]:
    """Write the counts of *keys* of *due_key*: how many rows were written, and False when the database refused one."""
    written = 0
    for key in keys:
        if not _in_time(deadline):
            break
        try:
            tail = await _claim_tail(redis, key, due_key)
        except Exception:
            logger.warning("Audit throttle sweep: could not take a count", exc_info=True)
            continue
        if tail is None:
            continue
        if not await _store(session, tail.summary()):
            template = json.dumps(tail.template)
            policy = throttle.index_policy(due_key)
            await throttle.give_back(key, "", tail.taken, template, policy, tail.count_ttl, claim=tail.claim)
            return written, False
        await _ack(tail.claim)
        written += 1
    return written, True
