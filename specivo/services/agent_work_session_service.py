"""AgentWorkSessionService: the agent sessions read model (one row per thread or unmatched window).

The read model (``specivo.models.agent_work_session``) is rebuilt from its
sources. Three writes happen live, in the transaction of the call that
causes them, each a single statement:

- a new connection window of an agent (``client_kind = 'agent'``) without a
  client session id gets its "connection only" row and that row's ``origin``
  connection (``open_connection_row``);
- an issue mark upserts the window's mark and the ``via_mark`` link of the
  window's current row (``record_mark``);
- moving an issue to another project moves its links (``issue_moved``).

``rebuild_window`` rebuilds the row and links of one unmatched window from
the window and its marks. Building rows from reporter data (client sessions,
subagent threads) and matching windows to them come on top of this.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import Integer, and_, case, delete, func, literal, literal_column, or_, select, true, update
from sqlalchemy.dialects.postgresql import Insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import aliased
from sqlalchemy.orm.attributes import set_committed_value

from specivo.core.utils import utcnow
from specivo.models.agent_session import AgentSession
from specivo.models.agent_work_activity import COUNTER_COLUMNS, AgentWorkActivity
from specivo.models.agent_work_session import (
    IDENTITY_CONNECTION,
    IDENTITY_DECLARED,
    MATCH_DECLARED,
    MATCH_MARKS,
    MATCH_ORIGIN,
    ROLE_TOUCHED,
    ROLE_WORKED,
    AgentSessionMark,
    AgentWorkSession,
    AgentWorkSessionConnection,
    AgentWorkSessionIssue,
)
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.issue import Issue
from specivo.services.agent_work_session_builder import (
    ActivitySource,
    EntrySource,
    LinkKey,
    LinkPlan,
    MarkSource,
    RowPlan,
    SessionPlan,
    WindowSource,
    activity_counters,
    plan_client_session,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

#: Version of the code that builds the read model. Raise it when the rows it writes change shape or
#: meaning: rows of an older version are rebuilt.
PROJECTION_VERSION = 1

#: The sequence behind ``agent_work_sessions.id`` (a ``BIGSERIAL``).
_ID_SEQUENCE = "agent_work_sessions_id_seq"

CLIENT_KIND_AGENT = "agent"

#: The issue part of the links' unique key, spelled as in the index. The ``0`` is written inline: a bound
#: parameter would not match the index expression once PostgreSQL caches a generic plan.
_LINK_KEY_ISSUE = func.coalesce(AgentWorkSessionIssue.issue_id, literal_column("0"))


async def lock_account_tree(session: AsyncSession, user_id: int) -> None:
    """Serialise the read model's tree writes of account *user_id* until the transaction ends.

    Rebuilds of one client session also change rows of others in its tree
    (a parent hangs its children under it, re-roots their subtrees, keeps the
    root's counts), and trees never cross accounts: one transaction advisory
    lock per account keeps those writes consistent and free of row lock
    cycles. Re-entrant within a transaction.
    """
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtext(literal(f"agent_work_sessions:{user_id}")))))


def _gets_connection_row(window: AgentSession) -> bool:
    """Whether *window* stands for an agent session of its own until it is matched: agent, no client id."""
    return window.client_kind == CLIENT_KIND_AGENT and window.external_session_id is None


@dataclass(frozen=True)
class _Link:
    """The fields of one mark link a rebuild wants."""

    project_id: int
    issue_id: int
    first_at: datetime
    last_at: datetime


class AgentWorkSessionService:
    """Stateless service for the agent sessions read model."""

    # ------------------------------------------------------------------
    # Live writes
    # ------------------------------------------------------------------

    async def open_connection_row(self, session: AsyncSession, window: AgentSession) -> None:
        """Give connection window *window* its "connection only" row and ``origin`` connection, if it has none.

        A no-op for a window that is not an agent's or carries a client
        session id. One statement: the row and its connection are inserted
        together, and nothing is written when the window has its row already.
        """
        if not _gets_connection_row(window):
            return
        await session.execute(self._insert_connection_row(window, window.started_at, window.last_activity_at))

    def _insert_connection_row(self, window: AgentSession, started_at: datetime, last_activity_at: datetime) -> Insert:
        """One ``INSERT`` of *window*'s "connection only" row (its own root) and its ``origin`` connection."""
        new_id = select(func.nextval(literal_column(f"'{_ID_SEQUENCE}'::regclass")).label("id")).cte("new_id")
        row = (
            pg_insert(AgentWorkSession)
            .from_select(
                [
                    "id",
                    "root_id",
                    "user_id",
                    "origin_session_id",
                    "thread_kind",
                    "identity",
                    "client_name",
                    "client_version",
                    "started_at",
                    "last_activity_at",
                    "tree_last_activity_at",
                    "ended_at",
                    "projection_version",
                ],
                select(
                    new_id.c.id,
                    new_id.c.id,
                    literal(window.user_id, Integer),
                    literal(window.id, Integer),
                    literal("main"),
                    literal(IDENTITY_CONNECTION),
                    literal(window.client_name, AgentWorkSession.client_name.type),
                    literal(window.client_version, AgentWorkSession.client_version.type),
                    literal(started_at, AgentWorkSession.started_at.type),
                    literal(last_activity_at, AgentWorkSession.last_activity_at.type),
                    literal(last_activity_at, AgentWorkSession.tree_last_activity_at.type),
                    literal(window.ended_at, AgentWorkSession.ended_at.type),
                    literal(PROJECTION_VERSION, AgentWorkSession.projection_version.type),
                ),
            )
            .on_conflict_do_nothing(
                index_elements=[AgentWorkSession.origin_session_id],
                index_where=AgentWorkSession.origin_session_id.is_not(None),
            )
            .returning(AgentWorkSession.id)
            .cte("row")
        )
        return pg_insert(AgentWorkSessionConnection).from_select(
            ["work_session_id", "agent_session_id", "match", "evidence"],
            select(row.c.id, literal(window.id, Integer), literal(MATCH_ORIGIN), literal(0, Integer)),
        )

    async def record_mark(
        self, session: AsyncSession, agent_session_id: int, issue: Issue, at: datetime | None = None
    ) -> None:
        """Record that window *agent_session_id* marked *issue*: its mark, and the link of its current row.

        The caller has checked that the window's account may see *issue*.
        Two statements: the mark upsert (a repeated mark only moves
        ``last_marked_at`` and counts it) and the ``via_mark`` link upsert on
        the row the window currently belongs to (a row it was matched to,
        else its "connection only" row). A window with no row (an API client,
        or one whose client session is not built yet) gets the mark only; the
        next rebuild links it.
        """
        at = at or utcnow()
        mark = pg_insert(AgentSessionMark).values(
            agent_session_id=agent_session_id,
            issue_id=issue.id,
            first_marked_at=at,
            last_marked_at=at,
            mark_count=1,
        )
        await session.execute(
            mark.on_conflict_do_update(
                index_elements=[AgentSessionMark.agent_session_id, AgentSessionMark.issue_id],
                set_={
                    "first_marked_at": func.least(AgentSessionMark.first_marked_at, mark.excluded.first_marked_at),
                    "last_marked_at": func.greatest(AgentSessionMark.last_marked_at, mark.excluded.last_marked_at),
                    "mark_count": AgentSessionMark.mark_count + 1,
                },
            )
        )

        current = (
            select(AgentWorkSession.id, AgentWorkSession.root_id)
            .join(AgentWorkSessionConnection, AgentWorkSessionConnection.work_session_id == AgentWorkSession.id)
            .where(AgentWorkSessionConnection.agent_session_id == agent_session_id)
            # A matched client session's row before the window's own "connection only" row.
            .order_by(
                (AgentWorkSessionConnection.match == MATCH_ORIGIN).asc(),
                AgentWorkSession.last_activity_at.desc(),
                AgentWorkSession.id.desc(),
            )
            .limit(1)
            .subquery("current")
        )
        link = pg_insert(AgentWorkSessionIssue).from_select(
            ["work_session_id", "root_id", "project_id", "issue_id", "role", "via_mark", "first_at", "last_at"],
            select(
                current.c.id,
                current.c.root_id,
                literal(issue.project_id, Integer),
                literal(issue.id, Integer),
                literal(ROLE_WORKED),
                true(),
                literal(at, AgentWorkSessionIssue.first_at.type),
                literal(at, AgentWorkSessionIssue.last_at.type),
            ),
        )
        await session.execute(
            link.on_conflict_do_update(
                index_elements=[
                    AgentWorkSessionIssue.work_session_id,
                    AgentWorkSessionIssue.project_id,
                    _LINK_KEY_ISSUE,
                ],
                set_={
                    "role": ROLE_WORKED,
                    "via_mark": True,
                    "first_at": func.least(AgentWorkSessionIssue.first_at, link.excluded.first_at),
                    "last_at": func.greatest(AgentWorkSessionIssue.last_at, link.excluded.last_at),
                },
            )
        )

    async def window_declared(self, session: AsyncSession, window: AgentSession) -> None:
        """Window *window* now carries a client session id: its "connection only" row stops standing for it.

        The row becomes the ``declared`` row of that client session, in place
        (same id, links and connection, now ``declared``), when the account
        has no row for the client session yet; otherwise it is deleted (its
        links with it) and the window is connected to the existing row. The
        next rebuild of the client session completes either. A no-op for a
        window without such a row.
        """
        if window.external_session_id is None:
            return
        # The rebuild's lock: a rebuild creating the same main row now would otherwise wait on this
        # transaction's row while this one waits on its lock.
        await lock_account_tree(session, window.user_id)
        row = (
            await session.execute(
                select(AgentWorkSession)
                .where(AgentWorkSession.origin_session_id == window.id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if row is None:
            return
        existing = await session.scalar(
            select(AgentWorkSession.id).where(
                AgentWorkSession.user_id == window.user_id,
                AgentWorkSession.external_session_id == window.external_session_id,
                AgentWorkSession.thread.is_(None),
            )
        )
        if existing is None:
            row.origin_session_id = None
            row.external_session_id = window.external_session_id
            row.identity = IDENTITY_DECLARED
            await session.flush()
            await session.execute(
                update(AgentWorkSessionConnection)
                .where(
                    AgentWorkSessionConnection.work_session_id == row.id,
                    AgentWorkSessionConnection.agent_session_id == window.id,
                )
                .values(match=MATCH_DECLARED)
            )
            return
        await session.delete(row)
        await session.flush()
        await session.execute(
            pg_insert(AgentWorkSessionConnection)
            .values(work_session_id=existing, agent_session_id=window.id, match=MATCH_DECLARED, evidence=0)
            .on_conflict_do_update(
                index_elements=[
                    AgentWorkSessionConnection.work_session_id,
                    AgentWorkSessionConnection.agent_session_id,
                ],
                set_={"match": MATCH_DECLARED},
            )
        )

    async def move_marks(self, session: AsyncSession, source_id: int, into_id: int) -> None:
        """Fold the marks of window *source_id* into window *into_id* (the source is being merged into it)."""
        moved = pg_insert(AgentSessionMark).from_select(
            ["agent_session_id", "issue_id", "first_marked_at", "last_marked_at", "mark_count"],
            select(
                literal(into_id, Integer),
                AgentSessionMark.issue_id,
                AgentSessionMark.first_marked_at,
                AgentSessionMark.last_marked_at,
                AgentSessionMark.mark_count,
            ).where(AgentSessionMark.agent_session_id == source_id),
        )
        await session.execute(
            moved.on_conflict_do_update(
                index_elements=[AgentSessionMark.agent_session_id, AgentSessionMark.issue_id],
                set_={
                    "first_marked_at": func.least(AgentSessionMark.first_marked_at, moved.excluded.first_marked_at),
                    "last_marked_at": func.greatest(AgentSessionMark.last_marked_at, moved.excluded.last_marked_at),
                    "mark_count": AgentSessionMark.mark_count + moved.excluded.mark_count,
                },
            )
        )

    async def issue_moved(self, session: AsyncSession, issue_id: int, project_id: int) -> None:
        """Move the links of issue *issue_id* to project *project_id* (the issue was moved there)."""
        await session.execute(
            update(AgentWorkSessionIssue)
            .where(AgentWorkSessionIssue.issue_id == issue_id)
            .values(project_id=project_id)
        )

    # ------------------------------------------------------------------
    # Rebuild
    # ------------------------------------------------------------------

    async def rebuild_window(self, session: AsyncSession, agent_session_id: int) -> AgentWorkSession | None:
        """Rebuild the "connection only" row of window *agent_session_id* and its links from its marks.

        Only an unmatched agent window has such a row: one of kind ``agent``
        with no client session id that no client session row was matched to.
        For any other window nothing is written and ``None`` is returned (the
        rebuild of its client session owns its rows). The row keeps its id;
        its times are the window's, widened by its marks; its links are one
        ``worked`` link per marked issue (``via_mark``), and links no mark
        names any more are removed. A rebuild that finds nothing to change
        writes nothing.

        The window's row is locked first (``FOR UPDATE``), which serialises
        the rebuild with the window's tool calls and with other rebuilds.
        """
        # The window's row lock: every tool call on the window takes it too (its activity update), so a
        # rebuild never runs between a live mark and its link, nor two rebuilds of one window at once.
        window = (
            await session.execute(
                select(AgentSession)
                .where(AgentSession.id == agent_session_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if window is None or not _gets_connection_row(window):
            return None
        matched = await session.scalar(
            select(func.count())
            .select_from(AgentWorkSessionConnection)
            .where(
                AgentWorkSessionConnection.agent_session_id == window.id,
                AgentWorkSessionConnection.match != MATCH_ORIGIN,
            )
        )
        if matched:
            return None

        marks = (
            await session.execute(
                select(
                    AgentSessionMark.issue_id,
                    Issue.project_id,
                    AgentSessionMark.first_marked_at,
                    AgentSessionMark.last_marked_at,
                )
                .join(Issue, Issue.id == AgentSessionMark.issue_id)
                .where(AgentSessionMark.agent_session_id == window.id)
            )
        ).all()
        wanted = {
            (m.project_id, m.issue_id): _Link(m.project_id, m.issue_id, m.first_marked_at, m.last_marked_at)
            for m in marks
        }
        started_at = min([window.started_at, *(link.first_at for link in wanted.values())])
        last_activity_at = max([window.last_activity_at, *(link.last_at for link in wanted.values())])

        row = await self._origin_row(session, window.id)
        if row is None:
            await session.execute(self._insert_connection_row(window, started_at, last_activity_at))
            row = await self._origin_row(session, window.id)
            if row is None:  # pragma: no cover - the insert above or a concurrent one made it
                raise RuntimeError(f"No connection only row for agent session {window.id}")
        else:
            self._refresh_row(row, window, started_at, last_activity_at)
            origin = await session.get(AgentWorkSessionConnection, (row.id, window.id))
            if origin is None:
                session.add(
                    AgentWorkSessionConnection(
                        work_session_id=row.id, agent_session_id=window.id, match=MATCH_ORIGIN, evidence=0
                    )
                )

        await self._replace_mark_links(session, row, wanted)
        await session.flush()
        return row

    async def _origin_row(self, session: AsyncSession, agent_session_id: int) -> AgentWorkSession | None:
        return (
            await session.execute(
                select(AgentWorkSession)
                .where(AgentWorkSession.origin_session_id == agent_session_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()

    def _refresh_row(
        self, row: AgentWorkSession, window: AgentSession, started_at: datetime, last_activity_at: datetime
    ) -> None:
        """Set the fields of *row* that come from *window*, touching only those that changed."""
        wanted = {
            "user_id": window.user_id,
            "root_id": row.id,
            "parent_id": None,
            "thread_kind": "main",
            "client_name": window.client_name,
            "client_version": window.client_version,
            "started_at": started_at,
            "last_activity_at": last_activity_at,
            "tree_last_activity_at": last_activity_at,
            "ended_at": window.ended_at,
            "child_count": 0,
            "projection_version": PROJECTION_VERSION,
        }
        for name, value in wanted.items():
            if getattr(row, name) != value:
                setattr(row, name, value)

    async def _replace_mark_links(
        self, session: AsyncSession, row: AgentWorkSession, wanted: dict[tuple[int, int], _Link]
    ) -> None:
        """Make *row*'s links exactly one ``via_mark`` link per entry of *wanted*; write only the differences."""
        existing = (
            (
                await session.execute(
                    select(AgentWorkSessionIssue)
                    .where(AgentWorkSessionIssue.work_session_id == row.id)
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        stale: list[int] = []
        seen: set[tuple[int, int]] = set()
        for link in existing:
            key = (link.project_id, link.issue_id) if link.issue_id is not None else None
            target = wanted.get(key) if key is not None else None
            if target is None:
                stale.append(link.id)
                continue
            seen.add(key)  # type: ignore[arg-type]
            values = {
                "root_id": row.root_id,
                "role": ROLE_WORKED,
                "via_usage": False,
                "via_activity": False,
                "via_mark": True,
                "step_count": 0,
                "first_at": target.first_at,
                "last_at": target.last_at,
            }
            for name, value in values.items():
                if getattr(link, name) != value:
                    setattr(link, name, value)
        if stale:
            await session.execute(
                delete(AgentWorkSessionIssue)
                .where(AgentWorkSessionIssue.id.in_(stale))
                .execution_options(synchronize_session="evaluate")
            )
        missing = [link for key, link in wanted.items() if key not in seen]
        if missing:
            stmt = pg_insert(AgentWorkSessionIssue).values(
                [
                    {
                        "work_session_id": row.id,
                        "root_id": row.root_id,
                        "project_id": link.project_id,
                        "issue_id": link.issue_id,
                        "role": ROLE_WORKED,
                        "via_mark": True,
                        "via_usage": False,
                        "via_activity": False,
                        "first_at": link.first_at,
                        "last_at": link.last_at,
                    }
                    for link in missing
                ]
            )
            # A live mark of the same issue may have linked it since the read above.
            await session.execute(
                stmt.on_conflict_do_update(
                    index_elements=[
                        AgentWorkSessionIssue.work_session_id,
                        AgentWorkSessionIssue.project_id,
                        _LINK_KEY_ISSUE,
                    ],
                    set_={
                        "role": ROLE_WORKED,
                        "via_mark": True,
                        "first_at": func.least(AgentWorkSessionIssue.first_at, stmt.excluded.first_at),
                        "last_at": func.greatest(AgentWorkSessionIssue.last_at, stmt.excluded.last_at),
                    },
                )
            )

    # ------------------------------------------------------------------
    # Rebuild of one client session
    # ------------------------------------------------------------------

    async def rebuild(self, session: AsyncSession, user_id: int, external_session_id: str) -> AgentWorkSession | None:
        """Make the rows and links of client session ``(user_id, external_session_id)`` match its sources.

        A pure function of the stored sources (``agent_work_session_builder``
        says what the rows should be): one main row and one row per subagent
        thread, keyed by the natural key so ids survive rebuilds; their links;
        the main row's ``declared`` connections; its parent and the rows
        below it. Rows of threads no source names any more are deleted, and
        the whole client session's rows when nothing names it. The "connection
        only" row of a window that now declares the id becomes the main row
        when there is none (it keeps its id), else it is deleted. Only
        *user_id*'s rows are read or written.

        Compares before writing: a rebuild that finds nothing to change
        writes nothing. Rebuilds of one account are serialised
        with a transaction advisory lock. Returns the main row, or ``None``
        when the client session has none.

        At most 8 read queries, whatever the number of threads, days and
        windows (one more to create the main row, and one to free the rows
        below a main row that is deleted).
        """
        rebuild = _ClientSessionRebuild(session, user_id, external_session_id)
        return await rebuild.run()


#: ``agent_work_activities`` columns the rebuild reads as numbers (the counters), for ``cleared``.
_ACTIVITY_COUNTERS = tuple(getattr(AgentWorkActivity, name) for name in COUNTER_COLUMNS)

#: A ``via_mark`` link marked this shortly before a rebuild began may come from a mark the rebuild did not read.
_LIVE_MARK_MARGIN = timedelta(minutes=1)

#: The identity index's thread part, spelled as in the index (an inline constant, see ``_LINK_KEY_ISSUE``).
_IDENTITY_KEY_THREAD = func.coalesce(AgentWorkSession.thread, literal_column("''"))


class _ClientSessionRebuild:
    """One run of ``AgentWorkSessionService.rebuild``: reads, compares, writes the differences."""

    def __init__(self, session: AsyncSession, user_id: int, external_session_id: str) -> None:
        self.db = session
        self.user_id = user_id
        self.external = external_session_id
        #: Roots whose ``child_count`` and ``tree_last_activity_at`` must be recomputed.
        self.roots: set[int] = set()
        self.changed = False
        #: The rows loaded in the session, by id, so statements that change rows can update them in memory.
        self.loaded: dict[int, AgentWorkSession] = {}
        self.started = utcnow()

    async def run(self) -> AgentWorkSession | None:
        db = self.db
        self.started = utcnow()
        await lock_account_tree(db, self.user_id)

        windows = await self._windows()
        entries = await self._entries()
        activities = await self._activities()
        declared = [w.id for w in windows if w.declared]
        rows = await self._rows(self._parent_refs(windows, entries), declared)
        session_rows = [r for r in rows if r.external_session_id == self.external]
        origin_rows = [r for r in rows if r.origin_session_id is not None]
        links = await self._links([r.id for r in session_rows + origin_rows])
        main = next((r for r in session_rows if r.thread is None), None)
        connections = await self._connections([r.id for r in ([main] if main else []) + origin_rows])
        # Marks after links: a link a live mark wrote is only ever seen together with its mark.
        marks = await self._marks([w.id for w in windows])

        plan = plan_client_session(self.external, entries, activities, windows, marks)
        if plan is None:
            if session_rows or origin_rows:
                await self._drop(main, session_rows, origin_rows)
            await self._finish()
            return None

        if main is None and origin_rows:
            # The oldest "connection only" row of a declaring window becomes the main row, in place.
            main = min(origin_rows, key=lambda r: r.id)
            origin_rows.remove(main)
            main.origin_session_id = None
            main.external_session_id = self.external
            main.identity = plan.main.identity
            self.changed = True
            await db.flush()
        if main is None:
            main = await self._insert_main(plan.main)
        await self._delete_rows([row.id for row in origin_rows])

        parent_ref = plan.main.parent_external_session_id
        parent = next(
            (r for r in rows if parent_ref is not None and r.thread is None and r.external_session_id == parent_ref),
            None,
        )
        await self._place_main(main, plan, parent)
        children = [
            r
            for r in rows
            if r.thread is None
            and r.external_session_id != self.external
            and r.parent_external_session_id == self.external
            and r.id != main.id
        ]
        for child in children:
            await self._hang_under(child, main)

        by_thread = await self._sync_subagents(main, plan, [r for r in session_rows if r.thread is not None])
        by_thread[None] = main
        await self._sync_links(plan, by_thread, links)
        await self._sync_connections(main, plan, connections)
        await self._finish()
        return main

    # -- reads -----------------------------------------------------------------------

    async def _windows(self) -> list[WindowSource]:
        """The windows that declare the client session id, and those matched to it by marks (same account)."""
        matched = (
            select(AgentWorkSessionConnection.agent_session_id)
            .join(AgentWorkSession, AgentWorkSession.id == AgentWorkSessionConnection.work_session_id)
            .where(
                AgentWorkSession.user_id == self.user_id,
                AgentWorkSession.external_session_id == self.external,
                AgentWorkSession.thread.is_(None),
                AgentWorkSessionConnection.match == MATCH_MARKS,
            )
        )
        result = await self.db.execute(
            select(
                AgentSession.id,
                AgentSession.external_session_id,
                AgentSession.started_at,
                AgentSession.last_activity_at,
                AgentSession.ended_at,
                AgentSession.client_name,
                AgentSession.client_version,
                AgentSession.parent_external_session_id,
            ).where(
                AgentSession.user_id == self.user_id,
                or_(AgentSession.external_session_id == self.external, AgentSession.id.in_(matched)),
            )
        )
        return [
            WindowSource(
                id=w.id,
                declared=w.external_session_id == self.external,
                started_at=w.started_at,
                last_activity_at=w.last_activity_at,
                ended_at=w.ended_at,
                client_name=w.client_name,
                client_version=w.client_version,
                parent_external_session_id=w.parent_external_session_id,
            )
            for w in result.all()
        ]

    async def _entries(self) -> list[EntrySource]:
        result = await self.db.execute(
            select(
                AiUsageEntry.id,
                AiUsageEntry.project_id,
                AiUsageEntry.issue_id,
                AiUsageEntry.started_at,
                AiUsageEntry.ended_at,
                AiUsageEntry.created_at,
                AiUsageEntry.parent_session_id,
                AiUsageEntry.tool_slug,
            ).where(AiUsageEntry.user_id == self.user_id, AiUsageEntry.external_session_id == self.external)
        )
        return [EntrySource(*row) for row in result.all()]

    async def _activities(self) -> list[ActivitySource]:
        timeline = AgentWorkActivity.timeline
        result = await self.db.execute(
            select(
                AgentWorkActivity.usage_entry_id,
                AgentWorkActivity.thread,
                AgentWorkActivity.thread_kind,
                AgentWorkActivity.level,
                AgentWorkActivity.usage_date,
                AgentWorkActivity.updated_at,
                AgentWorkActivity.tool_slug,
                # Segments are sorted and do not overlap: the first starts and the last ends the timeline.
                timeline.op("->")(literal_column("0")).op("->>")(literal_column("0")).label("first"),
                timeline.op("->")(literal_column("-1")).op("->>")(literal_column("1")).label("last"),
                func.jsonb_array_length(timeline).label("segments"),
                AgentWorkActivity.categories,
                AgentWorkActivity.details.op("->>")(literal_column("'agent_type'")).label("agent_type"),
                *_ACTIVITY_COUNTERS,
            ).where(AgentWorkActivity.user_id == self.user_id, AgentWorkActivity.external_session_id == self.external)
        )
        return [
            ActivitySource(
                usage_entry_id=a.usage_entry_id,
                thread=a.thread,
                thread_kind=a.thread_kind,
                level=a.level,
                usage_date=a.usage_date,
                updated_at=a.updated_at,
                tool_slug=a.tool_slug,
                first=_instant(a.first),
                last=_instant(a.last),
                segments=a.segments or 0,
                counters=activity_counters(a._mapping),
                categories=a.categories or {},
                agent_type=a.agent_type,
            )
            for a in result.all()
        ]

    def _parent_refs(self, windows: list[WindowSource], entries: list[EntrySource]) -> set[str]:
        """Every parent client session id the sources name (the plan picks one of them)."""
        refs = {w.parent_external_session_id for w in windows if w.declared and w.parent_external_session_id}
        refs |= {e.parent_session_id for e in entries if e.parent_session_id}
        refs.discard(self.external)
        return refs

    async def _rows(self, parent_refs: set[str], declared: list[int]) -> list[AgentWorkSession]:
        """The client session's rows, the main rows of the parents it names, the main rows naming it as parent,
        and the "connection only" rows of the windows that declare it."""
        wanted = [
            AgentWorkSession.external_session_id == self.external,
            and_(AgentWorkSession.thread.is_(None), AgentWorkSession.parent_external_session_id == self.external),
        ]
        if parent_refs:
            wanted.append(
                and_(AgentWorkSession.thread.is_(None), AgentWorkSession.external_session_id.in_(sorted(parent_refs)))
            )
        if declared:
            wanted.append(AgentWorkSession.origin_session_id.in_(declared))
        result = await self.db.execute(
            select(AgentWorkSession)
            .where(AgentWorkSession.user_id == self.user_id, or_(*wanted))
            .order_by(AgentWorkSession.id)
            .execution_options(populate_existing=True)
        )
        rows = list(result.scalars().all())
        self.loaded.update((row.id, row) for row in rows)
        return rows

    async def _links(self, row_ids: list[int]) -> list[AgentWorkSessionIssue]:
        if not row_ids:
            return []
        result = await self.db.execute(
            select(AgentWorkSessionIssue)
            .where(AgentWorkSessionIssue.work_session_id.in_(row_ids))
            .execution_options(populate_existing=True)
        )
        return list(result.scalars().all())

    async def _connections(self, row_ids: list[int]) -> list[AgentWorkSessionConnection]:
        if not row_ids:
            return []
        result = await self.db.execute(
            select(AgentWorkSessionConnection)
            .where(AgentWorkSessionConnection.work_session_id.in_(row_ids))
            .execution_options(populate_existing=True)
        )
        return list(result.scalars().all())

    async def _marks(self, window_ids: list[int]) -> list[MarkSource]:
        if not window_ids:
            return []
        result = await self.db.execute(
            select(
                AgentSessionMark.agent_session_id,
                Issue.project_id,
                AgentSessionMark.issue_id,
                AgentSessionMark.first_marked_at,
                AgentSessionMark.last_marked_at,
            )
            .join(Issue, Issue.id == AgentSessionMark.issue_id)
            .where(AgentSessionMark.agent_session_id.in_(window_ids))
        )
        return [MarkSource(*row) for row in result.all()]

    # -- writes ----------------------------------------------------------------------

    async def _insert_main(self, wanted: RowPlan) -> AgentWorkSession:
        """Insert the client session's main row (its own root until it is placed); one statement."""
        new_id = select(func.nextval(literal_column(f"'{_ID_SEQUENCE}'::regclass")).label("id")).cte("new_id")
        values = self._row_values(wanted)
        columns = ["id", "root_id", "user_id", "external_session_id", *values]
        stmt = (
            pg_insert(AgentWorkSession)
            .from_select(
                columns,
                select(
                    new_id.c.id,
                    new_id.c.id,
                    literal(self.user_id, Integer),
                    literal(self.external, AgentWorkSession.external_session_id.type),
                    *(literal(value, getattr(AgentWorkSession, name).type) for name, value in values.items()),
                ),
            )
            # A window declaring the id may have turned its row into this one since the read (``window_declared``).
            .on_conflict_do_nothing(
                index_elements=[AgentWorkSession.user_id, AgentWorkSession.external_session_id, _IDENTITY_KEY_THREAD],
                index_where=AgentWorkSession.external_session_id.is_not(None),
            )
        )
        await self.db.execute(stmt)
        row = (
            await self.db.execute(
                select(AgentWorkSession)
                .where(
                    AgentWorkSession.user_id == self.user_id,
                    AgentWorkSession.external_session_id == self.external,
                    AgentWorkSession.thread.is_(None),
                )
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        self.loaded[row.id] = row
        self.changed = True
        self.roots.add(row.root_id)
        return row

    @staticmethod
    def _row_values(wanted: RowPlan) -> dict[str, Any]:
        return {
            "thread_kind": wanted.thread_kind,
            "identity": wanted.identity,
            "tool_slug": wanted.tool_slug,
            "client_name": wanted.client_name,
            "client_version": wanted.client_version,
            "agent_type": wanted.agent_type,
            "started_at": wanted.started_at,
            "last_activity_at": wanted.last_activity_at,
            "tree_last_activity_at": wanted.last_activity_at,
            "ended_at": wanted.ended_at,
            "parent_external_session_id": wanted.parent_external_session_id,
            "projection_version": PROJECTION_VERSION,
        }

    def _set(self, row: AgentWorkSession, values: dict[str, Any]) -> None:
        for name, value in values.items():
            if getattr(row, name) != value:
                setattr(row, name, value)
                self.changed = True
                if name == "last_activity_at":
                    self.roots.add(row.root_id)

    async def _place_main(self, main: AgentWorkSession, plan: SessionPlan, parent: AgentWorkSession | None) -> None:
        """Set the main row's fields, its parent (same account, never its own descendant) and its root."""
        values = self._row_values(plan.main)
        # The tree fields are kept by ``_finish``; a non-root's are its own.
        values.pop("tree_last_activity_at")
        values["thread"] = None
        self._set(main, values)
        if parent is not None and parent.id != main.parent_id and await self._is_at_or_below(parent.id, main.id):
            parent = None  # the named parent is below this row: a cycle, kept apart
        parent_id = parent.id if parent is not None else None
        root_id = parent.root_id if parent is not None else main.id
        if main.parent_id != parent_id:
            main.parent_id = parent_id
            self.changed = True
        await self._reroot(main, root_id)

    async def _hang_under(self, child: AgentWorkSession, main: AgentWorkSession) -> None:
        """Put the main row *child*, which names this client session as its parent, under *main*."""
        if child.parent_id != main.id and await self._is_at_or_below(main.id, child.id):
            return  # *main* is below *child*: a cycle, kept apart
        if child.parent_id != main.id:
            child.parent_id = main.id
            self.changed = True
        await self._reroot(child, main.root_id)

    async def _is_at_or_below(self, row_id: int, top_id: int) -> bool:
        """Whether row *row_id* is *top_id* or below it: walks up from *row_id* along ``parent_id``.

        One query, run only when a parent is about to change.
        """
        if row_id == top_id:
            return True
        await self.db.flush()
        up = select(AgentWorkSession.id, AgentWorkSession.parent_id).where(AgentWorkSession.id == row_id)
        chain = up.cte("chain", recursive=True)
        above = aliased(AgentWorkSession)
        chain = chain.union(select(above.id, above.parent_id).join(chain, above.id == chain.c.parent_id))
        found = await self.db.scalar(select(func.count()).select_from(chain).where(chain.c.id == top_id))
        return bool(found)

    async def _reroot(self, top: AgentWorkSession, root_id: int) -> None:
        """Give *top* and every row below it root *root_id* (rows and their links); nothing when it has it."""
        if top.root_id == root_id:
            return
        self.roots.update({top.root_id, root_id})
        self.changed = True
        await self.db.flush()
        tree = select(AgentWorkSession.id).where(AgentWorkSession.id == top.id).cte("tree", recursive=True)
        below = aliased(AgentWorkSession)
        tree = tree.union(select(below.id).join(tree, below.parent_id == tree.c.id))
        await self.db.execute(
            update(AgentWorkSessionIssue)
            .where(AgentWorkSessionIssue.work_session_id.in_(select(tree.c.id)))
            .values(root_id=root_id)
            .execution_options(synchronize_session=False)
        )
        moved = await self.db.execute(
            update(AgentWorkSession)
            .where(AgentWorkSession.id.in_(select(tree.c.id)), AgentWorkSession.root_id != root_id)
            .values(root_id=root_id)
            .returning(AgentWorkSession.id, AgentWorkSession.updated_at)
            .execution_options(synchronize_session=False)
        )
        for row_id, updated_at in moved.all():
            row = self.loaded.get(row_id)
            if row is not None:
                set_committed_value(row, "root_id", root_id)
                set_committed_value(row, "updated_at", updated_at)
        # Links loaded in the session are compared again by ``_sync_links``, which sets their root anyway.

    async def _sync_subagents(
        self, main: AgentWorkSession, plan: SessionPlan, existing: list[AgentWorkSession]
    ) -> dict[str | None, AgentWorkSession]:
        """One row per subagent thread of the plan, under *main*; rows of other threads are deleted."""
        by_thread: dict[str | None, AgentWorkSession] = {}
        gone: list[int] = []
        for row in existing:
            wanted = plan.subagents.get(row.thread or "")
            if wanted is None:
                self.roots.add(row.root_id)
                gone.append(row.id)
                continue
            values = self._row_values(wanted)
            values.pop("tree_last_activity_at")
            values.update(parent_id=main.id, child_count=0)
            if row.root_id != main.root_id:
                self.roots.update({row.root_id, main.root_id})
                values["root_id"] = main.root_id
            self._set(row, values)
            by_thread[row.thread] = row
        await self._delete_rows(gone)
        for thread, wanted in plan.subagents.items():
            if thread in by_thread:
                continue
            row = AgentWorkSession(
                user_id=self.user_id,
                external_session_id=self.external,
                thread=thread,
                parent_id=main.id,
                root_id=main.root_id,
                **self._row_values(wanted),
            )
            self.db.add(row)
            by_thread[thread] = row
            self.roots.add(main.root_id)
            self.changed = True
        await self.db.flush()
        self.loaded.update((row.id, row) for row in by_thread.values())
        return by_thread

    async def _sync_links(
        self,
        plan: SessionPlan,
        by_thread: dict[str | None, AgentWorkSession],
        existing: list[AgentWorkSessionIssue],
    ) -> None:
        """Make the links of the client session's rows the plan's; write only the differences."""
        row_threads = {row.id: thread for thread, row in by_thread.items()}
        seen: set[LinkKey] = set()
        stale: list[int] = []
        for link in existing:
            thread = row_threads.get(link.work_session_id, _NO_ROW)
            if thread is _NO_ROW:
                stale.append(link.id)  # an origin row's link: the row is gone
                continue
            key: LinkKey = (thread, link.project_id, link.issue_id)
            seen.add(key)
            wanted = plan.links.get(key)
            if wanted is None and not link.step_count:
                stale.append(link.id)
                continue
            # A link only steps still name stays, as ``touched`` (step attribution keeps its count).
            self._set_link(link, wanted or _TOUCHED, by_thread[thread].root_id)
        if stale:
            # A live mark may have flagged one of them since the read (marks are not under the lock): a
            # ``via_mark`` link marked lately stays, and the next rebuild reads its mark.
            await self.db.execute(
                delete(AgentWorkSessionIssue)
                .where(
                    AgentWorkSessionIssue.id.in_(stale),
                    ~and_(
                        AgentWorkSessionIssue.via_mark,
                        AgentWorkSessionIssue.last_at >= self.started - _LIVE_MARK_MARGIN,
                    ),
                )
                .execution_options(synchronize_session=False)
            )
            self.changed = True
        missing = [(key, wanted) for key, wanted in plan.links.items() if key not in seen]
        if not missing:
            return
        stmt = pg_insert(AgentWorkSessionIssue).values(
            [
                {
                    "work_session_id": by_thread[thread].id,
                    "root_id": by_thread[thread].root_id,
                    "project_id": project_id,
                    "issue_id": issue_id,
                    "role": ROLE_WORKED,
                    "via_usage": wanted.via_usage,
                    "via_activity": wanted.via_activity,
                    "via_mark": wanted.via_mark,
                    "step_count": 0,
                    "first_at": wanted.first_at,
                    "last_at": wanted.last_at,
                }
                for (thread, project_id, issue_id), wanted in missing
            ]
        )
        # A live mark may have linked the main row to the same issue since the read: keep both flags.
        await self.db.execute(
            stmt.on_conflict_do_update(
                index_elements=[
                    AgentWorkSessionIssue.work_session_id,
                    AgentWorkSessionIssue.project_id,
                    _LINK_KEY_ISSUE,
                ],
                set_={
                    "role": ROLE_WORKED,
                    "via_usage": AgentWorkSessionIssue.via_usage | stmt.excluded.via_usage,
                    "via_activity": AgentWorkSessionIssue.via_activity | stmt.excluded.via_activity,
                    "via_mark": AgentWorkSessionIssue.via_mark | stmt.excluded.via_mark,
                    "first_at": func.least(AgentWorkSessionIssue.first_at, stmt.excluded.first_at),
                    "last_at": func.greatest(AgentWorkSessionIssue.last_at, stmt.excluded.last_at),
                },
            )
        )
        self.changed = True

    def _set_link(self, link: AgentWorkSessionIssue, wanted: LinkPlan, root_id: int) -> None:
        worked = wanted.via_usage or wanted.via_activity or wanted.via_mark
        values: dict[str, Any] = {
            "root_id": root_id,
            "role": ROLE_WORKED if worked else ROLE_TOUCHED,
            "via_usage": wanted.via_usage,
            "via_activity": wanted.via_activity,
            "via_mark": wanted.via_mark,
        }
        if wanted.first_at is not None and wanted.last_at is not None:
            values.update(first_at=wanted.first_at, last_at=wanted.last_at)
        for name, value in values.items():
            if getattr(link, name) != value:
                setattr(link, name, value)
                self.changed = True

    async def _sync_connections(
        self, main: AgentWorkSession, plan: SessionPlan, existing: list[AgentWorkSessionConnection]
    ) -> None:
        """The main row's ``declared`` connections are the declaring windows; ``marks`` ones are left alone."""
        have: set[int] = set()
        for connection in existing:
            if connection.work_session_id != main.id:
                continue  # an origin row's connection, gone with the row
            if connection.match == MATCH_MARKS:
                continue
            if connection.agent_session_id in plan.declared_windows:
                have.add(connection.agent_session_id)
                if connection.match != MATCH_DECLARED:
                    connection.match = MATCH_DECLARED
                    self.changed = True
                continue
            await self.db.delete(connection)
            self.changed = True
        missing = sorted(plan.declared_windows - have)
        if missing:
            stmt = pg_insert(AgentWorkSessionConnection).values(
                [
                    {"work_session_id": main.id, "agent_session_id": window, "match": MATCH_DECLARED, "evidence": 0}
                    for window in missing
                ]
            )
            await self.db.execute(
                stmt.on_conflict_do_update(
                    index_elements=[
                        AgentWorkSessionConnection.work_session_id,
                        AgentWorkSessionConnection.agent_session_id,
                    ],
                    set_={"match": MATCH_DECLARED},
                )
            )
            self.changed = True

    async def _drop(
        self,
        main: AgentWorkSession | None,
        session_rows: list[AgentWorkSession],
        origin_rows: list[AgentWorkSession],
    ) -> None:
        """Nothing names the client session any more: delete its rows, after freeing the rows below it."""
        if main is not None:
            self.roots.add(main.root_id)
            # Rows of other client sessions below it become roots of their own (root_id cascades on delete).
            below = (
                (
                    await self.db.execute(
                        select(AgentWorkSession)
                        .where(
                            AgentWorkSession.parent_id == main.id,
                            AgentWorkSession.external_session_id.is_distinct_from(self.external),
                        )
                        .execution_options(populate_existing=True)
                    )
                )
                .scalars()
                .all()
            )
            self.loaded.update((row.id, row) for row in below)
            for child in below:
                child.parent_id = None
                await self._reroot(child, child.id)
        # The main row's delete takes its subagent rows (root_id cascades) and every row's links.
        await self._delete_rows([row.id for row in session_rows + origin_rows])

    async def _delete_rows(self, ids: list[int]) -> None:
        """Delete rows *ids* in one statement (their links and connections cascade)."""
        if not ids:
            return
        await self.db.flush()
        await self.db.execute(
            delete(AgentWorkSession)
            .where(AgentWorkSession.id.in_(ids))
            .execution_options(synchronize_session="evaluate")
        )
        for row_id in ids:
            self.loaded.pop(row_id, None)
        self.changed = True

    async def _finish(self) -> None:
        """Recompute the tree fields of the roots this rebuild touched; only rows whose values differ."""
        await self.db.flush()
        if not self.changed or not self.roots:
            return
        tree = (
            select(
                AgentWorkSession.root_id.label("root_id"),
                (func.count() - 1).label("below"),
                func.max(AgentWorkSession.last_activity_at).label("latest"),
            )
            .where(AgentWorkSession.root_id.in_(sorted(self.roots)))
            .group_by(AgentWorkSession.root_id)
            .subquery("tree")
        )
        is_root = AgentWorkSession.id == AgentWorkSession.root_id
        child_count = case((is_root, tree.c.below), else_=literal_column("0"))
        latest = case((is_root, tree.c.latest), else_=AgentWorkSession.last_activity_at)
        result = await self.db.execute(
            update(AgentWorkSession)
            .where(
                AgentWorkSession.root_id == tree.c.root_id,
                or_(
                    AgentWorkSession.child_count.is_distinct_from(child_count),
                    AgentWorkSession.tree_last_activity_at.is_distinct_from(latest),
                ),
            )
            .values(child_count=child_count, tree_last_activity_at=latest)
            .returning(
                AgentWorkSession.id,
                AgentWorkSession.child_count,
                AgentWorkSession.tree_last_activity_at,
                AgentWorkSession.updated_at,
            )
            .execution_options(synchronize_session=False)
        )
        # Rows loaded in the session get the values the statement wrote.
        for row_id, count, latest_at, updated_at in result.all():
            row = self.loaded.get(row_id)
            if row is not None:
                set_committed_value(row, "child_count", count)
                set_committed_value(row, "tree_last_activity_at", latest_at)
                set_committed_value(row, "updated_at", updated_at)


class _NoRow:
    """Marks a link whose row is not one of the client session's (an origin row's, about to go)."""


_NO_ROW: Any = _NoRow()
#: A link that only steps keep: no flag.
_TOUCHED = LinkPlan()


def _instant(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None
