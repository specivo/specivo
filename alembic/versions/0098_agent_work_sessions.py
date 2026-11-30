"""Agent sessions read model: issue marks, sessions per thread, their connections and issue links.

Create Date: 2026-11-28
Revision ID: 0098
Revises: 0097

New tables:

- ``agent_session_marks`` (source, written live): one row per connection
  window and issue it marked; primary key ``(agent_session_id, issue_id)``,
  both ``ON DELETE CASCADE``; index on ``issue_id``.
- ``agent_work_sessions`` (read model): one row per thread of a client
  session, or per unmatched window ("connection only", ``origin_session_id``).
  Unique on ``(user_id, external_session_id, COALESCE(thread, ''))`` where
  the session id is set and on ``origin_session_id`` where set; exactly one of
  the two identities; ``root_id`` (self, ``ON DELETE CASCADE``, deferrable)
  and ``parent_id`` (self, ``SET NULL``); indexes for paging roots by
  ``tree_last_activity_at`` and loading a tree.
- ``agent_work_session_connections`` (read model): ``(work_session_id,
  agent_session_id)`` with ``match`` in ``declared`` / ``marks`` / ``origin``.
- ``agent_work_session_issues`` (read model): the session to issue links,
  unique on ``(work_session_id, project_id, COALESCE(issue_id, 0))``, with
  ``role`` ``worked`` exactly when one of ``via_usage`` / ``via_activity`` /
  ``via_mark`` is set.

New indexes on source tables, built ``CONCURRENTLY`` outside the migration's
transaction (both tables can be large): ``ix_ai_usage_entries_user_session
(user_id, external_session_id) WHERE external_session_id IS NOT NULL`` and
``ix_agent_work_activities_user_session (user_id, external_session_id,
thread)``. An invalid index left by an interrupted build is dropped and built
again.

Nothing existing is rewritten: the read model is filled by the live writes
from now on and by the backfill. The downgrade drops the indexes and tables.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import context, op

revision = "0098"
down_revision = "0097"
branch_labels = None
depends_on = None

_SOURCE_INDEXES = (
    (
        "ix_ai_usage_entries_user_session",
        "ai_usage_entries (user_id, external_session_id) WHERE external_session_id IS NOT NULL",
    ),
    ("ix_agent_work_activities_user_session", "agent_work_activities (user_id, external_session_id, thread)"),
)


def _index_is_invalid(name: str) -> bool:
    if context.is_offline_mode():
        return False
    return bool(
        op.get_bind().scalar(
            sa.text("SELECT NOT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"), {"name": name}
        )
    )


def _create_tables() -> None:
    op.create_table(
        "agent_session_marks",
        sa.Column(
            "agent_session_id", sa.Integer(), sa.ForeignKey("agent_sessions.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("issue_id", sa.Integer(), sa.ForeignKey("issues.id", ondelete="CASCADE"), nullable=False),
        sa.Column("first_marked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_marked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("mark_count", sa.Integer(), nullable=False, server_default="1"),
        sa.PrimaryKeyConstraint("agent_session_id", "issue_id", name="pk_agent_session_marks"),
        sa.CheckConstraint("mark_count >= 1", name="ck_agent_session_marks_count"),
        sa.CheckConstraint("last_marked_at >= first_marked_at", name="ck_agent_session_marks_order"),
    )
    op.create_index("ix_agent_session_marks_issue_id", "agent_session_marks", ["issue_id"])

    op.create_table(
        "agent_work_sessions",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("external_session_id", sa.String(200), nullable=True),
        sa.Column("thread", sa.String(64), nullable=True),
        sa.Column("thread_kind", sa.String(10), nullable=False, server_default="main"),
        sa.Column(
            "origin_session_id", sa.Integer(), sa.ForeignKey("agent_sessions.id", ondelete="CASCADE"), nullable=True
        ),
        sa.Column(
            "parent_id", sa.BigInteger(), sa.ForeignKey("agent_work_sessions.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("root_id", sa.BigInteger(), nullable=False),
        sa.Column("tool_slug", sa.String(50), nullable=True),
        sa.Column("client_name", sa.String(100), nullable=True),
        sa.Column("client_version", sa.String(50), nullable=True),
        sa.Column("agent_type", sa.String(100), nullable=True),
        sa.Column("identity", sa.String(10), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_activity_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("tree_last_activity_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("step_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("steps_basis", sa.String(12), nullable=False, server_default="none"),
        sa.Column("child_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("projection_version", sa.SmallInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(
            ["root_id"],
            ["agent_work_sessions.id"],
            ondelete="CASCADE",
            deferrable=True,
            initially="IMMEDIATE",
            name="fk_agent_work_sessions_root_id",
        ),
        sa.CheckConstraint("thread_kind IN ('main', 'subagent')", name="ck_agent_work_sessions_thread_kind"),
        sa.CheckConstraint(
            "identity IN ('reporter', 'declared', 'connection')", name="ck_agent_work_sessions_identity"
        ),
        sa.CheckConstraint(
            "steps_basis IN ('none', 'connection', 'thread_time')", name="ck_agent_work_sessions_steps_basis"
        ),
        sa.CheckConstraint(
            "(external_session_id IS NULL) <> (origin_session_id IS NULL)", name="ck_agent_work_sessions_one_identity"
        ),
        sa.CheckConstraint(
            "(identity = 'connection') = (origin_session_id IS NOT NULL)", name="ck_agent_work_sessions_connection"
        ),
        sa.CheckConstraint(
            "thread IS NULL OR external_session_id IS NOT NULL", name="ck_agent_work_sessions_thread_needs_session"
        ),
        sa.CheckConstraint("thread_kind = 'main' OR thread IS NOT NULL", name="ck_agent_work_sessions_subagent_thread"),
        sa.CheckConstraint("step_count >= 0 AND child_count >= 0", name="ck_agent_work_sessions_counts"),
    )
    op.create_index(
        "uq_agent_work_sessions_identity",
        "agent_work_sessions",
        ["user_id", "external_session_id", sa.text("COALESCE(thread, '')")],
        unique=True,
        postgresql_where=sa.text("external_session_id IS NOT NULL"),
    )
    op.create_index(
        "uq_agent_work_sessions_origin",
        "agent_work_sessions",
        ["origin_session_id"],
        unique=True,
        postgresql_where=sa.text("origin_session_id IS NOT NULL"),
    )
    op.create_index(
        "ix_agent_work_sessions_root",
        "agent_work_sessions",
        ["root_id", "thread_kind", sa.text("last_activity_at DESC")],
    )
    op.create_index(
        "ix_agent_work_sessions_roots_recent",
        "agent_work_sessions",
        [sa.text("tree_last_activity_at DESC"), sa.text("id DESC")],
        postgresql_where=sa.text("id = root_id"),
    )
    op.create_index("ix_agent_work_sessions_parent", "agent_work_sessions", ["parent_id"])
    op.create_index(
        "ix_agent_work_sessions_user_recent", "agent_work_sessions", ["user_id", sa.text("last_activity_at DESC")]
    )

    op.create_table(
        "agent_work_session_connections",
        sa.Column(
            "work_session_id",
            sa.BigInteger(),
            sa.ForeignKey("agent_work_sessions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "agent_session_id", sa.Integer(), sa.ForeignKey("agent_sessions.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("match", sa.String(10), nullable=False),
        sa.Column("evidence", sa.SmallInteger(), nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("work_session_id", "agent_session_id", name="pk_agent_work_session_connections"),
        sa.CheckConstraint("match IN ('declared', 'marks', 'origin')", name="ck_agent_work_session_connections_match"),
        sa.CheckConstraint("evidence >= 0", name="ck_agent_work_session_connections_evidence"),
    )
    op.create_index(
        "ix_agent_work_session_connections_agent_session_id", "agent_work_session_connections", ["agent_session_id"]
    )

    op.create_table(
        "agent_work_session_issues",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "work_session_id",
            sa.BigInteger(),
            sa.ForeignKey("agent_work_sessions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("root_id", sa.BigInteger(), nullable=False),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("issue_id", sa.Integer(), sa.ForeignKey("issues.id", ondelete="CASCADE"), nullable=True),
        sa.Column("role", sa.String(8), nullable=False),
        sa.Column("via_usage", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("via_activity", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("via_mark", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("step_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("first_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("role IN ('worked', 'touched')", name="ck_agent_work_session_issues_role"),
        sa.CheckConstraint(
            "(role = 'worked') = (via_usage OR via_activity OR via_mark)", name="ck_agent_work_session_issues_worked"
        ),
        sa.CheckConstraint("step_count >= 0", name="ck_agent_work_session_issues_step_count"),
        sa.CheckConstraint("last_at >= first_at", name="ck_agent_work_session_issues_order"),
    )
    op.create_index(
        "uq_agent_work_session_issues_link",
        "agent_work_session_issues",
        ["work_session_id", "project_id", sa.text("COALESCE(issue_id, 0)")],
        unique=True,
    )
    op.create_index("ix_awsi_project_root", "agent_work_session_issues", ["project_id", "root_id"])
    op.create_index("ix_awsi_issue", "agent_work_session_issues", ["issue_id", "role", "root_id"])


def upgrade() -> None:
    _create_tables()
    with op.get_context().autocommit_block():
        for name, target in _SOURCE_INDEXES:
            if _index_is_invalid(name):
                op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
            op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {target}")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for name, _target in _SOURCE_INDEXES:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
    op.drop_table("agent_work_session_issues")
    op.drop_table("agent_work_session_connections")
    op.drop_table("agent_work_sessions")
    op.drop_table("agent_session_marks")
