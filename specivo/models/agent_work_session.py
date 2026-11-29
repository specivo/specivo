"""Agent sessions read model: one row per thread of a client session, its connections and its issues.

``agent_sessions`` stays the live *connection window* (one MCP connection,
or the REST calls of one key, while calls are less than the session timeout
apart). What the UI lists as "an agent session" is one thread of one client
session (the main conversation, or one subagent), or a connection window
whose client session is unknown ("connection only"). Those rows live here:

- ``agent_session_marks``: a source, written live. One row per window and
  issue the window marked (``AgentSessionService.record_issue``).
- ``agent_work_sessions``: one row per listed agent session.
- ``agent_work_session_connections``: which windows a row's client session
  ran over, and how that is known.
- ``agent_work_session_issues``: the session to issue links, with how each
  is known.

The last three are a read model: a function of the sources
(``agent_sessions``, the marks, ``security_audit_logs``, ``ai_usage_entries``
and ``agent_work_activities``), rebuilt by
``specivo.services.agent_work_session_service``. Only a new "connection only"
row and a mark's link are written live.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    PrimaryKeyConstraint,
    SmallInteger,
    String,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base, TimestampMixin

THREAD_KINDS = ("main", "subagent")
#: How a row is known: reporter data exists; only a window that declared the id; only a window.
IDENTITIES = ("reporter", "declared", "connection")
STEPS_BASES = ("none", "connection", "thread_time")
CONNECTION_MATCHES = ("declared", "marks", "origin")
LINK_ROLES = ("worked", "touched")

IDENTITY_CONNECTION = "connection"
IDENTITY_DECLARED = "declared"
IDENTITY_REPORTER = "reporter"
THREAD_MAIN = "main"
THREAD_SUBAGENT = "subagent"
MATCH_MARKS = "marks"
ROLE_TOUCHED = "touched"
MATCH_DECLARED = "declared"
MATCH_ORIGIN = "origin"
ROLE_WORKED = "worked"


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class AgentSessionMark(Base):
    """One issue one connection window marked: moved it into work, took it, started a timer on it.

    Written by ``AgentSessionService.record_issue`` in the tool call's
    transaction, with one ``INSERT ... ON CONFLICT DO UPDATE``. A second mark
    of the same issue only moves ``last_marked_at`` and counts it. It is the
    server's own record of the calls the AI usage reporter reads as issue
    marks: the join key for matching windows to client sessions, and the
    source of the links of sessions without a reporter.
    """

    __tablename__ = "agent_session_marks"
    __table_args__ = (
        PrimaryKeyConstraint("agent_session_id", "issue_id", name="pk_agent_session_marks"),
        CheckConstraint("mark_count >= 1", name="ck_agent_session_marks_count"),
        CheckConstraint("last_marked_at >= first_marked_at", name="ck_agent_session_marks_order"),
        Index("ix_agent_session_marks_issue_id", "issue_id"),
    )

    agent_session_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("agent_sessions.id", ondelete="CASCADE"), nullable=False
    )
    issue_id: Mapped[int] = mapped_column(Integer, ForeignKey("issues.id", ondelete="CASCADE"), nullable=False)
    first_marked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_marked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    mark_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")


class AgentWorkSession(Base, TimestampMixin):
    """One agent session as the UI lists it: one thread of a client session, or one unmatched window.

    Identity is the natural key: ``(user_id, external_session_id, thread)``
    for a client session's thread (``thread`` ``NULL`` for the main thread),
    ``origin_session_id`` for a "connection only" row. Rebuilds keep the
    ``id``, so links in URLs survive them.

    ``root_id`` is the top of the tree (the row itself for a root), so the
    list pages by roots and loads their children in one query;
    ``tree_last_activity_at`` and ``child_count`` are kept on roots.
    ``projection_version`` is the builder version that wrote the row: a
    higher ``PROJECTION_VERSION`` in code rebuilds older rows.

    No measured time, cost or work counters live here: they depend on who
    reads them and are read from the usage and activity rows.
    """

    __tablename__ = "agent_work_sessions"
    __table_args__ = (
        CheckConstraint(_in("thread_kind", THREAD_KINDS), name="ck_agent_work_sessions_thread_kind"),
        CheckConstraint(_in("identity", IDENTITIES), name="ck_agent_work_sessions_identity"),
        CheckConstraint(_in("steps_basis", STEPS_BASES), name="ck_agent_work_sessions_steps_basis"),
        CheckConstraint(
            "(external_session_id IS NULL) <> (origin_session_id IS NULL)", name="ck_agent_work_sessions_one_identity"
        ),
        CheckConstraint(
            "(identity = 'connection') = (origin_session_id IS NOT NULL)", name="ck_agent_work_sessions_connection"
        ),
        CheckConstraint(
            "thread IS NULL OR external_session_id IS NOT NULL", name="ck_agent_work_sessions_thread_needs_session"
        ),
        CheckConstraint("thread_kind = 'main' OR thread IS NOT NULL", name="ck_agent_work_sessions_subagent_thread"),
        CheckConstraint("step_count >= 0 AND child_count >= 0", name="ck_agent_work_sessions_counts"),
        Index(
            "uq_agent_work_sessions_identity",
            "user_id",
            "external_session_id",
            func.coalesce(text("thread"), text("''")),
            unique=True,
            postgresql_where=text("external_session_id IS NOT NULL"),
        ),
        # Unique where set; also serves the cascade from agent_sessions.
        Index(
            "uq_agent_work_sessions_origin",
            "origin_session_id",
            unique=True,
            postgresql_where=text("origin_session_id IS NOT NULL"),
        ),
        Index("ix_agent_work_sessions_root", "root_id", "thread_kind", text("last_activity_at DESC")),
        Index(
            "ix_agent_work_sessions_roots_recent",
            text("tree_last_activity_at DESC"),
            text("id DESC"),
            postgresql_where=text("id = root_id"),
        ),
        Index("ix_agent_work_sessions_parent", "parent_id"),
        # The rows naming a client session as their parent, found when that parent's row is built.
        Index(
            "ix_agent_work_sessions_parent_ref",
            "user_id",
            "parent_external_session_id",
            postgresql_where=text("parent_external_session_id IS NOT NULL"),
        ),
        Index("ix_agent_work_sessions_user_recent", "user_id", text("last_activity_at DESC")),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    external_session_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    thread: Mapped[str | None] = mapped_column(String(64), nullable=True)
    thread_kind: Mapped[str] = mapped_column(String(10), nullable=False, default="main", server_default="main")
    origin_session_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("agent_sessions.id", ondelete="CASCADE"), nullable=True
    )
    parent_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("agent_work_sessions.id", ondelete="SET NULL"), nullable=True
    )
    #: On a subagent row: its client session's main row (``parent_id`` is the thread that started it, which may
    #: be another subagent). ``NULL`` on main and "connection only" rows. No foreign key: the rebuild that
    #: deletes a main row deletes or re-files its subagents.
    main_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    #: On a client session's main row: the parent client session its sources name, resolved or not.
    parent_external_session_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    root_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "agent_work_sessions.id",
            ondelete="CASCADE",
            deferrable=True,
            initially="IMMEDIATE",
            name="fk_agent_work_sessions_root_id",
        ),
        nullable=False,
    )
    tool_slug: Mapped[str | None] = mapped_column(String(50), nullable=True)
    client_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    client_version: Mapped[str | None] = mapped_column(String(50), nullable=True)
    agent_type: Mapped[str | None] = mapped_column(String(100), nullable=True)
    identity: Mapped[str] = mapped_column(String(10), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_activity_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    tree_last_activity_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    step_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    steps_basis: Mapped[str] = mapped_column(String(12), nullable=False, default="none", server_default="none")
    #: The connections hold more steps than a rebuild reads (``STEP_READ_LIMIT``): the counts are of the newest.
    steps_truncated: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    child_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    projection_version: Mapped[int] = mapped_column(SmallInteger, nullable=False)

    def __repr__(self) -> str:
        return (
            f"<AgentWorkSession id={self.id} identity={self.identity} external={self.external_session_id!r} "
            f"thread={self.thread!r} origin={self.origin_session_id}>"
        )


class AgentWorkSessionConnection(Base):
    """A connection window a main row's client session ran over, and how that is known.

    ``match``: ``declared`` (the window carries the client session id),
    ``marks`` (the window's issue marks match the session's issue segments;
    ``evidence`` counts them) or ``origin`` (the window a "connection only"
    row stands for).
    """

    __tablename__ = "agent_work_session_connections"
    __table_args__ = (
        PrimaryKeyConstraint("work_session_id", "agent_session_id", name="pk_agent_work_session_connections"),
        CheckConstraint(_in("match", CONNECTION_MATCHES), name="ck_agent_work_session_connections_match"),
        CheckConstraint("evidence >= 0", name="ck_agent_work_session_connections_evidence"),
        Index("ix_agent_work_session_connections_agent_session_id", "agent_session_id"),
    )

    work_session_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("agent_work_sessions.id", ondelete="CASCADE"), nullable=False
    )
    agent_session_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("agent_sessions.id", ondelete="CASCADE"), nullable=False
    )
    match: Mapped[str] = mapped_column(String(10), nullable=False)
    evidence: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0, server_default="0")
    #: Matched to several client sessions: only its steps within this session's own span are this session's.
    shared: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")


class AgentWorkSessionIssue(Base):
    """The link of one agent session to one issue (or to a project without an issue), with how it is known.

    ``role`` is ``worked`` exactly when one of ``via_usage`` (reporter usage
    on the issue), ``via_activity`` (the thread's work activity anchored
    there) or ``via_mark`` (a mark by a linked window) is set; ``touched``
    links come from Specivo steps only. Lists, filters and the issue Agents
    tab read ``worked`` links.

    ``project_id`` is the issue's, denormalised: moving the issue updates its
    links in the same transaction. ``root_id`` copies the row's root for the
    list's ``EXISTS``.
    """

    __tablename__ = "agent_work_session_issues"
    __table_args__ = (
        CheckConstraint(_in("role", LINK_ROLES), name="ck_agent_work_session_issues_role"),
        CheckConstraint(
            "(role = 'worked') = (via_usage OR via_activity OR via_mark)", name="ck_agent_work_session_issues_worked"
        ),
        CheckConstraint("step_count >= 0", name="ck_agent_work_session_issues_step_count"),
        CheckConstraint("last_at >= first_at", name="ck_agent_work_session_issues_order"),
        # Leads with work_session_id, so it also serves the cascade and the per-row reads.
        Index(
            "uq_agent_work_session_issues_link",
            "work_session_id",
            "project_id",
            func.coalesce(text("issue_id"), text("0")),
            unique=True,
        ),
        Index("ix_awsi_project_root", "project_id", "root_id"),
        Index("ix_awsi_issue", "issue_id", "role", "root_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    work_session_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("agent_work_sessions.id", ondelete="CASCADE"), nullable=False
    )
    root_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    project_id: Mapped[int] = mapped_column(Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    issue_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("issues.id", ondelete="CASCADE"), nullable=True)
    role: Mapped[str] = mapped_column(String(8), nullable=False)
    via_usage: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    via_activity: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    via_mark: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    step_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    first_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
