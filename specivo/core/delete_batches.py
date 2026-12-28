"""Plan bounded deletes from PostgreSQL foreign keys, within one schema."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from graphlib import TopologicalSorter
from typing import TYPE_CHECKING, cast

from sqlalchemy import text
from sqlalchemy.engine import CursorResult

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.ext.asyncio import AsyncSession


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@dataclass(frozen=True)
class ForeignKey:
    child: str
    parent: str
    columns: tuple[str, ...]
    referenced: tuple[str, ...]
    action: str

    def matches(self, parent_rows: str) -> str:
        fields = ", ".join(f"r.{_quote(name)}" for name in self.columns)
        return f"({fields}) IN ({parent_rows})" if len(self.columns) > 1 else f"{fields} IN ({parent_rows})"


_FKS = text("""
    SELECT child.relname, parent.relname, fk.confdeltype::text,
           ARRAY(SELECT a.attname FROM unnest(fk.conkey) WITH ORDINALITY AS k(num, position)
                 JOIN pg_attribute a ON a.attrelid = fk.conrelid AND a.attnum = k.num ORDER BY k.position),
           ARRAY(SELECT a.attname FROM unnest(fk.confkey) WITH ORDINALITY AS k(num, position)
                 JOIN pg_attribute a ON a.attrelid = fk.confrelid AND a.attnum = k.num ORDER BY k.position)
    FROM pg_constraint fk
    JOIN pg_class child ON child.oid = fk.conrelid
    JOIN pg_class parent ON parent.oid = fk.confrelid
    JOIN pg_namespace n ON n.oid = parent.relnamespace AND n.oid = child.relnamespace
    WHERE fk.contype = 'f' AND fk.conparentid = 0 AND n.nspname = :schema
      AND fk.confdeltype IN ('a', 'r', 'c', 'n', 'd')
    ORDER BY child.relname, parent.relname, fk.conname
