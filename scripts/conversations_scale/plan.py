"""What a run makes and measures, the database it may use, and how a time is taken."""

from __future__ import annotations

import argparse
import statistics
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.ids import add_months, month_start

#: What the database's name has to contain, so nobody points the script at real data.
NAME_PART = "scale"
SETTINGS = (
    "server_version", "shared_buffers", "maintenance_work_mem", "work_mem", "max_wal_size", "fsync",
    "random_page_cost", "effective_cache_size", "effective_io_concurrency", "synchronous_commit", "wal_compression",
    "jit", "max_parallel_workers_per_gather",
)  # fmt: skip


@dataclass(frozen=True, slots=True)
class Plan:
    messages: int
    conversations: int
    #: The first day of each month with messages, oldest first; the last one is the current month.
    months: tuple[date, ...]
    vector_months: int
    repeat: int
    batches: int
    writers: int

    @classmethod
    def of(cls, args: argparse.Namespace, now: datetime) -> Plan:
        current = month_start(now)
        months = tuple(add_months(current, -back) for back in range(args.months - 1, -1, -1))
        return cls(
            args.messages, args.conversations, months, args.vector_months, args.repeat, args.batches, args.writers
        )

    @property
    def with_vectors(self) -> tuple[date, ...]:
        return self.months[-self.vector_months :]

    def facts(self) -> dict[str, Any]:
        return {
            "messages": self.messages,
            "conversations": self.conversations,
            "months": [f"{self.months[0]:%Y-%m}", f"{self.months[-1]:%Y-%m}"],
            "vector_months": self.vector_months,
        }


async def refuse_unfit_database(session: AsyncSession, *, loaded: bool) -> None:
    """Exit for a database that is no scratch one, lies in memory, or is not as a run expects it: empty or *loaded*."""
    name = await session.scalar(text("SELECT current_database()"))
    if NAME_PART not in str(name):
        sys.exit(f"The database {name!r} may be a real one: the name of a scratch database contains {NAME_PART!r}.")
    ours = await session.scalar(text("SELECT to_regnamespace('scale') IS NOT NULL"))
    if loaded and not ours:
        sys.exit("The load has not run in this database: leave --from-step out.")
    if not loaded and (ours or await session.scalar(text("SELECT EXISTS (SELECT 1 FROM conv.conversations)"))):
        sys.exit("The database has conversations already. Start with an empty one.")
    if await _in_memory(session):
        sys.exit("The database lies in memory (tmpfs). Its timings say nothing: use one on disk.")


async def _in_memory(session: AsyncSession) -> bool:
    """Whether the file system of the data directory is a tmpfs; needs a superuser and a Linux server."""
    directory = str(await session.scalar(text("SELECT current_setting('data_directory')")))
    mounts = str(await session.scalar(text("SELECT pg_read_file('/proc/mounts')")))
    entries = [line.split()[1:3] for line in mounts.splitlines()]
    above = [(point, kind) for point, kind in entries if directory == point or directory.startswith(f"{point}/")]
    return bool(above) and max(above, key=lambda entry: len(entry[0]))[1] == "tmpfs"


async def server_facts(session: AsyncSession) -> dict[str, Any]:
    rows = await session.execute(
        text("SELECT name, current_setting(name) FROM pg_settings WHERE name = ANY(:names)"), {"names": list(SETTINGS)}
    )
    pgvector = await session.scalar(text("SELECT extversion FROM pg_extension WHERE extname = 'vector'"))
    now = datetime.now(UTC).isoformat(timespec="seconds")
    return {"at": now, "pgvector": pgvector, **{name: value for name, value in rows}}


def required[T](found: T | None) -> T:
    """*found*, which an earlier step of the run made."""
    if found is None:
        raise RuntimeError("The database lacks something that the load makes")
    return found


class Stopwatch:
    def __init__(self) -> None:
        self._start = time.perf_counter()

    def seconds(self) -> float:
        return round(time.perf_counter() - self._start, 3)


async def timed(times: int, work: Callable[[int], Awaitable[Any]]) -> dict[str, float]:
    """How long *work* takes in milliseconds: the first call, and the median and the slowest of them all.

    The caches are warm: the load has just written these pages. The first call is no cold one.
    """
    took = []
    for turn in range(times):
        start = time.perf_counter()
        await work(turn)
        took.append((time.perf_counter() - start) * 1000)
    return {
        "first_ms": round(took[0], 1),
        "median_ms": round(statistics.median(took), 1),
        "slowest_ms": round(max(took), 1),
    }
