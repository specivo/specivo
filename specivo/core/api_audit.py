"""Audit of REST requests made with an API key or a bearer token.

One raw ASGI middleware, :class:`ApiRequestAuditMiddleware`, covers every route under
``/api/v1/``; no endpoint writes these rows itself. It looks at a request only after the
response has been sent, so nothing it does adds database work to the request.

* A **write** (POST, PUT, PATCH, DELETE) writes one ``api_request`` row: method, the route
  *template* (``/api/v1/issues/{issue_ref}/``, never the raw path or the query string), the
  path parameters that name an object, the status code, the key's id and name, the agent
  session, the client address, user agent and request id. Refused writes count: a 403, 404,
  409 or 422 shows probing. The project is set when the route names one. A write that
  succeeded (status below 400) always gets its own row, whatever else the key did that
  minute. Past :data:`REFUSED_ROWS_PER_MINUTE` refused writes in a minute, the rest are
  summed into one summary row at the end of the minute (count, routes, status split).
* A **read** (GET, HEAD) is counted, not logged one by one: each key or token gets one
  ``api_key_used`` row per :data:`READ_WINDOW_SECONDS`, with the number of reads, the route
  templates read, the status split and the distinct client addresses and user agents seen
  in that window (a key used from two places shows both).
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
import sys
import time
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select, text, update
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from specivo.core.app_url import base_path
from specivo.core.config import get_settings
from specivo.core.request_state import forget_request_state

logger = logging.getLogger(__name__)

#: Reads of one key or token are summed into one ``api_key_used`` row per window.
READ_WINDOW_SECONDS = 300

#: Own rows for refused writes (status 400 and up) per key or token per minute. The rest of
#: the minute's refusals are summed into one summary row. Successful writes are never
#: counted here and are never summed or dropped.
REFUSED_ROWS_PER_MINUTE = 60

#: Refused writes past the cap are summed per window of this length.
SUMMARY_WINDOW_SECONDS = 60

#: Most distinct client addresses, user agents and route templates kept in one window row.
MAX_ADDRESSES_PER_ROW = 50
MAX_USER_AGENTS_PER_ROW = 50
_USER_AGENT_KEPT = 200

#: The longest the whole audit of one request may take after the response (Redis included).
AUDIT_TIMEOUT_SECONDS = 2

#: The longest the shutdown flush of all open windows may take.
FLUSH_TIMEOUT_SECONDS = 10

#: The longest time a row may take to write after the response.
WRITE_TIMEOUT_SECONDS = 5

#: Most distinct route templates kept in one window row.
MAX_ROUTES_PER_ROW = 50

_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_READ_METHODS = frozenset({"GET", "HEAD"})

#: Route templates of the batch ingest endpoints (with and without the trailing slash).
INGEST_ROUTES: frozenset[str] = frozenset(
    {
        "/api/v1/ai-usage/ingest",
        "/api/v1/ai-usage/ingest/",
        "/api/v1/agent-activity/ingest",
        "/api/v1/agent-activity/ingest/",
    }
)

#: ``(method, route template)`` of the endpoints that audit themselves once per batch.
SELF_AUDITED_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        *(("POST", template) for template in INGEST_ROUTES),
        ("POST", "/api/v1/hermes/events/{token}"),
        ("POST", "/api/v1/hermes/events/{token}/"),
    }
)

#: Methods of an ingest endpoint: the batch push and its discovery read.
_INGEST_METHODS = frozenset({"POST", "GET", "HEAD"})


def is_ingest_call(scope: Scope) -> bool:
    """Whether a request is a batch push to an ingest endpoint, or its discovery ``GET``.

    A reporter pushing usage or activity is no agent work: such a call opens or
    extends no agent session (``specivo.core.security._track_agent_session``).
    The pushes audit themselves per batch (:data:`SELF_AUDITED_ROUTES`).
    """
    return scope.get("method") in _INGEST_METHODS and route_template(scope) in INGEST_ROUTES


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
        if isinstance(template, str):
            # Not an API route of the table: remember it, so a miss does not rebuild the table again.
            _templates[id(route)] = template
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
        if name.endswith("_id") and not str(value).isdigit():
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


@dataclass(frozen=True, slots=True)
class _Kind:
    """A kind of summary window: how long it is and the row it ends in."""

    name: str
    seconds_attr: str
    count_key: str


_READS = _Kind("reads", "READ_WINDOW_SECONDS", "reads")
_REFUSED = _Kind("refused", "SUMMARY_WINDOW_SECONDS", "writes")


@dataclass(slots=True)
class _Window:
    """A summary window of one key or token that this process opened and will write."""

    wid: str
    kind: _Kind
    identity: str
    base: dict[str, Any]
    app: object
    task: asyncio.Task[None] | None = None
    flushing: bool = False
    # Counters kept here only when Redis is not available.
    in_redis: bool = False
    n: int = 0
    routes: dict[str, int] = field(default_factory=dict)
    statuses: dict[str, int] = field(default_factory=dict)
    ips: dict[str, int] = field(default_factory=dict)
    agents: dict[str, int] = field(default_factory=dict)


#: The windows this process opened and has not written yet.
_open_windows: dict[str, _Window] = {}

#: Adds to a hash field, but only a new field while the hash holds fewer than ARGV[2] fields.
_BOUNDED_INCR = """
if redis.call('HEXISTS', KEYS[1], ARGV[1]) == 1 or redis.call('HLEN', KEYS[1]) < tonumber(ARGV[2]) then
  redis.call('HINCRBY', KEYS[1], ARGV[1], 1)
