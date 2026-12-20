"""Durable state of the corpus-wide maintenance jobs: where a run stands, so a new one resumes there.

The embedding backfill, the full-text reindex and the full link graph rebuild
walk a whole table (or a project's share of it) in id order and commit each
batch on its own. Each batch also moves the job's cursor in this table, in the
same transaction, so a worker that dies, a deploy or a failed batch loses at
most the batch in flight: the next run of the same job and scope picks up
after the last committed one (``specivo.services.maintenance_jobs``).

One row per job and scope. ``scope`` names what the run covers:
``instance``, ``project:<id>`` or ``model:<id>``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base

JOB_RUNNING = "running"
JOB_DONE = "done"
JOB_FAILED = "failed"
JOB_STATES = (JOB_RUNNING, JOB_DONE, JOB_FAILED)


class MaintenanceJob(Base):
    """Progress and resume point of one maintenance job over one scope."""

    __tablename__ = "maintenance_jobs"
    __table_args__ = (CheckConstraint("state IN ('running', 'done', 'failed')", name="ck_maintenance_jobs_state"),)

    job: Mapped[str] = mapped_column(String(40), primary_key=True)
    scope: Mapped[str] = mapped_column(String(40), primary_key=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    # What the run was started with (``reembed``, ``force``, a language fingerprint):
    # a run asked with other parameters starts over instead of resuming.
    params: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    # Where the last committed batch ended, for example ``{"phase": "journal", "last_id": 1234}``.
    cursor: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    # Job-specific counters (rows skipped as unchanged, failures, per-table counts).
    stats: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    processed: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    # Rows the run expects to visit, taken once at its start; an estimate on large scopes.
    total: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    total_is_estimate: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # How many times a run of this pass was started: 1, plus one per resume.
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    task_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Who asked for the current run (fresh or resumed); None for a run the instance started itself.
    requested_by_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL", name="fk_maintenance_jobs_requested_by_id_users"),
        nullable=True,
    )
    # The choices the current run was asked with (``restart``, ``force``); ``params`` decides resuming, these do not.
    run_options: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_batch_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:
        return f"<MaintenanceJob {self.job} {self.scope} {self.state} {self.processed}/{self.total}>"
