"""Time tracking models: TimeEntryActivity, TimeEntry, ActiveTimer."""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from specivo.models.base import Base, TimestampMixin


class TimeEntryActivity(Base):
    """Activity category for time entries (e.g. Development, Design, Testing)."""

    __tablename__ = "time_entry_activities"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")

    def __repr__(self) -> str:
        return f"<TimeEntryActivity id={self.id} name={self.name!r}>"


#: How a time entry was written. Same vocabulary as ``ai_usage_entries.source``.
TIME_ENTRY_SOURCE_MANUAL = "manual"
TIME_ENTRY_SOURCE_API = "api"
TIME_ENTRY_SOURCE_MCP = "mcp"
TIME_ENTRY_SOURCE_IMPORT = "import"
#: Time logged by a ``KEY-1 @2h`` commit message (``repository_commands``).
TIME_ENTRY_SOURCE_COMMIT = "commit"
TIME_ENTRY_SOURCES: tuple[str, ...] = (
    TIME_ENTRY_SOURCE_MANUAL,
    TIME_ENTRY_SOURCE_API,
    TIME_ENTRY_SOURCE_MCP,
    TIME_ENTRY_SOURCE_IMPORT,
    TIME_ENTRY_SOURCE_COMMIT,
)
#: The sources that mark an entry as agent-logged whoever its user is.
AGENT_TIME_ENTRY_SOURCES: tuple[str, ...] = (TIME_ENTRY_SOURCE_API, TIME_ENTRY_SOURCE_MCP)


class TimeEntry(Base, TimestampMixin):
    """Time logged against a project or issue.

    ``hours`` uses Numeric(8,2) — NOT Float — to avoid IEEE 754 rounding.
    ``spent_on`` is the date when the work was done (not when it was logged).
    ``issue_id`` is nullable: time can be logged at project level.

    ``source`` records how the entry was written and never changes after the
    insert: ``manual`` (the web UI, a cookie-session REST call, a timer stopped
    there), ``api`` (REST with an API key), ``mcp`` (an MCP tool),
    ``import`` (an importer) or ``commit`` (a ``KEY-1 @2h`` commit message).
    ``api_key_id`` and ``agent_session_id`` name the key and the agent
    session it came through; both are cleared when those rows are deleted,
    so ``source`` is the durable marker. ``on_behalf_of_id`` is the person
    an agent logged the time for (set from the acting principal by
    ``specivo.services.acted_for_stamps``, as for journals); NULL for a
    person's own time, an autonomous agent's, and entries older than it.

    An entry is **agent-logged** when its source is ``api`` or ``mcp``, or its
    user is a service account and it was not imported (``is_agent_logged`` here, and
    ``agent_logged_clause`` in ``specivo.services.time_entry_service`` for
    SQL). Agent-logged hours are kept out of people's spent hours.
    """

    __tablename__ = "time_entries"

    __table_args__ = (
        Index("ix_time_entries_project_id", "project_id"),
        Index("ix_time_entries_issue_id", "issue_id"),
        Index("ix_time_entries_user_id", "user_id"),
        Index("ix_time_entries_spent_on", "spent_on"),
        Index("ix_time_entries_activity_id", "activity_id"),
        Index("ix_time_entries_api_key_id", "api_key_id", postgresql_where=text("api_key_id IS NOT NULL")),
        Index(
            "ix_time_entries_agent_session_id",
            "agent_session_id",
            postgresql_where=text("agent_session_id IS NOT NULL"),
        ),
        Index(
            "ix_time_entries_on_behalf_of_id", "on_behalf_of_id", postgresql_where=text("on_behalf_of_id IS NOT NULL")
        ),
        CheckConstraint(
            "source IN (" + ", ".join(f"'{s}'" for s in TIME_ENTRY_SOURCES) + ")",
            name="ck_time_entries_source",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)

    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )

    issue_id: Mapped[int | None] = mapped_column(
        ForeignKey("issues.id", ondelete="SET NULL"),
        nullable=True,
    )

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )

    activity_id: Mapped[int] = mapped_column(
        ForeignKey("time_entry_activities.id", ondelete="RESTRICT"),
        nullable=False,
    )

    hours: Mapped[Decimal] = mapped_column(Numeric(8, 2), nullable=False)

    comments: Mapped[str | None] = mapped_column(Text, nullable=True)

    spent_on: Mapped[date] = mapped_column(Date, nullable=False)

    is_billable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    source: Mapped[str] = mapped_column(
        String(8), nullable=False, default=TIME_ENTRY_SOURCE_MANUAL, server_default=TIME_ENTRY_SOURCE_MANUAL
    )

    api_key_id: Mapped[int | None] = mapped_column(
        ForeignKey("api_keys.id", ondelete="SET NULL", name="fk_time_entries_api_key_id"),
        nullable=True,
    )

    agent_session_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_sessions.id", ondelete="SET NULL", name="fk_time_entries_agent_session_id"),
        nullable=True,
    )

    on_behalf_of_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL", name="fk_time_entries_on_behalf_of_id"),
        nullable=True,
    )

    # Relationships (lazy="raise" — always use selectinload explicitly)
    user = relationship("User", foreign_keys=[user_id], lazy="raise")
    activity = relationship("TimeEntryActivity", foreign_keys=[activity_id], lazy="raise")
    project = relationship("Project", foreign_keys=[project_id], lazy="raise")
    issue = relationship("Issue", foreign_keys=[issue_id], lazy="raise")
    agent_session = relationship("AgentSession", foreign_keys=[agent_session_id], lazy="raise")

    @property
    def is_agent_logged(self) -> bool:
        """Whether an agent logged this entry: source ``api``/``mcp``, or a service account's entry not imported.

        Imported entries are the source tracker's history of people's work,
        even when they belong to the import service account.

        Needs ``user`` loaded. The SQL form is
        ``specivo.services.time_entry_service.agent_logged_clause``.
        """
        return self.source in AGENT_TIME_ENTRY_SOURCES or (
            self.source != TIME_ENTRY_SOURCE_IMPORT and bool(self.user.is_service_account)
        )

    def __repr__(self) -> str:
        return f"<TimeEntry id={self.id} hours={self.hours} user_id={self.user_id}>"


class ActiveTimer(Base, TimestampMixin):
    """Running timer — at most one per user.

    When stopped, the elapsed time is computed and a TimeEntry is created.
    The ActiveTimer row is then deleted.
    """

    __tablename__ = "active_timers"

    __table_args__ = (
        UniqueConstraint("user_id", name="uq_active_timers_user_id"),
        Index("ix_active_timers_project_id", "project_id"),
        Index("ix_active_timers_issue_id", "issue_id", postgresql_where=text("issue_id IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )

    issue_id: Mapped[int | None] = mapped_column(
        ForeignKey("issues.id", ondelete="SET NULL"),
        nullable=True,
    )

    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    comments: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Relationships
    user = relationship("User", foreign_keys=[user_id], lazy="raise")
    project = relationship("Project", foreign_keys=[project_id], lazy="raise")
    issue = relationship("Issue", foreign_keys=[issue_id], lazy="raise")

    def __repr__(self) -> str:
        return f"<ActiveTimer id={self.id} user_id={self.user_id}>"
