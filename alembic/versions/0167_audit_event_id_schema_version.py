"""Give every security audit row a stable event id (UUIDv7) and a schema version.

Revision ID: 0167
Revises: 0165

- ``specivo_uuid7(timestamptz)``: a UUIDv7 for that instant, in SQL, because
  PostgreSQL only has ``uuidv7()`` from 18 on and an external server before 18
  is still supported. The
  application writes ``uuid.uuid7()`` itself; the column default covers any
  other insert.
- ``security_audit_logs.event_id``: added without a default, the default set
  afterwards (new rows only), the existing rows filled one partition at a time
  with the id of their own ``created_at`` (so the ids sort like the rows), then
  ``NOT NULL``. The fill updates every row: the upgrade runs in one
  transaction, so it needs free disk for a second copy of the whole audit log
  and its indexes, and the table stays locked until it commits (the upgrade
  note says so).
- ``security_audit_logs.schema_version``: ``smallint NOT NULL DEFAULT 1``, a
  constant default, so no rewrite either.

No index on ``event_id``: receivers remove duplicates by it, Specivo never
looks a row up by it, and this is the hottest write table. The export feed
reads ``(created_at, id)`` through ``ix_security_audit_created_at_id``.
"""

import sqlalchemy as sa

from alembic import op

revision = "0167"
down_revision = "0165"
branch_labels = None
depends_on = None

_TABLE = "security_audit_logs"

# The 48-bit Unix time in milliseconds, then version 7 and the RFC 4122 variant over random bits.
# gen_random_uuid() is version 4 (0100) with the variant already set: setting bits 52 and 53 makes
# the version nibble 0111.
_UUID7 = """
CREATE OR REPLACE FUNCTION specivo_uuid7(at timestamptz) RETURNS uuid
LANGUAGE sql VOLATILE PARALLEL SAFE AS $$
  SELECT encode(
    set_bit(
      set_bit(
        overlay(
          uuid_send(gen_random_uuid())
          PLACING substring(int8send(floor(extract(epoch FROM at) * 1000)::bigint) FROM 3)
          FROM 1 FOR 6
        ),
        52, 1
      ),
      53, 1
    ),
    'hex'
  )::uuid
$$
"""


def _partitions() -> list[str]:
    rows = op.get_bind().execute(
        sa.text(
            "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid"
            " WHERE i.inhparent = to_regclass(:parent) ORDER BY c.relname"
        ),
        {"parent": _TABLE},
    )
    return [str(name) for (name,) in rows]


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def upgrade() -> None:
    op.execute(_UUID7)
    op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN event_id uuid")
    op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN schema_version smallint NOT NULL DEFAULT 1")
    op.execute(f"ALTER TABLE {_TABLE} ALTER COLUMN event_id SET DEFAULT specivo_uuid7(clock_timestamp())")
    # The rows already there: each partition on its own, ids from the row's own time.
    for partition in _partitions():
        op.execute(
            f"UPDATE {_ident(partition)} SET event_id = specivo_uuid7(created_at) WHERE event_id IS NULL"  # noqa: S608
        )
    op.execute(f"ALTER TABLE {_TABLE} ALTER COLUMN event_id SET NOT NULL")


def downgrade() -> None:
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN schema_version")
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN event_id")
    op.execute("DROP FUNCTION IF EXISTS specivo_uuid7(timestamptz)")
