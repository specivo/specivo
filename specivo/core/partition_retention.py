"""Months leaving a sibling group: which months are pointed into from another, and dropping a month whole.

The other half of :mod:`specivo.core.partitioning` (creating and attaching
months), with the same locks and steps. A month that a row of another month
points into is *blocked*: it cannot be split out of a default partition, and
:func:`drop_month` refuses it (``ON DELETE CASCADE`` would reach into the
other month). Retention refuses and reports such a month; it never drops the
neighbouring month with it, nor deletes row by row.
"""

from __future__ import annotations

import logging
from datetime import date

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.partitioning import (
    PartitionBlockedError,
    PartitionsBusyError,
    Reference,
    SiblingGroup,
    _checked,
    _join_on,
    _lock,
    _locked,
    _range,
    _step,
    exists,
)

logger = logging.getLogger(__name__)


def _across_months(group: SiblingGroup) -> list[Reference]:
    """The references whose two rows can be in different months: not those that join range key to range key."""
    return [
        ref
        for ref in group.references
        if (group.tables[ref.child].key, group.tables[ref.parent].key)
        not in zip(ref.child_columns, ref.parent_columns, strict=True)
    ]


async def blocked_months(session: AsyncSession, group: SiblingGroup) -> list[date]:
    """The months a row of another month points into, oldest first (only with ``month_of_key``).

    Such a month cannot be split out of a default partition, nor dropped
    (:class:`PartitionBlockedError`). The referencing tables of a group are
    the small history tables, each read once and joined to the rows they
    point at by key. A table that is partitioned by its key into another
    (a message's attachments, by its passage) cannot be in another month
    and is not read.
    """
    if group.month_of_key is None:
        return []
    months: set[date] = set()
    for ref in _across_months(group):
        parent, child = group.tables[ref.parent], group.tables[ref.child]
        if not (await exists(session, parent.parent) and await exists(session, child.parent)):
            continue
        target = group.month_of_key.format(key=f"p.{_checked(parent.key)}")
        source = group.month_of_key.format(key=f"c.{_checked(child.key)}")
        rows = await session.scalars(
            text(
                f"SELECT DISTINCT {target} FROM {_checked(child.parent)} c"  # noqa: S608
                f" JOIN {_checked(parent.parent)} p ON {_join_on(ref)}"
                f" WHERE {target} IS NOT NULL AND {target} IS DISTINCT FROM {source}"
            )
        )
        months.update(rows.all())
    return sorted(months)


async def drop_month(session: AsyncSession, group: SiblingGroup, month: date, *, today: date) -> list[str]:
    """Drop *month* of every table of *group* together; the partitions dropped.

    Refuses (``ValueError``) a month that is not wholly before *today*'s
    month. Raises :class:`PartitionsBusyError` while another run holds the
    group's lock, and :class:`PartitionBlockedError` when a row of another
    month points at a row of this one (dropping would cascade into it). In
    one step: the ``locks_first`` tables, then the group's tables are locked
    up front (``ACCESS EXCLUSIVE``; for a table with foreign keys inside the
    group the whole tree from its root, which its detach and drop need, so
    every kind's rows of those tables wait until the caller commits: commit
    at once, and run it off-peak). Then, the tables that point at others first, each month
    partition is detached and dropped, and rows of the month still in a
    default partition are deleted. On any error nothing of the month is
    dropped and the error is raised. The caller commits.

    A blocked month (:func:`blocked_months`) is the retention rule's case:
    the caller (retention) refuses it, drops nothing of it, and reports it;
    it never drops the neighbouring month together with it, nor deletes row
    by row. The month a row belongs to is the month its id was built from
    when it was stored, whatever its times say later.
    """
    first = month.replace(day=1)
    if first >= today.replace(day=1):
        raise ValueError(f"{first:%Y-%m} is not wholly in the past")
    if not await _locked(session, group):
        raise PartitionsBusyError(group.key)
    dropped: list[str] = []
    async with _step(session, group):
        await _lock(session, group.locks_first, "SHARE ROW EXCLUSIVE")
        await _lock(session, _drop_locks(group), "ACCESS EXCLUSIVE")
        await _check_drop_references(session, group, first)
        for table in reversed(group.tables):
            name = _checked(table.name(first))
            if await exists(session, name):
                await session.execute(text(f"ALTER TABLE {_checked(table.parent)} DETACH PARTITION {name}"))
                await session.execute(text(f"DROP TABLE {name}"))
                dropped.append(name)
            elif await exists(session, table.default):
                await session.execute(
                    text(f"DELETE FROM {_checked(table.default)} WHERE {_range(table, first)}")  # noqa: S608
                )
    for name in dropped:
        logger.info("Dropped partition %s", name)
    return dropped


def _drop_locks(group: SiblingGroup) -> list[str]:
    """What a drop locks: the root of a table with keys in the group (its detach locks the tree), else its parent."""
    keyed = {i for ref in group.references for i in (ref.child, ref.parent)}
    return list(dict.fromkeys(t.root if i in keyed else t.parent for i, t in enumerate(group.tables)))


async def _check_drop_references(session: AsyncSession, group: SiblingGroup, month: date) -> None:
    """Raise :class:`PartitionBlockedError` when a row of another month points at a row of *month*."""
    for ref in _across_months(group):
        parent, child = group.tables[ref.parent], group.tables[ref.child]
        if not (await exists(session, parent.parent) and await exists(session, child.parent)):
            continue
        found = await session.scalar(
            text(
                f"SELECT EXISTS (SELECT 1 FROM {_checked(child.parent)} c"  # noqa: S608
                f" JOIN {_checked(parent.parent)} p ON {_join_on(ref)} WHERE {_range(parent, month, 'p')}"
                f" AND NOT ({_range(child, month, 'c')}))"
            )
        )
        if found:
            raise PartitionBlockedError(
                f"rows of {child.parent} of another month point at rows of {parent.parent} in {month:%Y-%m}"
            )
