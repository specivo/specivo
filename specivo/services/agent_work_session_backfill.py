"""Backfill of the agent sessions read model from the data stored before it existed.

The read model (``agent_work_sessions`` and its links) is filled live and by
rebuilds after each ingest, but usage entries, work activity rows and
connection windows stored before it existed have no rows. The backfill builds
them from those sources, without anyone re-sending data, in four steps (phases):

1. ``marks``: one ``agent_session_marks`` row per window with ``issue_id``
   set, at the window's ``last_activity_at``. Before the marks table existed
   a window kept only its last marked issue, so that is the one mark there is.
   An issue the window's account can no longer see gets no mark. Existing
   marks are left alone (``ON CONFLICT DO NOTHING``).
2. ``sessions``: every distinct ``(user_id, external_session_id)`` of the
   usage entries and of the windows that declare one, in keyset order:
   ``AgentWorkSessionService.rebuild``. Matching windows by marks happens
   inside the rebuild, so it needs the marks of step 1 first.
3. ``windows``: every agent window without a client session id that has no
   row of the current :data:`PROJECTION_VERSION` and is matched to no client
   session: ``rebuild_window`` (its "connection only" row and mark links).
4. ``stale``: rows still written by an older ``projection_version``: their
   client session or window is rebuilt (or its rows are deleted when nothing
   names it any more).

Each client session or window is rebuilt and committed on its own, so the
account's tree lock is held only for one rebuild and live ingest, marks and
rebuilds interleave with the backfill. Every rebuild compares before it
writes, so a second run writes nothing. A full run keeps its position in the
settings table (:data:`CURSOR_KEY`) after each batch: a run that was killed
starts again from its last batch, and the rebuilds it repeats write nothing.
When a full run finishes, the stored version marker (:data:`MARKER_KEY`) is
set to :data:`PROJECTION_VERSION` and the cursor is removed.

A run scoped to one account or to recent data (``user_id``, ``since``) keeps
no cursor and never sets the marker. A dry run reads in read-only
transactions and only counts what a run would look at.

The version marker drives the start-up hand-off: when the stored value is
behind :data:`PROJECTION_VERSION`, :func:`enqueue_backfill_if_behind` queues
the Celery task once (Redis ``SET NX``), and :func:`read_model_rebuilding`
tells the list page to say that agent sessions are being rebuilt.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from datetime import time as dt_time
from typing import TYPE_CHECKING, Any

from sqlalchemy import Select, and_, delete, event, exists, func, literal, or_, select, text, true, tuple_, union
from sqlalchemy.dialects.postgresql import insert as pg_insert

from specivo.models.agent_session import AgentSession
from specivo.models.agent_work_session import (
    MATCH_ORIGIN,
    AgentSessionMark,
    AgentWorkSession,
    AgentWorkSessionConnection,
)
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.issue import Issue
from specivo.models.setting import Setting
from specivo.models.user import User
from specivo.services.agent_work_session_service import (
    CLIENT_KIND_AGENT,
    PROJECTION_VERSION,
    AgentWorkSessionService,
)

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection, Engine
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = logging.getLogger(__name__)

#: Settings key of the version the stored read model was last fully built with.
MARKER_KEY = "agent_work_sessions.projection_version"
#: Settings key of a full run's position (JSON), present while a full run is unfinished.
CURSOR_KEY = "agent_work_sessions.backfill_cursor"

#: Items (windows or client sessions) per batch; the cursor is stored after each batch.
DEFAULT_BATCH_SIZE = 500

#: Advisory lock namespace: one writing run per instance (CLI ``--apply`` or the task; dry runs take none).
BACKFILL_LOCK_NAMESPACE = 0x5E57

#: The phases, in the order they run.
PHASES: tuple[str, ...] = ("marks", "sessions", "windows", "stale")

_service = AgentWorkSessionService()

#: Set once this process has seen the marker current (it never goes behind while the code runs).
_marker_current = False


# ---------------------------------------------------------------------------
# Counts and scope
# ---------------------------------------------------------------------------


@dataclass
class BackfillCounts:
    """What a run did (``--apply``) or would look at (dry run)."""

    #: Marks added from windows' last issue (dry run: windows whose mark is missing).
    marks: int = 0
    #: Client sessions rebuilt (dry run: distinct client sessions in the sources).
    sessions: int = 0
    #: Dry run only: client sessions that have no main row yet.
    sessions_without_row: int = 0
    #: Unmatched windows rebuilt (dry run: windows without a current row).
    windows: int = 0
    #: Rows of an older projection version rebuilt (dry run: such rows).
    stale: int = 0
    #: Client sessions or windows whose rebuild failed (rolled back and skipped).
    failed: int = 0
    #: Rows inserted, updated or deleted.
    rows_written: int = 0
    #: Batches committed.
    batches: int = 0
    #: True when every phase ran to its end (False when the deadline stopped the run).
    finished: bool = False
    started: float = field(default_factory=time.monotonic)

    @property
    def seconds(self) -> float:
        return time.monotonic() - self.started


Progress = Callable[[str, BackfillCounts], Awaitable[None]]


@dataclass(frozen=True)
class BackfillScope:
    """Which sources a run reads: one account, recent data, or everything."""

    user_id: int | None = None
    since: date | None = None

    @property
    def full(self) -> bool:
        return self.user_id is None and self.since is None

    @property
    def since_at(self) -> datetime | None:
        return datetime.combine(self.since, dt_time.min, tzinfo=UTC) if self.since else None


@dataclass
class Cursor:
    """A full run's position: the phase it is in and the last key it finished."""

    phase: str = PHASES[0]
    after: list[Any] | None = None

    def dump(self) -> str:
        return json.dumps({"version": PROJECTION_VERSION, "phase": self.phase, "after": self.after})

    @classmethod
    def load(cls, raw: str | None) -> Cursor:
        """The stored cursor, or the start when none is stored or it belongs to another version."""
        if not raw:
            return cls()
        try:
            data = json.loads(raw)
        except ValueError:
            return cls()
        if not isinstance(data, dict) or data.get("version") != PROJECTION_VERSION or data.get("phase") not in PHASES:
            return cls()
        after = data.get("after")
        return cls(data["phase"], after if isinstance(after, list) else None)


