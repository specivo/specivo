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
the window and its marks. ``rebuild`` builds one client session's rows from
reporter data and the windows linked to it: those that declare its id, and
those matched to it by issue marks (``agent_work_session_builder.match_windows``).
A matched window's "connection only" row becomes the session's main row
when it has none, else it goes; a window that loses its match gets its row
back.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    Date,
    DateTime,
    Integer,
    String,
    and_,
    case,
    cast,
    delete,
    exists,
    false,
    func,
    literal,
    literal_column,
    or_,
    select,
    true,
    union,
    update,
)
from sqlalchemy.dialects.postgresql import Insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased
from sqlalchemy.orm.attributes import set_committed_value

from specivo.core.lock_namespaces import LockNamespace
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
from specivo.services.agent_activity_retention import is_settled
from specivo.services.agent_session_steps import read_step_rows, step_windows
from specivo.services.agent_step_attribution import (
    BASIS_CONNECTION,
    BASIS_NONE,
    UNASSIGNED,
    StepRow,
    StepTally,
    count_steps,
)
from specivo.services.agent_work_session_builder import (
    MARK_MATCH_SLACK,
    ActivitySource,
    EntrySource,
    LinkKey,
    LinkPlan,
    MarkEvidence,
    MarkSource,
    RowPlan,
    SessionPlan,
    SessionTree,
    WindowMatch,
    WindowSource,
    activity_counters,
    apply_steps,
    main_tool,
    marks_for,
    match_windows,
    parent_ref,
    plan_client_session,
)
from specivo.services.agent_work_session_rebuilds import queue_rebuild

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.models.project import Project
    from specivo.models.user import User
    from specivo.services.agent_work_session_backfill import BackfillCounts
    from specivo.services.agent_work_session_reads import TreePage, WorkSessionFilters

logger = logging.getLogger(__name__)

#: Version of the code that builds the read model. Raise it when the rows it writes change shape or
#: meaning: rows of an older version are rebuilt.
PROJECTION_VERSION = 2

#: The sequence behind ``agent_work_sessions.id`` (a ``BIGSERIAL``).
_ID_SEQUENCE = "agent_work_sessions_id_seq"

CLIENT_KIND_AGENT = "agent"

#: The attribution of a usage entry the reporter took from the agent's own marking calls: the evidence
#: a mark is matched against (``AI_USAGE_ATTRIBUTION_METHODS``).
ATTRIBUTION_AGENT_LOG = "agent_log"
#: The attribution the ingest takes from a connection window overlapping the usage in time.
ATTRIBUTION_MCP_SESSION = "mcp_session"
#: The attribution the ingest takes from the one issue an unattended session created: no mark either.
ATTRIBUTION_MCP_CREATED = "mcp_created"


def _tool_prefixes() -> tuple[str, ...]:
    """The client name prefixes of the known AI tools (imported late: that module imports this one)."""
    from specivo.services.agent_session_service import TOOL_CLIENT_PREFIXES

    # Hermes is an agent of its own: its windows never match another tool's session.
    return (*TOOL_CLIENT_PREFIXES, "hermes")


def _span(instants: list[datetime | None]) -> tuple[datetime, datetime] | None:
    found = [moment for moment in instants if moment is not None]
    return (min(found), max(found)) if found else None


#: The issue part of the links' unique key, spelled as in the index. The ``0`` is written inline: a bound
#: parameter would not match the index expression once PostgreSQL caches a generic plan.
_LINK_KEY_ISSUE = func.coalesce(AgentWorkSessionIssue.issue_id, literal_column("0"))


async def lock_account_tree(session: AsyncSession, user_id: int) -> None:
    """Serialise the read model's tree writes of account *user_id* until the transaction ends.

    Rebuilds of one client session also change rows of others in its tree
    (a parent hangs its children under it, re-roots their subtrees, keeps the
    root's counts), and trees never cross accounts: one transaction advisory
    lock per account (``LockNamespace.AGENT_WORK_SESSION_ACCOUNT``, keyed by
    the user id) keeps those writes consistent and free of row lock cycles.
    Re-entrant within a transaction.
    """
    await session.execute(select(func.pg_advisory_xact_lock(int(LockNamespace.AGENT_WORK_SESSION_ACCOUNT), user_id)))


def _gets_connection_row(window: AgentSession) -> bool:
    """Whether *window* stands for an agent session of its own until it is matched: agent, no client id."""
    return window.client_kind == CLIENT_KIND_AGENT and window.external_session_id is None


@dataclass(frozen=True)
class _Candidate:
    """A window a rebuild may match by marks, and the client sessions it is stored as matched to."""

    source: WindowSource
    stored: frozenset[str]


@dataclass(frozen=True)
class _Link:
    """The fields of one mark link a rebuild wants."""

    project_id: int
    issue_id: int
    first_at: datetime
    last_at: datetime


