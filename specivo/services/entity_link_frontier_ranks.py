"""Reads capped per node, for a whole frontier in one statement: ``unnest(:ids)`` and a ``LATERAL`` subquery.

A neighbour read keeps, for each node, its first rows by id (a plain limit, or
the distinct-neighbour ranking of :class:`NeighbourCap`). Read node by node,
that is one statement per node and family; here the node ids are rows
(``sql_ids.id_rows``) and the per-node query is a ``LATERAL`` subquery that
refers to ``node``, so PostgreSQL runs the same index-ordered, limited read
once per node inside one statement. The ranking windows are partitioned by
node, so every node keeps exactly what its own read kept.

The builders take the node column and return the per-node ``SELECT``; a
subquery inside it that refers to the node must correlate to it
(``correlate_except``), as the ``LATERAL`` keyword alone does not reach nested
subqueries.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select, true

from specivo.core.sql_ids import id_rows

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.services.entity_link_neighbour_cap import NeighbourCap

#: Builds the per-node query (or an expression of it) from the node column.
PerNode = Callable[[Any], Any]


async def limited_per_node(
    session: AsyncSession, id_column: Any, ids: Sequence[int], build: PerNode, limit: int
) -> dict[int, list[Any]]:
    """The first *limit* values of ``build(node)`` (one column, ordered by it) for each of *ids*, by node.

    *id_column* types the ids (``sql_ids.id_rows``). Each node's values come
    in the order of the column, as one ``ORDER BY ... LIMIT`` read of the node.
    """
    if not ids:
        return {}
    nodes = id_rows(id_column, ids, "frontier")
    per_node = build(nodes.c.node)
    value = per_node.selected_columns[0]
    lateral = per_node.with_only_columns(value.label("value")).order_by(value).limit(limit).lateral()
    stmt = (
        select(nodes.c.node, lateral.c.value)
        .select_from(nodes)
        .join(lateral, true())
        .order_by(nodes.c.node, lateral.c.value)
    )
    found: dict[int, list[Any]] = defaultdict(list)
    for node_id, item in await session.execute(stmt):
        found[node_id].append(item)
    return found


async def ranked_per_node(
    session: AsyncSession,
    cap: NeighbourCap,
    id_column: Any,
    ids: Sequence[int],
    visible: PerNode,
    row_id: Any,
    neighbour: PerNode,
    stmt: Any,
) -> dict[int, list[Any]]:
    """The rows of *stmt* among each node's ``visible(node)`` ones, within the cap's neighbours, by node.

    Per node exactly ``NeighbourCap.ranked`` and ``keep_ranked`` of a read of
    that node alone: its first :attr:`NeighbourCap.batch` rows by *row_id*,
    ranked by ``neighbour(node)`` (the far end), and the whole family again
    for the nodes whose batch was too small to tell (``needs_whole``). Rows
    come in *row_id* order; ``cap.hit`` notes a node that lost one.
    """
    if not ids:
        return {}
    by_node = await _ranked(session, cap, id_column, ids, visible, row_id, neighbour, stmt, whole=False)
    again = [node for node, rows in by_node.items() if cap.needs_whole([row[-3:] for row in rows])]
    if again:
        by_node.update(await _ranked(session, cap, id_column, again, visible, row_id, neighbour, stmt, whole=True))
    return {
        node: [row[:-4] for row in cap.keep_ranked(rows, lambda row: (row[-3], row[-2]))]
        for node, rows in by_node.items()
    }


async def _ranked(
    session: AsyncSession,
    cap: NeighbourCap,
    id_column: Any,
    ids: Sequence[int],
    visible: PerNode,
    row_id: Any,
    neighbour: PerNode,
    stmt: Any,
    *,
    whole: bool,
) -> dict[int, list[Any]]:
    """``(*stmt's columns, node, rn, dr, n)`` per node: ``NeighbourCap.ranked`` with every window per node."""
    nodes = id_rows(id_column, ids, "frontier")
    node = nodes.c.node
    base = visible(node).with_only_columns(
        row_id.label("rid"), neighbour(node).label("nkey"), maintain_column_froms=True
    )
    if not whole:
        base = base.order_by(row_id).limit(cap.batch)
    lateral = base.lateral()
    rows = select(node, lateral.c.rid, lateral.c.nkey).select_from(nodes).join(lateral, true()).subquery()
    per_far_end = (rows.c.node, rows.c.nkey)
    inner = select(
        rows.c.node,
        rows.c.rid,
        func.row_number().over(partition_by=per_far_end, order_by=rows.c.rid).label("rn"),
        func.min(rows.c.rid).over(partition_by=per_far_end).label("first"),
        func.count().over(partition_by=rows.c.node).label("n"),
    ).subquery()
    ranks = select(
        inner.c.node,
        inner.c.rid,
        inner.c.rn,
        inner.c.n,
        func.dense_rank().over(partition_by=inner.c.node, order_by=inner.c.first).label("dr"),
    ).subquery()
    kept = (
        select(ranks.c.node, ranks.c.rid, ranks.c.rn, ranks.c.dr, ranks.c.n)
        .where(ranks.c.rn <= cap.per_neighbour + 1, ranks.c.dr <= cap.fetch)
        .subquery()
    )
    joined = (
        stmt.add_columns(kept.c.node, kept.c.rn, kept.c.dr, kept.c.n)
        .join(kept, kept.c.rid == row_id)
        .order_by(kept.c.node, row_id)
    )
    found: dict[int, list[Any]] = defaultdict(list)
    for row in await session.execute(joined):
        found[row[-4]].append(tuple(row))
    return found
