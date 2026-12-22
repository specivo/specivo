"""Index meeting recordings by content hash.

A new recording with the bytes of one whose probe crashed ffprobe is kept
download only from the start; the upload looks the hash up across the
instance. Built concurrently: the attachments table can be large.

Revision ID: 0177
Revises: 0176
"""

from sqlalchemy import text

from alembic import op

revision = "0177"
down_revision = "0176"
branch_labels = None
depends_on = None

_INDEX = "ix_attachments_meeting_content_hash"


def upgrade() -> None:
    with op.get_context().autocommit_block():
        valid = op.get_bind().scalar(
            text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"), {"name": _INDEX}
        )
        if valid is False:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX}")
        op.execute(
            f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX} ON attachments (content_hash) "
            "WHERE container_type = 'Meeting' AND content_hash IS NOT NULL"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX}")