class AgentWorkSessionService:
    """Stateless service for the agent sessions read model.

    The writes live here; the reads (the project list, one session, who may
    see them) are in ``agent_work_session_reads``, reached through the
    methods below.
    """

    # ------------------------------------------------------------------
    # Reads (see agent_work_session_reads)
    # ------------------------------------------------------------------

    async def visible_conditions(self, session: AsyncSession, project: Project, user: User) -> ColumnElement[bool]:
        """The predicate on ``agent_work_session_issues`` keeping *project*'s links *user* may see."""
        from specivo.services.agent_work_session_reads import visible_link_clause

        return await visible_link_clause(session, user, project)

    async def list_for_project(
        self,
        session: AsyncSession,
        project: Project,
        user: User,
        filters: WorkSessionFilters | None = None,
        offset: int = 0,
        limit: int = 25,
    ) -> TreePage:
        """One page of *project*'s session trees *user* may see (``agent_work_session_reads.list_for_project``)."""
        from specivo.services.agent_work_session_reads import list_for_project

        return await list_for_project(session, project, user, filters, offset=offset, limit=limit)

    async def get_for_project(
        self, session: AsyncSession, project: Project, work_session_id: int, user: User
    ) -> AgentWorkSession:
        """Row *work_session_id* if *user* may see it in *project*, else ``NotFoundError``."""
        from specivo.services.agent_work_session_reads import get_for_project

        return await get_for_project(session, project, work_session_id, user)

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
        upsert = link.on_conflict_do_update(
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
        # A client session's rebuild may be deleting the row the link points to (a matched window's
        # "connection only" row, or a main row whose sources are gone): the link then fails its foreign key.
        # The mark is the matching evidence and must stay; the next rebuild links it.
        try:
            async with session.begin_nested():
                await session.execute(upsert)
        except IntegrityError:
            logger.info("The link of a mark of agent session %d is left to the next rebuild", agent_session_id)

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
        # A declared id wins over a match by marks: the sessions it was matched to drop it in their rebuild.
        dropped = await session.execute(
            delete(AgentWorkSessionConnection)
            .where(
                AgentWorkSessionConnection.agent_session_id == window.id,
                AgentWorkSessionConnection.match == MATCH_MARKS,
            )
            .returning(AgentWorkSessionConnection.work_session_id)
            .execution_options(synchronize_session=False)
        )
        dropped_rows = [row_id for (row_id,) in dropped.all()]
        if dropped_rows:
            externals = await session.scalars(
                select(AgentWorkSession.external_session_id).where(
                    AgentWorkSession.id.in_(dropped_rows), AgentWorkSession.external_session_id.is_not(None)
                )
            )
            for external in externals.all():
                queue_rebuild(session, window.user_id, external)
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

        The window's row is locked first (``FOR NO KEY UPDATE``), which
        serialises the rebuild with the window's tool calls, then the
        account's tree lock (``lock_account_tree``), which serialises it with
        the rebuilds of client sessions that match windows to themselves.
        """
        # The window's row lock: every tool call on the window takes it too (its activity update), so a
        # rebuild never runs between a live mark and its link, nor two rebuilds of one window at once. Not
        # ``FOR UPDATE``: a client session's rebuild, holding the account lock, references the window from
        # the rows it writes (a foreign key takes ``KEY SHARE``), and must never wait for this lock.
        window = (
            await session.execute(
                select(AgentSession)
                .where(AgentSession.id == agent_session_id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if window is None or not _gets_connection_row(window):
            return None
        # Window first, then account: the order ``window_declared`` takes them in, inside a tool call.
        await lock_account_tree(session, window.user_id)
        return await self._rebuild_unmatched(session, window)

    async def _rebuild_unmatched(self, session: AsyncSession, window: AgentSession) -> AgentWorkSession | None:
        """``rebuild_window`` after its locks: the row and links of *window* unless something matched it."""
        if not _gets_connection_row(window):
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
        # Every step of the window is this row's: without reporter data no thread can be told apart.
        rows, total = await read_step_rows(session, step_windows([(window.id, False)], None, None))
        counts = count_steps(rows, {row.id: UNASSIGNED for row in rows})
        steps = {(project_id, issue_id): tally for (_t, project_id, issue_id), tally in counts.by_link.items()}
        started_at = min([window.started_at, *(link.first_at for link in wanted.values())])
        last_activity_at = max([window.last_activity_at, *(link.last_at for link in wanted.values())])

        row = await self._origin_row(session, window.id)
        if row is None:
            await session.execute(self._insert_connection_row(window, started_at, last_activity_at))
            row = await self._origin_row(session, window.id)
            if row is None:  # pragma: no cover - the insert above or a concurrent one made it
                raise RuntimeError(f"No connection only row for agent session {window.id}")
        else:
            origin = await session.get(AgentWorkSessionConnection, (row.id, window.id))
            if origin is None:
                session.add(
                    AgentWorkSessionConnection(
                        work_session_id=row.id, agent_session_id=window.id, match=MATCH_ORIGIN, evidence=0
                    )
                )
        self._refresh_row(row, window, started_at, last_activity_at, counts.by_thread.get(None, 0), total > len(rows))

        await self._replace_window_links(session, row, wanted, steps)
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
        self,
        row: AgentWorkSession,
        window: AgentSession,
        started_at: datetime,
        last_activity_at: datetime,
        step_count: int,
        steps_truncated: bool,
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
            "step_count": step_count,
            "steps_basis": BASIS_CONNECTION,
            "steps_truncated": steps_truncated,
            "projection_version": PROJECTION_VERSION,
        }
        for name, value in wanted.items():
            if getattr(row, name) != value:
                setattr(row, name, value)

    async def _replace_window_links(
        self,
        session: AsyncSession,
        row: AgentWorkSession,
        marks: dict[tuple[int, int], _Link],
        steps: dict[tuple[int, int | None], StepTally],
    ) -> None:
        """Make *row*'s links one per marked issue (``via_mark``) and one per link its steps count on.

        A link only steps name is ``touched``. Writes only the differences.
        """
        wanted: dict[tuple[int, int | None], LinkPlan] = {}
        for (project_id, issue_id), mark in marks.items():
            wanted[(project_id, issue_id)] = LinkPlan(via_mark=True, first_at=mark.first_at, last_at=mark.last_at)
        for key, tally in steps.items():
            if tally.first_at is None or tally.last_at is None:  # pragma: no cover - a tally has steps
                continue
            plan = wanted.setdefault(key, LinkPlan())
            plan.step_count = tally.count
            plan.widen(tally.first_at, tally.last_at)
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
        seen: set[tuple[int, int | None]] = set()
        for link in existing:
            link_key = (link.project_id, link.issue_id)
            target = wanted.get(link_key)
            if target is None:
                stale.append(link.id)
                continue
            seen.add(link_key)
            values = {
                "root_id": row.root_id,
                "role": ROLE_WORKED if target.worked else ROLE_TOUCHED,
                "via_usage": False,
                "via_activity": False,
                "via_mark": target.via_mark,
                "step_count": target.step_count,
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
        missing = [(key, plan) for key, plan in wanted.items() if key not in seen]
        if missing:
            stmt = pg_insert(AgentWorkSessionIssue).values(
                [
                    {
                        "work_session_id": row.id,
                        "root_id": row.root_id,
                        "project_id": project_id,
                        "issue_id": issue_id,
                        "role": ROLE_WORKED if plan.worked else ROLE_TOUCHED,
                        "via_mark": plan.via_mark,
                        "via_usage": False,
                        "via_activity": False,
                        "step_count": plan.step_count,
                        "first_at": plan.first_at,
                        "last_at": plan.last_at,
                    }
                    for (project_id, issue_id), plan in missing
                ]
            )
            # A live mark of the same issue may have linked it since the read above.
            await session.execute(stmt.on_conflict_do_update(index_elements=_LINK_KEY, set_=_merged_link(stmt)))

    # ------------------------------------------------------------------
    # Rebuild of one client session
    # ------------------------------------------------------------------

    async def rebuild(self, session: AsyncSession, user_id: int, external_session_id: str) -> AgentWorkSession | None:
        """Make the rows and links of client session ``(user_id, external_session_id)`` match its sources.

        A pure function of the stored sources (``agent_work_session_builder``
        says what the rows should be): one main row and one row per subagent
        thread, keyed by the natural key so ids survive rebuilds; their links;
        the main row's connections (``declared`` for the windows that declare
        the id, ``marks`` for the windows without one that its issue marks
        match to this session, ``agent_work_session_builder.match_windows``);
        its parent and the rows below it. Rows of threads no source names any
        more are deleted, and the whole client session's rows when nothing
        names it. The "connection only" row of a window that now declares the
        id or is matched to it becomes the main row when there is none (it
        keeps its id), else it is deleted; a window that lost its match and
        is matched to nothing else gets its row back. Other client sessions
        whose matches to the same windows changed are queued for a rebuild.
        Only *user_id*'s rows are read or written.

        Compares before writing: a rebuild that finds nothing to change
        writes nothing. Rebuilds of one account are serialised
        with a transaction advisory lock. Returns the main row, or ``None``
        when the client session has none.

        A *settled* client session (every usage entry before the activity
        retention cutoff, and no activity row left) is not rebuilt: its rows
        stay as last built, since its activity was purged
        (``agent_activity_retention``). Returns ``None`` for it.

        Specivo steps: the newest ``STEP_READ_LIMIT`` audit rows of the
        session's windows are assigned to its threads
        (``agent_work_session_builder.apply_steps``) and counted on the rows
        and links; ``steps_basis`` says whether a timeline assigned them.

        At most 9 read queries (8 without a window: the steps are the ninth),
        whatever the number of threads, days and
        windows (one more to create the main row, one to free the rows below
        a main row that is deleted, and a few per window that gets its
        "connection only" row back).
        """
        rebuild = _ClientSessionRebuild(session, user_id, external_session_id)
        return await rebuild.run()

    # ------------------------------------------------------------------
    # Backfill
    # ------------------------------------------------------------------

    async def backfill(
        self,
        factory: async_sessionmaker[AsyncSession],
        engine: AsyncEngine,
        *,
        batch: int = 500,
        **options: Any,
    ) -> BackfillCounts | None:
        """Build the rows of the data stored before the read model existed, *batch* items per batch.

        Takes the backfill's advisory lock on *engine* first and returns ``None``
        when another writing run holds it. Safe to run again and resumable; see
        ``specivo.services.agent_work_session_backfill`` (``options``:
        ``user_id``, ``since``, ``restart``, ``deadline``, ``progress``).
        """
        from specivo.core.locks import try_advisory_lock
        from specivo.services.agent_work_session_backfill import BACKFILL_LOCK_NAMESPACE, backfill

        async with try_advisory_lock(engine, BACKFILL_LOCK_NAMESPACE, 0) as acquired:
            if not acquired:
                return None
            return await backfill(factory, apply=True, batch_size=batch, **options)


#: ``agent_work_activities`` columns the rebuild reads as numbers (the counters), for ``cleared``.
_ACTIVITY_COUNTERS = tuple(getattr(AgentWorkActivity, name) for name in COUNTER_COLUMNS)

#: ``agent_work_session_connections.evidence`` is a ``SMALLINT``.
_MAX_EVIDENCE = 32767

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

        declaring = await self._windows()
        entries = await self._entries()
        activities = await self._activities()
        if not activities and is_settled([e.usage_date for e in entries]):
            # Its activity is past retention: keep its rows as built.
            return None
        candidates, evidence, tree = await self._candidates(
            entries, activities, parent_ref(self.external, entries, declaring), main_tool(entries)
        )
        matches = match_windows(
            evidence, {c.source.id: c.source.client_name for c in candidates.values()}, _tool_prefixes(), tree
        )
        matched = {wid: match for wid, match in matches.items() if self.external in match.sessions}
        self._queue_others(candidates, matches, evidence, tree)
        windows = declaring + [
            replace(candidates[wid].source, shared=len(matched[wid].sessions) > 1) for wid in sorted(matched)
        ]
        declared = [w.id for w in declaring]
        rows = await self._rows(self._parent_refs(windows, entries), declared + sorted(matched))
        session_rows = [r for r in rows if r.external_session_id == self.external]
        origin_rows = [r for r in rows if r.origin_session_id is not None]
        links = await self._links([r.id for r in session_rows + origin_rows])
        main = next((r for r in session_rows if r.thread is None), None)
        connections = await self._connections([r.id for r in ([main] if main else []) + origin_rows])
        # Marks after links: a link a live mark wrote is only ever seen together with its mark.
        marks = marks_for(self.external, await self._marks([w.id for w in windows]), matched)

        plan = plan_client_session(self.external, entries, activities, windows, marks)
        if plan is None:
            await self._drop_session(main, session_rows, origin_rows, connections)
            return None

        if windows:
            rows_read, total = await self._steps(plan, windows)
            apply_steps(plan, rows_read)
            for planned in (plan.main, *plan.subagents.values()):
                planned.steps_truncated = total > len(rows_read)
        else:
            # No connection: Specivo saw no step of this session, and cannot say it made none.
            for planned in (plan.main, *plan.subagents.values()):
                planned.steps_basis = BASIS_NONE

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

        named = plan.main.parent_external_session_id
        parent = next(
            (r for r in rows if named is not None and r.thread is None and r.external_session_id == named),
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
        lost = await self._sync_connections(main, plan, connections, matched)
        await self._restore_windows(lost)
        await self._finish()
        return main

    # -- reads -----------------------------------------------------------------------

    async def _windows(self) -> list[WindowSource]:
        """The windows of the account that declare the client session id (matched ones: ``_candidates``)."""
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
            ).where(AgentSession.user_id == self.user_id, AgentSession.external_session_id == self.external)
        )
        return [
            WindowSource(
                id=w.id,
                declared=True,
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
                AiUsageEntry.usage_date,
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
                AgentWorkActivity.timeline,
                AgentWorkActivity.parent_thread,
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
                timeline=a.timeline or (),
                parent_thread=a.parent_thread,
            )
            for a in result.all()
        ]

    async def _candidates(
        self,
        entries: list[EntrySource],
        activities: list[ActivitySource],
        parent: str | None,
        tool: str | None,
    ) -> tuple[dict[int, _Candidate], list[MarkEvidence], SessionTree]:
        """The windows that may be matched to this client session by marks, the evidence of their marks,
        and the session tree around the sessions that explain them.

        One query. Candidates are the account's agent windows without a
        client session id whose span, widened by the slack, overlaps the
        client session's span (from its entries and activity) or the span of
        a main row below it (a mark its children explain at once resolves to
        it). For each instant one of their marks was made at (first and last
        of each mark), every client session of the account that explains it
        (see ``agent_work_session_builder``), whatever that session is:
        whether a mark is ambiguous depends on the others. Each candidate
        also carries the client sessions it is stored as matched to, so a
        rebuild can tell which other sessions' matches changed. The tree is
        the parent and tool of the main rows of those sessions and of every
        session above them; this session's own come from its sources
        (*parent*, *tool*), so the answer does not wait for its row.
        """
        span = _span(
            [
                *(moment for e in entries for moment in (e.first, e.last)),
                *(moment for a in activities for moment in (a.first, a.last)),
            ]
        )
        main_rows = and_(AgentWorkSession.user_id == self.user_id, AgentWorkSession.thread.is_(None))
        # The main rows below this session, at any depth, by the parent each names (``UNION`` ends a loop).
        below = (
            select(
                AgentWorkSession.external_session_id.label("external"),
                AgentWorkSession.started_at.label("started_at"),
                AgentWorkSession.last_activity_at.label("last_activity_at"),
            )
            .where(main_rows, AgentWorkSession.parent_external_session_id == self.external)
            .cte("below", recursive=True)
        )
        child = aliased(AgentWorkSession)
        below = below.union(
            select(child.external_session_id, child.started_at, child.last_activity_at).where(
                child.user_id == self.user_id,
                child.thread.is_(None),
                child.parent_external_session_id == below.c.external,
            )
        )
        # The envelope of the spans below (evaluated once; NULL, so false, when nothing is below) keeps the
        # per-window probe of ``below`` to the windows that can be near one of them.
        below_from = select(func.min(below.c.started_at) - MARK_MATCH_SLACK).scalar_subquery()
        below_to = select(func.max(below.c.last_activity_at) + MARK_MATCH_SLACK).scalar_subquery()
        near_descendant = and_(
            AgentSession.started_at <= below_to,
            AgentSession.last_activity_at >= below_from,
            exists(
                select(literal_column("1"))
                .select_from(below)
                .where(
                    below.c.started_at - MARK_MATCH_SLACK <= AgentSession.last_activity_at,
                    below.c.last_activity_at + MARK_MATCH_SLACK >= AgentSession.started_at,
                )
            ),
        )
        if span is not None:
            lo, hi = span[0] - MARK_MATCH_SLACK, span[1] + MARK_MATCH_SLACK
            near_self = and_(AgentSession.started_at <= hi, AgentSession.last_activity_at >= lo)
        else:
            near_self = false()
        stored = (
            select(func.array_agg(AgentWorkSession.external_session_id))
            .select_from(AgentWorkSessionConnection)
            .join(AgentWorkSession, AgentWorkSession.id == AgentWorkSessionConnection.work_session_id)
            .where(
                AgentWorkSessionConnection.agent_session_id == AgentSession.id,
                AgentWorkSessionConnection.match == MATCH_MARKS,
            )
            .correlate(AgentSession)
            .scalar_subquery()
        )
        cand = (
            select(
                AgentSession.id,
                AgentSession.started_at,
                AgentSession.last_activity_at,
                AgentSession.ended_at,
                AgentSession.client_name,
                AgentSession.client_version,
                stored.label("stored"),
            )
            .where(
                AgentSession.user_id == self.user_id,
                AgentSession.client_kind == CLIENT_KIND_AGENT,
                AgentSession.external_session_id.is_(None),
                or_(
                    near_self,
                    near_descendant,
                    # A window stored as matched to this session is always looked at again.
                    AgentSession.id.in_(
                        select(AgentWorkSessionConnection.agent_session_id)
                        .join(AgentWorkSession, AgentWorkSession.id == AgentWorkSessionConnection.work_session_id)
                        .where(
                            AgentWorkSession.user_id == self.user_id,
                            AgentWorkSession.external_session_id == self.external,
                            AgentWorkSession.thread.is_(None),
                            AgentWorkSessionConnection.match == MATCH_MARKS,
                        )
                    ),
                ),
            )
            .cte("cand")
        )
        mark = AgentSessionMark
        instants = union(
            *(
                select(mark.agent_session_id.label("window_id"), mark.issue_id.label("issue_id"), at.label("at")).join(
                    cand, cand.c.id == mark.agent_session_id
                )
                for at in (mark.first_marked_at, mark.last_marked_at)
            )
        ).cte("instants")
        at = instants.c.at
        # Usage days are UTC days and spans stay within a day of theirs: bounds the indexes can use.
        day_from = cast(at - timedelta(days=1), Date)
        day_to = cast(at + timedelta(days=1), Date)
        entry = aliased(AiUsageEntry)
        by_usage = (
            select(instants.c.window_id, instants.c.issue_id, at, entry.external_session_id, entry.tool_slug)
            .select_from(instants)
            .join(
                entry,
                and_(
                    entry.issue_id == instants.c.issue_id,
                    entry.user_id == self.user_id,
                    entry.attribution_method == ATTRIBUTION_AGENT_LOG,
                    entry.external_session_id.is_not(None),
                    entry.usage_date.between(day_from, day_to),
                    entry.started_at - MARK_MATCH_SLACK <= at,
                    func.coalesce(entry.ended_at, entry.started_at) + MARK_MATCH_SLACK >= at,
                ),
            )
        )
        anchor = aliased(AiUsageEntry)
        activity = aliased(AgentWorkActivity)
        segment = func.jsonb_array_elements(activity.timeline).table_valued("value").alias("segment")
        stamp = DateTime(timezone=True)
        near = exists(
            select(literal_column("1"))
            .select_from(segment)
            .where(
                cast(segment.c.value.op("->>")(literal_column("0")), stamp) - MARK_MATCH_SLACK <= at,
                cast(segment.c.value.op("->>")(literal_column("1")), stamp) + MARK_MATCH_SLACK >= at,
            )
        )
        by_activity = (
            select(instants.c.window_id, instants.c.issue_id, at, activity.external_session_id, activity.tool_slug)
            .select_from(instants)
            .join(
                anchor,
                and_(
                    anchor.issue_id == instants.c.issue_id,
                    anchor.user_id == self.user_id,
                    anchor.usage_date.between(day_from, day_to),
                    # An issue the ingest took from an overlapping window is time overlap, and a created issue
                    # is no mark: never evidence.
                    anchor.attribution_method.not_in((ATTRIBUTION_MCP_SESSION, ATTRIBUTION_MCP_CREATED)),
                ),
            )
            .join(
                activity,
                and_(
                    activity.usage_entry_id == anchor.id,
                    activity.user_id == self.user_id,
                    activity.external_session_id.is_not(None),
                    activity.usage_date.between(day_from, day_to),
                ),
            )
            .where(near)
        )
        # ``UNION``, not ``UNION ALL``: every entry and activity row of a session near an instant gives the same
        # evidence, and only distinct evidence counts (``match_windows`` keeps sets).
        found = union(by_usage, by_activity).cte("found")
        # The main rows of the sessions that explain a mark, and of the parent this session names, and
        # every main row above them by the parent each names (``UNION`` ends a loop).
        # One ``IN`` over a union (not an ``OR``), so the seed can use the identity index.
        seeds: Any = select(found.c.external_session_id)
        if parent is not None:
            seeds = union(seeds, select(literal(parent, String)))
        up = (
            select(
                AgentWorkSession.external_session_id.label("external"),
                AgentWorkSession.parent_external_session_id.label("parent"),
                AgentWorkSession.tool_slug.label("tool"),
            )
            .where(main_rows, AgentWorkSession.external_session_id.in_(seeds))
            .cte("up", recursive=True)
        )
        above = aliased(AgentWorkSession)
        up = up.union(
            select(above.external_session_id, above.parent_external_session_id, above.tool_slug).where(
                above.user_id == self.user_id, above.thread.is_(None), above.external_session_id == up.c.parent
            )
        )
        tree_rows = (
            select(func.jsonb_agg(func.jsonb_build_array(up.c.external, up.c.parent, up.c.tool)))
            .select_from(up)
            .scalar_subquery()
        )
        result = await self.db.execute(
            select(
                *(column for column in cand.c if column.name != "stored"),
                # Like the tree: read once per window, not once per evidence row.
                case((func.row_number().over(partition_by=cand.c.id) == 1, cand.c.stored)).label("stored"),
                found.c.issue_id,
                found.c.at,
                found.c.external_session_id,
                found.c.tool_slug,
                # The tree is computed once but would be sent (and decoded) on every row: rows times tree
                # entries, which grew a rebuild to hundreds of MB. Only the first row carries it.
                case((func.row_number().over() == 1, tree_rows)).label("tree"),
            )
            .select_from(cand)
            .outerjoin(found, found.c.window_id == cand.c.id)
        )
        candidates: dict[int, _Candidate] = {}
        evidence: list[MarkEvidence] = []
        parents: dict[str, str | None] = {}
        tools: dict[str, str | None] = {}
        rows = result.all()
        tree_entries = next((row.tree for row in rows if row.tree is not None), None) or []
        for external, named, row_tool in tree_entries:
            parents[external], tools[external] = named, row_tool
        parents[self.external], tools[self.external] = parent, tool
        # One row of each window carries its stored matches, in no particular order.
        stored_by_window = {row.id: row.stored for row in rows if row.stored is not None}
        for row in rows:
            if row.id not in candidates:
                candidates[row.id] = _Candidate(
                    source=WindowSource(
                        id=row.id,
                        declared=False,
                        started_at=row.started_at,
                        last_activity_at=row.last_activity_at,
                        ended_at=row.ended_at,
                        client_name=row.client_name,
                        client_version=row.client_version,
                        parent_external_session_id=None,
                    ),
                    stored=frozenset(s for s in (stored_by_window.get(row.id) or ()) if s is not None),
                )
            if row.external_session_id is not None:
                evidence.append(MarkEvidence(row.id, row.issue_id, row.at, row.external_session_id, row.tool_slug))
        return candidates, evidence, SessionTree(parents, tools)

    def _queue_others(
        self,
        candidates: dict[int, _Candidate],
        matches: dict[int, WindowMatch],
        evidence: list[MarkEvidence],
        tree: SessionTree,
    ) -> None:
        """Queue the rebuild of every other client session whose stored match to a candidate is no longer right.

        This rebuild writes only its own session's connections; another
        session gains or loses a window in its own rebuild, which reaches the
        same answer (the match is a function of the window's marks and the
        account's data, not of which session asks). An ancestor that owns a
        window this session's evidence explains is queued too: its share
        (marks, span, evidence) may have changed although the window's set
        of sessions did not.
        """
        ancestors = set(tree.chain(self.external) or ()) - {self.external}
        if ancestors:
            mine = {item.window_id for item in evidence if item.external_session_id == self.external}
            for window_id in sorted(mine):
                match = matches.get(window_id)
                for owner in sorted(set(match.sessions) & ancestors if match is not None else ()):
                    queue_rebuild(self.db, self.user_id, owner)
        for window_id, candidate in candidates.items():
            match = matches.get(window_id)
            wanted = set(match.sessions) if match is not None else set()
            if wanted == candidate.stored:
                continue
            # Every session's share of the window changes (a window shared by two keeps only the marks that
            # matched each), not only the share of the sessions that were added or removed.
            for external in sorted((wanted | candidate.stored) - {self.external}):
                queue_rebuild(self.db, self.user_id, external)

    def _parent_refs(self, windows: list[WindowSource], entries: list[EntrySource]) -> set[str]:
        """Every parent client session id the sources name (the plan picks one of them)."""
        refs = {w.parent_external_session_id for w in windows if w.declared and w.parent_external_session_id}
        refs |= {e.parent_session_id for e in entries if e.parent_session_id}
        refs.discard(self.external)
        return refs

    async def _rows(self, parent_refs: set[str], windows: list[int]) -> list[AgentWorkSession]:
        """The client session's rows, the main rows of the parents it names, the main rows naming it as parent,
        and the "connection only" rows of *windows* (those that declare it or are matched to it)."""
        wanted = [
            AgentWorkSession.external_session_id == self.external,
            and_(AgentWorkSession.thread.is_(None), AgentWorkSession.parent_external_session_id == self.external),
        ]
        if parent_refs:
            wanted.append(
                and_(AgentWorkSession.thread.is_(None), AgentWorkSession.external_session_id.in_(sorted(parent_refs)))
            )
        if windows:
            wanted.append(AgentWorkSession.origin_session_id.in_(windows))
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

    async def _steps(self, plan: SessionPlan, windows: list[WindowSource]) -> tuple[list[StepRow], int]:
        """The newest audit rows of the session's windows and how many there are (one read).

        A window shared with other client sessions gives only its rows within this session's own span.
        """
        scope = step_windows([(w.id, w.shared) for w in windows], plan.main.started_at, plan.main.last_activity_at)
        return await read_step_rows(self.db, scope)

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
            "step_count": wanted.step_count,
            "steps_basis": wanted.steps_basis,
            "steps_truncated": wanted.steps_truncated,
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
        """One row per subagent thread of the plan, in *main*'s tree; rows of other threads are deleted.

        A subagent hangs under the subagent that started it (``parent_thread``), else under *main*;
        ``main_id`` is always *main*.
        """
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
            # The parent is set below, once every subagent row has an id.
            values.update(main_id=main.id, child_count=0)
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
                main_id=main.id,
                root_id=main.root_id,
                **self._row_values(wanted),
            )
            self.db.add(row)
            by_thread[thread] = row
            self.roots.add(main.root_id)
            self.changed = True
        await self.db.flush()
        for thread, wanted in plan.subagents.items():
            above = by_thread.get(wanted.parent_thread) if wanted.parent_thread is not None else None
            self._set(by_thread[thread], {"parent_id": above.id if above is not None else main.id})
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
            if wanted is None:
                stale.append(link.id)
                continue
            self._set_link(link, wanted, by_thread[thread].root_id)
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
                    "role": ROLE_WORKED if wanted.worked else ROLE_TOUCHED,
                    "via_usage": wanted.via_usage,
                    "via_activity": wanted.via_activity,
                    "via_mark": wanted.via_mark,
                    "step_count": wanted.step_count,
                    "first_at": wanted.first_at,
                    "last_at": wanted.last_at,
                }
                for (thread, project_id, issue_id), wanted in missing
            ]
        )
        # A live mark may have linked the main row to the same issue since the read: keep both flags.
        await self.db.execute(stmt.on_conflict_do_update(index_elements=_LINK_KEY, set_=_merged_link(stmt)))
        self.changed = True

    def _set_link(self, link: AgentWorkSessionIssue, wanted: LinkPlan, root_id: int) -> None:
        values: dict[str, Any] = {
            "root_id": root_id,
            "role": ROLE_WORKED if wanted.worked else ROLE_TOUCHED,
            "via_usage": wanted.via_usage,
            "via_activity": wanted.via_activity,
            "via_mark": wanted.via_mark,
            "step_count": wanted.step_count,
        }
        if wanted.first_at is not None and wanted.last_at is not None:
            values.update(first_at=wanted.first_at, last_at=wanted.last_at)
        for name, value in values.items():
            if getattr(link, name) != value:
                setattr(link, name, value)
                self.changed = True

    async def _sync_connections(
        self,
        main: AgentWorkSession,
        plan: SessionPlan,
        existing: list[AgentWorkSessionConnection],
        matched: dict[int, WindowMatch],
    ) -> list[int]:
        """Make the main row's connections the declaring windows (``declared``) and the matched ones (``marks``).

        Returns the windows whose ``marks`` connection was removed: they may
        need their "connection only" row back.
        """
        wanted: dict[int, tuple[str, int, bool]] = {wid: (MATCH_DECLARED, 0, False) for wid in plan.declared_windows}
        for wid, match in matched.items():
            evidence = min(match.evidence(self.external), _MAX_EVIDENCE)
            wanted.setdefault(wid, (MATCH_MARKS, evidence, len(match.sessions) > 1))
        have: set[int] = set()
        lost: list[int] = []
        for connection in existing:
            if connection.work_session_id != main.id:
                continue  # an origin row's connection, gone with the row
            target = wanted.get(connection.agent_session_id)
            if target is None:
                if connection.match == MATCH_MARKS:
                    lost.append(connection.agent_session_id)
                await self.db.delete(connection)
                self.changed = True
                continue
            have.add(connection.agent_session_id)
            # A converted "connection only" row's ``origin`` connection becomes the window's match here.
            if (connection.match, connection.evidence, connection.shared) != target:
                connection.match, connection.evidence, connection.shared = target
                self.changed = True
        missing = sorted(set(wanted) - have)
        if missing:
            stmt = pg_insert(AgentWorkSessionConnection).values(
                [
                    {
                        "work_session_id": main.id,
                        "agent_session_id": window,
                        "match": wanted[window][0],
                        "evidence": wanted[window][1],
                        "shared": wanted[window][2],
                    }
                    for window in missing
                ]
            )
            await self.db.execute(
                stmt.on_conflict_do_update(
                    index_elements=[
                        AgentWorkSessionConnection.work_session_id,
                        AgentWorkSessionConnection.agent_session_id,
                    ],
                    set_={
                        "match": stmt.excluded.match,
                        "evidence": stmt.excluded.evidence,
                        "shared": stmt.excluded.shared,
                    },
                )
            )
            self.changed = True
        return lost

    async def _restore_windows(self, window_ids: list[int]) -> None:
        """Give each window that lost its match, and is matched to nothing else, its "connection only" row back.

        Runs under the account lock this rebuild holds, so no other rebuild
        matches the window meanwhile; the window's row itself is not locked
        (see ``rebuild_window``).
        """
        if not window_ids:
            return
        await self.db.flush()
        service = AgentWorkSessionService()
        for window_id in sorted(set(window_ids)):
            window = await self.db.get(AgentSession, window_id, populate_existing=True)
            if window is not None and window.user_id == self.user_id:
                await service._rebuild_unmatched(self.db, window)
        self.changed = True

    async def _drop_session(
        self,
        main: AgentWorkSession | None,
        session_rows: list[AgentWorkSession],
        origin_rows: list[AgentWorkSession],
        connections: list[AgentWorkSessionConnection],
    ) -> None:
        """Nothing names the client session any more: drop its rows and give matched windows their own back."""
        lost = [
            c.agent_session_id
            for c in connections
            if main is not None and c.work_session_id == main.id and c.match == MATCH_MARKS
        ]
        if session_rows or origin_rows:
            await self._drop(main, session_rows, origin_rows)
        await self._restore_windows(lost)
        await self._finish()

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

#: The links' unique key, as the conflict target of their upserts.
_LINK_KEY: list[Any] = [AgentWorkSessionIssue.work_session_id, AgentWorkSessionIssue.project_id, _LINK_KEY_ISSUE]


def _merged_link(stmt: Insert) -> dict[str, Any]:
    """The ``ON CONFLICT DO UPDATE`` values of a link upsert: the flags of both ORed, the role from them.

    A live mark may have written the link since the rebuild read it: its ``via_mark`` stays.
    """
    via_usage = AgentWorkSessionIssue.via_usage | stmt.excluded.via_usage
    via_activity = AgentWorkSessionIssue.via_activity | stmt.excluded.via_activity
    via_mark = AgentWorkSessionIssue.via_mark | stmt.excluded.via_mark
    return {
        "role": case((or_(via_usage, via_activity, via_mark), literal(ROLE_WORKED)), else_=literal(ROLE_TOUCHED)),
        "via_usage": via_usage,
        "via_activity": via_activity,
        "via_mark": via_mark,
        "step_count": stmt.excluded.step_count,
        "first_at": func.least(AgentWorkSessionIssue.first_at, stmt.excluded.first_at),
        "last_at": func.greatest(AgentWorkSessionIssue.last_at, stmt.excluded.last_at),
    }


def _instant(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None
