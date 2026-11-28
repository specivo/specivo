"""Audit of REST requests made with an API key or a bearer token.

One raw ASGI middleware, :class:`ApiRequestAuditMiddleware`, covers every route under
``/api/v1/``; no endpoint writes these rows itself. It looks at a request only after the
response has been sent, so nothing it does adds database work to the request.

* A **write** (POST, PUT, PATCH, DELETE) writes one ``api_request`` row: method, the route
  *template* (``/api/v1/issues/{issue_ref}/``, never the raw path or the query string), the
  path parameters that name an object, the status code, the key's id and name, the agent
  session, the client address, user agent and request id. Refused writes count: a 403, 404,
  409 or 422 shows probing. The project is set when the route names one.
* A **read** (GET, HEAD) is counted, not logged one by one: each key or token gets one
  ``api_key_used`` row per :data:`READ_WINDOW_SECONDS`, with the number of reads and the
  route templates read in that window.
* Browser sessions (the ``access_token`` cookie) are not covered here: they have their own
  sign-in audit. Neither are the ingest endpoints in :data:`SELF_AUDITED_ROUTES`, which
  record themselves once per batch.

Request and response bodies, the query string and the ``Authorization`` header are never
read. The row is written in a session of its own, with a timeout; a failure is logged and
never fails the request. Redis holds the read counters and the flood guards; without Redis
the read windows are kept in the process and the guards are skipped.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select, update
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from specivo.core.app_url import base_path
from specivo.core.config import get_settings

logger = logging.getLogger(__name__)

#: Reads of one key or token are summed into one ``api_key_used`` row per window.
READ_WINDOW_SECONDS = 300

#: Write rows per key or token per minute. Past it one marked row is written and the rest
#: of the minute is dropped, so a runaway client cannot flood the log.
WRITE_ROWS_PER_MINUTE = 600

#: A key or token that is rate limited (429) writes one row a minute, not one per refusal.
THROTTLED_ROW_WINDOW_SECONDS = 60

#: The longest time a row may take to write after the response.
WRITE_TIMEOUT_SECONDS = 5

#: Most distinct route templates kept in one ``api_key_used`` row.
MAX_ROUTES_PER_ROW = 50

_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_READ_METHODS = frozenset({"GET", "HEAD"})

#: ``(method, route template)`` of the endpoints that audit themselves once per batch.
SELF_AUDITED_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/api/v1/ai-usage/ingest"),
        ("POST", "/api/v1/ai-usage/ingest/"),
        ("POST", "/api/v1/agent-activity/ingest"),
        ("POST", "/api/v1/agent-activity/ingest/"),
        ("POST", "/api/v1/hermes/events/{token}"),
        ("POST", "/api/v1/hermes/events/{token}/"),
    }
)

#: Path parameters named like these hold a secret or a login handle; they are never stored.
_NEVER_STORED_PARAMS = frozenset({"token", "session_id"})
#: Path parameters (besides ``*_id``) that name an object.
_NAMING_PARAMS = frozenset({"project_key", "key", "issue_ref", "slug", "code", "principal_type"})
_PARAM_VALUE_MAX = 100


def _names_an_object(name: str) -> bool:
    if name in _NEVER_STORED_PARAMS:
        return False
    return name in _NAMING_PARAMS or name.endswith("_id")


#: Full route template of each endpoint, by the identity of its route object. FastAPI keeps
#: included routers apart, so ``route.path_format`` alone lacks the router prefixes
#: (``/issues/{issue_ref}/`` instead of ``/api/v1/issues/{issue_ref}/``).
_templates: dict[int, str] = {}
_templates_app: int | None = None


def _load_templates(app: object) -> None:
    global _templates_app
    from fastapi.routing import APIRoute, iter_route_contexts

    found: dict[int, str] = {}
    for context in iter_route_contexts(getattr(app, "routes", [])):
        if isinstance(context.original_route, APIRoute):
            found[id(context.original_route)] = str(context.path_format or context.path)
    _templates.clear()
    _templates.update(found)
    _templates_app = id(app)


def route_template(scope: Scope) -> str | None:
    """The route template of the matched route without the stealth prefix, or ``None``.

    Read from the route FastAPI matched (``/api/v1/issues/{issue_ref}/``), so the raw path
    and the query string are never involved. ``None`` for a request no route matched.
    """
    route = scope.get("route")
    if route is None:
        return None
    app = scope.get("app")
    template = _templates.get(id(route)) if _templates_app == id(app) else None
    if template is None and app is not None:
        _load_templates(app)
        template = _templates.get(id(route))
    if template is None:
        template = getattr(route, "path_format", None) or getattr(route, "path", None)
    if not isinstance(template, str):
        return None
    prefix = base_path()
    if prefix and template.startswith(prefix + "/"):
        template = template[len(prefix) :]
    return template


def named_params(scope: Scope) -> dict[str, Any]:
    """The path parameters of the matched route that name an object (keys, refs, slugs, ids)."""
    params = scope.get("path_params") or {}
    result: dict[str, Any] = {}
    for name, value in params.items():
        if not _names_an_object(name):
            continue
        result[name] = value if isinstance(value, int) else str(value)[:_PARAM_VALUE_MAX]
    return result


def _project_key_of(params: Mapping[str, Any], template: str) -> str | None:
    """The project key a route names, from ``{project_key}``, ``/projects/{key}`` or an issue ref."""
    key = params.get("project_key")
    if key is None and template.startswith(("/api/v1/projects/{key}",)):
        key = params.get("key")
    if key is None and isinstance(params.get("issue_ref"), str):
        head, sep, _ = params["issue_ref"].rpartition("-")
        key = head if sep else None
    return key.strip() if isinstance(key, str) and key.strip() else None


@dataclass(slots=True)
class _Window:
    """The reads of one key or token in the window this process opened for it."""

    identity: str
    base: dict[str, Any]
    app: object
    opened_at: float = field(default_factory=time.monotonic)
    task: asyncio.Task[None] | None = None
    # Counters kept here only when Redis is not available.
    reads: int = 0
    refused: int = 0
    routes: dict[str, int] = field(default_factory=dict)
    in_redis: bool = False


#: The windows this process opened and has not written yet.
_open_windows: dict[str, _Window] = {}


def _reset_for_tests() -> None:
    """Forget every open window and cancel their timers."""
    for window in _open_windows.values():
        if window.task is not None:
            window.task.cancel()
    _open_windows.clear()


def _session_provider(app: object) -> Any:
    from specivo.core.database import get_db

    overrides = getattr(app, "dependency_overrides", None) or {}
    return overrides.get(get_db, get_db)


async def _write_rows(app: object, rows: list[dict[str, Any]], *, count_session: int | None = None) -> None:
    """Insert *rows* in a short transaction of their own.

    Rows that carry ``_project_key`` get the project's id. *count_session* is the agent
    session whose ``tool_call_count`` goes up by one, in the same transaction.
    """
    from specivo.models.agent_session import AgentSession
    from specivo.models.project import Project
    from specivo.services.security_audit_service import bounded_log

    async with asynccontextmanager(_session_provider(app))() as session:
        for row in rows:
            project_key = row.pop("_project_key", None)
            if project_key and row.get("project_id") is None:
                row["project_id"] = await session.scalar(
                    select(Project.id).where(func.upper(Project.key) == project_key.upper())
                )
            session.add(bounded_log(row))
        if count_session is not None:
            await session.execute(
                update(AgentSession)
                .where(AgentSession.id == count_session)
                .values(tool_call_count=AgentSession.tool_call_count + 1)
                .execution_options(synchronize_session=False)
            )


async def _write_safely(app: object, rows: list[dict[str, Any]], *, count_session: int | None = None) -> None:
    try:
        await asyncio.wait_for(_write_rows(app, rows, count_session=count_session), WRITE_TIMEOUT_SECONDS)
    except Exception:
        logger.warning("API request audit write failed", exc_info=True)


async def _redis() -> Any | None:
    try:
        from specivo.core.redis import get_redis

        return await get_redis()
    except Exception:
        logger.debug("API request audit: Redis unavailable", exc_info=True)
        return None


async def _admit_write(identity: str, status: int) -> tuple[bool, bool]:
    """Whether a write row is written, and whether it is the marked overflow row.

    A rate-limited (429) answer writes one row a minute per key; a key past
    :data:`WRITE_ROWS_PER_MINUTE` rows in a minute writes one marked row and then none.
    Both are skipped (the row is written) when Redis cannot be asked.
    """
    redis = await _redis()
    if redis is None:
        return True, False
    try:
        if status == 429:
            fresh = await redis.set(f"audit:api_throttled:{identity}", "1", nx=True, ex=THROTTLED_ROW_WINDOW_SECONDS)
            return bool(fresh), False
        bucket = f"audit:api_writes:{identity}:{int(time.time() // 60)}"
        pipe = redis.pipeline(transaction=False)
        pipe.incr(bucket)
        pipe.expire(bucket, 120)
        count = int((await pipe.execute())[0])
    except Exception:
        logger.debug("API request audit: write guard unavailable", exc_info=True)
        return True, False
    if count > WRITE_ROWS_PER_MINUTE:
        return False, False
    return True, count == WRITE_ROWS_PER_MINUTE


class ApiRequestAuditMiddleware:
    """Write the audit rows of REST requests made with an API key or token (module docstring)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] not in _WRITE_METHODS | _READ_METHODS:
            await self.app(scope, receive, send)
            return

        status = 500

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            # Nothing below may fail or delay the request: the response is out.
            try:
                await self._audit(scope, status)
            except Exception:
                logger.warning("API request audit failed", exc_info=True)

    async def _audit(self, scope: Scope, status: int) -> None:
        state = scope.get("state") or {}
        actor = state.get("api_audit_actor")
        if not actor:
            return
        template = route_template(scope)
        api_prefix = get_settings().api_v1_prefix
        if template is None or not template.startswith(api_prefix + "/"):
            return
        method = scope["method"]
        if (method, template) in SELF_AUDITED_ROUTES:
            return

        from specivo.services.security_audit_service import current_request_info

        origin = current_request_info()
        identity = f"key:{actor['api_key_id']}" if actor.get("api_key_id") else f"user:{actor['user_id']}"
        base: dict[str, Any] = {
            "user_id": actor["user_id"],
            "agent_session_id": state.get("agent_session_id"),
            **origin,
        }
        who = {
            "source": "rest",
            "auth": actor["auth"],
            **(
                {"api_key_id": actor["api_key_id"], "api_key_name": actor.get("api_key_name")}
                if actor.get("api_key_id")
                else {}
            ),
        }
        app = scope.get("app")
        if method in _WRITE_METHODS:
            await self._audit_write(app, identity, base, who, scope, template, status)
        else:
            await note_read(app, identity, {**base, "_who": who}, template, status)

    @staticmethod
    async def _audit_write(
        app: object,
        identity: str,
        base: dict[str, Any],
        who: dict[str, Any],
        scope: Scope,
        template: str,
        status: int,
    ) -> None:
        from specivo.services.security_audit_service import AuditEvent

        admitted, overflow = await _admit_write(identity, status)
        if not admitted:
            return
        params = named_params(scope)
        details: dict[str, Any] = {
            **who,
            "method": scope["method"],
            "route": template,
            "status": status,
        }
        if params:
            details["params"] = params
        if overflow:
            details["rate_capped"] = WRITE_ROWS_PER_MINUTE
        row = {
            "event_type": str(AuditEvent.API_REQUEST),
            **base,
            # A 404 can mean "a project the caller cannot reach": it is not tied to the project,
            # so the project's own timeline never shows an outsider's probe (the key stays in
            # ``params`` for administrators).
            "_project_key": None if status == 404 else _project_key_of(params, template),
            "details": details,
        }
        # A write counts as one call of its agent session, like an MCP tool call.
        await _write_safely(app, [row], count_session=base.get("agent_session_id"))


