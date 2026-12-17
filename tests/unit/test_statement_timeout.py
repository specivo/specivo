"""Request classes of the statement timeout: the route mapping, the settings and the error check.

The database side (the ``SET LOCAL`` per transaction, the answers per surface)
is in ``tests/integration/test_statement_timeout.py``.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.routing import _IncludedRouter

from specivo.core.config import Settings
from specivo.core.statement_timeout import (
    ROUTE_CLASSES,
    RequestClass,
    classify,
    current_class,
    is_statement_timeout,
    request_class,
    set_local_sql,
    timeout_ms,
    timeout_seconds_label,
)

pytestmark = pytest.mark.unit

_BASE = {"database_url": "postgresql+asyncpg://u:p@localhost/db", "redis_url": "redis://localhost/0"}


def _settings(**values: object) -> Settings:
    return Settings(_env_file=None, secret_key="k" * 40, **_BASE, **values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("GET", "/projects/ACME/issues/", RequestClass.READ),
        ("HEAD", "/api/v1/issues/ACME-1/", RequestClass.READ),
        ("OPTIONS", "/api/v1/issues/", RequestClass.READ),
        ("POST", "/api/v1/projects/ACME/issues/", RequestClass.WRITE),
        ("PATCH", "/api/v1/issues/ACME-1/", RequestClass.WRITE),
        ("DELETE", "/api/v1/tags/3/", RequestClass.WRITE),
        ("POST", "/mcp/", RequestClass.WRITE),
        ("GET", "/health/", RequestClass.HEALTH),
        ("GET", "/api/v1/ai-usage/report/", RequestClass.REPORT),
        ("GET", "/api/v1/projects/ACME/ai-usage/report/people/", RequestClass.REPORT),
        ("GET", "/projects/ACME/ai-usage/report/", RequestClass.REPORT),
        ("GET", "/admin/ai-spend/entries/", RequestClass.REPORT),
        ("GET", "/admin/audit-log/", RequestClass.REPORT),
        ("GET", "/api/v1/admin/audit-logs/", RequestClass.REPORT),
        ("GET", "/admin/ai-reimbursement-claims/7/export/", RequestClass.REPORT),
        ("GET", "/projects/ACME/sprints/analytics/", RequestClass.REPORT),
        ("POST", "/api/v1/admin/ai-usage/recompute/", RequestClass.REPORT),
        ("POST", "/admin/exchange-rates/import/", RequestClass.REPORT),
        # A report-like word elsewhere in a path is not a report.
        ("GET", "/projects/ACME/wiki/report-template/", RequestClass.READ),
        ("POST", "/api/v1/projects/ACME/knowledge-report/dismissals/", RequestClass.WRITE),
    ],
)
def test_classify(method: str, path: str, expected: RequestClass) -> None:
    assert classify(method, path) is expected


def test_defaults_and_env_names(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings()
    assert timeout_ms(RequestClass.READ, settings) == 10_000
    assert timeout_ms(RequestClass.WRITE, settings) == 30_000
    assert timeout_ms(RequestClass.REPORT, settings) == 120_000
    assert timeout_ms(RequestClass.HEALTH, settings) == 3_000
    assert settings.db_statement_timeout_anonymous_seconds == 2
    assert (settings.db_pool_size, settings.db_max_overflow, settings.db_pool_timeout_seconds) == (10, 20, 30)

    monkeypatch.setenv("DB_STATEMENT_TIMEOUT_READ_SECONDS", "2.5")
    monkeypatch.setenv("DB_STATEMENT_TIMEOUT_REPORT_SECONDS", "0")
    monkeypatch.setenv("DB_POOL_SIZE", "5")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "0")
    from_env = _settings()
    assert timeout_ms(RequestClass.READ, from_env) == 2_500
    assert timeout_ms(RequestClass.REPORT, from_env) == 0
    assert (from_env.db_pool_size, from_env.db_max_overflow) == (5, 0)


@pytest.mark.parametrize(
    "values",
    [
        {"db_statement_timeout_read_seconds": -1},
        {"db_statement_timeout_anonymous_seconds": 0},
        {"db_pool_size": 0},
        {"db_max_overflow": -1},
    ],
)
def test_out_of_range_values_are_refused(values: dict[str, object]) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        _settings(**values)


def test_request_class_is_scoped() -> None:
    assert current_class() is None
    with request_class(RequestClass.WRITE):
        assert current_class() is RequestClass.WRITE
        with request_class(RequestClass.READ):
            assert current_class() is RequestClass.READ
        assert current_class() is RequestClass.WRITE
    assert current_class() is None


def test_sql_and_labels() -> None:
    assert set_local_sql(10_000) == "SET LOCAL statement_timeout = 10000"
    assert timeout_seconds_label(10_000) == "10"
    assert timeout_seconds_label(2_500) == "2.5"
    assert timeout_seconds_label(0) == ""
    assert timeout_seconds_label(None) == ""


def test_is_statement_timeout() -> None:
    from sqlalchemy.exc import DBAPIError

    cancelled = DBAPIError("SELECT 1", {}, SimpleNamespace(sqlstate="57014"))  # type: ignore[arg-type]
    other = DBAPIError("SELECT 1", {}, SimpleNamespace(sqlstate="23505"))  # type: ignore[arg-type]
    assert is_statement_timeout(cancelled)
    assert not is_statement_timeout(other)
    assert not is_statement_timeout(ValueError("x"))
    wrapped = RuntimeError("wrapped")
    wrapped.__cause__ = cancelled
    assert is_statement_timeout(wrapped)


def _routes(items):
    for route in items:
        if isinstance(route, _IncludedRouter):
            yield from _routes(route.effective_candidates())
        else:
            yield route


def test_every_route_pattern_matches_a_route() -> None:
    """A pattern that no route matches any more (a renamed path) fails here, not silently in production."""
    from specivo.main import create_app

    paths = [str(getattr(route, "path", "")) for route in _routes(create_app().routes)]
    stale = [pattern.pattern for pattern, _cls in ROUTE_CLASSES if not any(pattern.search(path) for path in paths)]
    assert stale == []


def test_the_app_installs_the_middleware_and_handler() -> None:
    from sqlalchemy.exc import DBAPIError

    from specivo.core.exceptions import database_error_handler
    from specivo.core.statement_timeout import StatementTimeoutMiddleware
    from specivo.main import create_app

    app = create_app()
    assert any(m.cls is StatementTimeoutMiddleware for m in app.user_middleware)
    assert app.exception_handlers[DBAPIError] is database_error_handler
