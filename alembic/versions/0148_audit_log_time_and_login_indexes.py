"""Index the audit log by time and by the login an admin action names.

Create Date: 2026-12-17
Revision ID: 0148
Revises: 0147

Three partitioned indexes on ``security_audit_logs``, so every monthly
partition, the default one and those created later get them:

- ``ix_security_audit_created_at_id`` on ``(created_at DESC, id DESC)``: the
  admin audit log lists newest first. With only the BRIN index on
  ``created_at`` PostgreSQL read every row of the range and sorted it before
  keeping one page; the B-tree hands rows over in order and the read stops
  after the page. The BRIN index stays.
- ``ix_security_audit_target_login`` on ``lower(details ->> 'target_login')``,
  partial (``WHERE (details ->> 'target_login') IS NOT NULL``): the audit log
  finds the events of a login no user has any more through it, instead of
  reading the whole table.
- ``ix_security_audit_login_hint`` on ``lower(details ->> 'login_hint')``,
  partial (``WHERE event_type = 'login_failure'``): the other half of that
  lookup, the failed sign-ins that named the login.

The audit table takes a row on nearly every request, so the indexes are built
without blocking writes: each is created on the parent alone (``ON ONLY``,
invalid until complete), built on each partition with ``CREATE INDEX
CONCURRENTLY`` and attached; the parent index turns valid when the last
partition's is attached. Each concurrent build reads its partition twice and
waits for the transactions running at its start, so a long transaction holds
the upgrade up, not the other way round. The indexes took about 2 seconds
for 3 million audit rows on a test instance; budget a few seconds per million
on slow disks.

An upgrade interrupted half-way can be run again: an invalid index a
cancelled build left is dropped and built again, an index built but not
attached is attached, and partitions whose index is attached to the parent's
already are skipped.

A partition attached while the upgrade runs (the daily partition task) gets
its index from the parent at once, PostgreSQL builds or matches it during the
attach, and is skipped. A partition pending detach is skipped too: it is on
its way out. A month the retention job drops while the upgrade builds its
index aborts the upgrade; run it again.

Downgrade drops the three indexes (with their partitions' indexes).
"""

from __future__ import annotations

from sqlalchemy import text

from alembic import op

revision = "0148"
down_revision = "0147"
branch_labels = None
depends_on = None

_PARENT = "security_audit_logs"

#: Name of the parent index, suffix of the partitions' indexes, and the index body after ``ON <table>``.
_INDEXES: tuple[tuple[str, str, str], ...] = (
    ("ix_security_audit_created_at_id", "created_at_id_idx", "(created_at DESC, id DESC)"),
    (
        "ix_security_audit_target_login",
        "target_login_idx",
        "(lower(details ->> 'target_login')) WHERE (details ->> 'target_login') IS NOT NULL",
    ),
    (
        "ix_security_audit_login_hint",
        "login_hint_idx",
        "(lower(details ->> 'login_hint')) WHERE event_type = 'login_failure'",
    ),
)


def _ident(name: str) -> str:
    """*name* as a quoted SQL identifier."""
    return '"' + name.replace('"', '""') + '"'


def _partitions() -> list[str]:
    """The partitions of the audit table, the default one included, those pending detach left out."""
    rows = op.get_bind().execute(
        text(
            "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid"
            " WHERE i.inhparent = to_regclass(:parent) AND NOT i.inhdetachpending ORDER BY c.relname"
        ),
        {"parent": _PARENT},
    )
    return [str(name) for (name,) in rows]


def _index_state(name: str) -> str | None:
    """``valid``, ``invalid`` (a cancelled concurrent build) or ``None`` (no such index)."""
    valid = op.get_bind().scalar(
        text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(quote_ident(:name))"), {"name": name}
    )
    if valid is None:
        return None
    return "valid" if valid else "invalid"


def _covered(parent_index: str) -> set[str]:
    """The partitions with an index attached to *parent_index*, whatever its name (a re-run, a partition attached since)."""
    rows = op.get_bind().execute(
        text(
            "SELECT t.relname FROM pg_inherits i JOIN pg_index x ON x.indexrelid = i.inhrelid"
            " JOIN pg_class t ON t.oid = x.indrelid WHERE i.inhparent = to_regclass(quote_ident(:name))"
        ),
        {"name": parent_index},
    )
    return {str(name) for (name,) in rows}


def _build_on_partition(parent_index: str, partition: str, suffix: str, body: str) -> None:
    """Build the index of one partition concurrently and attach it to *parent_index*."""
    child = f"{partition}_{suffix}"[:63]
    if _index_state(child) == "invalid":
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_ident(child)}")
    op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_ident(child)} ON {_ident(partition)} {body}")
    op.execute(f"ALTER INDEX {_ident(parent_index)} ATTACH PARTITION {_ident(child)}")


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for parent_index, suffix, body in _INDEXES:
            op.execute(f"CREATE INDEX IF NOT EXISTS {_ident(parent_index)} ON ONLY {_ident(_PARENT)} {body}")
            covered = _covered(parent_index)
            for partition in [p for p in _partitions() if p not in covered]:
                _build_on_partition(parent_index, partition, suffix, body)


def downgrade() -> None:
    for parent_index, _suffix, _body in reversed(_INDEXES):
        op.execute(f"DROP INDEX IF EXISTS {_ident(parent_index)}")
