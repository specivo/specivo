"""Which delivery errors are retried, and how long a try waits and holds its row."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError
from redis.exceptions import TimeoutError as RedisTimeoutError
from sqlalchemy.exc import IntegrityError, InterfaceError, OperationalError

from specivo.core.constants import REPOSITORY_SWEEP_AGE_SECONDS
from specivo.core.exceptions import AppError, ValidationError
from specivo.services import repository_delivery_retry as retry


class _PgError(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


def _db_error(sqlstate: str) -> OperationalError:
    return OperationalError("UPDATE projects", {}, _PgError(sqlstate))


@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (_db_error("40P01"), retry.TEMPORARY),
        (_db_error("55P03"), retry.TEMPORARY),
        (_db_error("42P01"), retry.PERMANENT),
        (RedisError("down"), retry.TEMPORARY),
        (RedisConnectionError("refused"), retry.TEMPORARY),
        (RedisTimeoutError("slow"), retry.TEMPORARY),
        (OSError("reset"), retry.TEMPORARY),
        (TimeoutError(), retry.TEMPORARY),
        (KeyError("x"), retry.PERMANENT),
        (ValueError("x"), retry.PERMANENT),
        (IntegrityError("INSERT", {}, _PgError("23505")), retry.PERMANENT),
        (AppError(code="rate_limit_exceeded", message="Slow down", status_code=429), retry.TEMPORARY),
        (AppError(code="service_unavailable", message="Busy", status_code=503), retry.TEMPORARY),
        (ValidationError("No such tracker"), retry.PERMANENT),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, BaseException) else str(value),
)
def test_errors_are_classified(exc, kind):
    assert retry.classify(exc) == kind


def test_an_error_classify_cannot_handle_is_permanent(monkeypatch):
    def _broken(_exc):
        raise TypeError("broken")

    monkeypatch.setattr(retry, "classify", _broken)
    outcome = retry.failure_outcome(_db_error("40P01"), 2)
    assert (outcome.status, outcome.reason) == ("failed", retry.REASON_PERMANENT)


@pytest.mark.parametrize(
    ("exc", "reason"),
    [
        (
            AppError(code="tracker_requires_metadata", message="Required fields", status_code=422),
            "tracker_requires_metadata",
        ),
        (AppError(code="invalid_tracker", message="The tracker is gone", status_code=422), "permanent_error"),
        (ValueError("tracker_requires_metadata"), "permanent_error"),
    ],
)
def test_a_named_refusal_keeps_its_code_as_the_reason(exc, reason):
    outcome = retry.failure_outcome(exc, 1)
    assert (outcome.status, outcome.reason) == ("failed", reason)
    assert outcome.detail.endswith("It is not retried.")


def test_a_named_code_on_a_temporary_refusal_is_retried_as_usual():
    exc = AppError(code="tracker_requires_metadata", message="Busy", status_code=503)
    outcome = retry.failure_outcome(exc, 1)
    assert (outcome.status, outcome.reason) == ("accepted", "temporary_error")


def test_backoff_follows_the_started_tries():
    assert [retry.backoff_seconds(n) for n in range(1, 6)] == [60, 300, 900, 3600, 3600]


def test_a_lease_is_never_shorter_than_the_sweep_age():
    assert all(retry.lease_seconds(n) >= REPOSITORY_SWEEP_AGE_SECONDS for n in range(6))
    assert retry.lease_seconds(3) == 3600


def test_the_fifth_started_try_is_the_last():
    assert [retry.tries_left(n) for n in range(1, 6)] == [True, True, True, True, False]
    temporary = retry.failure_outcome(_db_error("40P01"), 4)
    assert (temporary.status, "Attempt 5 of 5 in 3600 s" in temporary.detail) == ("accepted", True)
    final = retry.failure_outcome(_db_error("40P01"), 5)
    assert (final.status, final.reason) == ("failed", retry.REASON_EXHAUSTED)


@pytest.mark.parametrize(("event", "clears"), [("issues", True), ("push", False)])
def test_a_used_up_row_gets_no_more_tries(event, clears):
    from specivo.models.repository import RepositoryDelivery

    fresh = RepositoryDelivery(event=event, attempts=4, detail=None)
    assert retry.exhausted(fresh) is None
    used_up = RepositoryDelivery(event=event, attempts=5, detail="Processing failed: OperationalError.")
    outcome = retry.exhausted(used_up)
    assert outcome is not None
    assert (outcome.status, outcome.reason, outcome.clear_payload) == ("failed", retry.REASON_EXHAUSTED, clears)
    assert outcome.detail == "Gave up after 5 attempts. Processing failed: OperationalError."
    assert retry.exhausted(RepositoryDelivery(event=event, attempts=5, detail=None)).detail == retry.GAVE_UP_PREFIX


def _session(*, invalidated: bool = False) -> AsyncMock:
    session = AsyncMock()
    session.connection.return_value = MagicMock(invalidated=invalidated)
    return session


async def test_a_failed_try_is_undone_to_its_savepoint_and_the_row_stays_locked():
    session, handler = _session(), AsyncMock()
    await retry.undo_try(session, handler, _db_error("40P01"))
    handler.rollback.assert_awaited_once()
    session.rollback.assert_not_awaited()


async def test_a_disconnect_the_handler_swallowed_undoes_the_whole_transaction():
    session, handler = _session(invalidated=True), AsyncMock()
    await retry.undo_try(session, handler, ValueError("the handler hid the lost connection"))
    session.rollback.assert_awaited_once()


async def test_a_lost_connection_undoes_the_whole_transaction():
    # SQLAlchemy skips the savepoint rollback on an invalidated connection, without an error.
    session, handler = AsyncMock(), AsyncMock()
    lost = OperationalError("UPDATE projects", {}, _PgError("08006"), connection_invalidated=True)
    await retry.undo_try(session, handler, lost)
    session.rollback.assert_awaited_once()
    handler.rollback.assert_not_awaited()


async def test_a_savepoint_that_cannot_be_rolled_back_undoes_the_whole_transaction():
    session, handler = AsyncMock(), AsyncMock()
    handler.rollback.side_effect = InterfaceError("ROLLBACK TO SAVEPOINT", {}, Exception("connection is closed"))
    await retry.undo_try(session, handler, _db_error("40P01"))
    session.rollback.assert_awaited_once()
