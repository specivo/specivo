"""The reporter API key columns become BIGINT, the type of ``api_keys.id``.

Create Date: 2026-12-03
Revision ID: 0109
Revises: 0108

``ai_usage_entries.reporter_api_key_id`` and
``agent_work_activities.reporter_api_key_id`` reference ``api_keys.id``
(``BIGINT``) but were created as ``INTEGER``. Their models said ``Integer`` too,
so autogenerate saw no drift. Both columns, and their models, are now
``BIGINT``; with ``0108`` this makes every reference to ``api_keys.id`` a
``BIGINT``.

The type change rewrites each table under an ``ACCESS EXCLUSIVE`` lock. Their
foreign keys and indexes are kept and rebuilt by PostgreSQL.

The downgrade turns both columns back into ``INTEGER``; it fails if a stored id
no longer fits, as the ``0108`` downgrade does.
"""

from __future__ import annotations

from alembic import op

revision = "0109"
down_revision = "0108"
branch_labels = None
depends_on = None

_COLUMNS = (("ai_usage_entries", "reporter_api_key_id"), ("agent_work_activities", "reporter_api_key_id"))


def upgrade() -> None:
    for table, column in _COLUMNS:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN {column} TYPE BIGINT")


def downgrade() -> None:
    for table, column in _COLUMNS:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN {column} TYPE INTEGER")
