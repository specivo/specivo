"""Structured error handling with machine-readable error codes."""

from __future__ import annotations

import html
import logging
import re
from http import HTTPStatus
from typing import Any

from fastapi import Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger(__name__)

#: What PostgreSQL says to a NUL character: in text (``character_not_in_repertoire``), in ``jsonb``
#: (``untranslatable_character``).
_UNSTORABLE_TEXT = ("22021", "22P05")


class AppError(Exception):
    """Base application error with structured error code."""

    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 400,
        field: str | None = None,
        details: dict | None = None,
        headers: dict[str, str] | None = None,
    ):
        super().__init__(message)  # makes str(exc) return the message
        self.code = code
        self.message = message
        self.status_code = status_code
        self.field = field
        self.details = details
        self.headers = headers


class NotFoundError(AppError):
    def __init__(self, message: str = "Not found", **kwargs):
        super().__init__(code="not_found", message=message, status_code=404, **kwargs)


class PermissionDeniedError(AppError):
    def __init__(self, message: str = "Permission denied", **kwargs):
        super().__init__(code="permission_denied", message=message, status_code=403, **kwargs)


class ConflictError(AppError):
    def __init__(self, message: str = "Conflict", **kwargs):
        super().__init__(code="conflict_lock_version", message=message, status_code=409, **kwargs)


class UnauthorizedError(AppError):
    def __init__(self, message: str = "Unauthorized", **kwargs):
        super().__init__(code="unauthorized", message=message, status_code=401, **kwargs)


class AnonymousAccessDeniedError(UnauthorizedError):
    """The anonymous user may not reach this project (401).

    Raised identically whether the project is private, not opted in to
    anonymous reading, archived, or the instance switch is off, so the
    response reveals none of those. It carries no project key.
    """

    def __init__(self) -> None:
        super().__init__("Authentication required")


class ValidationError(AppError):
    def __init__(self, message: str = "Validation error", **kwargs):
        super().__init__(code="validation_error", message=message, status_code=422, **kwargs)


# Map HTTP status codes to semantic error codes
_HTTP_STATUS_CODES: dict[int, str] = {
    status.HTTP_400_BAD_REQUEST: "bad_request",
    status.HTTP_401_UNAUTHORIZED: "unauthorized",
    status.HTTP_403_FORBIDDEN: "permission_denied",
    status.HTTP_404_NOT_FOUND: "not_found",
    status.HTTP_405_METHOD_NOT_ALLOWED: "method_not_allowed",
    status.HTTP_409_CONFLICT: "conflict",
    status.HTTP_410_GONE: "gone",
    status.HTTP_422_UNPROCESSABLE_CONTENT: "validation_error",
    status.HTTP_429_TOO_MANY_REQUESTS: "rate_limit_exceeded",
    status.HTTP_500_INTERNAL_SERVER_ERROR: "internal_error",
    status.HTTP_502_BAD_GATEWAY: "bad_gateway",
    status.HTTP_503_SERVICE_UNAVAILABLE: "service_unavailable",
}

# Default human-readable titles for common HTTP error codes
_ERROR_TITLES: dict[int, str] = {
    400: "Bad request",
    401: "Unauthorized",
    403: "Access denied",
    404: "Page not found",
    405: "Method not allowed",
    409: "Conflict",
    410: "Gone",
    422: "Validation error",
    429: "Too many requests",
    500: "Something went wrong",
    502: "Bad gateway",
    503: "Service unavailable",
}

# Default user-facing messages for common HTTP error codes
_ERROR_MESSAGES: dict[int, str] = {
    403: (
        "You don't have permission to view this resource. "
        "If you believe this is a mistake, contact your project administrator."
    ),
    404: (
        "The page you're looking for doesn't exist or has been moved. "
        "Check the URL or navigate back to familiar ground."
    ),
    500: (
        "An unexpected error occurred. The issue has been logged "
        "and we'll look into it. Try refreshing the page or come back later."
    ),
}


def _error_body(errors: list[dict]) -> dict:
    return {"errors": errors}


def _wants_html(request: Request) -> bool:
    """Return True if the request prefers an HTML response (browser)."""
    accept = request.headers.get("accept", "")
    # Quick heuristic: browsers send text/html before application/json.
    # API clients (fetch with json, curl, httpie) send application/json
    # or omit text/html entirely.
    if "text/html" not in accept:
        return False
    # If both are present, check which appears first
    html_pos = accept.find("text/html")
    json_pos = accept.find("application/json")
    if json_pos == -1:
        return True
    return html_pos < json_pos


