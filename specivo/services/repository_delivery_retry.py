"""Bounded retries of repository webhook deliveries: the sweeper's claim, backoff, and failure records.

Forges do not resend a failed delivery, so Specivo retries it itself, for
every delivery kind. Two columns on ``repository_deliveries`` drive it:

- ``attempts``: the tries that started. ``process_delivery`` counts one
  under the row lock, before the handler runs (:func:`start_attempt`), so
  time a row spends queued while no worker runs is never counted.
- ``next_attempt_at``: when an ``accepted`` row is due again. A new row is
  due :data:`~specivo.core.constants.REPOSITORY_SWEEP_AGE_SECONDS` after it
  arrived, in case its task was lost (a row without the column is due then
  too); a failed try or the hourly window of issue mirroring moves it later.

A row waiting for a retry or for the hourly window stays ``accepted``, with
``detail`` saying why; ``failed`` is final.

**The claim** (:func:`claim_due`) is one ``UPDATE ... WHERE id IN (SELECT ...
FOR UPDATE SKIP LOCKED) RETURNING``. It only sets a lease: ``next_attempt_at``
moves by :func:`lease_seconds` (at least the sweep age), so a sweeper that
runs again while the queue lags does not queue the row twice. A row with
:data:`~specivo.core.constants.REPOSITORY_RETRY_MAX_ATTEMPTS` started tries
is marked ``failed`` by the claim instead of being queued again.

**A task carries the attempt count it was queued with.** ``process_delivery``
takes a row that is not due yet only from a task whose count matches the
row's (:func:`is_due`), so a stale or duplicated task never runs a row that
waits for its backoff or its hourly window.

**Errors** (:func:`classify`): temporary ones are retried with the backoff
:data:`~specivo.core.constants.REPOSITORY_RETRY_BACKOFF_SECONDS` (deadlock
40P01, serialization 40001, lock timeout 55P03, statement cancelled 57014, a
lost connection, Valkey unreachable or timing out, and our own 429 and 503
refusals); everything else is permanent and ends the row as ``failed`` with
the cause in the delivery log. After the last started try a row is
``failed`` whatever the error.

**Recording** (:func:`record_failure`, :func:`defer`, :func:`drop`) happens
after the caller rolled the failed work back, in a new transaction: a broken
connection is replaced on rollback, so the record never goes through the
connection that failed. The record writes the started count again, since
the rollback undid it. When that write fails too, it is logged, and the
lease brings the row back.
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, case, func, literal, null, select, text, true, update
from sqlalchemy.exc import DBAPIError, IntegrityError, InterfaceError
from sqlalchemy.ext.asyncio import AsyncSession, AsyncSessionTransaction

from specivo.core.constants import (
    REPOSITORY_RETRY_BACKOFF_SECONDS,
    REPOSITORY_RETRY_MAX_ATTEMPTS,
    REPOSITORY_SWEEP_AGE_SECONDS,
    REPOSITORY_SWEEP_BATCH,
)
from specivo.core.error_text import describe_error
from specivo.core.exceptions import AppError
from specivo.core.redis import REDIS_ERRORS
from specivo.core.utils import utcnow
from specivo.models.repository import (
    DELIVERY_ACCEPTED,
    DELIVERY_FAILED,
    DELIVERY_IGNORED,
    MIRROR_EVENTS,
    RepositoryDelivery,
)
from specivo.services.repository_delivery_result import DETAIL_MAX_LENGTH, ProcessResult, cut_detail

logger = logging.getLogger(__name__)

#: SQLSTATEs a retry can fix: deadlock, serialization failure, lock not available, statement cancelled.
TEMPORARY_SQLSTATES = frozenset({"40P01", "40001", "55P03", "57014"})

TEMPORARY = "temporary"
PERMANENT = "permanent"

#: ``repository_deliveries.reason`` codes written here.
REASON_TEMPORARY = "temporary_error"
REASON_PERMANENT = "permanent_error"
REASON_EXHAUSTED = "attempts_exhausted"
#: A mirrored issue cannot be created: its tracker requires metadata the mirror cannot fill.
REASON_TRACKER_REQUIRES_METADATA = "tracker_requires_metadata"
#: ``AppError`` codes a permanent failure keeps as its reason, so the set-up panel can name the
#: cause; any other permanent failure is ``permanent_error``.
NAMED_FAILURE_REASONS = frozenset({REASON_TRACKER_REQUIRES_METADATA})
#: The start of a row's detail once its tries are used up; the claim and processing both write it.
GAVE_UP_PREFIX = f"Gave up after {REPOSITORY_RETRY_MAX_ATTEMPTS} attempts. "
REASON_HOURLY_LIMIT = "hourly_limit"
REASON_BACKLOG_FULL = "backlog_full"
REASON_MIRRORING_OFF = "mirroring_off"
#: The filters of the mirror leave the forge issue out.
REASON_FILTERED = "filtered"
REASON_DISABLED = "integration_disabled"
DETAIL_DISABLED = "The integration is disabled."
#: A new comment while the repository's comments are not copied.
REASON_COMMENTS_OFF = "comments_off"
#: A comment whose issue was not mirrored (in time); it can be copied once the issue is.
REASON_COMMENT_WITHOUT_ISSUE = "comment_without_issue"
#: The issue or comment was deleted on the forge while the delivery waited.
REASON_DELETED_FIRST = "deleted_first"
#: A transfer whose new repository could not be told from the connections; it can be once each sent its id.
REASON_REPOSITORY_UNCLEAR = "repository_unclear"
#: Ignored rows a forge redelivery accepts again, as it does failed ones: dropped while waiting, not judged.
REDELIVERABLE_REASONS = (
    REASON_BACKLOG_FULL,
    REASON_MIRRORING_OFF,
    REASON_COMMENTS_OFF,
    REASON_COMMENT_WITHOUT_ISSUE,
    REASON_REPOSITORY_UNCLEAR,
    REASON_DISABLED,
)
#: The outcomes after which a row of the mirror was not done, only given up (:func:`what_is_left`).
GIVEN_UP_REASONS = frozenset({*REDELIVERABLE_REASONS, REASON_EXHAUSTED})
#: HTTP statuses of our own refusals that pass: too many requests, a pool or service busy.
_TEMPORARY_STATUSES = frozenset({429, 503})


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


def what_is_left(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    """What a mirror's row that is given up keeps of its payload: nothing, or the ids a deletion names.

    Those tell a later delivery that the issue or comment is gone (``issue_mirror.deletions``).
    """
    if payload is None or payload.get("action") != "deleted":
        return None
    named = {key: payload[key] for key in ("issue", "comment") if isinstance(payload.get(key), dict)}
    return {"action": "deleted", **{key: {"id": item.get("id")} for key, item in named.items()}}


def _what_is_left() -> ColumnElement[Any]:
    """:func:`what_is_left` in SQL, for a row of the mirror."""
    payload = RepositoryDelivery.payload
    ids = [
        case(
            (payload.has_key(key), func.jsonb_build_object(key, func.jsonb_build_object("id", payload[key]["id"]))),
            else_=text("'{}'::jsonb"),
        )
        for key in ("issue", "comment")
    ]
    left = func.jsonb_build_object("action", "deleted").op("||")(ids[0]).op("||")(ids[1])
    return case((payload["action"].astext == "deleted", left), else_=null())


def backoff_seconds(started: int) -> int:
    """The wait after the failure of try number *started* (1 for the first)."""
    steps = REPOSITORY_RETRY_BACKOFF_SECONDS
    return steps[min(max(started - 1, 0), len(steps) - 1)]


def lease_seconds(started: int) -> int:
    """How long a claim holds a row with *started* tries: the next backoff, never under the sweep age."""
    return max(REPOSITORY_SWEEP_AGE_SECONDS, backoff_seconds(started + 1))


def tries_left(started: int) -> bool:
    """Whether a row with *started* tries may have another."""
    return started < REPOSITORY_RETRY_MAX_ATTEMPTS


def exhausted(delivery: RepositoryDelivery) -> ProcessResult | None:
    """The ``failed`` outcome for a row whose tries are used up, or None while it may have another.

    The claim fails such rows too, but a stray task (its worker died on the
    last try and the lease ran out) can reach the row first: it must not
    start one more try.
    """
    if tries_left(delivery.attempts or 0):
        return None
    detail = GAVE_UP_PREFIX + (delivery.detail or "")
    return ProcessResult(
        DELIVERY_FAILED,
        cut_detail(detail) or "",
        reason=REASON_EXHAUSTED,
        clear_payload=delivery.event in MIRROR_EVENTS,
    )


async def start_attempt(session: AsyncSession, delivery: RepositoryDelivery, *, now: datetime | None = None) -> int:
    """Count a try of *delivery* (locked by the caller) and lease the row, and commit; the started count.

    Committed before the handler runs, in a transaction of its own: a worker
    killed mid-try (out of memory, SIGKILL) has still used up its attempt,
    so a payload that kills workers ends as ``failed`` after
    :data:`~specivo.core.constants.REPOSITORY_RETRY_MAX_ATTEMPTS` tries. The
    lease (the retry's backoff, at least the sweep age) keeps the sweeper away
    while the try runs, and brings the row back if it never reports.
    """
    started = (delivery.attempts or 0) + 1
    delivery.attempts = started
    delivery.next_attempt_at = (now or utcnow()) + timedelta(
        seconds=max(REPOSITORY_SWEEP_AGE_SECONDS, backoff_seconds(started))
    )
    await session.commit()
    return started


async def undo_try(session: AsyncSession, handler: AsyncSessionTransaction, exc: BaseException) -> None:
    """Undo a try that raised *exc*, keeping the delivery row locked for recording its outcome.

    Rolling back to the handler's savepoint keeps the lock taken before it:
    the sweeper cannot claim the row (its lease may have run out during a long
    try) before the failure and its backoff are written. A lost connection
    has lost the lock too, and SQLAlchemy then skips the savepoint rollback
    without an error, so the whole transaction is rolled back instead and the
    outcome is recorded in a new one; the same when the savepoint rollback fails.
    """
    if getattr(exc, "connection_invalidated", False):
        await session.rollback()
        return
    try:
        await handler.rollback()
        # A disconnect the handler swallowed leaves the connection invalidated all the same.
        lost = (await session.connection()).invalidated
    except Exception as err:  # noqa: BLE001 - the whole transaction is rolled back instead
        logger.warning("Could not roll back to the try's savepoint (%s)", describe_error(err))
        lost = True
    if lost:
        await session.rollback()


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
    statement timeout, Valkey unreachable, and our own 429 and 503 (a busy
    connection pool) do.
    """
    if isinstance(exc, AppError):
        return TEMPORARY if exc.status_code in _TEMPORARY_STATUSES else PERMANENT
    if isinstance(exc, IntegrityError | ValueError):
        return PERMANENT
    if isinstance(exc, (InterfaceError, ConnectionError, *REDIS_ERRORS)):
        return TEMPORARY
    if isinstance(exc, DBAPIError):
        if getattr(exc, "connection_invalidated", False):
            return TEMPORARY
        return TEMPORARY if _sqlstate(exc) in TEMPORARY_SQLSTATES else PERMANENT
    return PERMANENT


def is_due(delivery: RepositoryDelivery, attempt: int | None, now: datetime | None = None) -> bool:
    """Whether a task queued with the started count *attempt* may process *delivery* now.

    A row that is due may be processed by any task. One that is not due yet
    (just received, claimed a moment ago, or waiting for a retry or the
    hourly window) only by a task queued with the row's current count: once
    a try started, older tasks are stale. ``None`` (the hook endpoint's
    first task, a direct call) counts as no try yet.
    """
    due_at = delivery.next_attempt_at
    if due_at is None or due_at <= (now or utcnow()):
        return True
    return (attempt or 0) == delivery.attempts


def _cut(text: str) -> str:
    return text[:DETAIL_MAX_LENGTH]


async def claim_due(
    session: AsyncSession, *, now: datetime | None = None, limit: int = REPOSITORY_SWEEP_BATCH
) -> list[tuple[int, int]]:
    """Lease the accepted rows that are due: ``(id, started count)`` of each row to queue. The caller commits.

    A row whose tries are used up becomes ``failed`` (reason
    ``attempts_exhausted``) instead. Rows another sweeper or a worker holds are
    skipped. The rows due first are taken first, so deliveries waiting for the
    hourly window of issue mirroring never hold up a lost push.
    """
    at = now or utcnow()
    due_at = func.coalesce(
        RepositoryDelivery.next_attempt_at,
        RepositoryDelivery.received_at + func.make_interval(0, 0, 0, 0, 0, 0, REPOSITORY_SWEEP_AGE_SECONDS),
    )
    due = (
        select(RepositoryDelivery.id)
        .where(RepositoryDelivery.status == DELIVERY_ACCEPTED, due_at <= at)
        .order_by(due_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    used_up = RepositoryDelivery.attempts >= REPOSITORY_RETRY_MAX_ATTEMPTS
    lease = case(
        *((RepositoryDelivery.attempts == n, literal(lease_seconds(n))) for n in range(REPOSITORY_RETRY_MAX_ATTEMPTS)),
        else_=literal(lease_seconds(REPOSITORY_RETRY_MAX_ATTEMPTS)),
    )
    rows = await session.execute(
        update(RepositoryDelivery)
        .where(RepositoryDelivery.id.in_(due.scalar_subquery()))
        .values(
            status=case((used_up, DELIVERY_FAILED), else_=DELIVERY_ACCEPTED),
            next_attempt_at=case((used_up, None), else_=literal(at) + func.make_interval(0, 0, 0, 0, 0, 0, lease)),
            processed_at=case((used_up, literal(at)), else_=None),
            reason=case((used_up, REASON_EXHAUSTED), else_=RepositoryDelivery.reason),
            payload=case(
                (used_up & RepositoryDelivery.event.in_(MIRROR_EVENTS), _what_is_left()),
                else_=RepositoryDelivery.payload,
            ),
            detail=case(
                (
                    used_up,
                    func.left(
                        func.concat(
                            GAVE_UP_PREFIX,
                            func.coalesce(RepositoryDelivery.detail, ""),
                        ),
                        DETAIL_MAX_LENGTH,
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
    except Exception as exc:  # noqa: BLE001 - the lease brings the row back
        logger.warning("Could not record the outcome of repository delivery %d (%s)", delivery_pk, describe_error(exc))
        await session.rollback()
        return False
    return True


def _permanent_reason(exc: BaseException) -> str:
    """The reason of a permanent failure: a named ``AppError`` code, else ``permanent_error``."""
    if isinstance(exc, AppError) and exc.code in NAMED_FAILURE_REASONS:
        return exc.code
    return REASON_PERMANENT


def failure_outcome(exc: BaseException, started: int) -> Outcome:
    """What the failure of try number *started* does to its row.

    An error that cannot even be classified counts as permanent.
    """
    try:
        kind = classify(exc)
    except Exception:  # noqa: BLE001 - the failure is recorded whatever classify does
        logger.warning("Could not classify a repository delivery error (%s)", type(exc).__name__)
        kind = PERMANENT
    cause = describe_error(exc)
    if kind == PERMANENT:
        return Outcome(DELIVERY_FAILED, _cut(f"Processing failed: {cause}. It is not retried."), _permanent_reason(exc))
    if not tries_left(started):
        return Outcome(
            DELIVERY_FAILED,
            _cut(f"Processing failed: {cause}. Gave up after {started} attempts."),
            REASON_EXHAUSTED,
        )
    wait = backoff_seconds(started)
    return Outcome(
        DELIVERY_ACCEPTED,
        _cut(f"Processing failed: {cause}. Attempt {started + 1} of {REPOSITORY_RETRY_MAX_ATTEMPTS} in {wait} s."),
        REASON_TEMPORARY,
    )


async def record_failure(
    session: AsyncSession,
    delivery_pk: int,
    exc: BaseException,
    *,
    started: int,
    event: str,
    now: datetime | None = None,
) -> Outcome:
    """Record the failure of try number *started* once the caller has undone the try (:func:`undo_try`); commits.

    A failed row of the issue mirror loses its text (someone else's, never
    needed again; :func:`what_is_left`). Returns what was recorded.
    """
    at = now or utcnow()
    outcome = failure_outcome(exc, started)
    values: dict = {"detail": outcome.detail, "reason": outcome.reason, "attempts": started}
    if outcome.status == DELIVERY_ACCEPTED:
        values["next_attempt_at"] = at + timedelta(seconds=backoff_seconds(started))
    else:
        values |= {"status": outcome.status, "processed_at": at, "next_attempt_at": None}
        if event in MIRROR_EVENTS:
            values["payload"] = _what_is_left()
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
    """Mark a mirror's row ``ignored`` without its text (:func:`what_is_left`), on a session rolled back; commits."""
    at = now or utcnow()
    await _write(
        session,
        delivery_pk,
        {
            "status": DELIVERY_IGNORED,
            "detail": _cut(detail),
            "reason": reason,
            "payload": _what_is_left(),
            "processed_at": at,
            "next_attempt_at": None,
        },
    )
    return Outcome(DELIVERY_IGNORED, _cut(detail), reason)


async def drop_waiting(
    session: AsyncSession,
    integration_id: int,
    detail: str,
    reason: str,
    *,
    events: Collection[str] | None = None,
    only: ColumnElement[bool] | None = None,
) -> int:
    """Mark the accepted (waiting) rows of the integration ``ignored``, keeping :func:`what_is_left`; the count.

    Only rows of *events*, and only those *only* holds for, when given. Runs in the caller's transaction (no commit).
    """
    stmt = update(RepositoryDelivery).where(
        RepositoryDelivery.integration_id == integration_id, RepositoryDelivery.status == DELIVERY_ACCEPTED
    )
    if events is not None:
        stmt = stmt.where(RepositoryDelivery.event.in_(events))
    if only is not None:
        stmt = stmt.where(only)
    result = await session.execute(
        stmt.values(
            status=DELIVERY_IGNORED,
            detail=_cut(detail),
            reason=reason,
            payload=_what_is_left(),
            processed_at=utcnow(),
            next_attempt_at=None,
        ).execution_options(synchronize_session=False)
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def waiting_ahead(
    session: AsyncSession,
    integration_id: int,
    event: str,
    delivery_pk: int,
    *,
    cap: int,
    line: ColumnElement[bool] | None = None,
) -> int:
    """Accepted rows of *event* of the integration received before row *delivery_pk*, counted up to *cap*.

    *line* is one more condition on the rows counted.
    """
    ahead = (
        select(RepositoryDelivery.id)
        .where(
            RepositoryDelivery.integration_id == integration_id,
            RepositoryDelivery.event == event,
            RepositoryDelivery.status == DELIVERY_ACCEPTED,
            RepositoryDelivery.id < delivery_pk,
            true() if line is None else line,
        )
        .limit(cap)
        .subquery()
    )
    return int(await session.scalar(select(func.count()).select_from(ahead)) or 0)


async def waiting_count(
    session: AsyncSession, integration_id: int, event: str, *, cap: int, line: ColumnElement[bool] | None = None
) -> int:
    """Accepted rows of *event* (and *line*) for the integration, counted up to *cap* (the scan stops there)."""
    capped = (
        select(RepositoryDelivery.id)
        .where(
            RepositoryDelivery.integration_id == integration_id,
            RepositoryDelivery.status == DELIVERY_ACCEPTED,
            RepositoryDelivery.event == event,
            true() if line is None else line,
        )
        .limit(cap)
        .subquery()
    )
    return int(await session.scalar(select(func.count()).select_from(capped)) or 0)