# ---------------------------------------------------------------------------
# Version marker
# ---------------------------------------------------------------------------


async def stored_version(session: AsyncSession) -> int:
    """The projection version the stored read model was last fully built with (0: never)."""
    raw = await session.scalar(select(Setting.value).where(Setting.key == MARKER_KEY))
    try:
        return int(raw) if raw else 0
    except ValueError:
        return 0


async def is_behind(session: AsyncSession) -> bool:
    """Whether the stored read model was built by an older version than this code's."""
    return await stored_version(session) < PROJECTION_VERSION


async def read_model_rebuilding(session: AsyncSession) -> bool:
    """Whether the list page should say "Agent sessions are being rebuilt" (the marker is behind).

    One query until the marker is seen current, none after that in this process.
    """
    global _marker_current
    if _marker_current:
        return False
    behind = await is_behind(session)
    if not behind:
        _marker_current = True
    return behind


def _forget_marker_cache() -> None:
    """Tests: read the marker again on the next :func:`read_model_rebuilding`."""
    global _marker_current
    _marker_current = False


async def _set_setting(session: AsyncSession, key: str, value: str) -> None:
    stmt = pg_insert(Setting).values(key=key, value=value)
    await session.execute(stmt.on_conflict_do_update(index_elements=["key"], set_={"value": value}))


async def _load_cursor(factory: async_sessionmaker[AsyncSession]) -> Cursor:
    async with factory() as session:
        raw = await session.scalar(select(Setting.value).where(Setting.key == CURSOR_KEY))
        await session.commit()  # ends the read (see _Run)
    return Cursor.load(raw)


async def _save_cursor(factory: async_sessionmaker[AsyncSession], cursor: Cursor) -> None:
    async with factory() as session:
        await _set_setting(session, CURSOR_KEY, cursor.dump())
        await session.commit()


