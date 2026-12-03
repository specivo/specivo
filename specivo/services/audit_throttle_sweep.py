"""The sweep of the audit throttle (:mod:`specivo.services.audit_throttle`): counts of keys that stopped.

Run by Celery beat every :data:`~specivo.services.audit_throttle.SWEEP_INTERVAL_SECONDS`
(``sweep-audit-throttle``). It settles the claims nobody dropped in time,
then writes the overflow counts, then one summary row per key whose window
closed with a count waiting. Every name of the throttle is read through its
module at call time, so a test that patches one there patches it here too.
"""

from __future__ import annotations

import json
import logging
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from specivo.services import audit_throttle as throttle
from specivo.services import audit_throttle_lua as lua

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: At most this many counts are written per run and index (and claims settled); the rest wait.
SWEEP_LIMIT = 1000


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
    result = await redis.eval(
        lua.CLAIM_TAIL,
        8,
        *throttle.state_keys(key, due_key),
        throttle.claim_key(mark),
        throttle.CLAIMS_KEY,
        key,
        *throttle.claim_args(),
    )
    if result is None:
        return None
    events, template, members, ttl, latest, first, last, claimed = result
    return _Tail(
        key=key,
        taken=throttle.Taken.read(events, members, latest, first, last),
        template=json.loads(template),
        count_ttl=min(max(int(ttl), 1), throttle.DUE_INDEXES[due_key]),
        claim=mark if claimed else "",
    )


