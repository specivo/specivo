"""A statement timeout for every request, chosen by what kind of request it is.

Each HTTP request and each MCP tool call gets a *request class*
(:class:`RequestClass`): a read, a write, a report or a health check. The
class decides the ``statement_timeout`` of every transaction the request's
sessions begin (``SET LOCAL``, so it ends with the transaction and never
reaches a pooled connection's next user). The limits are settings
(``DB_STATEMENT_TIMEOUT_<CLASS>_SECONDS``, 0 for no limit).

How the class is chosen:

- **HTTP** (:class:`StatementTimeoutMiddleware`): ``GET``, ``HEAD`` and
  ``OPTIONS`` are reads, every other method a write, except the paths in
  :data:`ROUTE_CLASSES` (reports, admin exports and recomputations, the
  health check), matched on the path without the stealth prefix.
- **MCP**: the HTTP request of the transport is a write (a ``POST``); each
  tool call then narrows it by the tool's ``readOnlyHint``
  (``specivo.mcp.compact_server``).
- **WebSocket** connections (live updates): reads, for the handshake's
  checks and whatever the connection queries later (per statement).
- **Anything else** (Celery tasks, commands, migrations) has no class and
  keeps the server's own setting.

How it is applied: :func:`apply_to_transaction` runs on SQLAlchemy's
``after_begin`` of the sessions made by ``get_session_factory()``, so a
handler that commits half way and starts a second transaction gets the
limit again. A block that needs another limit sets its own ``SET LOCAL`` in
a savepoint and rolls the savepoint back (``run_bounded`` in
``specivo.services.search_keyword``, the anonymous reader scope): rolling
back to the savepoint restores the request's limit.

When a statement runs past the limit PostgreSQL cancels it (SQLSTATE
``57014``); :func:`is_statement_timeout` recognises the error, and the web,
REST and MCP surfaces each answer it in their own way (``specivo.core.exceptions``,
``specivo.mcp.app``).
"""

from __future__ import annotations

import contextvars
import enum
import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from starlette.types import ASGIApp, Receive, Scope, Send

if TYPE_CHECKING:
    from specivo.core.db_settings import DatabaseSettings

#: SQLSTATE of a statement cancelled by ``statement_timeout`` (or by a cancel request).
QUERY_CANCELED = "57014"


class RequestClass(enum.StrEnum):
    """What kind of work a request does, which decides its statement timeout."""

    READ = "read"
    WRITE = "write"
    REPORT = "report"
    HEALTH = "health"


#: Paths (without the stealth prefix) whose class is not the one their method gives.
#: The first match wins; anything unlisted is a read (GET, HEAD, OPTIONS) or a write.
#: Routes that are not plain reads or writes: ``(methods or None for any, path pattern, class)``.
ROUTE_CLASSES: tuple[tuple[frozenset[str] | None, re.Pattern[str], RequestClass], ...] = (
    (None, re.compile(r"^/health/"), RequestClass.HEALTH),
    # AI spend reports (pages, REST, their drill-downs).
    (None, re.compile(r"^/(api/v1/)?(projects/[^/]+/)?ai-usage/report/"), RequestClass.REPORT),
    (None, re.compile(r"^/admin/ai-spend/"), RequestClass.REPORT),
    (None, re.compile(r"^/partials/dashboard/spend/"), RequestClass.REPORT),
    # Reports about conversations with clients.
    (None, re.compile(r"^/(api/v1/)?projects/[^/]+/reports/"), RequestClass.REPORT),
    # Exports (reimbursement claims) and the audit log, which reads a large partitioned table.
    (None, re.compile(r"^/(api/v1/)?(my|admin)/ai-reimbursement-claims/[^/]+/export/$"), RequestClass.REPORT),
    (None, re.compile(r"^/(api/v1/)?admin/audit-logs?/"), RequestClass.REPORT),
    (None, re.compile(r"^/api/v1/admin/audit/export/$"), RequestClass.REPORT),
    (None, re.compile(r"^/projects/[^/]+/sprints/analytics/"), RequestClass.REPORT),
    # Admin recomputations and imports that rewrite many rows in one request.
    (None, re.compile(r"^/(api/v1/)?admin/(ai-usage|ai-model-prices)/recompute/"), RequestClass.REPORT),
    (None, re.compile(r"^/(api/v1/)?admin/exchange-rates/import/"), RequestClass.REPORT),
    # Deletes that cascade through many rows: a project (every issue, page and file in it; the
    # settings page calls this route too) and issues in bulk.
    (frozenset({"DELETE"}), re.compile(r"^/api/v1/projects/[^/]+/$"), RequestClass.REPORT),
    (frozenset({"POST"}), re.compile(r"^/api/v1/issues/bulk-delete/$"), RequestClass.REPORT),
)

_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