async def _finish(factory: async_sessionmaker[AsyncSession]) -> None:
    """Set the marker to this code's version and drop the cursor, in one transaction."""
    async with factory() as session:
        await _set_setting(session, MARKER_KEY, str(PROJECTION_VERSION))
        await session.execute(delete(Setting).where(Setting.key == CURSOR_KEY))
        await session.commit()


# ---------------------------------------------------------------------------
# Start-up hand-off
# ---------------------------------------------------------------------------

#: Redis key that makes the start-up hand-off happen once, whatever the number of web workers starting.
ENQUEUE_KEY = "specivo:agent_work_sessions:backfill_enqueued"
#: How long the start-up hand-off stays taken (restarts within it queue nothing).
ENQUEUE_KEY_SECONDS = 600


async def enqueue_backfill_if_behind(session: AsyncSession) -> bool:
    """Queue the backfill task once when the stored marker is behind; returns whether it was queued.

    Called on application start. Several web workers start at once, so the
    hand-off is taken with a Redis ``SET NX`` first. Never raises: a start
    must not fail because the broker or Redis is down (the next start tries
    again).
    """
    try:
        if not await is_behind(session):
            return False
        from specivo.core.redis import get_redis

        redis = await get_redis()
        if not await redis.set(ENQUEUE_KEY, "1", nx=True, ex=ENQUEUE_KEY_SECONDS):
            return False
        from specivo.tasks.agent_sessions import backfill_agent_work_sessions

        await asyncio.to_thread(backfill_agent_work_sessions.apply_async, retry=False)
    except Exception as exc:  # noqa: BLE001 - never fail the start
        logger.warning("Could not queue the agent sessions backfill (%s)", type(exc).__name__)
        return False
    logger.info("Agent sessions read model is behind version %d: backfill queued", PROJECTION_VERSION)
    return True


# ---------------------------------------------------------------------------
# Pages (keyset reads)
# ---------------------------------------------------------------------------


def _marks_page(scope: BackfillScope, after: int | None, limit: int) -> Select[int, int]:
    stmt = select(AgentSession.id, AgentSession.user_id).where(AgentSession.issue_id.is_not(None))
    if after is not None:
        stmt = stmt.where(AgentSession.id > after)
    if scope.user_id is not None:
        stmt = stmt.where(AgentSession.user_id == scope.user_id)
    if scope.since_at is not None:
        stmt = stmt.where(AgentSession.last_activity_at >= scope.since_at)
    return stmt.order_by(AgentSession.id).limit(limit)


def _client_sessions(scope: BackfillScope, after: tuple[int, str] | None, limit: int | None) -> Select[Any]:
    """Distinct ``(user_id, external)`` of the usage entries and the declaring windows, after *after*."""
    parts = []
    for table, user_col, external_col, since_clause in (
        (
            AiUsageEntry,
            AiUsageEntry.user_id,
            AiUsageEntry.external_session_id,
            (AiUsageEntry.usage_date >= scope.since) if scope.since else None,
        ),
        (
            AgentSession,
            AgentSession.user_id,
            AgentSession.external_session_id,
            (AgentSession.last_activity_at >= scope.since_at) if scope.since_at else None,
        ),
    ):
        stmt = select(user_col.label("user_id"), external_col.label("external")).select_from(table)
        stmt = stmt.where(external_col.is_not(None))
        if after is not None:
            stmt = stmt.where(tuple_(user_col, external_col) > tuple_(literal(after[0]), literal(after[1])))
        if scope.user_id is not None:
            stmt = stmt.where(user_col == scope.user_id)
        if since_clause is not None:
            stmt = stmt.where(since_clause)
        stmt = stmt.distinct().order_by(user_col, external_col)
        if limit is not None:
            stmt = stmt.limit(limit)
        sub = stmt.subquery()
        parts.append(select(sub.c.user_id, sub.c.external))
    both = union(*parts).subquery()
    out = select(both.c.user_id, both.c.external).order_by(both.c.user_id, both.c.external)
    return out.limit(limit) if limit is not None else out


