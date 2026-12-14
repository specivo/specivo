"""Resumable maintenance jobs: their progress table, and the digests a link rebuild skips by.

Create Date: 2026-12-14
Revision ID: 0144
Revises: 0143

``maintenance_jobs`` holds one row per job and scope (the embedding backfill
of a model, the full-text reindex and the full link graph rebuild of the
instance or a project): its state, its cursor (where the last committed batch
ended), rows done out of the expected total, and when it started and last
moved. Those jobs now commit batch by batch and resume from the cursor.

``link_source_digests`` holds, per link source (issue, comment, wiki page), a
digest of the text its links were last built from. A full link rebuild skips
the sources whose digest is unchanged.

Both tables start empty: the first full link rebuild after the upgrade
rebuilds every source and fills the digests; later ones skip what did not
change. Downgrade drops both tables, losing only progress records and
digests.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0144"
down_revision = "0143"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "maintenance_jobs",
        sa.Column("job", sa.String(40), primary_key=True),
        sa.Column("scope", sa.String(40), primary_key=True),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("params", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("cursor", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("stats", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("processed", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("total", sa.BigInteger(), nullable=True),
        sa.Column("total_is_estimate", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("task_id", sa.String(64), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_batch_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("state IN ('running', 'done', 'failed')", name="ck_maintenance_jobs_state"),
    )
    op.create_table(
        "link_source_digests",
        sa.Column("source_type", sa.String(16), primary_key=True),
        sa.Column("source_id", sa.Integer(), primary_key=True),
        sa.Column("digest", sa.LargeBinary(16), nullable=False),
        sa.Column("has_dropped_candidates", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("built_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table("link_source_digests")
    op.drop_table("maintenance_jobs")
