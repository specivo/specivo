"""Index the credential audit trail by time for its retention.

Create Date: 2026-12-18
Revision ID: 0155
Revises: 0154

``ix_credential_audit_logs_created_at``, built ``CONCURRENTLY``: the new daily
purge past ``CREDENTIAL_AUDIT_RETENTION_MONTHS`` (default 24) reads the oldest
rows through it, batch after batch. The first purge after the upgrade deletes
every row older than the retention (in batches, in the background).

An upgrade interrupted half-way can be run again: an invalid index a
cancelled build left is dropped and built again. Downgrade drops the index.
"""

from __future__ import annotations

from sqlalchemy import text

from alembic import op

revision = "0155"
down_revision = "0154"
branch_labels = None
depends_on = None

_CREDENTIAL_INDEX = "ix_credential_audit_logs_created_at"


def _index_valid(name: str) -> bool | None:
    """True or False (a cancelled concurrent build), ``None`` when there is no such index."""
    valid = op.get_bind().scalar(
        text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(quote_ident(:name))"), {"name": name}
    )
    return None if valid is None else bool(valid)


def _create_credential_index() -> None:
    if _index_valid(_CREDENTIAL_INDEX) is False:
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_CREDENTIAL_INDEX}")
    op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_CREDENTIAL_INDEX} ON credential_audit_logs (created_at)")


def upgrade() -> None:
    with op.get_context().autocommit_block():
        _create_credential_index()


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_CREDENTIAL_INDEX}")