def _windows_needing_row(scope: BackfillScope) -> list[Any]:
    """Agent windows without a client session id, matched to nothing, without a row of this version."""
    current_row = exists().where(
        AgentWorkSession.origin_session_id == AgentSession.id,
        AgentWorkSession.projection_version == PROJECTION_VERSION,
    )
    matched = exists().where(
        AgentWorkSessionConnection.agent_session_id == AgentSession.id,
        AgentWorkSessionConnection.match != MATCH_ORIGIN,
    )
    clauses = [
        AgentSession.client_kind == CLIENT_KIND_AGENT,
        AgentSession.external_session_id.is_(None),
        ~current_row,
        ~matched,
    ]
    if scope.user_id is not None:
        clauses.append(AgentSession.user_id == scope.user_id)
    if scope.since_at is not None:
        clauses.append(AgentSession.last_activity_at >= scope.since_at)
    return clauses


def _stale_rows(scope: BackfillScope) -> list[Any]:
    clauses = [AgentWorkSession.projection_version < PROJECTION_VERSION]
    if scope.user_id is not None:
        clauses.append(AgentWorkSession.user_id == scope.user_id)
    if scope.since_at is not None:
        clauses.append(AgentWorkSession.last_activity_at >= scope.since_at)
    return clauses


# ---------------------------------------------------------------------------
# Step 1: marks
# ---------------------------------------------------------------------------


async def _visible_by_user(session: AsyncSession, user_ids: Sequence[int]) -> Any:
    """One predicate over ``AgentSession.user_id`` and ``Issue``: the issue is visible to the window's account."""
    from specivo.services.issue_service import IssueService

    users = (await session.execute(select(User).where(User.id.in_(sorted(set(user_ids)))))).scalars().all()
    issues = IssueService()
    parts = []
    for user in users:
        clause = await issues.visible_issues_clause(session, user)
        parts.append(and_(AgentSession.user_id == user.id, clause if clause is not None else true()))
    return or_(*parts) if parts else literal(False)


def _missing_marks(window_ids: Sequence[int], visible: Any) -> Select[int, int | None, datetime, datetime, int]:
    """The windows of *window_ids* whose last issue is visible to their account and has no mark yet."""
    has_mark = exists().where(
        AgentSessionMark.agent_session_id == AgentSession.id,
        AgentSessionMark.issue_id == AgentSession.issue_id,
    )
    return (
        select(
            AgentSession.id.label("agent_session_id"),
            AgentSession.issue_id.label("issue_id"),
            AgentSession.last_activity_at.label("first_marked_at"),
            AgentSession.last_activity_at.label("last_marked_at"),
            literal(1).label("mark_count"),
        )
        .join(Issue, Issue.id == AgentSession.issue_id)
        .where(AgentSession.id.in_(list(window_ids)), ~has_mark, visible)
    )


async def _marks_batch(session: AsyncSession, page: Sequence[Any], *, apply: bool) -> int:
    visible = await _visible_by_user(session, [row.user_id for row in page])
    source = _missing_marks([row.id for row in page], visible)
    if not apply:
        return int(await session.scalar(select(func.count()).select_from(source.subquery())) or 0)
    stmt = pg_insert(AgentSessionMark).from_select(
        ["agent_session_id", "issue_id", "first_marked_at", "last_marked_at", "mark_count"], source
    )
    result = await session.execute(stmt.on_conflict_do_nothing())
    return max(int(getattr(result, "rowcount", 0) or 0), 0)


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------


