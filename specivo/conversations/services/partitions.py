"""Month partitions of the passage tables, per kind: the sibling groups, and what the task and the health check ask.

The passage tables are partitioned by ``LIST (kind)``, then by ``RANGE`` of
a UUID v7 per month (:mod:`specivo.conversations.ids`). For one kind, the
month partitions of all of them are a sibling group
(:class:`~specivo.core.partitioning.SiblingGroup`): created together,
split out of the kind's default partition together, dropped together.
:data:`SIBLINGS` lists them, referenced tables first; a table added later
that holds text of a passage joins the list with its range column, and :data:`REFERENCES` gets
its foreign keys inside the group.

- :func:`kinds_in_use`: the kinds that have a conversation, and ``chat`` as
  soon as a source exists. A kind is only given month partitions once it is
  in use.
- :func:`ensure`: for every kind, its list partitions and their defaults
  where missing; for each kind in use, the current UTC month and
  :data:`MONTHS_AHEAD` more, every month that only some of the siblings have
  (a table that joined the group later), and every month that has rows
  waiting in the kind's default partition (a message from years ago).
- :func:`drop_month`: one month of one kind, every sibling together;
  refused for a month that is not wholly in the past. Retention uses it.
- :func:`months_before`: the months of a kind that are older than a date, and
  :func:`hold_writers`, the lock retention takes before it decides about one.
- :func:`missing_next_month`: the next month's partitions a kind in use
  lacks (the health warning).
- :func:`blocked_months`: per kind, the months a history row of another
  month points into. The code writes no such row (a redaction takes the
  month of the rows it hides, ``transcript_redaction``); one left by an
  older version keeps its month in the default partition and refuses its
  drop, and the health check and the dashboard report it.
- :func:`overview`: per kind and month, the row estimates and sizes.

``ingest_batches`` (who sent what) is partitioned by month of ``received_at``,
in a group of its own (:func:`batch_group`); :func:`ensure` makes its months
ahead once a source exists (the catch-up makes the current one anywhere).

``message_keys`` is hash partitioned into a fixed number of parts
(:data:`FIXED_PARTITIONED_TABLES`): nothing to manage.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from functools import partial

from sqlalchemy import exists, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.ids import (
    add_months,
    default_partition_name,
    kind_partition_name,
    month_bounds,
    month_start,
    partition_name,
)
from specivo.conversations.models.conversation import KIND_CHAT, KINDS, SCHEMA, Conversation
from specivo.conversations.models.source import Source
from specivo.core import partition_retention, partitioning
from specivo.core.partitioning import ListLevel, MonthTable, Reference, SiblingGroup

#: The passage tables partitioned by kind and month, with their range column; referenced tables first.
SIBLINGS: tuple[tuple[str, str], ...] = (
    ("passages", "id"),
    ("passage_revisions", "id"),
    ("passage_redactions", "id"),
    ("passage_revision_originals", "revision_id"),
    ("passage_attachments", "passage_id"),
    ("passage_reactions", "passage_id"),
    ("passage_chunks", "id"),
    ("passage_embeddings", "chunk_id"),
)
#: The foreign keys between siblings (indexes into :data:`SIBLINGS`).
REFERENCES: tuple[Reference, ...] = (
    Reference(child=2, child_columns=("kind", "revision_id"), parent=1, parent_columns=("kind", "id")),
    Reference(child=3, child_columns=("kind", "revision_id"), parent=1, parent_columns=("kind", "id")),
    Reference(child=3, child_columns=("kind", "redaction_id"), parent=2, parent_columns=("kind", "id")),
    Reference(child=4, child_columns=("kind", "passage_id"), parent=0, parent_columns=("kind", "id")),
    Reference(child=5, child_columns=("kind", "passage_id"), parent=0, parent_columns=("kind", "id")),
    Reference(child=7, child_columns=("kind", "chunk_id"), parent=6, parent_columns=("kind", "id")),
)
#: Partitioned tables with a fixed set of partitions (hash), which nothing creates or drops.
FIXED_PARTITIONED_TABLES: tuple[str, ...] = (f"{SCHEMA}.message_keys",)
#: The table of who sent what, and the key its months are reported under.
BATCHES = "ingest_batches"
#: Months created ahead of the current one.
MONTHS_AHEAD = 3
#: The first day of the UTC month of a UUID v7 column.
#: Its first 48 bits are Unix milliseconds. PostgreSQL added UUID v7 support to
#: ``uuid_extract_timestamp`` in 18, so decode those bits on every supported major.
_UUID7_MS = "('x' || left(replace({key}::text, '-', ''), 12))::bit(48)::bigint"
_MONTH_OF_KEY = (
    "CASE WHEN substr({key}::text, 15, 1) = '7' THEN "
    f"(date_trunc('month', to_timestamp(({_UUID7_MS}) / 1000.0) AT TIME ZONE 'UTC'))::date END"
)
#: What the foreign keys of the passage tables point at outside the group, in the order writers lock them.
_LOCKS_FIRST = (f"{SCHEMA}.conversations", f"{SCHEMA}.speakers", f"{SCHEMA}.threads")
#: A short wait: readers queue behind a lock request, so a step gives up fast and the next run tries again.
LOCK_TIMEOUT = "1s"
_MONTH_SUFFIX = re.compile(r"_(\d{4})_(\d{2})$")


def _qualified(name: str) -> str:
    return f"{SCHEMA}.{name}"


def _bounds(month: date) -> tuple[str, str]:
    lower, upper = month_bounds(month)
    return str(lower), str(upper)


def _month_name(table: str, kind: str, month: date) -> str:
    return _qualified(partition_name(table, kind, month))


def _table(table: str, key: str, kind: str) -> MonthTable:
    return MonthTable(
        parent=_qualified(kind_partition_name(table, kind)),
        key=key,
        default=_qualified(default_partition_name(table, kind)),
        name=partial(_month_name, table, kind),
        bounds=_bounds,
        level=ListLevel(root=_qualified(table), value=kind),
    )


def group(kind: str) -> SiblingGroup:
    """The sibling group of *kind*."""
    if kind not in KINDS:
        raise ValueError(f"unknown conversation kind: {kind!r}")
    return SiblingGroup(
        key=f"{SCHEMA}.{kind}",
        tables=tuple(_table(table, key, kind) for table, key in SIBLINGS),
        references=REFERENCES,
        month_of_key=_MONTH_OF_KEY,
        locks_first=_LOCKS_FIRST,
        lock_timeout=LOCK_TIMEOUT,
    )


def groups() -> list[SiblingGroup]:
    """The sibling group of every kind, in use or not (the registry)."""
    return [group(kind) for kind in KINDS]


def _batch_month_name(month: date) -> str:
    return _qualified(f"{BATCHES}_{month.year:04d}_{month.month:02d}")


def _utc_bounds(month: date) -> tuple[str, str]:
    return f"{month.isoformat()} 00:00+00", f"{add_months(month, 1).isoformat()} 00:00+00"


def batch_group() -> SiblingGroup:
    """The months of ``ingest_batches``."""
    parent = _qualified(BATCHES)
    return SiblingGroup(
        key=parent,
        tables=(
            MonthTable(
                parent=parent,
                key="received_at",
                default=_qualified(f"{BATCHES}_default"),
                name=_batch_month_name,
                bounds=_utc_bounds,
            ),
        ),
        month_of_key="date_trunc('month', {key} AT TIME ZONE 'UTC')::date",
        locks_first=(f"{SCHEMA}.conversations",),
        lock_timeout=LOCK_TIMEOUT,
    )


def _this_month(today: date | None) -> date:
    return month_start(today or datetime.now(UTC).date())


async def kinds_in_use(session: AsyncSession) -> list[str]:
    """The kinds that have a conversation, and ``chat`` when a source exists, in :data:`KINDS` order."""
    used = [kind for kind in KINDS if await session.scalar(select(exists().where(Conversation.kind == kind)))]
    if KIND_CHAT not in used and await _has_source(session):
        used.append(KIND_CHAT)
    return sorted(used, key=KINDS.index)


async def _has_source(session: AsyncSession) -> bool:
    return bool(await session.scalar(select(exists(select(Source.id)))))


async def ensure(
    session: AsyncSession, *, months_ahead: int = MONTHS_AHEAD, today: date | None = None, commit: bool = False
) -> dict[str, list[str]]:
    """Create the partitions (see the module docstring); the names created per kind.

    Every kind gets its list partitions and their default partitions (empty
    tables, so the first conversation of a new kind can store passages before
    the next run); only the kinds in use get months. A kind with nothing
    created is left out. The months of :data:`BATCHES` are named under that
    key once a source exists. With *commit* every step is its own transaction (the
    daily task); else the caller commits.
    """
    first = _this_month(today)
    ahead = [add_months(first, n) for n in range(months_ahead + 1)]
    used = await kinds_in_use(session)
    created: dict[str, list[str]] = {}
    for kind in KINDS:
        months = sorted({*ahead, *await _incomplete_months(session, kind)}) if kind in used else []
        names = await partitioning.ensure(session, group(kind), months, commit=commit)
        if names:
            created[kind] = names
    if await _has_source(session):
        names = await partitioning.ensure(session, batch_group(), ahead, commit=commit)
        if names:
            created[BATCHES] = names
    return created


async def _incomplete_months(session: AsyncSession, kind: str) -> list[date]:
    """The months of *kind* that some siblings have a partition for and others lack."""
    tables = group(kind).tables
    children = await _children(session, [table.parent for table in tables])
    return [usage.month for usage in _usage(kind, True, children).months if usage.month and usage.tables < len(tables)]


async def drop_month(session: AsyncSession, kind: str, month: date, *, today: date | None = None) -> list[str]:
    """Drop *month* of *kind* in every sibling table together; the partitions dropped.

    Rows of the month still in the kind's default partition are deleted too.
    ``ValueError`` for a month that is not wholly before the current UTC
    month (or an unknown kind); :class:`~specivo.core.partitioning.PartitionsBusyError`
    while partitions of the kind are being created. Any other error rolls the
    whole month back and is raised. The caller commits.
    """
    return await partition_retention.drop_month(session, group(kind), month, today=_this_month(today))


async def months_before(session: AsyncSession, kind: str, first_kept: date) -> list[date]:
    """The months of *kind* before *first_kept* that have partitions, or rows in a default partition; oldest first."""
    tables = group(kind).tables
    found = {
        usage.month
        for usage in _usage(kind, True, await _children(session, [table.parent for table in tables])).months
        if usage.month
    }
    upper = month_bounds(first_kept)[0]
    for table in tables:
        if await partitioning.exists(session, table.default):
            month = _MONTH_OF_KEY.format(key=table.key)
            rows = await session.scalars(
                text(f"SELECT DISTINCT {month} FROM {table.default} WHERE {table.key} < :upper"),  # noqa: S608
                {"upper": upper},
            )
            found.update(at for at in rows if at is not None)
    return sorted(month for month in found if month < first_kept)


async def hold_writers(session: AsyncSession) -> None:
    """Let nobody write a passage until the transaction ends, the lock a drop takes first anyway.

    What must agree with the drop (whether a held conversation has rows, the excerpts of the month) is
    settled under it. Waits as briefly as every other partition step.
    """
    await session.execute(text("SELECT set_config('lock_timeout', :value, true)"), {"value": LOCK_TIMEOUT})
    await session.execute(text(f"LOCK TABLE {SCHEMA}.conversations IN SHARE ROW EXCLUSIVE MODE"))


async def missing_next_month(
    session: AsyncSession, *, today: date | None = None, used: list[str] | None = None
) -> list[str]:
    """The next month's partitions that a kind in use (*used*, else asked) does not have (qualified names)."""
    following = add_months(_this_month(today), 1)
    kinds = await kinds_in_use(session) if used is None else used
    wanted = [table.name(following) for kind in kinds for table in group(kind).tables]
    if KIND_CHAT in kinds and await _has_source(session):
        wanted.append(_batch_month_name(following))
    return await partitioning.missing(session, wanted)


