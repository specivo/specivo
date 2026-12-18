"""Drop the audit log's BRIN index on created_at: PostgreSQL 18 is now the minimum.

Create Date: 2026-12-18
Revision ID: 0156
Revises: 0155

``idx_security_audit_created_at_brin`` served the reads of a stretch of the
audit log with no other filter (the audit throttle sweep, the admin list
filtered only by date) on PostgreSQL before 18, which cannot skip-scan a
composite index. Specivo now needs PostgreSQL 18
(``specivo.core.postgres_support.MIN_SUPPORTED_PG_MAJOR``), where those reads
use the time B-tree ``ix_security_audit_created_at_id`` or a skip scan of a
composite ending in ``created_at``; every audit insert stops paying for the
BRIN.

The index is partitioned, and PostgreSQL cannot drop a partitioned index
concurrently. ``DROP INDEX`` is a catalog change: it takes ``ACCESS
EXCLUSIVE`` on the audit table and its partitions for an instant, and waits
at most ``lock_timeout`` (10 s) for it, so audit writes never queue behind
it for longer. It fails with a clear message instead.

Downgrade builds the BRIN again like 0155 builds its partial index: on the
parent alone (``ON ONLY``, invalid until complete), ``CREATE INDEX
CONCURRENTLY`` on each partition, attached; writes go on meanwhile.
"""

from __future__ import annotations

from sqlalchemy import text

from alembic import op

revision = "0156"
down_revision = "0155"
branch_labels = None
depends_on = None

_PARENT = "security_audit_logs"
_INDEX = "idx_security_audit_created_at_brin"
_BODY = "USING brin (created_at)"
_SUFFIX = "created_at_brin_idx"
#: How long the drop waits for the audit table's lock before it gives up.
_LOCK_TIMEOUT = "10s"


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def upgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'")
    try:
        op.execute(f"DROP INDEX IF EXISTS {_INDEX}")
    except Exception as exc:
        if "lock timeout" not in str(exc):
            raise
        raise RuntimeError(
            f"{_PARENT} stayed locked for {_LOCK_TIMEOUT} (a long transaction or a running audit export holds it). "
            "Stop the api and worker containers, or wait for it to end, then run the migration again."
        ) from exc


def _partitions() -> list[str]:
    rows = op.get_bind().execute(
        text(
            "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid"
            " WHERE i.inhparent = to_regclass(:parent) AND c.relkind = 'r' ORDER BY c.relname"
        ),
        {"parent": _PARENT},
    )
    return [str(name) for (name,) in rows]


def _covered() -> set[str]:
    """The partitions that already have an index attached to the parent index."""
    rows = op.get_bind().execute(
        text(
            "SELECT t.relname FROM pg_inherits i JOIN pg_index x ON x.indexrelid = i.inhrelid"
            " JOIN pg_class t ON t.oid = x.indrelid WHERE i.inhparent = to_regclass(:name)"
        ),
        {"name": _INDEX},
    )
    return {str(name) for (name,) in rows}


def _index_valid(name: str) -> bool | None:
    return op.get_bind().scalar(
        text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"), {"name": name}
    )


def downgrade() -> None:
    op.execute(f"CREATE INDEX IF NOT EXISTS {_INDEX} ON ONLY {_PARENT} {_BODY}")
    with op.get_context().autocommit_block():
        covered = _covered()
        for partition in [p for p in _partitions() if p not in covered]:
            child = f"{partition}_{_SUFFIX}"[:63]
            if _index_valid(child) is False:
                op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_ident(child)}")
            op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_ident(child)} ON {_ident(partition)} {_BODY}")
            op.execute(f"ALTER INDEX {_INDEX} ATTACH PARTITION {_ident(child)}")