class _Run:
    """One backfill run: the phases in order, a batch at a time, from *cursor*.

    A read-only transaction is ended with a commit, not a rollback: a rollback
    expires every object the session holds, so the next access would load it
    again.
    """

    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        *,
        scope: BackfillScope,
        batch_size: int,
        deadline: float | None,
        progress: Progress | None,
    ) -> None:
        self.factory = factory
        self.scope = scope
        self.batch_size = batch_size
        self.deadline = deadline
        self.progress = progress
        self.counts = BackfillCounts()
        self.cursor = Cursor()
        self._bind: Engine | Connection | None = None

    # -- bookkeeping ---------------------------------------------------------------

    def _out_of_time(self) -> bool:
        return self.deadline is not None and time.monotonic() >= self.deadline

    def _count_writes(self, _conn: Any, cursor: Any, statement: str, *_args: Any) -> None:
        head = statement.lstrip()[:6].upper()
        if "INTO settings" in statement or "FROM settings" in statement:  # the run's own cursor and marker
            return
        if head in {"INSERT", "UPDATE", "DELETE"} or (head.startswith("WITH") and "INSERT INTO" in statement):
            self.counts.rows_written += max(int(getattr(cursor, "rowcount", 0) or 0), 0)

    async def _watch_writes(self, session: AsyncSession) -> None:
        if self._bind is None:
            self._bind = session.get_bind()
            event.listen(self._bind, "after_cursor_execute", self._count_writes)

    def _unwatch(self) -> None:
        if self._bind is not None:
            event.remove(self._bind, "after_cursor_execute", self._count_writes)
            self._bind = None

    async def _batch_done(self, phase: str, after: list[Any] | None) -> None:
        self.counts.batches += 1
        self.cursor = Cursor(phase, after)
        if self.scope.full:
            await _save_cursor(self.factory, self.cursor)
        if self.progress is not None:
            await self.progress(phase, self.counts)

    # -- phases ----------------------------------------------------------------------

    async def run(self, start: Cursor) -> BackfillCounts:
        try:
            for index, phase in enumerate(PHASES):
                if index < PHASES.index(start.phase):
                    continue
                after = start.after if phase == start.phase else None
                handler = getattr(self, f"_phase_{phase}")
                if not await handler(after):
                    return self.counts  # out of time; the cursor says where to go on
            if self.scope.full:
                await _finish(self.factory)
            self.counts.finished = True
            return self.counts
        finally:
            self._unwatch()

    async def _phase_marks(self, after: list[Any] | None) -> bool:
        last = int(after[0]) if after else None
        while True:
            if self._out_of_time():
                return False
            async with self.factory() as session:
                await self._watch_writes(session)
                page = (await session.execute(_marks_page(self.scope, last, self.batch_size))).all()
                if not page:
                    await session.commit()  # ends the read (see _Run)
                    return True
                self.counts.marks += await _marks_batch(session, page, apply=True)
                await session.commit()
            last = page[-1].id
            await self._batch_done("marks", [last])

    async def _phase_sessions(self, after: list[Any] | None) -> bool:
        last: tuple[int, str] | None = (int(after[0]), str(after[1])) if after else None
        while True:
            async with self.factory() as session:
                await self._watch_writes(session)
                page = (await session.execute(_client_sessions(self.scope, last, self.batch_size))).all()
                await session.commit()  # ends the read (see _Run)
                if not page:
                    return True
                for user_id, external in page:
                    if self._out_of_time():
                        await self._batch_done("sessions", list(last) if last else None)
                        return False
                    if await self._rebuild(session, user_id, external):
                        self.counts.sessions += 1
                    last = (user_id, external)
            await self._batch_done("sessions", list(last) if last else None)

    async def _phase_windows(self, after: list[Any] | None) -> bool:
        last = int(after[0]) if after else None
        clauses = _windows_needing_row(self.scope)
        while True:
            async with self.factory() as session:
                await self._watch_writes(session)
                stmt = select(AgentSession.id).where(*clauses)
                if last is not None:
                    stmt = stmt.where(AgentSession.id > last)
                page = list((await session.execute(stmt.order_by(AgentSession.id).limit(self.batch_size))).scalars())
                await session.commit()  # ends the read (see _Run)
                if not page:
                    return True
                for window_id in page:
                    if self._out_of_time():
                        await self._batch_done("windows", [last] if last is not None else None)
                        return False
                    if await self._rebuild_window(session, window_id):
                        self.counts.windows += 1
                    last = window_id
            await self._batch_done("windows", [last])

    async def _phase_stale(self, after: list[Any] | None) -> bool:
        last = int(after[0]) if after else None
        clauses = _stale_rows(self.scope)
        while True:
            async with self.factory() as session:
                await self._watch_writes(session)
                stmt = select(
                    AgentWorkSession.id,
                    AgentWorkSession.user_id,
                    AgentWorkSession.external_session_id,
                    AgentWorkSession.origin_session_id,
                ).where(*clauses)
                if last is not None:
                    stmt = stmt.where(AgentWorkSession.id > last)
                page = (await session.execute(stmt.order_by(AgentWorkSession.id).limit(self.batch_size))).all()
                await session.commit()  # ends the read (see _Run)
                if not page:
                    return True
                done: set[tuple[int, str] | int] = set()
                for row in page:
                    if self._out_of_time():
                        await self._batch_done("stale", [last] if last is not None else None)
                        return False
                    key: tuple[int, str] | int = (
                        (row.user_id, row.external_session_id)
                        if row.external_session_id is not None
                        else row.origin_session_id
                    )
                    if key not in done:
                        done.add(key)
                        if isinstance(key, tuple):
                            ok = await self._rebuild(session, *key)
                        else:
                            ok = await self._rebuild_window(session, key)
                        if ok:
                            self.counts.stale += 1
                    last = row.id
            await self._batch_done("stale", [last])

    # -- one item ----------------------------------------------------------------------

    async def _rebuild(self, session: AsyncSession, user_id: int, external: str) -> bool:
        """Rebuild one client session and commit it; a failure is rolled back, logged and counted."""
        try:
            await _service.rebuild(session, user_id, external)
            await session.commit()
        except Exception:
            await session.rollback()
            self.counts.failed += 1
            logger.exception("Backfill: rebuilding a client session of user %d failed", user_id)
            return False
        return True

    async def _rebuild_window(self, session: AsyncSession, window_id: int) -> bool:
        try:
            await _service.rebuild_window(session, window_id)
            await session.commit()
        except Exception:
            await session.rollback()
            self.counts.failed += 1
            logger.exception("Backfill: rebuilding the row of window %d failed", window_id)
            return False
        return True


