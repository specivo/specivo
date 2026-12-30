"""Indexes for the thread and the requester of client requests.

Create Date: 2026-12-28
Revision ID: 0261
Revises: 0254

Both are foreign keys with ON DELETE SET NULL: without an index, deleting a
speaker or a thread reads all of ``conv.requests``.
"""

from __future__ import annotations

from alembic import op

revision = "0261"
down_revision = "0254"
branch_labels = None
depends_on = None

_COLUMNS = ("thread_id", "requester_speaker_id")


def upgrade() -> None:
    for column in _COLUMNS:
        op.execute(f"CREATE INDEX ix_requests_{column} ON conv.requests ({column}) WHERE {column} IS NOT NULL")


def downgrade() -> None:
    for column in _COLUMNS:
        op.execute(f"DROP INDEX conv.ix_requests_{column}")