async def note_read(app: object, identity: str, base: dict[str, Any], template: str, status: int) -> None:
    """Count one read in the identity's window; the process that opens a window writes its row.

    Redis (one pipelined round trip) holds the counters, so reads served by any worker add
    up; the worker that wins the window's gate sleeps until it ends and writes the row.
    Without Redis the counters live in this process.
    """
    window = _open_windows.get(identity)
    redis = await _redis()
    opened = False
    if redis is not None:
        counters = f"audit:api_reads:{identity}"
        try:
            pipe = redis.pipeline(transaction=False)
            pipe.set(f"audit:api_reads_gate:{identity}", "1", nx=True, ex=READ_WINDOW_SECONDS)
            pipe.hincrby(counters, "n", 1)
            pipe.hincrby(counters, f"t:{template}", 1)
            if status >= 400:
                pipe.hincrby(counters, "x", 1)
            pipe.expire(counters, READ_WINDOW_SECONDS * 3)
            results = await pipe.execute()
            opened = bool(results[0]) and window is None
            if opened:
                window = _Window(identity=identity, base=base, app=app, in_redis=True)
        except Exception:
            logger.debug("API request audit: read counters unavailable", exc_info=True)
            redis = None
            window = _open_windows.get(identity)
    if redis is None:
        if window is None:
            window = _Window(identity=identity, base=base, app=app)
            opened = True
        window.reads += 1
        window.refused += 1 if status >= 400 else 0
        window.routes[template] = window.routes.get(template, 0) + 1
    if opened and window is not None:
        _open_windows[identity] = window
        window.task = asyncio.get_running_loop().create_task(_flush_after(window))