def _render_error_html(
    request: Request,
    status_code: int,
    title: str | None = None,
    message: str | None = None,
    details: dict[str, str] | None = None,
) -> HTMLResponse:
    """Render a styled HTML error page.

    Uses the authenticated layout (pages/error.html with sidebar + header)
    when possible, falling back to the standalone layout (_shared/errors/error.html)
    if the template or user context is unavailable.
    """
    title = title or _ERROR_TITLES.get(status_code, "Error")
    message = message or _ERROR_MESSAGES.get(status_code, str(status_code))

    # Always include the request path in details for context
    if details is None:
        details = {}
    if "Path" not in details:
        details["Path"] = str(request.url.path)

    context = {
        "request": request,
        "status_code": status_code,
        "title": title,
        "message": message,
        "details": details if details else None,
    }

    try:
        from specivo.web.deps import get_templates

        templates = get_templates()

        # Try the full layout first (with sidebar/header)
        try:
            return templates.TemplateResponse(
                request,
                "pages/error.html",
                context,
                status_code=status_code,
            )
        except Exception as exc:  # noqa: BLE001 - the full layout needs more context; the bare page follows
            logger.debug("Error page layout failed for %s, using the bare page: %s", status_code, type(exc).__name__)

        # Fall back to standalone error template
        return templates.TemplateResponse(
            request,
            "errors/error.html",
            context,
            status_code=status_code,
        )
    except Exception:
        # Last resort: if template rendering itself fails, return minimal HTML
        logger.exception("Failed to render error template for %s", status_code)
        return HTMLResponse(
            # The message can echo user input: escape it, the title too.
            content=f"<h1>{status_code} — {html.escape(str(title))}</h1><p>{html.escape(str(message))}</p>",
            status_code=status_code,
        )


# Paths that are not web pages: their callers are programs and always get the
# JSON error, whatever their Accept header says. Listed without the stealth
# prefix.
_NON_PAGE_PREFIXES = ("/api/", "/mcp", "/scim/", "/hooks/", "/health")


def _is_page_request(request: Request) -> bool:
    """Whether *request* is for a web page (or an htmx partial of one), not the API."""
    from specivo.core.app_url import strip_base

    path = strip_base(request.url.path)
    if path.startswith(_NON_PAGE_PREFIXES):
        return False
    return request.headers.get("hx-request") == "true" or _wants_html(request)


def _render_rate_limited(request: Request, exc: AppError) -> HTMLResponse:
    """The 429 a person sees: a page in the app's layout, or a fragment for htmx.

    Keeps every header the limiter set (``Retry-After``, ``X-RateLimit-*``)
    and is never cached. When the refusing limit is a search budget the page
    says that searching is paused; any other limit gets the general wording.
    """
    from specivo.core.middleware import ANONYMOUS_READER_STATE_KEY
    from specivo.core.search_limits import SEARCH_BUCKETS

    headers = dict(exc.headers or {})
    headers["Cache-Control"] = "no-store"
    try:
        retry_after = max(1, int(headers.get("Retry-After") or (exc.details or {}).get("retry_after") or 60))
    except TypeError, ValueError:
        retry_after = 60
    headers["Retry-After"] = str(retry_after)
    htmx = request.headers.get("hx-request") == "true"
    context = {
        "status_code": 429,
        "retry_after": retry_after,
        "is_search": getattr(request.state, "rate_limit_bucket", None) in SEARCH_BUCKETS,
        "retry_url": request.url.path + (f"?{request.url.query}" if request.url.query else ""),
        "anonymous": bool(getattr(request.state, ANONYMOUS_READER_STATE_KEY, False)),
    }
    template = "pages/_rate_limited_inline.html" if htmx else "pages/rate_limited.html"
    try:
        from specivo.web.deps import get_templates

        return get_templates().TemplateResponse(request, template, context, status_code=429, headers=headers)
    except Exception:
        logger.exception("Failed to render the rate limit page")
        return HTMLResponse(
            content=f"<h1>429 - {_ERROR_TITLES[429]}</h1><p>Retry-After: {retry_after}</p>",
            status_code=429,
            headers=headers,
        )