async def blocked_months(session: AsyncSession, *, used: list[str] | None = None) -> dict[str, list[date]]:
    """Per kind in use (*used*, else asked), the months a row of another month points into; kinds without any left out.

    Cheap: only the referencing history tables (redactions and the originals
    they hid) are read, each joined to its target by key.
    """
    kinds = await kinds_in_use(session) if used is None else used
    found = {kind: await partition_retention.blocked_months(session, group(kind)) for kind in kinds}
    return {kind: months for kind, months in found.items() if months}


@dataclass(slots=True)
class MonthUsage:
    """The partitions of one month (or the default partitions, ``month`` None) of a kind, all siblings together."""

    month: date | None
    #: Rows by the planner's estimate, summed; None while any of its partitions has not been analysed.
    rows: int | None = 0
    bytes: int = 0
    #: How many sibling partitions exist.
    tables: int = 0

    def add(self, rows: int, size: int) -> None:
        self.tables += 1
        self.bytes += size
        self.rows = None if rows < 0 or self.rows is None else self.rows + rows  # -1: never analysed


@dataclass(slots=True)
class KindPartitions:
    """A kind's partitions for the admin dashboard."""

    kind: str
    in_use: bool
    months: list[MonthUsage] = field(default_factory=list)
    default: MonthUsage = field(default_factory=lambda: MonthUsage(month=None))
    #: The next month's partitions it lacks (only reported for a kind in use).
    missing_next_month: list[str] = field(default_factory=list)
    #: Months a row of another month points into: they cannot leave the default partition nor be dropped.
    blocked_months: list[date] = field(default_factory=list)


