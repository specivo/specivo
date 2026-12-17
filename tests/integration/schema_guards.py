"""Catalogue checks for the index rules of the database design (wiki "Database Design", "Indexes").

Both checks read ``pg_index`` and ``pg_constraint`` of the connection they are
given, so they see what the migrations built, not what the models say, and they
see tables a test created in its own transaction. Indexes are compared by
definition (access method, key columns, operator classes, collations, sort
options, expressions, ``INCLUDE`` columns and predicate), never by name.

- :func:`redundant_indexes`: two indexes with the same definition, or a plain
  non-unique B-tree index whose key columns lead a longer B-tree index with the
  same predicate. The longer one may go on with expressions (``(project_id,
  lower(name))`` leads with ``project_id``).
- :func:`bare_foreign_keys`: a foreign key whose columns do not lead any index
  of the table. On a partitioned table, the partition key columns may be left
  out (partition pruning finds them). The clones PostgreSQL adds for each
  partition of a partitioned referenced table are skipped. A partial index counts when its predicate
  is ``col IS NOT NULL`` on the key's single column: a lookup by a value never
  matches a ``NULL``.

Partitions are skipped: their indexes are copies of the parent's.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

#: The schemas the models live in.
SCHEMAS = ("public", "conv")

_INDEXES_SQL = text(
    """
    SELECT n.nspname || '.' || t.relname AS table_name,
           i.relname AS index_name,
           am.amname AS method,
           x.indisunique AS is_unique,
           EXISTS (SELECT 1 FROM pg_constraint k WHERE k.conindid = x.indexrelid) AS backs_constraint,
           x.indnullsnotdistinct AS nulls_not_distinct,
           x.indimmediate AS immediate,
           i.reloptions::text[] AS reloptions,
           x.indnkeyatts AS key_count,
           x.indkey::int2[] AS columns,
           x.indclass::oid[] AS opclasses,
           x.indcollation::oid[] AS collations,
           x.indoption::int2[] AS options,
           pg_get_expr(x.indexprs, x.indrelid) AS expressions,
           pg_get_expr(x.indpred, x.indrelid) AS predicate
      FROM pg_index x
      JOIN pg_class i ON i.oid = x.indexrelid
      JOIN pg_class t ON t.oid = x.indrelid
      JOIN pg_namespace n ON n.oid = t.relnamespace
      JOIN pg_am am ON am.oid = i.relam
     WHERE n.nspname = ANY(:schemas) AND NOT t.relispartition AND x.indisvalid AND x.indislive
    """
)

_FOREIGN_KEYS_SQL = text(
    """
    SELECT n.nspname || '.' || t.relname AS table_name,
           c.conname AS name,
           c.conkey::int2[] AS columns,
           ARRAY(SELECT a.attname::text FROM unnest(c.conkey) WITH ORDINALITY k(num, ord)
                   JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.num ORDER BY k.ord) AS column_names,
           COALESCE(p.partattrs::int2[], '{}') AS partition_columns
      FROM pg_constraint c
      JOIN pg_class t ON t.oid = c.conrelid
      JOIN pg_namespace n ON n.oid = t.relnamespace
      LEFT JOIN pg_partitioned_table p ON p.partrelid = t.oid
     WHERE c.contype = 'f' AND c.conparentid = 0 AND n.nspname = ANY(:schemas) AND NOT t.relispartition
    """
)


@dataclass(frozen=True, slots=True)
class IndexDef:
    """One index as the catalogue defines it."""

    table: str
    name: str
    method: str
    unique: bool
    backs_constraint: bool
    nulls_not_distinct: bool
    immediate: bool
    reloptions: tuple[str, ...]
    key_count: int
    columns: tuple[int, ...]
    opclasses: tuple[int, ...]
    collations: tuple[int, ...]
    options: tuple[int, ...]
    expressions: str | None
    predicate: str | None

    @property
    def definition(self) -> tuple[object, ...]:
        """Everything that makes two indexes the same, except uniqueness and name."""
        return (
            self.table,
            self.method,
            self.nulls_not_distinct,
            self.immediate,
            self.reloptions,
            self.columns,
            self.opclasses,
            self.collations,
            self.options,
            self.expressions,
            self.predicate,
        )

    def key(self, count: int) -> tuple[object, ...]:
        """The first *count* key columns with their operator classes, collations and sort options."""
        return (
            self.columns[:count],
            self.opclasses[:count],
            self.collations[:count],
            self.options[:count],
        )


@dataclass(frozen=True, slots=True)
class ForeignKey:
    table: str
    name: str
    columns: tuple[int, ...]
    column_names: tuple[str, ...]
    partition_columns: tuple[int, ...]


async def load_indexes(conn: AsyncConnection, schemas: Iterable[str] = SCHEMAS) -> list[IndexDef]:
    rows = (await conn.execute(_INDEXES_SQL, {"schemas": list(schemas)})).mappings().all()
    return [
        IndexDef(
            table=row["table_name"],
            name=row["index_name"],
            method=row["method"],
            unique=row["is_unique"],
            backs_constraint=row["backs_constraint"],
            nulls_not_distinct=row["nulls_not_distinct"],
            immediate=row["immediate"],
            reloptions=tuple(row["reloptions"] or ()),
            key_count=row["key_count"],
            columns=tuple(row["columns"]),
            opclasses=tuple(row["opclasses"]),
            collations=tuple(row["collations"]),
            options=tuple(row["options"]),
            expressions=row["expressions"],
            predicate=row["predicate"],
        )
        for row in rows
    ]


async def load_foreign_keys(conn: AsyncConnection, schemas: Iterable[str] = SCHEMAS) -> list[ForeignKey]:
    rows = (await conn.execute(_FOREIGN_KEYS_SQL, {"schemas": list(schemas)})).mappings().all()
    return [
        ForeignKey(
            table=row["table_name"],
            name=row["name"],
            columns=tuple(row["columns"]),
            column_names=tuple(row["column_names"]),
            partition_columns=tuple(row["partition_columns"]),
        )
        for row in rows
    ]


def _is_plain_btree(index: IndexDef) -> bool:
    """A B-tree index on columns only, with no INCLUDE columns."""
    return index.method == "btree" and index.expressions is None and len(index.columns) == index.key_count


def _leads(shorter: IndexDef, longer: IndexDef) -> bool:
    """Whether *shorter*'s key columns are the first key columns of *longer*, with the same predicate.

    *shorter* is plain (no expression), so when its columns equal *longer*'s
    first ones those are plain columns too: an expression shows as column 0.
    """
    count = shorter.key_count
    return (
        shorter.table == longer.table
        and longer.method == "btree"
        and longer.key_count > count
        and shorter.predicate == longer.predicate
        and shorter.key(count) == longer.key(count)
    )


def redundant_indexes(indexes: list[IndexDef]) -> list[str]:
    """``"table: index (same as / led by other)"`` for every index another one makes redundant."""
    found: list[str] = []
    by_definition: dict[tuple[object, ...], IndexDef] = {}
    # Of two with the same definition, the one a constraint stands on (else a unique one) is kept.
    for index in sorted(indexes, key=lambda i: (not i.backs_constraint, not i.unique, i.name)):
        first = by_definition.setdefault(index.definition, index)
        if first is not index:
            found.append(f"{index.table}: {index.name} (same definition as {first.name})")
    for index in indexes:
        if index.unique or not _is_plain_btree(index):
            continue
        covers = [other for other in indexes if other is not index and _leads(index, other)]
        cover = min(covers, key=lambda other: other.name, default=None)
        if cover is not None:
            found.append(f"{index.table}: {index.name} (its columns lead {cover.name})")
    return sorted(found)


def _leading(index: IndexDef, columns: frozenset[int]) -> bool:
    """Whether *columns* are the first key columns of *index* (INCLUDE columns do not count)."""
    return len(columns) <= index.key_count and frozenset(index.columns[: len(columns)]) == columns


def _serves(index: IndexDef, fk: ForeignKey) -> bool:
    if index.table != fk.table or index.method != "btree":
        return False
    full = frozenset(fk.columns)
    without_partition_key = full - frozenset(fk.partition_columns)
    if not (_leading(index, full) or (without_partition_key and _leading(index, without_partition_key))):
        return False
    if index.predicate is None:
        return True
    return len(fk.column_names) == 1 and index.predicate == f"({fk.column_names[0]} IS NOT NULL)"


def bare_foreign_keys(
    indexes: list[IndexDef], foreign_keys: list[ForeignKey], allowed: Mapping[str, str] | None = None
) -> list[str]:
    """``"table.(columns) [constraint]"`` for every foreign key no index is led by.

    *allowed* maps a foreign key as ``schema.table.(columns)`` to the reason
    it needs no index.
    """
    allowed = allowed or {}
    found: list[str] = []
    for fk in foreign_keys:
        name = f"{fk.table}.({', '.join(fk.column_names)})"
        if name not in allowed and not any(_serves(index, fk) for index in indexes):
            found.append(f"{name} [{fk.name}]")
    return sorted(found)
