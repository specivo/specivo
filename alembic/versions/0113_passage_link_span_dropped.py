"""Passage links record when a transcript edit dropped their span.

Create Date: 2026-12-03
Revision ID: 0113
Revises: 0112

Adds ``passage_links.span_dropped_at`` (nullable): set when an edit of a
passage's text changed the words a link's span quoted, or a split left the
span empty, so the link fell back to the whole passage (``specivo.services.passage_link_hooks``). Existing rows
keep NULL; nothing needs to be run after the upgrade.

Downgrade: drops the column; the links keep their current spans.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0113"
down_revision = "0112"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("passage_links", sa.Column("span_dropped_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("passage_links", "span_dropped_at")
