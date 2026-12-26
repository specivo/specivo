"""Bounded retries of repository webhook deliveries: the sweeper's claim, backoff, and failure records.

Forges do not resend a failed delivery, so Specivo retries it itself, for
every delivery kind. Two columns on ``repository_deliveries`` drive it:

- ``attempts``: the tries the sweeper has claimed. The first try, queued by
  the hook endpoint right after the delivery arrived, is not counted.
- ``next_attempt_at``: when an ``accepted`` row is due again. A new row is
  due :data:`~specivo.core.constants.REPOSITORY_SWEEP_AGE_SECONDS` after it
  arrived, in case its task was lost; a failed try or the hourly window of
  issue mirroring moves it later.

A row waiting for a retry or for the hourly window stays ``accepted``, with
``detail`` saying why; ``failed`` is final.

**The claim** (:func:`claim_due`) is one ``UPDATE ... WHERE id IN (SELECT ...
FOR UPDATE SKIP LOCKED) RETURNING``: it counts the attempt and moves
``next_attempt_at`` by the backoff *before* the task runs, then the caller
commits and queues the rows. A worker that dies mid-way has therefore still
used up its attempt. A row whose tries are used up is marked ``failed`` by
the claim instead of being queued again.

**A task carries the attempt it was queued for.** ``process_delivery`` takes
a row that is not due yet only from the task of its current attempt
(:func:`is_due`), so a stale or duplicated task never runs a row that waits
for its backoff or its hourly window.

**Errors** (:func:`classify`): temporary ones are retried with the backoff
:data:`~specivo.core.constants.REPOSITORY_RETRY_BACKOFF_SECONDS` (deadlock
40P01, serialization 40001, lock timeout 55P03, statement cancelled 57014,
and a lost connection); everything else is permanent and ends the row as
``failed`` with the cause in the delivery log. After
:data:`~specivo.core.constants.REPOSITORY_RETRY_MAX_ATTEMPTS` tries a row is
``failed`` whatever the error.

**Recording** (:func:`record_failure`, :func:`defer`, :func:`drop`) happens
after the caller rolled the failed work back, in a new transaction: a broken
connection is replaced on rollback, so the record never goes through the
connection that failed. When that write fails too, it is logged and the
claim has already counted the attempt.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import case, func, literal, select, update
from sqlalchemy.exc import DBAPIError, IntegrityError, InterfaceError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import (
    REPOSITORY_RETRY_BACKOFF_SECONDS,
    REPOSITORY_RETRY_MAX_ATTEMPTS,
    REPOSITORY_SWEEP_BATCH,
)
from specivo.core.error_text import describe_error
from specivo.core.exceptions import AppError
from specivo.core.utils import utcnow
from specivo.models.repository import DELIVERY_ACCEPTED, DELIVERY_FAILED, DELIVERY_IGNORED, RepositoryDelivery

logger = logging.getLogger(__name__)

#: SQLSTATEs a retry can fix: deadlock, serialization failure, lock not available, statement cancelled.
TEMPORARY_SQLSTATES = frozenset({"40P01", "40001", "55P03", "57014"})

TEMPORARY = "temporary"
PERMANENT = "permanent"

#: ``repository_deliveries.reason`` codes written here.
REASON_TEMPORARY = "temporary_error"
REASON_PERMANENT = "permanent_error"
REASON_EXHAUSTED = "attempts_exhausted"
REASON_HOURLY_LIMIT = "hourly_limit"
REASON_BACKLOG_FULL = "backlog_full"

_DETAIL_MAX_LENGTH = 1000


class DeliveryDeferred(Exception):  # noqa: N818 - a signal, not an error
    """Raised by a handler to give the row back until *until*: the transaction is rolled back, nothing is counted.

    Issue mirroring raises it when the integration's hourly budget is spent.
    """

    def __init__(self, until: datetime, detail: str, *, reason: str = REASON_HOURLY_LIMIT) -> None:
        super().__init__(detail)
        self.until = until
        self.detail = detail
        self.reason = reason


@dataclass(frozen=True, slots=True)
class Outcome:
    """What a failure record did to the row: its status (``accepted`` while it waits) and the log line."""

    status: str
    detail: str
    reason: str


def backoff_seconds(attempts: int) -> int:
    """The wait after a failed try when *attempts* tries have been claimed so far (0 for the first try)."""
    steps = REPOSITORY_RETRY_BACKOFF_SECONDS
    return steps[min(max(attempts, 0), len(steps) - 1)]


def tries_left(attempts: int) -> bool:
    """Whether a row that has had ``attempts + 1`` tries may have another."""
    return attempts + 1 < REPOSITORY_RETRY_MAX_ATTEMPTS


def _sqlstate(exc: BaseException) -> str | None:
    orig = getattr(exc, "orig", None)
    for candidate in (orig, getattr(orig, "__cause__", None), exc):
        code = getattr(candidate, "sqlstate", None) or getattr(candidate, "pgcode", None)
        if code:
            return str(code)
    return None


def classify(exc: BaseException) -> str:
    """:data:`TEMPORARY` for an error a retry can fix, else :data:`PERMANENT`.

    Our own refusals (``AppError``: a deleted tracker, ``$git`` without
    ``add_issues``), integrity and validation errors never get better by
    waiting; neither does a bug. A lost connection, a deadlock, a lock or
    statement timeout do.
    """
    if isinstance(exc, AppError | IntegrityError | ValueError):
        return PERMANENT
    if isinstance(exc, InterfaceError | OSError | ConnectionError):
        return TEMPORARY
    if isinstance(exc, DBAPIError):
        if getattr(exc, "connection_invalidated", False):
            return TEMPORARY
        return TEMPORARY if _sqlstate(exc) in TEMPORARY_SQLSTATES else PERMANENT
    return PERMANENT


def is_due(delivery: RepositoryDelivery, attempt: int | None, now: datetime | None = None) -> bool:
    """Whether a task queued for *attempt* may process *delivery* now.

    A row that is due may be processed by any task. One that is not due yet
    (just received, claimed a moment ago, or waiting for a retry or the
    hourly window) only by the task queued for its current attempt. ``None``
    (a direct call, or a task queued before tasks carried their attempt)
    counts as the current attempt.
    """
    due_at = delivery.next_attempt_at
    if due_at is None or due_at <= (now or utcnow()):
        return True
    return attempt is None or attempt == delivery.attempts


def _cut(text: str) -> str:
    return text[:_DETAIL_MAX_LENGTH]


async def claim_due(
    session: AsyncSession, *, now: datetime | None = None, limit: int = REPOSITORY_SWEEP_BATCH
) -> list[tuple[int, int]]:
    """Claim the accepted rows that are due: ``(id, attempt)`` of each row to queue. The caller commits.

    A row whose tries are used up becomes ``failed`` (reason
    ``attempts_exhausted``) instead. Rows another sweeper or a worker holds are
    skipped. The rows due first are taken first, so deliveries waiting for the
    hourly window of issue mirroring never hold up a lost push.
    """
    at = now or utcnow()
    due = (
        select(RepositoryDelivery.id)
        .where(RepositoryDelivery.status == DELIVERY_ACCEPTED, RepositoryDelivery.next_attempt_at <= at)
        .order_by(RepositoryDelivery.next_attempt_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    used_up = RepositoryDelivery.attempts + 1 >= REPOSITORY_RETRY_MAX_ATTEMPTS
    steps = REPOSITORY_RETRY_BACKOFF_SECONDS
    lease = case(
        *((RepositoryDelivery.attempts == n, literal(steps[n])) for n in range(len(steps) - 1)),
        else_=literal(steps[-1]),
    )
    rows = await session.execute(
        update(RepositoryDelivery)
        .where(RepositoryDelivery.id.in_(due.scalar_subquery()))
        .values(
            status=case((used_up, DELIVERY_FAILED), else_=DELIVERY_ACCEPTED),
            attempts=case((used_up, RepositoryDelivery.attempts), else_=RepositoryDelivery.attempts + 1),
            next_attempt_at=case((used_up, None), else_=literal(at) + func.make_interval(0, 0, 0, 0, 0, 0, lease)),
            processed_at=case((used_up, literal(at)), else_=None),
            reason=case((used_up, REASON_EXHAUSTED), else_=RepositoryDelivery.reason),
            detail=case(
                (
                    used_up,
                    func.left(
                        func.concat(
                            f"Gave up after {REPOSITORY_RETRY_MAX_ATTEMPTS} attempts. ",
                            func.coalesce(RepositoryDelivery.detail, ""),
                        ),
                        _DETAIL_MAX_LENGTH,
                    ),
                ),
                else_=RepositoryDelivery.detail,
            ),
        )
        .returning(RepositoryDelivery.id, RepositoryDelivery.attempts, RepositoryDelivery.status)
        .execution_options(synchronize_session=False)
    )
    claimed = [(int(row_id), int(attempts)) for row_id, attempts, status in rows.all() if status == DELIVERY_ACCEPTED]
    return sorted(claimed)


async def _write(session: AsyncSession, delivery_pk: int, values: dict) -> bool:
    """Apply *values* to the row if it is still accepted, and commit. False (logged) when that fails too."""
    try:
        await session.execute(
            update(RepositoryDelivery)
            .where(RepositoryDelivery.id == delivery_pk, RepositoryDelivery.status == DELIVERY_ACCEPTED)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        await session.commit()
    except Exception as exc:  # noqa: BLE001 - the sweeper's claim already counted the attempt
        logger.warning("Could not record the outcome of repository delivery %d (%s)", delivery_pk, describe_error(exc))
        await session.rollback()
        return False
    return True


def failure_outcome(exc: BaseException, attempts: int) -> Outcome:
    """What a failed try does to a row that has had *attempts* claimed tries before it."""
    kind = classify(exc)
    cause = describe_error(exc)
    if kind == PERMANENT:
        return Outcome(DELIVERY_FAILED, _cut(f"Processing failed: {cause}. It is not retried."), REASON_PERMANENT)
    if not tries_left(attempts):
        return Outcome(
            DELIVERY_FAILED,
            _cut(f"Processing failed: {cause}. Gave up after {REPOSITORY_RETRY_MAX_ATTEMPTS} attempts."),
            REASON_EXHAUSTED,
        )
    wait = backoff_seconds(attempts)
    return Outcome(
        DELIVERY_ACCEPTED,
        _cut(f"Processing failed: {cause}. Attempt {attempts + 2} of {REPOSITORY_RETRY_MAX_ATTEMPTS} in {wait} s."),
        REASON_TEMPORARY,
    )


async def record_failure(
    session: AsyncSession, delivery_pk: int, exc: BaseException, *, attempts: int, now: datetime | None = None
) -> Outcome:
    """Record a failed try on a session the caller has rolled back; commits. Returns what was recorded."""
    at = now or utcnow()
    outcome = failure_outcome(exc, attempts)
    values: dict = {"detail": outcome.detail, "reason": outcome.reason}
    if outcome.status == DELIVERY_ACCEPTED:
        values["next_attempt_at"] = at + timedelta(seconds=backoff_seconds(attempts))
    else:
        values |= {"status": outcome.status, "processed_at": at, "next_attempt_at": None}
    await _write(session, delivery_pk, values)
    return outcome


async def defer(session: AsyncSession, delivery_pk: int, wait: DeliveryDeferred) -> Outcome:
    """Give the row back until ``wait.until``, on a session the caller has rolled back; commits.

    Waiting is not failing: the attempt count starts again.
    """
    detail = _cut(wait.detail)
    await _write(
        session,
        delivery_pk,
        {"next_attempt_at": wait.until, "attempts": 0, "detail": detail, "reason": wait.reason},
    )
    return Outcome(DELIVERY_ACCEPTED, detail, wait.reason)


async def drop(
    session: AsyncSession, delivery_pk: int, detail: str, reason: str, *, now: datetime | None = None
) -> Outcome:
    """Mark the row ``ignored`` without its payload, on a session the caller has rolled back; commits."""
    at = now or utcnow()
    await _write(
        session,
        delivery_pk,
        {
            "status": DELIVERY_IGNORED,
            "detail": _cut(detail),
            "reason": reason,
            "payload": None,
            "processed_at": at,
            "next_attempt_at": None,
        },
    )
    return Outcome(DELIVERY_IGNORED, _cut(detail), reason)


async def drop_waiting(session: AsyncSession, integration_id: int, detail: str, reason: str) -> int:
    """Mark every accepted (waiting) row of the integration ``ignored`` without its payload; the count.

    Runs in the caller's transaction (no commit).
    """
    result = await session.execute(
        update(RepositoryDelivery)
        .where(RepositoryDelivery.integration_id == integration_id, RepositoryDelivery.status == DELIVERY_ACCEPTED)
        .values(
            status=DELIVERY_IGNORED,
            detail=_cut(detail),
            reason=reason,
            payload=None,
            processed_at=utcnow(),
            next_attempt_at=None,
        )
        .execution_options(synchronize_session=False)
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def waiting_count(session: AsyncSession, integration_id: int, event: str, *, cap: int) -> int:
    """Accepted rows of *event* for the integration, counted up to *cap* (the scan stops there)."""
    capped = (
        select(RepositoryDelivery.id)
        .where(
            RepositoryDelivery.integration_id == integration_id,
            RepositoryDelivery.status == DELIVERY_ACCEPTED,
            RepositoryDelivery.event == event,
        )
        .limit(cap)
        .subquery()
    )
    return int(await session.scalar(select(func.count()).select_from(capped)) or 0)