async def _flush_after(window: _Window) -> None:
    try:
        await asyncio.sleep(READ_WINDOW_SECONDS)
    except asyncio.CancelledError:
        return
    await _flush_window(window)


async def _flush_window(window: _Window, *, force: bool = False) -> None:
    """Write the ``api_key_used`` row of a window and close it.

    *force* closes a window before its time, so the next read opens a new one.
    """
    if _open_windows.get(window.identity) is window:
        del _open_windows[window.identity]
    reads, refused, routes = window.reads, window.refused, dict(window.routes)
    if window.in_redis:
        counts = await _take_redis_counts(window.identity, reopen=force)
        if counts is None:
            return
        reads, refused, routes = counts
    if reads <= 0:
        return
    from specivo.services.security_audit_service import AuditEvent

    who = dict(window.base.get("_who") or {})
    ordered = sorted(routes.items(), key=lambda item: (-item[1], item[0]))
    details: dict[str, Any] = {
        **who,
        "reads": reads,
        "window_seconds": READ_WINDOW_SECONDS,
        "routes": dict(ordered[:MAX_ROUTES_PER_ROW]),
    }
    if len(ordered) > MAX_ROUTES_PER_ROW:
        details["routes_omitted"] = len(ordered) - MAX_ROUTES_PER_ROW
    if refused:
        details["refused"] = refused
    row = {
        "event_type": str(AuditEvent.API_KEY_USED),
        **{k: v for k, v in window.base.items() if not k.startswith("_")},
        "details": details,
    }
    await _write_safely(window.app, [row])


async def _take_redis_counts(identity: str, *, reopen: bool = False) -> tuple[int, int, dict[str, int]] | None:
    """Read and delete the window's counters; ``None`` when Redis cannot be asked.

    With *reopen* the window's gate goes too (a window closed early).
    """
    redis = await _redis()
    if redis is None:
        return None
    try:
        counters = f"audit:api_reads:{identity}"
        pipe = redis.pipeline(transaction=True)
        pipe.hgetall(counters)
        pipe.delete(counters)
        if reopen:
            pipe.delete(f"audit:api_reads_gate:{identity}")
        data = (await pipe.execute())[0]
    except Exception:
        logger.warning("API request audit: read counters lost", exc_info=True)
        return None
    routes = {k[2:]: int(v) for k, v in data.items() if k.startswith("t:")}
    return int(data.get("n", 0)), int(data.get("x", 0)), routes


async def flush_open_windows() -> None:
    """Write every open read window now (shutdown, and tests)."""
    for window in list(_open_windows.values()):
        if window.task is not None:
            window.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await window.task
        await _flush_window(window, force=True)