#: The request class in force, or None outside a request (tasks, commands, migrations).
_request_class: contextvars.ContextVar[RequestClass | None] = contextvars.ContextVar(
    "statement_timeout_request_class", default=None
)


def classify(method: str, path: str) -> RequestClass:
    """The request class of *method* on *path* (the path without the stealth prefix)."""
    method = method.upper()
    for methods, pattern, request_class in ROUTE_CLASSES:
        if (methods is None or method in methods) and pattern.search(path):
            return request_class
    return RequestClass.READ if method in _READ_METHODS else RequestClass.WRITE


def timeout_ms(request_class: RequestClass, settings: DatabaseSettings | None = None) -> int:
    """The statement timeout of *request_class* in milliseconds; 0 for no limit."""
    if settings is None:
        from specivo.core.db_settings import get_database_settings

        settings = get_database_settings()
    seconds = {
        RequestClass.READ: settings.db_statement_timeout_read_seconds,
        RequestClass.WRITE: settings.db_statement_timeout_write_seconds,
        RequestClass.REPORT: settings.db_statement_timeout_report_seconds,
        RequestClass.HEALTH: settings.db_statement_timeout_health_seconds,
    }[request_class]
    return round(seconds * 1000)


def anonymous_timeout_ms(settings: DatabaseSettings | None = None) -> int:
    """An anonymous visitor's statement timeout in milliseconds (``DB_STATEMENT_TIMEOUT_ANONYMOUS_SECONDS``).

    Every query on the routes open to anonymous reading is an indexed read that
    finishes far inside it; the limit is there so a crafted search cannot hold
    a connection open. ``specivo.core.security.anonymous_read_scope`` sets it in
    a savepoint, in place of the request's read limit.
    """
    if settings is None:
        from specivo.core.db_settings import get_database_settings

        settings = get_database_settings()
    return round(settings.db_statement_timeout_anonymous_seconds * 1000)


def current_class() -> RequestClass | None:
    """The request class of the request or tool call in progress, if any."""
    return _request_class.get()


def current_timeout_ms() -> int | None:
    """The statement timeout of the request in progress in milliseconds (0: none); None outside a request."""
    request_class = _request_class.get()
    return None if request_class is None else timeout_ms(request_class)


@contextmanager
def request_class(value: RequestClass | None) -> Iterator[None]:
    """Run the block as a request of class *value*; the previous class comes back afterwards.

    None runs it as outside any request: the server's own limit applies.
    """
    token = _request_class.set(value)
    try:
        yield
    finally:
        _request_class.reset(token)


def set_local_sql(ms: int) -> str:
    """The ``SET LOCAL`` statement for a limit of *ms* milliseconds (an integer, never user input)."""
    return f"SET LOCAL statement_timeout = {int(ms)}"


def apply_to_transaction(session: Any, transaction: Any, connection: Any) -> None:  # noqa: ARG001
    """``after_begin`` listener: give the new transaction the request's statement timeout.

    Does nothing outside a request, so Celery tasks, commands and migrations
    keep the server's own setting; nothing either for a limit of 0, so the
    role's or database's own ``statement_timeout`` applies. Only the outer
    transaction gets it: SQLAlchemy fires ``after_begin`` for a savepoint
    (``begin_nested``) too, and setting it again there would lift a stricter
    limit set before the savepoint (the anonymous reader's).
    """
    if getattr(transaction, "nested", False):
        return
    ms = current_timeout_ms()
    if ms:
        connection.exec_driver_sql(set_local_sql(ms))


def is_statement_timeout(exc: BaseException) -> bool:
    """Whether *exc* (a SQLAlchemy ``DBAPIError`` or the driver's error) is a cancelled statement."""
    return has_sqlstate(exc, QUERY_CANCELED)


def has_sqlstate(exc: BaseException, *codes: str) -> bool:
    """Whether *exc*, or an error it came from, carries one of the SQLSTATE *codes*."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if getattr(current, "sqlstate", None) in codes or getattr(current, "pgcode", None) in codes:
            return True
        current = getattr(current, "orig", None) or getattr(current, "__cause__", None)
    return False


def timeout_seconds_label(ms: int | None) -> str:
    """The limit in whole seconds for messages ("10"), or "" when there is none."""
    if not ms:
        return ""
    return f"{ms / 1000:g}"


class StatementTimeoutMiddleware:
    """Set the request class of each HTTP request and WebSocket connection (see the module docstring).

    Raw ASGI, so the class stays set while a streamed response body is sent
    (a download that reads in its own session keeps the limit per statement).
    The lifespan gets no class.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            with request_class(RequestClass.READ):
                await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        from specivo.core.app_url import strip_base

        with request_class(classify(scope.get("method", "GET"), strip_base(scope.get("path", "/")))):
            await self.app(scope, receive, send)
