"""Store the own-wiki reading of a [[KEY:Page]] link beside its cross-project one.

Create Date: 2026-12-05
Revision ID: 0125
Revises: 0124

Adds ``entity_links.prefix_project_id`` (nullable, ``ON DELETE SET NULL``,
partial index). ``[[KEY:Page]]`` renders as a link into ``KEY``'s wiki for a
reader who may read it, and as the title ``KEY:Page`` of the text's own wiki
for anyone else, exactly as when no project has the key. The link graph now
stores both readings: the own-wiki row carries the project ``KEY`` names and
is shown only to readers who may not read that project's wiki, so the graph
gives every reader the answer the page gives them.

The rows are derived from the text, so the upgrade fills nothing in: it marks
every project as never fully indexed (``links_rebuilt_at`` NULL), and the
hourly link graph backfill rebuilds each one.

Downgrade: the rows that carry a project are deleted (the old code never
stores them), then the index and the column are dropped.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0125"
down_revision = "0124"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "entity_links",
        sa.Column(
            "prefix_project_id",
            sa.Integer(),
            sa.ForeignKey("projects.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_entity_links_prefix_project_id",
        "entity_links",
        ["prefix_project_id"],
        postgresql_where=sa.text("prefix_project_id IS NOT NULL"),
    )
    op.execute("UPDATE projects SET links_rebuilt_at = NULL")


def downgrade() -> None:
    op.execute("DELETE FROM entity_links WHERE prefix_project_id IS NOT NULL")
    op.drop_index("ix_entity_links_prefix_project_id", table_name="entity_links")
    op.drop_column("entity_links", "prefix_project_id")