async def overview(session: AsyncSession, *, today: date | None = None) -> list[KindPartitions]:
    """Every kind that is in use or has partitions: its months (newest first) and default, with estimates and sizes."""
    used = await kinds_in_use(session)
    missing = set(await missing_next_month(session, today=today, used=used))
    following = add_months(_this_month(today), 1)
    result: list[KindPartitions] = []
    for kind in KINDS:
        tables = group(kind).tables
        children = await _children(session, [table.parent for table in tables])
        if children or kind in used:
            entry = _usage(kind, kind in used, children)
            entry.missing_next_month = [t.name(following) for t in tables if t.name(following) in missing]
            entry.blocked_months = await partition_retention.blocked_months(session, group(kind))
            result.append(entry)
    return result


def _usage(kind: str, in_use: bool, children: list[tuple[str, int, int]]) -> KindPartitions:
    """A kind's partitions summed per month over the siblings; the default partitions apart."""
    entry = KindPartitions(kind=kind, in_use=in_use)
    months: dict[date, MonthUsage] = {}
    for name, estimate, size in children:
        match = _MONTH_SUFFIX.search(name)
        if match is None:
            entry.default.add(estimate, size)
            continue
        month = date(int(match[1]), int(match[2]), 1)
        months.setdefault(month, MonthUsage(month=month)).add(estimate, size)
    entry.months = [months[month] for month in sorted(months, reverse=True)]
    return entry


async def _children(session: AsyncSession, parents: Iterable[str]) -> list[tuple[str, int, int]]:
    """``(name, row estimate, total bytes)`` of the partitions of *parents* that exist."""
    rows = await session.execute(
        text(
            "SELECT child.relname, child.reltuples::bigint, pg_total_relation_size(child.oid)"
            " FROM pg_inherits i JOIN pg_class child ON child.oid = i.inhrelid"
            " WHERE i.inhparent IN (SELECT to_regclass(n) FROM unnest(CAST(:parents AS text[])) AS n)"
            " ORDER BY child.relname"
        ),
        {"parents": list(parents)},
    )
    return [(name, int(estimate), int(size)) for name, estimate, size in rows.all()]
