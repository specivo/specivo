"""Index the soft-reference columns of schema conv, so a core delete clears them without a full scan.

Create Date: 2026-12-18
Revision ID: 0158
Revises: 0157

Deleting a user, an API key, an agent session or an external participant
clears the ids ``conv`` keeps of it (``soft_references.forget_statements``):
``UPDATE ... SET col = NULL WHERE col IN (...)`` on the history, the excerpts
and the speakers. Without an index each of those scanned its whole table,
in the request that deletes. Each column gets a partial index (``WHERE col
IS NOT NULL``): most rows of the optional ones hold NULL.

Writes go on while the indexes build. A plain table gets ``CREATE INDEX
CONCURRENTLY``. A partitioned table (the history tables, partitioned by
kind, then by month) gets its index on the parent alone (``ON ONLY``,
invalid until complete), then the same on each partitioned child, down to
the leaves, which are built ``CONCURRENTLY`` and attached level by level;
a month attached later gets its index from the parent. A run stopped half
way is picked up again: an invalid leaf index is dropped and built anew, an
index already attached is skipped.

The downgrade drops them: ``CONCURRENTLY`` for a plain table; for a
partitioned one an instant ``ACCESS EXCLUSIVE`` that waits at most
``lock_timeout``.
"""

from __future__ import annotations

from sqlalchemy import text

from alembic import op

revision = "0158"
down_revision = "0157"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT = "10s"

#: ``(table in conv, column)``: the columns of ``specivo.conversations.services.soft_references``.
_COLUMNS: tuple[tuple[str, str], ...] = (
    ("conversations", "author_id"),
    ("conversation_members", "added_by_id"),
    ("speakers", "mapped_by_id"),
    ("speakers", "mapped_on_behalf_of_id"),
    ("speakers", "mapped_via_api_key_id"),
    ("passage_revisions", "user_id"),
    ("passage_revisions", "on_behalf_of_id"),
    ("passage_revisions", "api_key_id"),
    ("passage_revisions", "agent_session_id"),
    ("passage_redactions", "purged_by_id"),
    ("excerpts", "created_by_id"),
    ("excerpts", "created_on_behalf_of_id"),
    ("excerpts", "created_via_api_key_id"),
    ("excerpts", "created_agent_session_id"),
)


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _qualified(name: str) -> str:
    return f"conv.{_ident(name)}"


def _scalar(sql: str, **params: object) -> object:
    return op.get_bind().scalar(text(sql), params)


def _relkind(table: str) -> str | None:
    return _scalar(  # type: ignore[return-value]
        "SELECT relkind::text FROM pg_class WHERE oid = to_regclass(:t)", t=f"conv.{table}"
    )


def _children(table: str) -> list[str]:
    rows = op.get_bind().execute(
        text(
            "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid"
            " WHERE i.inhparent = to_regclass(:t) ORDER BY c.relname"
        ),
        {"t": f"conv.{table}"},
    )
    return [str(name) for (name,) in rows]


def _attached(index: str) -> set[str]:
    """The tables whose index is attached to the partitioned *index*."""
    rows = op.get_bind().execute(
        text(
            "SELECT t.relname FROM pg_inherits i JOIN pg_index x ON x.indexrelid = i.inhrelid"
            " JOIN pg_class t ON t.oid = x.indrelid WHERE i.inhparent = to_regclass(:i)"
        ),
        {"i": f"conv.{index}"},
    )
    return {str(name) for (name,) in rows}


def _child_index(table: str, column: str) -> str:
    return f"ix_{table}_{column}"[:63]


def _build(table: str, column: str, index: str) -> None:
    """*index* on ``conv.table (column) WHERE column IS NOT NULL``, at every level below a partitioned table."""
    body = f"({_ident(column)}) WHERE {_ident(column)} IS NOT NULL"
    if _relkind(table) != "p":
        if _scalar("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:i)", i=f"conv.{index}") is False:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_qualified(index)}")
        op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_ident(index)} ON {_qualified(table)} {body}")
        return
    op.execute(f"CREATE INDEX IF NOT EXISTS {_ident(index)} ON ONLY {_qualified(table)} {body}")
    done = _attached(index)
    for child in _children(table):
        if child in done:
            continue
        child_index = _child_index(child, column)
        _build(child, column, child_index)
        op.execute(f"ALTER INDEX {_qualified(index)} ATTACH PARTITION {_qualified(child_index)}")


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for table, column in _COLUMNS:
            _build(table, column, f"ix_{table}_{column}")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for table, column in _COLUMNS:
            index = _qualified(f"ix_{table}_{column}")
            if _relkind(table) == "p":
                op.execute(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
                try:
                    op.execute(f"DROP INDEX IF EXISTS {index}")
                finally:
                    op.execute("RESET lock_timeout")
            else:
                op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {index}")