async def _due(redis: Any, due_key: str = throttle.DUE_KEY) -> list[str]:
    """The keys whose window has closed with a count waiting, oldest first, at most :data:`SWEEP_LIMIT`.

    Read from the due index, not by scanning Valkey: a key that keeps going
    is moved to its window's end when the sweep meets it, so it never holds
    back the keys that stopped. Entries older than their counts can live
    are dropped first: nothing is left to write for them.
    """
    now, _ = await redis.time()
    await redis.zremrangebyscore(due_key, "-inf", f"({now - throttle.DUE_INDEXES[due_key]}")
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

    First the claims nobody dropped in time are settled (:func:`_reclaim`).
    Then the overflow counts (events of keys a full due index could not
    take) are written, one row per event type, every run. Then each due
    index is read apart (at most :data:`SWEEP_LIMIT` keys each), so
    per-address keys never hold back the others. Each count is taken
    atomically (a window still open, or a count already taken by the key's
    next row or by another sweep, is skipped) and its row committed on its
    own. When the database fails, a count goes back and the sweep stops:
    the database is not asked again until the next run. Never raises.
    """
    try:
        redis = await throttle.get_redis()
    except Exception:
        logger.warning("Audit throttle sweep: Valkey unavailable", exc_info=True)
        return 0
    if not await _reclaim(session, redis):
        return 0
    written, stored = await _sweep_overflow(session, redis)
    for due_key in throttle.DUE_INDEXES:
        if not stored:
            break
        count, stored = await _sweep_index(session, redis, due_key)
        written += count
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
            await _give_back_overflow(self.key, self.taken, claim=self.mark)
        elif self.due in throttle.DUE_INDEXES:
            policy = throttle.index_policy(self.due)
            ttl = min(self.count_ttl, throttle.DUE_INDEXES[self.due])
            await throttle.give_back(self.key, "", self.taken, self.template, policy, ttl, claim=self.mark)
        else:  # nothing it could go back to
            await throttle.ack(self.mark)


async def _due_claims(redis: Any) -> list[_Claim]:
    """The claims past their TTL (at most :data:`SWEEP_LIMIT`); entries whose record expired are dropped."""
    seconds, micro = await redis.time()
    now = seconds + micro / 1_000_000
    names = list(await redis.zrangebyscore(throttle.CLAIMS_KEY, "-inf", now, start=0, num=SWEEP_LIMIT))
    claims: list[_Claim] = []
    for name in names:
        record = await redis.hgetall(name)
        if not record:
            await redis.zrem(throttle.CLAIMS_KEY, name)
            continue
        claims.append(_Claim.read(name.removeprefix(throttle.CLAIM_PREFIX), record))
    return claims


async def _stored_claims(session: AsyncSession, claims: list[_Claim]) -> set[str]:
    """The marks among *claims* that a committed audit row names."""
    from sqlalchemy import select

    from specivo.models.security_audit import SecurityAuditLog

    mark = SecurityAuditLog.details["throttle_claim"].astext
    since = datetime.fromtimestamp(min(claim.at for claim in claims) - throttle.CLAIM_LOOKBACK_SECONDS, UTC)
    stmt = select(mark).where(SecurityAuditLog.created_at >= since, mark.in_([claim.mark for claim in claims]))
    found = set((await session.execute(stmt)).scalars())
    await session.commit()
    return found


async def _reclaim(session: AsyncSession, redis: Any) -> bool:
    """Settle the claims nobody dropped in time: False when the database could not be asked.

    A claim whose row was committed is dropped (its taker could not drop
    it); any other is given back to its key, which writes it later. Two
    sweeps at once give a claim back once: the give-back drops it in the
    same step and does nothing when it is gone.
    """
    try:
        claims = await _due_claims(redis)
    except Exception:
        logger.warning("Audit throttle sweep: could not read the claims", exc_info=True)
        return True
    if not claims:
        return True
    try:
        stored = await _stored_claims(session, claims)
    except Exception:
        logger.warning("Audit throttle sweep: could not check claims against the audit log", exc_info=True)
        await session.rollback()
        return False
    for claim in claims:
        if claim.mark in stored:
            await throttle.ack(claim.mark)
        else:
            logger.warning("Audit throttle: giving back %d event(s) of an unfinished claim", claim.taken.events)
            await claim.give_back()
    return True


async def _sweep_overflow(session: AsyncSession, redis: Any) -> tuple[int, bool]:
    """Write each overflow count as one row of its event type: how many, and False when the database refused one.

    The row has ``details["overflow"]`` and ``details["summary"]`` set, the
    count, the addresses (capped) and the time span, and nothing else: it
    stands for events of many keys (addresses, reasons) a full due index
    turned away.
    """
    try:
        event_types = sorted(await redis.smembers(throttle.OVERFLOW_TYPES))
    except Exception:
        logger.warning("Audit throttle sweep: Valkey unavailable", exc_info=True)
        return 0, True
    written = 0
    for event_type in event_types:
        mark = secrets.token_hex(8)
        keys = [*throttle.overflow_keys(event_type), throttle.claim_key(mark), throttle.CLAIMS_KEY]
        try:
            result = await redis.eval(
                lua.CLAIM_OVERFLOW,
                6,
                *keys,
                event_type,
                *throttle.claim_args(),
                throttle.PER_ADDRESS_COUNT_TTL_SECONDS,
            )
        except Exception:
            logger.warning("Audit throttle sweep: could not take an overflow count", exc_info=True)
            continue
        if result is None:
            continue
        taken, claim = throttle.Taken.read(*result[:5]), mark if result[5] else ""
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
        if claim:
            await throttle.ack(claim)
        written += 1
    return written, True


async def _give_back_overflow(event_type: str, taken: throttle.Taken, claim: str = "") -> None:
    await throttle.run_script(
        lua.RESTORE_OVERFLOW,
        [*throttle.overflow_keys(event_type), throttle.claim_key(claim) if claim else "", throttle.CLAIMS_KEY],
        event_type,
        taken.events,
        throttle.PER_ADDRESS_COUNT_TTL_SECONDS,
        throttle.MAX_ADDRESSES,
        *taken.args(),
        "1" if claim else "",
        *taken.members,
    )


async def _sweep_index(session: AsyncSession, redis: Any, due_key: str) -> tuple[int, bool]:
    """:func:`sweep` one due index: how many rows were written, and False when the database refused one."""
    try:
        keys = await _due(redis, due_key)
    except Exception:
        logger.warning("Audit throttle sweep: Valkey unavailable", exc_info=True)
        return 0, True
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
            policy = throttle.index_policy(due_key)
            await throttle.give_back(key, "", tail.taken, template, policy, tail.count_ttl, claim=tail.claim)
            return written, False
        if tail.claim:
            await throttle.ack(tail.claim)
        written += 1
    return written, True
