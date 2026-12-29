"""Async database engine and session factory."""

import asyncio
import logging
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager, nullcontext, suppress
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, Request
from sqlalchemy import event
from sqlalchemy.engine import Connection, ExceptionContext
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session, SessionTransaction
from sqlalchemy.pool import NullPool

# Registers the session listeners that track flushed writes before any session flushes.
from specivo.core import replica_stickiness
from specivo.core.config import get_settings
from specivo.core.db_settings import get_database_settings
from specivo.core.replica_lag import PROBE_TIMEOUT_SECONDS, ReplicaLag
from specivo.core.statement_timeout import apply_to_transaction

logger = logging.getLogger(__name__)


async def _register_ltree_codec(conn):
    """Register ltree type with asyncpg connection so it handles ltree as text."""
    await conn.set_type_codec(
        "ltree",
        encoder=str,
        decoder=str,
        schema="public",
        format="text",
    )


class RequestSession(Session):
    """The sync session behind :func:`get_session_factory`'s sessions.

    Each transaction it begins gets the statement timeout of the request or
    MCP tool call in progress (``specivo.core.statement_timeout``); outside
    one (tasks, commands) nothing is set.
    """


event.listen(RequestSession, "after_begin", apply_to_transaction)


_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        settings = get_settings()
        db_settings = get_database_settings()
        # WARNING: When debug=True, SQLAlchemy echo=True logs ALL SQL statements
        # including those containing sensitive data (passwords, tokens, user info).
        # This MUST be disabled in production. The warning below alerts operators
        # at startup; CI should fail if DEBUG=true reaches staging/production.
        if settings.debug:
            logger.warning(
                "Database engine created with debug=True — SQL statements will be logged. Do not use in production."
            )
        _engine = _make_engine(settings.database_url, db_settings.db_pool_size, db_settings.db_max_overflow)
    return _engine