else
  redis.call('HINCRBY', KEYS[1], '_omitted', 1)
end
redis.call('EXPIRE', KEYS[1], ARGV[3])
return 1
"""


def _reset_for_tests() -> None:
    """Forget every open window and cancel their timers."""
    for window in _open_windows.values():
        if window.task is not None:
            window.task.cancel()
    _open_windows.clear()


def _bump(counts: dict[str, int], name: str, limit: int) -> None:
    if name in counts or len(counts) < limit:
        counts[name] = counts.get(name, 0) + 1
    else:
        counts["_omitted"] = counts.get("_omitted", 0) + 1


def _session_provider(app: object) -> Any:
    from specivo.core.database import get_db

    overrides = getattr(app, "dependency_overrides", None) or {}
    return overrides.get(get_db, get_db)


async def _write_rows(app: object, rows: list[dict[str, Any]], *, count_session: int | None = None) -> None:
    """Insert *rows* in a short transaction of their own.

    Rows that carry ``_project_key`` get the project's id. *count_session* is the agent
    session whose ``tool_call_count`` goes up by one, in a second transaction that may fail.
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
        # Its own short transaction: a concurrent request of the same agent session holds the
        # session row while it runs, and the audit row must not wait for it (or be lost with it).
        try:
            async with asynccontextmanager(_session_provider(app))() as session:
                # The short wait is for this update alone. ``SET LOCAL`` lasts until the transaction
                # ends, and a provided session may go on in the same one (a test's shared connection,
                # where a commit only releases a savepoint): the caller's value is put back. A failed
                # update rolls back, which undoes the setting by itself.
                previous = await session.scalar(text("SELECT current_setting('lock_timeout')"))
                await session.execute(text("SET LOCAL lock_timeout = '200ms'"))
                await session.execute(
                    update(AgentSession)
                    .where(AgentSession.id == count_session)
                    .values(tool_call_count=AgentSession.tool_call_count + 1)
                    .execution_options(synchronize_session=False)
                )
                await session.execute(text("SELECT set_config('lock_timeout', :value, true)"), {"value": previous})
        except Exception:
            logger.debug("API request audit: session call count skipped", exc_info=True)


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


