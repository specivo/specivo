"""Partition raw AI usage by UTC usage date.

Revision ID: 0168
Revises: 0167

Both directions rewrite the table under an exclusive lock. Keep room for
the old and new copies, their indexes, and the WAL. Copy before installing
the rollup triggers so existing daily totals and pending deltas stay intact.

The partitioned primary key includes the day. A narrow table preserves the
existing global entry IDs and reporter keys, and is the foreign-key target
for reimbursement snapshots and the agent-work activity read model.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from alembic import op

revision = "0168"
down_revision = "0167"
branch_labels = None
depends_on = None

_TABLE = "public.ai_usage_entries"
_OLD = "public.ai_usage_entries_before_partition"
_KEYS = "public.ai_usage_entry_keys"
_PK = "ai_usage_entries_pkey"
_DEDUP = "uq_ai_usage_entries_user_key"
_KEY_TRIGGER = "ai_usage_entry_keys_"
_KEY_FUNCTION = "public.sync_ai_usage_entry_keys"

_TRANSITIONS = (
    ("insert", "NEW TABLE AS new_rows"),
    ("update", "OLD TABLE AS old_rows NEW TABLE AS new_rows"),
    ("delete", "OLD TABLE AS old_rows"),
    ("truncate", ""),
)


def _month_after(day: date, months: int = 1) -> date:
    index = day.year * 12 + day.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def _months() -> list[date]:
    today = datetime.now(UTC).date()
    months = {_month_after(today, n) for n in range(4)}
    months.update(
        op.get_bind().scalars(
            text(
                f"SELECT DISTINCT date_trunc('month', usage_date)::date FROM {_OLD}"  # noqa: S608
                " WHERE usage_date BETWEEN DATE '0001-01-01' AND DATE '9999-11-30'"
            )
        )
    )
    return sorted(months)


def _create_partitions() -> None:
    for month in _months():
        name = f"public.ai_usage_entries_{month.year:04d}_{month.month:02d}"
        op.execute(
            f"CREATE TABLE {name} PARTITION OF {_TABLE} FOR VALUES FROM ('{month}') TO ('{_month_after(month)}')"
        )
    op.execute(f"CREATE TABLE public.ai_usage_entries_default PARTITION OF {_TABLE} DEFAULT")


def _schema(sql: str) -> list[Any]:
    return list(op.get_bind().execute(text(sql), {"table": _TABLE}))


def _capture_schema() -> tuple[list[Any], list[Any], list[Any]]:
    """Definitions named against the canonical table before it is renamed."""
    fks = _schema(
        "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint"
        " WHERE conrelid = to_regclass(:table) AND contype = 'f' ORDER BY conname"
    )
    indexes = _schema(
        "SELECT c.relname, pg_get_indexdef(i.indexrelid) FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid"
        " WHERE i.indrelid = to_regclass(:table) AND NOT i.indisprimary ORDER BY c.relname"
    )
    triggers = _schema(
        "SELECT tgname, pg_get_triggerdef(oid) FROM pg_trigger"
        " WHERE tgrelid = to_regclass(:table) AND NOT tgisinternal ORDER BY tgname"
    )
    return fks, indexes, triggers


def _copy_rows() -> None:
    conn = op.get_bind()
    columns = conn.scalars(
        text(
            "SELECT attname FROM pg_attribute WHERE attrelid = to_regclass(:table)"
            " AND attnum > 0 AND NOT attisdropped AND attgenerated = '' ORDER BY attnum"
        ),
        {"table": _OLD},
    )
    names = ", ".join(conn.dialect.identifier_preparer.quote(column) for column in columns)
    op.execute(f"INSERT INTO {_TABLE} ({names}) SELECT {names} FROM {_OLD}")  # noqa: S608


@dataclass(frozen=True)
class _ForeignKey:
    table: str
    name: str
    definition: str


def _lock(table: str) -> None:
    try:
        op.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == "55P03":
            raise RuntimeError(f"another session holds a lock on {table}; retry when idle") from exc
        raise


def _dependent_keys(source: str, target: str) -> list[_ForeignKey]:
    conn = op.get_bind()
    rows = conn.execute(
        text(
            "SELECT format('%I.%I', ns.nspname, rel.relname), quote_ident(fk.conname),"
            " pg_get_constraintdef(fk.oid), fk.confrelid::regclass::text"
            " FROM pg_constraint fk JOIN pg_class rel ON rel.oid = fk.conrelid"
            " JOIN pg_namespace ns ON ns.oid = rel.relnamespace"
            " WHERE fk.confrelid = CAST(:source AS regclass) AND fk.contype = 'f' AND fk.conparentid = 0"
            " ORDER BY ns.nspname, rel.relname, fk.conname"
        ),
        {"source": source},
    )
    return [
        _ForeignKey(
            table,
            name,
            definition.replace(f" REFERENCES {referenced}(", f" REFERENCES {target}(", 1).removesuffix(" NOT VALID"),
        )
        for table, name, definition, referenced in rows
    ]


def _repoint_dependents(keys: list[_ForeignKey]) -> None:
    for key in keys:
        op.execute(f"ALTER TABLE {key.table} DROP CONSTRAINT {key.name}")
        op.execute(f"ALTER TABLE {key.table} ADD CONSTRAINT {key.name} {key.definition} NOT VALID")


def _create_keys() -> None:
    op.execute(
        f"""CREATE TABLE {_KEYS} (
            id bigint PRIMARY KEY,
            user_id integer NOT NULL,
            idempotency_key varchar(128),
            CONSTRAINT uq_ai_usage_entry_keys_user_key UNIQUE (user_id, idempotency_key)
        )"""
    )
    op.execute(
        f"INSERT INTO {_KEYS} (id, user_id, idempotency_key) SELECT id, user_id, idempotency_key FROM {_OLD}"  # noqa: S608
    )


def _install_key_triggers() -> None:
    # Parent statement triggers also see an UPDATE moving a row to a different
    # month as one update. Moving a row out of the default via ATTACH leaves
    # the global key alone: the partition manager moves it between child tables.
    op.execute(
        f"""CREATE FUNCTION {_KEY_FUNCTION}() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
        BEGIN
            CASE TG_OP
                WHEN 'INSERT' THEN
                    INSERT INTO {_KEYS} (id, user_id, idempotency_key)
                    SELECT id, user_id, idempotency_key FROM new_rows ORDER BY id;
                WHEN 'UPDATE' THEN
                    UPDATE {_KEYS} k SET user_id = n.user_id, idempotency_key = n.idempotency_key
                    FROM new_rows n JOIN old_rows o USING (id)
                    WHERE k.id = n.id
                      AND (n.user_id, n.idempotency_key) IS DISTINCT FROM (o.user_id, o.idempotency_key);
                WHEN 'DELETE' THEN
                    DELETE FROM {_KEYS} k USING old_rows o WHERE k.id = o.id;
                WHEN 'TRUNCATE' THEN
                    DELETE FROM {_KEYS};
            END CASE;
            RETURN NULL;
        END
        $$"""  # noqa: S608 - table and function names are constants
    )
    for event, transition in _TRANSITIONS:
        refs = f"REFERENCING {transition}" if transition else ""
        op.execute(
            f"CREATE TRIGGER {_KEY_TRIGGER}{event} AFTER {event.upper()} ON {_TABLE}"
            f" {refs} FOR EACH STATEMENT EXECUTE FUNCTION {_KEY_FUNCTION}()"
        )


def _swap(*, partitioned: bool) -> None:
    op.execute("SET LOCAL lock_timeout = '30s'")
    conn = op.get_bind()
    _lock(_TABLE)
    if not partitioned:
        _lock(_KEYS)
    source, target = (_TABLE, _KEYS) if partitioned else (_KEYS, _TABLE)
    keys = _dependent_keys(source, target)
    for table in sorted({key.table for key in keys} - {_TABLE, _KEYS}):
        _lock(table)
    fks, indexes, triggers = _capture_schema()
    op.execute(f"ALTER TABLE {_TABLE} RENAME TO ai_usage_entries_before_partition")
    partition = "PARTITION BY RANGE (usage_date)" if partitioned else ""
    op.execute(
        f"CREATE TABLE {_TABLE} (LIKE {_OLD} INCLUDING DEFAULTS INCLUDING CONSTRAINTS INCLUDING COMMENTS) {partition}"
    )
    if partitioned:
        _create_partitions()
        _create_keys()
    _copy_rows()
    # The copied default still points to this sequence, including its high-water mark.
    op.execute(f"ALTER SEQUENCE public.ai_usage_entries_id_seq OWNED BY {_TABLE}.id")
    if not partitioned:
        # The old partitioned table still owns the index name until it is dropped.
        op.execute(f"ALTER INDEX public.{_PK} RENAME TO ai_usage_entries_before_partition_pkey")
        op.execute(f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_PK} PRIMARY KEY (id)")
    _repoint_dependents(keys)

    op.execute(f"DROP TABLE {_OLD}")
    if partitioned:
        op.execute(f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_PK} PRIMARY KEY (id, usage_date)")
    for name, definition in fks:
        op.execute(f"ALTER TABLE {_TABLE} ADD CONSTRAINT {conn.dialect.identifier_preparer.quote(name)} {definition}")
    for name, definition in indexes:
        if name != _DEDUP:
            op.execute(definition)
    key_columns = "user_id, idempotency_key, usage_date" if partitioned else "user_id, idempotency_key"
    op.execute(f"CREATE UNIQUE INDEX {_DEDUP} ON {_TABLE} ({key_columns}) WHERE idempotency_key IS NOT NULL")
    for name, definition in triggers:
        if not name.startswith(_KEY_TRIGGER):
            op.execute(definition)
    for key in keys:
        op.execute(f"ALTER TABLE {key.table} VALIDATE CONSTRAINT {key.name}")


def upgrade() -> None:
    _swap(partitioned=True)
    _install_key_triggers()


def downgrade() -> None:
    _swap(partitioned=False)
    op.execute(f"DROP FUNCTION {_KEY_FUNCTION}()")
    op.execute(f"DROP TABLE {_KEYS}")