def _make_engine(url: str, pool_size: int, max_overflow: int) -> AsyncEngine:
    settings = get_settings()
    engine = create_async_engine(
        url,
        echo=settings.debug,
        hide_parameters=True,
        pool_pre_ping=True,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=get_database_settings().db_pool_timeout_seconds,
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _on_connect(dbapi_connection, connection_record):  # noqa: ARG001
        dbapi_connection.run_async(_register_ltree_codec)

    if settings.debug:
        from specivo.core.middleware import install_sql_debug_hooks

        install_sql_debug_hooks(engine)
    return engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(
            bind=get_engine(),
            class_=AsyncSession,
            sync_session_class=RequestSession,
            expire_on_commit=False,
        )
    return _session_factory


def set_engine(engine: AsyncEngine) -> None:
    """Replace the global engine (used by tests to inject a test engine)."""
    global _engine, _session_factory
    _engine = engine
    _session_factory = None  # Force recreation with new engine


async def get_db(request: Request = None) -> AsyncGenerator[AsyncSession]:  # type: ignore[assignment]
    """Yield a transactional async DB session; commit on clean exit.

    Commits when the handler returns normally, rolls back on any exception,
    and always closes the session, even if commit/rollback raises.

    **Never depend on this with a bare** ``Depends(get_db)``. Use
    :data:`DbSession` (or :data:`DB_SESSION` where a default value is needed).
    Both declare ``scope="function"``, so FastAPI runs the code after
    ``yield`` -- the commit -- once the endpoint has returned and its response
    has been serialized, but *before* the response is sent. With the default
    request scope the commit ran after the response had gone out, so a client
    that wrote and then read straight away (a browser reload, an API client,
    an MCP agent) could read stale data. ``tests/integration/
    test_commit_before_response.py`` checks every route for this.

    Consequences of the function scope:

    - the session is closed by the time a ``StreamingResponse`` body or a
      background task runs, so neither may use it; open a session of their
      own from :func:`get_session_factory` instead;
    - a yield dependency that takes the session (``get_reader``,
      ``get_web_reader``) must itself be declared with ``scope="function"``
      -- FastAPI refuses to start otherwise.

    For multi-step transactions that need savepoints, use
    ``session.begin_nested()`` inside the endpoint.
    """
    factory = get_session_factory()
    async with factory() as session:
        watch = (
            replica_stickiness.watch_writes(session) if request is not None and replica_configured() else nullcontext()
        )
        with watch as marker:
            committed = False
            try:
                yield session
                await session.commit()
                committed = True
            except Exception:
                await session.rollback()
                raise
            finally:
                if (
                    marker is not None
                    and (marker.committed or (committed and request.method not in {"GET", "HEAD"}))
                    and (keys := request_pin_keys())
                ):
                    await replica_stickiness.pin(*keys)


DB_SESSION: Any = Depends(get_db, scope="function")
"""The session dependency as a default value: ``db: AsyncSession = DB_SESSION``.

Used where ``db`` follows parameters that have defaults, so the
:data:`DbSession` annotation (a parameter without a default) cannot be used.
"""

DbSession = Annotated[AsyncSession, DB_SESSION]
"""The request's DB session, committed before the response is sent."""


class ReplicaSession(RequestSession):
    """Apply the request's DB settings and enforce read-only on every transaction."""


@event.listens_for(ReplicaSession, "after_begin")
def _read_only(_session: Session, transaction: SessionTransaction, conn: Connection) -> None:
    if not transaction.nested:
        conn.exec_driver_sql("SET TRANSACTION READ ONLY")


@dataclass(frozen=True)
class Replica:
    sessions: async_sessionmaker[AsyncSession]
    lag: ReplicaLag


_replica: Replica | None = None


def replica_configured() -> bool:
    return bool(get_settings().database_replica_url)


def replica_status() -> str | None:
    if _replica is not None:
        return _replica.lag.status
    return "unknown" if replica_configured() else None


@asynccontextmanager
async def replica_lifespan() -> AsyncIterator[None]:
    global _replica
    url = get_settings().database_replica_url
    if not url:
        yield
        return

    settings = get_database_settings()
    try:
        engine = _make_engine(url, settings.replica_pool_size, settings.replica_max_overflow)
    except Exception:  # noqa: BLE001 - malformed URLs may appear in driver errors
        logger.warning("Could not configure the database replica")
        yield
        return
    sessions = async_sessionmaker(engine, sync_session_class=ReplicaSession, expire_on_commit=False)
    lag = ReplicaLag(settings.replica_max_lag_seconds)
    watch_replica_errors(engine, lag)
    primary_probe, standby_probe = _probe_engine(get_settings().database_url), _probe_engine(url)
    _replica = Replica(sessions, lag)
    task = asyncio.create_task(lag.run(primary_probe, standby_probe), name="database-replica-lag")
    try:
        yield
    finally:
        _replica = None
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await asyncio.gather(engine.dispose(), primary_probe.dispose(), standby_probe.dispose())


def _probe_engine(url: str) -> AsyncEngine:
    """An engine beside the request pools that connects anew for every sample.

    A kept connection would go on answering for a server the URL no longer leads to, or one that
    refuses new connections, while requests get something else.
    """
    return create_async_engine(url, hide_parameters=True, poolclass=NullPool)


def watch_replica_errors(engine: AsyncEngine, lag: ReplicaLag) -> None:
    @event.listens_for(engine.sync_engine, "handle_error")
    def reject_failed_read(context: ExceptionContext) -> None:
        # A failed pre-ping can be repaired during checkout. Report only
        # failures that reach a reader, including errors caught by services.
        if not context.is_pre_ping and (context.is_disconnect or _replica_error(context.sqlalchemy_exception)):
            lag.reject("unreachable")


# Recovery conflicts (40001, 40P01), and a server that stops, starts or drops the database.
_REPLICA_FAILURES = frozenset({"40001", "40P01", "57P01", "57P02", "57P03", "57P04"})
_TOO_MANY_CONNECTIONS = "53300"


def _sqlstate(error: BaseException) -> str:
    return getattr(getattr(error, "orig", None), "sqlstate", None) or ""


def _replica_error(error: BaseException | None) -> bool:
    if isinstance(error, DBAPIError):
        sqlstate = _sqlstate(error)
        return error.connection_invalidated or sqlstate.startswith("08") or sqlstate in _REPLICA_FAILURES
    return isinstance(error, OSError)


@asynccontextmanager
async def read_session(primary: AsyncSession, *keys: str) -> AsyncIterator[AsyncSession]:
    """Route one read, preserving the caller's primary session on fallback."""
    replica = _replica
    if (
        replica is None
        or not keys
        or replica.lag.status != "ok"
        or replica_stickiness.has_application_writes(primary)
        or await replica_stickiness.pinned(*keys)
    ):
        yield primary
        return

    async with replica.sessions(info={"specivo.primary_session": primary}) as session:
        try:
            # Checkout and SET TRANSACTION happen here, before the reader
            # runs. Only a failure at this boundary can safely fall back.
            async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
                await session.connection()
        except PoolTimeout, TimeoutError:
            # The pool can be busy while the standby remains healthy.
            pass
        except (SQLAlchemyError, OSError) as exc:
            # Nothing was read yet, so whatever refused the connection, the primary can answer.
            # A server out of connections still serves those the pool holds.
            if _sqlstate(exc) != _TOO_MANY_CONNECTIONS:
                replica.lag.reject("unreachable")
        else:
            if replica.lag.status == "ok":
                yield session
                return

    yield primary


def identity_session(session: AsyncSession) -> AsyncSession:
    """Resolve authentication information on the primary even during a replica read."""
    primary: AsyncSession | None = session.info.get("specivo.primary_session")
    return session if primary is None else primary


def request_pin_keys() -> tuple[str, ...]:
    from specivo.services import acting_principal

    principal = acting_principal.current()
    if principal is not None and principal.api_key_id is not None:
        key = replica_stickiness.api_key_pin(principal.api_key_id)
        person_id = principal.on_behalf_of_id
        return (key,) if person_id is None else (key, replica_stickiness.user_pin(person_id))
    user_id = acting_principal.signed_in_user_id()
    return () if user_id is None else (replica_stickiness.user_pin(user_id),)


async def get_read_db(db: DbSession) -> AsyncGenerator[AsyncSession]:
    """Read dependency, declared after the endpoint's primary authentication dependency."""
    if _replica is None:
        yield db
        return
    async with read_session(db, *request_pin_keys()) as session:
        yield session


READ_DB_SESSION: Any = Depends(get_read_db, scope="function")
ReadDbSession = Annotated[AsyncSession, READ_DB_SESSION]
