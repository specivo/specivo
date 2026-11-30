"""The DEBUG SQL profiler keeps a bounded record per request, and long-lived tasks drop a request's state.

With ``DEBUG=true`` every query of a request was kept, in full, in a list held by
the request's context. A request (or a task started inside one) that runs
thousands of queries held them all. The list now keeps the first
``SQL_DEBUG_MAX_QUERIES`` queries, cut to ``SQL_DEBUG_MAX_SQL_CHARS``, and still
counts and times every one.
"""

from __future__ import annotations

import asyncio

import pytest

from specivo.core import middleware
from specivo.core.middleware import _QueryLog, _sql_debug_queries
from specivo.core.request_state import forget_request_state
from specivo.services.api_key_scope import ProjectScope, _current_scope, bound_scope
from specivo.services.markdown_budget import _request_budget, end_request_budget, start_request_budget
from specivo.services.security_audit_service import _audit_context, bind_audit_context, reset_audit_context

pytestmark = pytest.mark.unit


def _run(log: _QueryLog, n: int, sql: str = "SELECT 1", duration_ms: float = 1.0) -> None:
    for _ in range(n):
        log.finished(log.started(sql), duration_ms)


def test_the_log_keeps_the_first_queries_and_counts_and_times_all_of_them() -> None:
    log = _QueryLog()
    _run(log, middleware.SQL_DEBUG_MAX_QUERIES * 5)

    assert len(log) == middleware.SQL_DEBUG_MAX_QUERIES
    assert log.total == middleware.SQL_DEBUG_MAX_QUERIES * 5
    assert log.total_ms == pytest.approx(middleware.SQL_DEBUG_MAX_QUERIES * 5)


def test_a_query_past_the_cap_changes_no_kept_record() -> None:
    log = _QueryLog()
    _run(log, middleware.SQL_DEBUG_MAX_QUERIES, duration_ms=1.0)

    _run(log, 1, duration_ms=99.0)

    assert [q.duration_ms for q in log] == [1.0] * middleware.SQL_DEBUG_MAX_QUERIES
    assert log.total_ms == pytest.approx(middleware.SQL_DEBUG_MAX_QUERIES + 99.0)


def test_a_kept_query_is_cut_to_the_kept_length() -> None:
    log = _QueryLog()
    _run(log, 1, "SELECT " + "x, " * 10_000)

    assert len(log[0].sql) == middleware.SQL_DEBUG_MAX_SQL_CHARS


def test_overlapping_queries_each_get_their_own_duration() -> None:
    """Two tasks of one request share its log: a statement's time goes to its own record."""
    log = _QueryLog()
    first = log.started("SELECT 1")
    second = log.started("SELECT 2")
    log.finished(second, 5.0)
    log.finished(first, 30.0)

    assert [q.duration_ms for q in log] == [30.0, 5.0]
    assert log.total_ms == pytest.approx(35.0)


async def test_a_task_started_in_a_request_drops_that_requests_state() -> None:
    query_token = _sql_debug_queries.set(_QueryLog())
    audit_token = bind_audit_context([])
    budget_token = start_request_budget(5.0)
    seen: dict[str, object] = {}

    async def long_lived() -> None:
        forget_request_state()
        seen.update(
            queries=_sql_debug_queries.get(),
            audit=_audit_context.get(),
            budget=_request_budget.get(),
            scope=_current_scope.get(),
        )

    try:
        with bound_scope(ProjectScope(project_ids=frozenset({1}))):
            await asyncio.create_task(long_lived())
            # Only the task's copy of the context changed: the request keeps its state.
            assert _current_scope.get() is not None
        assert _sql_debug_queries.get() is not None
        assert _audit_context.get() is not None
        assert _request_budget.get() is not None
    finally:
        end_request_budget(budget_token)
        reset_audit_context(audit_token)
        _sql_debug_queries.reset(query_token)
    assert seen == {"queries": None, "audit": None, "budget": None, "scope": None}
