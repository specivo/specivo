"""Agent work activity: what an agent did on its own machine, summarised by a reporter.

One row is the complete summary of one group: one thread of one agent session
on one UTC day and issue segment (contract ``specivo.agent-activity.v1``,
``docs/contracts/agent-activity/v1/``). A reporter replaces its row by sending
the group again (``idempotency_key``, unique per target user).

Every row hangs off an **anchor** usage entry (``usage_entry_id``, ``ON DELETE
CASCADE``): the activity has no project or issue of its own. Its issue, its
project and who may read it are the anchor entry's, so moving the entry to
another issue moves the activity, and deleting the entry deletes it.

The reporter columns (``user_id``, ``reporter_user_id``,
``reporter_api_key_id``) mean what they mean on ``ai_usage_entries``.

``level`` is the privacy level the record was built at. The counters,
``categories`` (runs and seconds by category) and ``timeline`` (labelled
active spans) are the ``counts`` level; ``details`` holds what the higher
levels add: ``mcp_servers``, ``commands``, ``files``, ``files_outside`` and
``agent_type`` (``names``), ``commits`` (``commits``). The ingest refuses any
property above the record's level, so ``details`` never holds more than
``level`` allows. No prompt, file content, diff, command argument, absolute
path or tool output is ever stored.

Three optional ``counts`` properties have columns of their own, ``NULL`` when
the record left them out: ``active_seconds`` (the thread's measured active
seconds in the group), ``parent_thread`` (the thread of the subagent that
started this one) and ``thread_usage`` (the thread's share of the group's
usage by model, ``[{"model", "requests", "tokens": {...}}]``, never above the
usage entries the reporter sent).
"""

from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from specivo.core.agent_activity_ingest import LEVELS, THREAD_KINDS
from specivo.models.base import Base, TimestampMixin

#: The integer counters of the ``counts`` level, as columns.
COUNTER_COLUMNS: tuple[str, ...] = (
    "files_changed",
    "lines_added",
    "lines_removed",
    "subagents_spawned",
    "test_runs",
    "test_runs_failed",
)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class AgentWorkActivity(Base, TimestampMixin):
    """The work activity summary of one agent thread on one day, anchored to a usage entry."""

    __tablename__ = "agent_work_activities"

    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key", name="uq_agent_work_activities_user_key"),
        CheckConstraint(_in("level", LEVELS), name="ck_agent_work_activities_level"),
        CheckConstraint(_in("thread_kind", THREAD_KINDS), name="ck_agent_work_activities_thread_kind"),
        CheckConstraint("activity_version >= 1", name="ck_agent_work_activities_version"),
        CheckConstraint("revision >= 1", name="ck_agent_work_activities_revision"),
        CheckConstraint(
            " AND ".join(f"{name} >= 0" for name in COUNTER_COLUMNS) + " AND test_runs_failed <= test_runs",
            name="ck_agent_work_activities_counters",
        ),
        CheckConstraint(
            "active_seconds IS NULL OR (active_seconds >= 0 AND active_seconds <= 10000000)",
            name="ck_agent_work_activities_active_seconds",
        ),
        CheckConstraint(
            "parent_thread IS NULL OR thread IS NULL OR parent_thread <> thread",
            name="ck_agent_work_activities_parent_thread",
        ),
        Index("ix_agent_work_activities_usage_entry_id", "usage_entry_id"),
        # API keys are deleted (SET NULL). No index on reporter_user_id or tool_slug (migration
        # 0154): users and tools are never deleted and no read starts from them.
        Index("ix_agent_work_activities_reporter_api_key_id", "reporter_api_key_id"),
        # The retention purge takes the rows past the cutoff by day, batch after batch
        # (``AGENT_ACTIVITY_RETENTION_DAYS``). A B-tree, not a BRIN: its scans skip the rows
        # earlier batches deleted, where a BRIN bitmap scan would read them again each batch.
        Index("ix_agent_work_activities_usage_date", "usage_date"),
        # The agent sessions read model reads a client session's threads by it (built concurrently).
        Index("ix_agent_work_activities_user_session", "user_id", "external_session_id", "thread"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)

    # -- who -------------------------------------------------------------------
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    reporter_user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    reporter_api_key_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)

    # -- anchor ----------------------------------------------------------------
    usage_entry_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("ai_usage_entry_keys.id", ondelete="CASCADE"), nullable=False
    )

    # -- group -----------------------------------------------------------------
    tool_slug: Mapped[str] = mapped_column(String(50), ForeignKey("ai_tools.slug", ondelete="RESTRICT"), nullable=False)
    external_session_id: Mapped[str] = mapped_column(String(200), nullable=False)
    thread: Mapped[str | None] = mapped_column(String(64), nullable=True)
    thread_kind: Mapped[str] = mapped_column(String(10), nullable=False, default="main", server_default="main")
    usage_date: Mapped[date] = mapped_column(Date, nullable=False)
    level: Mapped[str] = mapped_column(String(10), nullable=False)
    activity_version: Mapped[int] = mapped_column(SmallInteger, nullable=False)

    # -- counts level ----------------------------------------------------------
    files_changed: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    lines_added: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    lines_removed: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    subagents_spawned: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    test_runs: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    test_runs_failed: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    categories: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    timeline: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))

    # -- names and commits levels ----------------------------------------------
    details: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )

    # -- optional counts-level fields ------------------------------------------
    active_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    parent_thread: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # ``none_as_null``: a record without ``models`` stores SQL NULL, not the JSON value null.
    thread_usage: Mapped[list[Any] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)

    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")

    def __repr__(self) -> str:
        return (
            f"<AgentWorkActivity id={self.id} user_id={self.user_id} "
            f"usage_entry_id={self.usage_entry_id} level={self.level!r}>"
        )