async def app_error_handler(request: Request, exc: AppError) -> JSONResponse | HTMLResponse:
    if exc.status_code == 429 and _is_page_request(request):
        return _render_rate_limited(request, exc)
    if _wants_html(request) and exc.status_code in (403, 404, 500):
        return _render_error_html(
            request,
            status_code=exc.status_code,
            message=exc.message if exc.message != exc.code else None,
            details=exc.details,
        )
    return JSONResponse(
        status_code=exc.status_code,
        content=_error_body([{"code": exc.code, "message": exc.message, "field": exc.field, "details": exc.details}]),
        headers=exc.headers,
    )


def _outside_prefix(request: Request) -> bool:
    """Whether a stealth prefix is set and *request* is not under it.

    Such a request reached no route of the application (only ``robots.txt``
    and the sitemap live outside the prefix). Its error must not render a
    page: the page would link the prefix, its assets and the product to
    whoever probes the root.
    """
    from specivo.core.app_url import base_path, is_under_base

    return bool(base_path()) and not is_under_base(request.url.path)


def _bare_error(status_code: int) -> PlainTextResponse:
    """An error that says nothing about what is serving it."""
    try:
        phrase = HTTPStatus(status_code).phrase
    except ValueError:
        phrase = "Error"
    return PlainTextResponse(phrase, status_code=status_code)


async def http_exception_handler(
    request: Request, exc: StarletteHTTPException
) -> JSONResponse | HTMLResponse | PlainTextResponse:
    if _outside_prefix(request):
        return _bare_error(exc.status_code)

    # Skip HTML rendering for redirect responses (302, 307, etc.)
    if 300 <= exc.status_code < 400:
        return JSONResponse(
            status_code=exc.status_code,
            content=_error_body([{"code": "redirect", "message": str(exc.detail), "field": None, "details": None}]),
            headers=exc.headers,
        )

    if _wants_html(request) and exc.status_code in (403, 404, 500):
        detail_str = str(exc.detail) if exc.detail else None
        # Use the detail as message only if it is meaningful (not just "Not Found")
        message = None
        if detail_str and detail_str not in ("Not Found", "Forbidden", "Internal Server Error"):
            message = detail_str
        return _render_error_html(
            request,
            status_code=exc.status_code,
            message=message,
        )

    code = _HTTP_STATUS_CODES.get(exc.status_code, "http_error")
    return JSONResponse(
        status_code=exc.status_code,
        content=_error_body([{"code": code, "message": str(exc.detail), "field": None, "details": None}]),
        headers=exc.headers,
    )


async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse | HTMLResponse:
    """Catch-all for unhandled exceptions — renders a 500 page for browsers."""
    logger.exception("Unhandled exception: %s", exc)

    if _wants_html(request):
        return _render_error_html(request, status_code=500)

    return JSONResponse(
        status_code=500,
        content=_error_body(
            [{"code": "internal_error", "message": "Internal server error", "field": None, "details": None}]
        ),
    )


#: The error code of a request whose database statement ran past the request's statement timeout.
STATEMENT_TIMEOUT_CODE = "statement_timeout"
#: Response header naming the error, so the browser script can show the note of a cut-off htmx request.
ERROR_CODE_HEADER = "X-Specivo-Error"


def statement_timeout_message(timeout_ms: int | None) -> str:
    """What the caller is told when a statement ran past the request's limit."""
    from specivo.core.statement_timeout import timeout_seconds_label

    limit = timeout_seconds_label(timeout_ms)
    took = f"took longer than {limit} seconds" if limit else "took too long"
    return (
        f"The database {took} to answer this request, so it was stopped "
        "(time spent waiting for a row another change holds counts too). "
        "Narrow it (a filter, one project, a smaller page or date range) or try again in a moment."
    )


def _route_label(request: Request) -> str:
    """The matched route's path template (``/api/v1/projects/{key}/``), else the raw path."""
    route = request.scope.get("route")
    return str(getattr(route, "path", None) or request.url.path)