async def _own_row_allowed(identity: str, status: int) -> bool:
    """Whether a write answered with *status* gets a row of its own.

    A write that succeeded always does. A refused one does while the key has written fewer
    than :data:`REFUSED_ROWS_PER_MINUTE` refusal rows this minute; the counter holds
    refusals only, so a burst of junk requests can never keep a real write out of the log.
    Without Redis every row is written.
    """
    if status < 400:
        return True
    redis = await _redis()
    if redis is None:
        return True
    try:
        bucket = f"audit:api_refused:{identity}:{int(time.time() // 60)}"
        pipe = redis.pipeline(transaction=False)
        pipe.incr(bucket)
        pipe.expire(bucket, 120)
        count = int((await pipe.execute())[0])
    except Exception:
        logger.debug("API request audit: refusal counter unavailable", exc_info=True)
        return True
    return count <= REFUSED_ROWS_PER_MINUTE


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
                await asyncio.wait_for(self._audit(scope, status), AUDIT_TIMEOUT_SECONDS)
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
            await note_window(app, _READS, identity, {**base, "_who": who}, template, status)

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

        if not await _own_row_allowed(identity, status):
            # Past the cap of refused writes: summed into the minute's summary row.
            await note_window(app, _REFUSED, identity, {**base, "_who": who}, f"{scope['method']} {template}", status)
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
        row = {
            "event_type": str(AuditEvent.API_REQUEST),
            **base,
            # A refused write is not tied to the project (a 404 can mean "a project the caller cannot reach", and
            # a 422 or 403 is answered before the route checks access),
            # so the project's own timeline never shows an outsider's probe (the key stays in
            # ``params`` for administrators).
            "_project_key": None if status >= 400 else _project_key_of(params, template),
            "details": details,
        }
        # A write counts as one call of its agent session, like an MCP tool call.
        await _write_safely(app, [row], count_session=base.get("agent_session_id"))


async def note_window(app: object, kind: _Kind, identity: str, base: dict[str, Any], label: str, status: int) -> None:
    """Count one request in the identity's window; the process that opens a window writes its row.

    Redis (one pipelined round trip) holds the counters, so requests served by any worker add
    up; the worker that wins the window's gate sleeps until it ends and writes the row.
    Without Redis the counters live in this process. Besides the totals the window records
    the distinct client addresses and user agents it saw, so a key used from two places
    shows both in one row.
    """
    wid = f"{kind.name}:{identity}"
    window = _open_windows.get(wid)
    redis = await _redis()
    ip = str(base.get("ip_address") or "-")
    agent = str(base.get("user_agent") or "-")[:_USER_AGENT_KEPT]
    opened = False
    if redis is not None:
        counters = f"audit:api_win:{wid}"
        seconds = getattr(sys.modules[__name__], kind.seconds_attr)
        ttl = seconds * 3
        try:
            pipe = redis.pipeline(transaction=False)
            pipe.set(f"audit:api_win_gate:{wid}", "1", nx=True, ex=seconds)
            pipe.hincrby(counters, "n", 1)
            pipe.hincrby(counters, f"t:{label}", 1)
            pipe.hincrby(counters, f"s:{status}", 1)
            pipe.expire(counters, ttl)
            pipe.eval(_BOUNDED_INCR, 1, f"{counters}:ips", ip, MAX_ADDRESSES_PER_ROW, ttl)
            pipe.eval(_BOUNDED_INCR, 1, f"{counters}:uas", agent, MAX_USER_AGENTS_PER_ROW, ttl)
            results = await pipe.execute()
            opened = bool(results[0]) and window is None
            if opened:
                window = _Window(wid=wid, kind=kind, identity=identity, base=base, app=app, in_redis=True)
        except Exception:
            logger.debug("API request audit: window counters unavailable", exc_info=True)
            redis = None
            window = _open_windows.get(wid)
    if redis is None:
        if window is None:
            window = _Window(wid=wid, kind=kind, identity=identity, base=base, app=app)
            opened = True
        window.n += 1
        window.routes[label] = window.routes.get(label, 0) + 1
        window.statuses[str(status)] = window.statuses.get(str(status), 0) + 1
        _bump(window.ips, ip, MAX_ADDRESSES_PER_ROW)
        _bump(window.agents, agent, MAX_USER_AGENTS_PER_ROW)
    if opened and window is not None:
        _open_windows[wid] = window
        window.task = asyncio.get_running_loop().create_task(_flush_after(window))


async def _flush_after(window: _Window) -> None:
    # Created inside the request that opened the window: do not keep that request's state for minutes.
    forget_request_state()
    try:
        await asyncio.sleep(getattr(sys.modules[__name__], window.kind.seconds_attr))
    except asyncio.CancelledError:
        return
    window.flushing = True
    await _flush_window(window)