""")


@dataclass(frozen=True)
class Batch:
    schema: str
    table: str
    predicate: str
    clear: tuple[str, ...] = ()

    def statement(self) -> str:
        table = f"{_quote(self.schema)}.{_quote(self.table)}"
        # Names are quoted catalog identifiers. Predicates are composed here or are
        # static expressions supplied by the purge service; values are bound.
        picked = (
            f"SELECT r.tableoid, r.ctid FROM {table} AS r WHERE {self.predicate} "  # noqa: S608
            f"LIMIT :batch_size FOR UPDATE"
        )
        # The array lets Postgres fetch the chosen heap tuples directly. Keep
        # tableoid in the join because two partitions can have the same ctid.
        match = (
            "r.ctid = ANY (ARRAY(SELECT ctid FROM picked)) AND r.tableoid = picked.tableoid AND r.ctid = picked.ctid"
        )
        if self.clear:
            assignments = ", ".join(f"{_quote(name)} = NULL" for name in self.clear)
            return f"WITH picked AS ({picked}) UPDATE {table} AS r SET {assignments} FROM picked WHERE {match}"  # noqa: S608
        return f"WITH picked AS ({picked}) DELETE FROM {table} AS r USING picked WHERE {match}"  # noqa: S608

    async def locked_ids(self, session: AsyncSession, project_id: int, batch_size: int) -> list[int]:
        table = f"{_quote(self.schema)}.{_quote(self.table)}"
        sql = f"SELECT r.id FROM {table} AS r WHERE {self.predicate} LIMIT :batch_size FOR UPDATE"  # noqa: S608
        return list(await session.scalars(text(sql), {"project_id": project_id, "batch_size": batch_size}))

    async def execute(self, session: AsyncSession, project_id: int, batch_size: int) -> int:
        result = await session.execute(text(self.statement()), {"project_id": project_id, "batch_size": batch_size})
        return cast(CursorResult, result).rowcount


class Cascade:
    """Discover descendants and keep each physical delete inside one explicit batch.

    Partitions inherit the root table's foreign keys. A batch identifies rows
    by both tableoid and ctid, which together are unique across those partitions.
    """

    def __init__(self, schema: str, root: str, scope: str, foreign_keys: list[ForeignKey]) -> None:
        self.schema = schema
        self.root = root
        self.scope = scope
        self.foreign_keys = foreign_keys
        self.paths: dict[str, list[ForeignKey]] = defaultdict(list)
        self.paths[root] = []
        self._discover(root)
        order: TopologicalSorter[str] = TopologicalSorter()
        for child, paths in self.paths.items():
            order.add(child)
            for path in paths:
                order.add(path.parent, child)
        self.order = tuple(order.static_order())

    @classmethod
    async def load(cls, session: AsyncSession, schema: str, root: str, scope: str) -> Cascade:
        rows = (await session.execute(_FKS, {"schema": schema})).all()
        fks = [
            ForeignKey(child, parent, tuple(fields), tuple(refs), action)
            for child, parent, action, fields, refs in rows
        ]
        return cls(schema, root, scope, fks)

    def _discover(self, parent: str) -> None:
        for fk in self.foreign_keys:
            if fk.action != "c" or fk.parent != parent or fk.child == parent:
                continue
            fresh = fk.child not in self.paths
            self.paths[fk.child].append(fk)
            if fresh:
                self._discover(fk.child)

    def predicate(self, table: str) -> str:
        if table == self.root:
            return f"r.{_quote(self.scope)} = :project_id"
        return " OR ".join(self._matches(fk) for fk in self.paths[table])

    def _matches(self, fk: ForeignKey, parent_predicate: str | None = None) -> str:
        if fk.parent == self.root and fk.referenced == (self.scope,):
            return f"r.{_quote(fk.columns[0])} = :project_id"
        refs = ", ".join(f"r.{_quote(name)}" for name in fk.referenced)
        parent = f"{_quote(self.schema)}.{_quote(fk.parent)}"
        predicate = parent_predicate if parent_predicate is not None else self.predicate(fk.parent)
        return fk.matches(f"SELECT {refs} FROM {parent} AS r WHERE {predicate}")  # noqa: S608

    def _path_predicates(self, table: str) -> Iterator[str]:
        if table == self.root:
            yield self.predicate(table)
            return
        for fk in sorted(self.paths[table], key=lambda path: path.parent != self.root):
            for predicate in self._path_predicates(fk.parent):
                yield self._matches(fk, predicate)

    def cleanup(self, table: str) -> tuple[Batch, ...]:
        """Run reference updates before deleting the owning row so they are bounded too."""
        return tuple(
            Batch(self.schema, fk.child, self._matches(fk), fk.columns)
            for fk in self.foreign_keys
            if fk.action == "n" and fk.parent == table
        )

    def delete(self, table: str, *, handled_child: tuple[str, tuple[str, ...]] | None = None) -> Batch:
        return self._delete_batch(table, self.predicate(table), handled_child)

    def deletes(self, table: str) -> Iterator[Batch]:
        """One indexed path at a time for tables where combining paths scans unrelated rows."""
        for predicate in self._path_predicates(table):
            yield self._delete_batch(table, predicate, None)

    def _delete_batch(self, table: str, predicate: str, handled_child: tuple[str, tuple[str, ...]] | None) -> Batch:
        conditions = [f"({predicate})"]
        conditions.extend(
            self._no_dependent(fk)
            for fk in self.foreign_keys
            if fk.parent == table and fk.child != table and (fk.child, fk.columns) != handled_child
        )
        return Batch(self.schema, table, " AND ".join(conditions))

    def _no_dependent(self, fk: ForeignKey) -> str:
        table = f"{_quote(self.schema)}.{_quote(fk.child)}"
        matches = " AND ".join(
            f"child.{_quote(column)} = r.{_quote(ref)}" for column, ref in zip(fk.columns, fk.referenced, strict=True)
        )
        return f"NOT EXISTS (SELECT 1 FROM {table} AS child WHERE {matches})"  # noqa: S608

    async def direct_dependent(self, session: AsyncSession, project_id: int) -> str | None:
        """Check again before a final delete in case a dependency appeared during the purge."""
        for fk in self.foreign_keys:
            if fk.parent != self.root:
                continue
            table = f"{_quote(self.schema)}.{_quote(fk.child)}"
            sql = f"SELECT EXISTS (SELECT 1 FROM {table} AS r WHERE {self._matches(fk)})"  # noqa: S608
            if await session.scalar(text(sql), {"project_id": project_id}):
                return f"{self.schema}.{fk.child}"
        return None

    def blocking_foreign_keys(self) -> tuple[ForeignKey, ...]:
        """References that require an explicit policy before the owning rows are deleted."""
        return tuple(fk for fk in self.foreign_keys if fk.action in {"a", "r", "d"} and fk.parent in self.paths)

    def self_cascades(self) -> tuple[ForeignKey, ...]:
        return tuple(
            fk for fk in self.foreign_keys if fk.action == "c" and fk.parent == fk.child and fk.parent in self.paths
        )
