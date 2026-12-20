"""SecurityAuditLog model — immutable append-only audit trail for security events."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, DateTime, FetchedValue, Index, Integer, SmallInteger, String, Uuid, func, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base


class SecurityAuditLog(Base):
    """Immutable audit trail for security-relevant events.

    Events include: access_granted, access_denied, search_query,
    resource_access, auth_failure, permission_change.

    Partitioned by RANGE on created_at (monthly) for efficient pruning.
    """

    __tablename__ = "security_audit_logs"

    __table_args__ = (
        # The fewest indexes the read paths need: this is the hottest write
        # table. Event type and user are led by the composites below.
        # No BRIN on created_at (dropped by 0156): a read of a stretch of time
        # with no other filter (the audit throttle sweep, the admin list
        # filtered by date) uses the time B-tree below, or a skip scan of a
        # composite ending in created_at on PostgreSQL 18 and newer.
        # The admin list's order (newest first, id breaking ties): a page is read
        # from the index and the read stops after it, instead of sorting the range.
        Index("ix_security_audit_created_at_id", text("created_at DESC"), text("id DESC")),
        # The rows that name a login as an admin action's target (a former login's
        # events); partial, as most rows carry no target login. Same expression as
        # ``_target_login_clause``, which writes the key into the SQL so generic plans match too.
        Index(
            "ix_security_audit_target_login",
            text("lower(details ->> 'target_login')"),
            postgresql_where=text("(details ->> 'target_login') IS NOT NULL"),
        ),
        # The failed sign-ins that named a login (the other half of that lookup).
        Index(
            "ix_security_audit_login_hint",
            text("lower(details ->> 'login_hint')"),
            postgresql_where=text("event_type = 'login_failure'"),
        ),
        Index("ix_security_audit_project_id", "project_id"),
        Index("ix_security_audit_resource", "resource_type", "resource_id"),
        # Composite indexes for admin listing: WHERE event_type = X ORDER BY created_at DESC
        Index("ix_security_audit_event_type_created", "event_type", "created_at"),
        Index("ix_security_audit_user_id_created", "user_id", "created_at"),
        # The tool calls of one agent session, in order (session detail page).
        Index("ix_security_audit_agent_session_created", "agent_session_id", "created_at"),
        # The audit throttle sweep's claim lookup (rows naming ``details.throttle_claim``): partial, as
        # few rows carry one, so it costs next to nothing on the other writes.
        Index(
            "ix_security_audit_throttle_claim",
            text("(details ->> 'throttle_claim')"),
            postgresql_where=text("details ? 'throttle_claim'"),
        ),
        # The rows still without ``issue_ids``, for its backfill (migration 0155): empty once it is done.
        Index("ix_security_audit_issue_ids_missing", "id", postgresql_where=text("issue_ids IS NULL")),
        {"postgresql_partition_by": "RANGE (created_at)"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # The event's stable id across systems (a UUIDv7, made when the event is recorded): what an export
    # receiver removes duplicates by. ``id`` stays internal. The server default (migration 0167) covers
    # inserts that do not go through the ORM.
    event_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, nullable=False, default=uuid.uuid7, server_default=text("specivo_uuid7(clock_timestamp())")
    )
    # The version of this event type's ``details`` shape (``security_audit_service.EVENT_SCHEMA_VERSIONS``).
    schema_version: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1, server_default=text("1"))
    event_type: Mapped[str] = mapped_column(String(50), nullable=False)
    user_id: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )
    resource_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    resource_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    project_id: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )
    permission: Mapped[str | None] = mapped_column(String(50), nullable=True)
    # The agent session of an MCP tool call. Not a foreign key: audit rows outlive sessions.
    agent_session_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    details: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    # The issues the details and the resource name, derived by the ``trg_security_audit_issue_ids``
    # trigger on insert (whatever is written is replaced; ``specivo.services.audit_issue_refs`` has the
    # rule). NULL only on rows written before migration 0155 that its backfill job has not reached yet.
    issue_ids: Mapped[list[int] | None] = mapped_column(ARRAY(Integer), nullable=True, server_default=FetchedValue())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