async def _take_redis_window(wid: str, *, reopen: bool) -> _Window | None:
    """Read and delete a window's counters as a detached :class:`_Window`; ``None`` if Redis fails."""
    redis = await _redis()
    if redis is None:
        return None
    counters = f"audit:api_win:{wid}"
    try:
        pipe = redis.pipeline(transaction=True)
        pipe.hgetall(counters)
        pipe.hgetall(f"{counters}:ips")
        pipe.hgetall(f"{counters}:uas")
        pipe.delete(counters, f"{counters}:ips", f"{counters}:uas")
        if reopen:
            pipe.delete(f"audit:api_win_gate:{wid}")
        data, ips, agents, *_ = await pipe.execute()
    except Exception:
        logger.warning("API request audit: window counters lost", exc_info=True)
        return None
    taken = _Window(wid=wid, kind=_READS, identity="", base={}, app=None)
    taken.n = int(data.get("n", 0))
    taken.routes = {k[2:]: int(v) for k, v in data.items() if k.startswith("t:")}
    taken.statuses = {k[2:]: int(v) for k, v in data.items() if k.startswith("s:")}
    taken.ips = {k: int(v) for k, v in ips.items()}
    taken.agents = {k: int(v) for k, v in agents.items()}
    return taken


def _ranked(counts: dict[str, int], limit: int) -> tuple[dict[str, int], int]:
    """The *limit* most frequent entries of *counts*, and how many requests the rest account for."""
    omitted = counts.get("_omitted", 0)
    ordered = sorted(((k, v) for k, v in counts.items() if k != "_omitted"), key=lambda item: (-item[1], item[0]))
    for _, v in ordered[limit:]:
        omitted += v
    return dict(ordered[:limit]), omitted


async def _flush_window(window: _Window, *, force: bool = False) -> None:
    """Write the summary row of a window and close it.

    *force* closes a window before its time, so the next request opens a new one.
    """
    if _open_windows.get(window.wid) is window:
        del _open_windows[window.wid]
    data = window
    if window.in_redis:
        data = await _take_redis_window(window.wid, reopen=force)  # type: ignore[assignment]
        if data is None:
            return
    if data.n <= 0:
        return
    from specivo.services.security_audit_service import AuditEvent

    routes, routes_omitted = _ranked(data.routes, MAX_ROUTES_PER_ROW)
    ips, ips_omitted = _ranked(data.ips, MAX_ADDRESSES_PER_ROW)
    agents, agents_omitted = _ranked(data.agents, MAX_USER_AGENTS_PER_ROW)
    seconds = getattr(sys.modules[__name__], window.kind.seconds_attr)
    details: dict[str, Any] = {
        **dict(window.base.get("_who") or {}),
        window.kind.count_key: data.n,
        "window_seconds": seconds,
        "routes": routes,
        "statuses": dict(sorted(data.statuses.items())),
        "ips": ips,
        "user_agents": agents,
    }
    refused = sum(v for k, v in data.statuses.items() if k.isdigit() and int(k) >= 400)
    if window.kind is _READS and refused:
        details["refused"] = refused
    if window.kind is _REFUSED:
        details["summary"] = True
    for name, count in (("routes", routes_omitted), ("ips", ips_omitted), ("user_agents", agents_omitted)):
        if count:
            details[f"{name}_omitted"] = count
    event = AuditEvent.API_KEY_USED if window.kind is _READS else AuditEvent.API_REQUEST
    row = {
        "event_type": str(event),
        **{k: v for k, v in window.base.items() if not k.startswith("_") and k != "request_id"},
        "details": details,
    }
    await _write_safely(window.app, [row])


async def flush_open_windows() -> None:
    """Write every open window now (shutdown, and tests), within :data:`FLUSH_TIMEOUT_SECONDS` in all."""
    windows = list(_open_windows.values())
    for window in windows:
        # A window already writing is left alone: its counters are taken.
        if window.task is not None and not window.flushing:
            window.task.cancel()

    async def one(window: _Window) -> None:
        if not window.flushing:
            await _flush_window(window, force=True)

    with contextlib.suppress(Exception):
        await asyncio.wait_for(
            asyncio.gather(*(one(w) for w in windows), return_exceptions=True), FLUSH_TIMEOUT_SECONDS
        )
