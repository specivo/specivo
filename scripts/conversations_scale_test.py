#!/usr/bin/env python3
"""Fill a scratch database with chat messages and measure how the conversation storage behaves at that size.

Run by hand, never as part of the test suite. The database must be a scratch one **on disk**: its name has to
contain ``scale``, it has to be empty of conversations, and one in memory (tmpfs) is refused, because its timings
say nothing about a server. Everything stays in the database afterwards; drop it, or its volume, yourself.

    docker volume create scale-data
    docker run -d --name scale-db -p 127.0.0.1:55490:5432 --shm-size 2g -v scale-data:/var/lib/postgresql \\
      -e POSTGRES_USER=specivo -e POSTGRES_PASSWORD=specivo -e POSTGRES_DB=specivo_scale pgvector/pgvector:pg19 \\
      -c random_page_cost=1.1 -c effective_io_concurrency=200 -c wal_compression=on -c work_mem=16MB \\
      -c shared_buffers=2GB -c effective_cache_size=6GB -c maintenance_work_mem=512MB -c max_wal_size=4GB \\
      -c max_parallel_workers_per_gather=2 -c max_parallel_maintenance_workers=2
    docker run -d --name scale-valkey -p 127.0.0.1:55491:6379 valkey/valkey:9-alpine
    export DATABASE_URL=postgresql+asyncpg://specivo:specivo@localhost:55490/specivo_scale
    export REDIS_URL=redis://localhost:55491/0 SECRET_KEY=$(openssl rand -hex 32)
    export VECTOR_INDEX_BUILD_MEMORY=1GB VECTOR_INDEX_BUILD_PARALLEL_WORKERS=2
    uv run alembic upgrade head
    uv run python scripts/conversations_scale_test.py --messages 200000 --out scale.json

The server's settings are those of the ``medium`` profile in ``docker-compose.yml``. ``--messages 20000000
--conversations 5000 --batches 1500`` is the full test, late in a month: the ingest writes into the current one. Start
small, but with more than 1,000 chats, since a search of fewer uses other plans. The time and the space grow with the
number of messages, and a small run says how much a full one needs. After a failure ``--from-step`` goes on with a
loaded database. Docker on a Mac does not wait for the disk as a server does: name the machine beside the numbers.

What it does, in this order: ``load`` (24 months of messages with their index rows, and vectors for the last 12),
``sizes``, ``pages``, ``search``, ``pruning``, ``ingest``, ``vectors`` (into the
index in use), ``drop`` (the oldest month) and ``retention`` (the largest
chat, in batches). The load writes the rows with SQL, without foreign key checks; everything measured after it runs
the product's own code. The last four change the data, so they come last.

The exit code is 1 when a dated read reads other months than it should, except for the reads that are known to
(``reads.KNOWN_UNPRUNED``): those are reported, and fail the run only with ``--strict``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.conversations_scale import load, reads, writes
from scripts.conversations_scale.plan import Plan, Stopwatch, refuse_unfit_database, server_facts
from specivo.conversations import ports
from specivo.core.database import get_session_factory

type Step = Callable[[Plan], Awaitable[dict[str, Any]]]

STEPS: dict[str, Step] = {
    "load": load.run,
    "sizes": reads.sizes,
    "pages": reads.pages,
    "search": reads.search,
    "pruning": reads.pruning,
    "ingest": writes.ingest,
    "vectors": writes.live_vectors,
    "drop": writes.drop_oldest_month,
    "retention": writes.retention,
}


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--messages", type=int, default=200_000)
    parser.add_argument("--conversations", type=int, default=1200)
    parser.add_argument("--months", type=int, default=24, choices=range(4, 25), metavar="4-24")
    parser.add_argument("--vector-months", type=int, default=12, help="the latest months whose chunks get a vector")
    parser.add_argument("--repeat", type=int, default=10, help="how often each read is timed")
    parser.add_argument("--batches", type=int, default=25, help="ingest: batches of 200 messages for each writer")
    parser.add_argument("--writers", type=int, default=4)
    parser.add_argument("--from-step", choices=list(STEPS), default="load", help="go on with a loaded database")
    parser.add_argument("--strict", action="store_true", help="exit with 1 for the known unpruned reads too")
    parser.add_argument("--out", type=Path, help="write the results here as JSON too; --from-step adds to them")
    return parser.parse_args()


async def _main(args: argparse.Namespace) -> int:
    plan = Plan.of(args, datetime.now(UTC))
    async with get_session_factory()() as session:
        await refuse_unfit_database(session, loaded=args.from_step != "load")
        results: dict[str, Any] = {"plan": plan.facts(), "server": await server_facts(session)}
    if args.from_step != "load" and args.out and args.out.exists():
        results = json.loads(args.out.read_text()) | results
    ports.ensure_core()
    names = list(STEPS)
    for name in names[names.index(args.from_step) :]:
        watch = Stopwatch()
        results[name] = await STEPS[name](plan)
        results[name]["step_seconds"] = watch.seconds()
        print(json.dumps({name: results[name]}, indent=2, default=str), flush=True)
        if args.out:
            args.out.write_text(json.dumps(results, indent=2, default=str) + "\n")
    pruning = results.get("pruning", {})
    known, unexpected = pruning.get("known"), pruning.get("unexpected")
    if known:
        print(f"Known finding, dated reads that read other months: {known}", file=sys.stderr)
    if unexpected:
        print(f"Dated reads that read other months: {unexpected}", file=sys.stderr)
    return 1 if unexpected or (args.strict and known) else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(_arguments())))