async def _dry_run(factory: async_sessionmaker[AsyncSession], scope: BackfillScope, batch_size: int) -> BackfillCounts:
    """Count what a run would look at, in read-only transactions."""
    counts = BackfillCounts()
    last: int | None = None
    while True:
        async with factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            page = (await session.execute(_marks_page(scope, last, batch_size))).all()
            if page:
                counts.marks += await _marks_batch(session, page, apply=False)
            await session.rollback()
        if not page:
            break
        last = page[-1].id
        counts.batches += 1
    async with factory() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        pairs = _client_sessions(scope, None, None).subquery()
        counts.sessions = int(await session.scalar(select(func.count()).select_from(pairs)) or 0)
        main_row = exists().where(
            AgentWorkSession.user_id == pairs.c.user_id,
            AgentWorkSession.external_session_id == pairs.c.external,
            AgentWorkSession.thread.is_(None),
        )
        counts.sessions_without_row = int(
            await session.scalar(select(func.count()).select_from(pairs).where(~main_row)) or 0
        )
        counts.windows = int(
            await session.scalar(select(func.count()).select_from(AgentSession).where(*_windows_needing_row(scope)))
            or 0
        )
        counts.stale = int(
            await session.scalar(select(func.count()).select_from(AgentWorkSession).where(*_stale_rows(scope))) or 0
        )
        await session.rollback()
    counts.finished = True
    return counts


async def backfill(
    factory: async_sessionmaker[AsyncSession],
    *,
    apply: bool = False,
    user_id: int | None = None,
    since: date | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    restart: bool = False,
    deadline: float | None = None,
    progress: Progress | None = None,
) -> BackfillCounts:
    """Build the read model rows of the stored sources; see the module docstring.

    Without *apply* nothing is written: the counts say how many marks are
    missing, how many client sessions there are (and how many have no row),
    how many windows need a row and how many rows are stale.

    With *apply*, a full run (no *user_id*, no *since*) continues from the
    stored cursor unless *restart*; it stops between two items once
    ``time.monotonic()`` passes *deadline* (``finished`` is then False and
    the cursor says where to go on). The caller holds
    :data:`BACKFILL_LOCK_NAMESPACE` so two writing runs never overlap.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    scope = BackfillScope(user_id, since)
    if not apply:
        return await _dry_run(factory, scope, batch_size)
    start = Cursor() if restart or not scope.full else await _load_cursor(factory)
    run = _Run(factory, scope=scope, batch_size=batch_size, deadline=deadline, progress=progress)
    return await run.run(start)
