"""Embedding model lifecycle: states, file fingerprint, and the drop job's new name.

Revision ID: 0170
Revises: 0167

- ``embedding_models.state`` (``building``, ``active``, ``retired``),
  ``fingerprint`` (hex SHA-256 of the model's files), ``activated_at`` and
  ``retired_at``. At most one row is building; the default row
  must be active.
- Existing rows: the default becomes ``active`` (activated when it was
  registered); every other row becomes ``retired`` with no ``retired_at``, so
  the grace-period drop never removes it on its own (an administrator drops
  it). Those rows were never written with new content, so they are not made
  ``active``. Fingerprints are computed by the embeddings worker at its first
  start (the files are not readable from a migration).
- ``project_embedding_configs`` is dropped: nothing read it.
- Maintenance job rows ``embedding_model_retire`` are renamed
  ``embedding_model_drop`` (removing a model is now called a drop; "retired"
  is the state of a replaced model). Backfill rows lose their ``reembed``
  parameter when it was false, so an interrupted backfill still resumes
  (re-embedding in place is gone).

Downgrade drops the columns and recreates ``project_embedding_configs``
empty; the vectors of a ``building`` model stay in its partition.
"""

import sqlalchemy as sa

from alembic import op

revision = "0170"
down_revision = "0167"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "embedding_models",
        sa.Column("state", sa.String(16), nullable=False, server_default="active"),
    )
    op.add_column("embedding_models", sa.Column("fingerprint", sa.String(64), nullable=True))
    op.add_column("embedding_models", sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("embedding_models", sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True))
    op.execute("UPDATE embedding_models SET state = 'active', activated_at = created_at WHERE is_default")
    op.execute("UPDATE embedding_models SET state = 'retired' WHERE NOT is_default")
    op.create_check_constraint(
        "ck_embedding_models_state", "embedding_models", "state IN ('building', 'active', 'retired')"
    )
    op.create_check_constraint(
        "ck_embedding_models_default_is_active", "embedding_models", "NOT is_default OR state = 'active'"
    )
    op.create_index(
        "uq_embedding_models_single_building",
        "embedding_models",
        ["state"],
        unique=True,
        postgresql_where=sa.text("state = 'building'"),
    )

    op.drop_table("project_embedding_configs")

    op.execute("UPDATE maintenance_jobs SET job = 'embedding_model_drop' WHERE job = 'embedding_model_retire'")
    op.execute(
        "UPDATE maintenance_jobs SET params = params - 'reembed'"
        " WHERE job = 'embedding_backfill' AND params->>'reembed' = 'false'"
    )


def downgrade() -> None:
    op.execute(
        "UPDATE maintenance_jobs SET params = params || '{\"reembed\": false}'::jsonb"
        " WHERE job = 'embedding_backfill' AND NOT params ? 'reembed'"
    )
    op.execute("UPDATE maintenance_jobs SET job = 'embedding_model_retire' WHERE job = 'embedding_model_drop'")

    op.create_table(
        "project_embedding_configs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("model_id", sa.Integer(), sa.ForeignKey("embedding_models.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("project_id", "model_id", name="uq_project_embedding_config"),
    )

    op.drop_index("uq_embedding_models_single_building", table_name="embedding_models")
    op.drop_constraint("ck_embedding_models_default_is_active", "embedding_models", type_="check")
    op.drop_constraint("ck_embedding_models_state", "embedding_models", type_="check")
    op.drop_column("embedding_models", "retired_at")
    op.drop_column("embedding_models", "activated_at")
    op.drop_column("embedding_models", "fingerprint")
    op.drop_column("embedding_models", "state")
