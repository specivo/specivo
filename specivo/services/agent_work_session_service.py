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
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import Integer, delete, func, literal, literal_column, select, true, update
from sqlalchemy.dialects.postgresql import Insert
from sqlalchemy.dialects.postgresql import insert as pg_insert

from specivo.core.utils import utcnow
from specivo.models.agent_session import AgentSession
from specivo.models.agent_work_session import (
    IDENTITY_CONNECTION,
    IDENTITY_DECLARED,
    MATCH_DECLARED,
    MATCH_ORIGIN,
    ROLE_WORKED,
    AgentSessionMark,
    AgentWorkSession,
    AgentWorkSessionConnection,
    AgentWorkSessionIssue,
)
from specivo.models.issue import Issue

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