async def database_error_handler(request: Request, exc: Exception) -> JSONResponse | HTMLResponse:
    """Answer a statement cut off by the statement timeout; any other database error goes on as before.

    An int path id the driver refused to encode for its column (out of the column's integer range)
    is answered as an unknown id: the 404 of :func:`app_error_handler` (``specivo.core.path_ids``).
    Text with a NUL character, in a search or a form field, is refused with 422 ``invalid_text``:
    PostgreSQL takes it in no text column and no comparison.

    A cancelled statement (SQLSTATE 57014) gets a 503 with the code
    ``statement_timeout``: a page in the app's layout for a browser, a short
    note for an htmx request, the JSON error envelope for everyone else. It is
    logged as a warning with the route and the limit in force. Every other
    database error is re-raised, so it reaches the catch-all handler (and the
    test client) exactly as it did without this handler.
    """
    from specivo.core.i18n import gettext as _
    from specivo.core.middleware import ANONYMOUS_READER_STATE_KEY
    from specivo.core.path_ids import path_id_overflow
    from specivo.core.statement_timeout import (
        anonymous_timeout_ms,
        current_class,
        current_timeout_ms,
        has_sqlstate,
        is_statement_timeout,
    )

    if path_id_overflow(request, exc):
        # An int path id its column cannot hold: the unknown id's 404 (specivo.core.path_ids).
        return await app_error_handler(request, NotFoundError())
    if has_sqlstate(exc, *_UNSTORABLE_TEXT):
        # Without the error: it quotes the statement and what was sent.
        logger.warning("Text that cannot be stored: %s %s", request.method, _route_label(request))
        message = _("The text holds a character that can't be stored")
        return await app_error_handler(request, AppError(code="invalid_text", message=message, status_code=422))
    if not is_statement_timeout(exc):
        raise exc
    # The limit that fired: an anonymous visitor's reads run under the stricter anonymous one.
    anonymous = getattr(request.state, ANONYMOUS_READER_STATE_KEY, False)
    timeout_ms = anonymous_timeout_ms() if anonymous else current_timeout_ms()
    request_class = current_class()
    logger.warning(
        "Statement timeout: %s %s (request class %s, limit %s ms)",
        request.method,
        _route_label(request),
        request_class.value if request_class is not None else "none",
        timeout_ms if timeout_ms is not None else "server default",
    )
    message = statement_timeout_message(timeout_ms)
    headers = {ERROR_CODE_HEADER: STATEMENT_TIMEOUT_CODE, "Cache-Control": "no-store"}
    if _is_page_request(request) and not _outside_prefix(request):
        if request.headers.get("hx-request") == "true":
            return HTMLResponse(
                f'<div class="sp-request-timeout-inline" role="alert">{html.escape(message)}</div>',
                status_code=503,
                headers=headers,
            )
        response = _render_error_html(request, status_code=503, title="The request took too long", message=message)
        response.headers.update(headers)
        return response
    return JSONResponse(
        status_code=503,
        content=_error_body(
            [
                {
                    "code": STATEMENT_TIMEOUT_CODE,
                    "message": message,
                    "field": None,
                    "details": {"timeout_seconds": (timeout_ms or 0) / 1000 or None},
                }
            ]
        ),
        headers=headers,
    )


_SECRET_FIELD = re.compile(r"(?i)(key|secret|password|token|(connect|link)_code)$")


def _echoable_input(error: Any, field_parts: list[str]) -> Any:
    """The input to show back with a validation error, or None.

    Never a key, secret, password or token (any part of the path naming one:
    proxies and client logs keep answers), never a whole object or list (it
    may hold one), and nothing for a missing field or a body-level error.
    """
    raw_input = error.get("input")
    if error.get("type") == "missing" or not field_parts or isinstance(raw_input, dict | list):
        return None
    if any(_SECRET_FIELD.search(part) for part in field_parts):
        return None
    return raw_input


async def request_validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:  # noqa: ARG001
    """Convert Pydantic V2 RequestValidationError into the standard error envelope."""
    errors = []
    for error in exc.errors():
        loc = error.get("loc", ())
        # Skip the first element if it's "body" / "query" / "path" — keep field path only
        field_parts = [str(p) for p in loc if p not in ("body", "query", "path", "header")]
        field = ".".join(field_parts) if field_parts else None
        raw_input = _echoable_input(error, field_parts)
        if isinstance(raw_input, bytes):
            raw_input = raw_input.decode("utf-8", errors="replace")
        errors.append(
            {
                "code": "validation_error",
                "message": error.get("msg", "Validation error"),
                "field": field,
                "details": {"type": error.get("type"), "input": raw_input},
            }
        )
    return JSONResponse(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, content=_error_body(errors))
