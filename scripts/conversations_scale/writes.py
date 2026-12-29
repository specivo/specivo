"""What writing costs: messages from bots, their vectors, the drop of a month, and a chat that expires in batches.

The ingest is the product's own function, called without HTTP and authentication around it.
"""

from __future__ import annotations

import asyncio
import multiprocessing
import random
import statistics
import time
from collections import Counter
from collections.abc import Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from itertools import accumulate, batched
from typing import Any

from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from scripts.conversations_scale.load import BOT, DIMENSIONS, MODEL, VOCABULARY, word
from scripts.conversations_scale.plan import Plan, Stopwatch, required
from scripts.conversations_scale.reads import newest_month
from specivo.conversations import api as conversations
from specivo.conversations import ports
from specivo.conversations.ids import month_bounds
from specivo.conversations.models.conversation import Conversation
from specivo.core.config import get_settings
from specivo.core.database import get_engine, get_session_factory
from specivo.models.search import EmbeddingModel
from specivo.models.user import User

BATCH = 200
#: The words of a message are as common as those of the load.
_VOCABULARY = [word(rank) for rank in range(VOCABULARY)]
_WEIGHTS = list(accumulate(1 / (rank + 3) for rank in range(VOCABULARY)))
#: Chunks whose vectors are stored in one transaction, as the worker does.
EMBEDDED = 64
#: The largest chat keeps this many days.
KEPT_DAYS = 90


async def ingest(plan: Plan) -> dict[str, Any]:
    """Batches of 200 messages by several writers at once, each a process of its own with a chat of its own."""
    async with get_session_factory()() as session:
        chats = list(
            await session.execute(
                select(Conversation.source_id, Conversation.external_chat_id)
                .order_by(Conversation.passage_sequence.desc())
                .offset(1)
                .limit(plan.writers)
            )
        )
    before = await newest_month(plan)
    watch = Stopwatch()
    loop = asyncio.get_running_loop()
    with ProcessPoolExecutor(plan.writers, mp_context=multiprocessing.get_context("spawn")) as pool:
        jobs = [
            loop.run_in_executor(pool, _writer, required(s), str(c), plan.batches, n) for n, (s, c) in enumerate(chats)
        ]
        runs = await asyncio.gather(*jobs)
    took = [seconds for run in runs for seconds in run["seconds"]]
    # From the first batch of any writer to the last: the start of the processes does not count.
    began = min(run["began"] for run in runs)
    busy = max(run["ended"] for run in runs) - began
    by_minute = Counter(int((at - began) // 60) for run in runs for at in run["stored_at"])
    messages = len(took) * BATCH
    return {
        "writers": len(runs),
        "messages": messages,
        "seconds": round(busy, 1),
        "seconds_with_start": watch.seconds(),
        "messages_per_second": round(messages / busy),
        "messages_by_minute": [by_minute[minute] * BATCH for minute in sorted(by_minute)],
        "batch_median_ms": round(statistics.median(took) * 1000),
        "batch_slowest_ms": round(max(took) * 1000),
        "search_newest_month_before": before,
        "search_newest_month_after": await newest_month(plan),
    }


def _writer(source_id: int, chat: str, batches: int, seed: int) -> dict[str, Any]:
    return asyncio.run(_write(source_id, chat, batches, seed))


async def _write(source_id: int, chat: str, batches: int, seed: int) -> dict[str, Any]:
    ports.ensure_core()
    rng = random.Random(seed)  # noqa: S311 - sample data, the same in every run
    took, stored_at = [], []
    start = datetime.now(UTC) - timedelta(minutes=batches * 10)
    try:
        async with get_session_factory()() as session:
            bot = required(await session.scalar(select(User).where(User.login == BOT)))
            await session.commit()
            began = time.time()
            for number in range(batches):
                events = [_message(rng, start, number * BATCH + n) for n in range(BATCH)]
                watch = time.perf_counter()
                out = await conversations.ingest_events(session, source_id, chat, events, "live", bot)
                await session.commit()
                took.append(time.perf_counter() - watch)
                stored_at.append(time.time())
                stored = [result.result for result in out.results].count("stored")
                if stored != BATCH:
                    raise RuntimeError(f"Only {stored} of {BATCH} messages were stored")
            return {"seconds": took, "stored_at": stored_at, "began": began, "ended": time.time()}
    finally:
        await get_engine().dispose()


def _message(rng: random.Random, start: datetime, n: int) -> dict[str, Any]:
    person = f"new-{n // 2 % 4}"
    words = " ".join(rng.choices(_VOCABULARY, cum_weights=_WEIGHTS, k=12))
    return {
        "type": "message",
        "external_id": f"live-{n}",
        "occurred_at": (start + timedelta(seconds=n * 3)).isoformat(),
        "sender": {"external_user_id": person, "display_name": person},
        "text": words,
    }


async def live_vectors(plan: Plan) -> dict[str, Any]:
    """Vectors for what the ingest brought, stored into the index in use; without the time a model takes for them."""
    lower, upper = month_bounds(plan.months[-1])
    waiting = (
        "SELECT c.id, n.v::real[] FROM conv.passage_chunks c JOIN scale.points n ON n.kind = 'noise'"
        " AND n.id = abs(hashtext(c.id::text)) % (SELECT count(*) FROM scale.points WHERE kind = 'noise')"
        " WHERE c.kind = 'chat' AND c.id >= :lower AND c.id < :upper AND NOT EXISTS (SELECT 1 FROM"
        " conv.passage_embeddings e WHERE e.kind = c.kind AND e.chunk_id = c.id) ORDER BY c.id LIMIT 10000"
    )
    async with get_session_factory()() as session:
        model = required(await session.scalar(select(EmbeddingModel.id).where(EmbeddingModel.name == MODEL)))
        await conversations.ensure_vector_index(session, model, DIMENSIONS)
        rows = (await session.execute(text(waiting), {"lower": lower, "upper": upper})).all()
        await session.commit()
        watch, stored = Stopwatch(), 0
        for part in batched(rows, EMBEDDED, strict=False):
            values = [((conversations.KIND_CHAT, chunk_id), vector) for chunk_id, vector in part]
            stored += await conversations.store_embeddings(session, model, values)
            await session.commit()
        seconds = watch.seconds()
    return {"vectors": stored, "seconds": seconds, "vectors_per_second": round(stored / seconds)}


async def drop_oldest_month(plan: Plan) -> dict[str, Any]:
    """The month's partitions, and then the keys of its messages, which the retention run deletes row by row."""
    month = plan.months[0]
    async with get_session_factory()() as session:
        lower, upper = month_bounds(month)
        count = "SELECT count(*) FROM conv.passages WHERE kind = 'chat' AND id >= :lower AND id < :upper"
        rows = await session.scalar(text(count), {"lower": lower, "upper": upper})
        await session.commit()
        watch = Stopwatch()
        dropped, attempts = await _drop(session, month)
        seconds = watch.seconds()
        start_of_month = datetime.combine(plan.months[-1], datetime.min.time(), UTC)
        tidied, result = Stopwatch(), conversations.RetentionResult()
        with _chats_keep(len(plan.months) - 2):
            await conversations.apply_retention(session, start_of_month, result)
        if result.failures or result.messages or not result.message_keys:
            raise RuntimeError(f"The retention run did something else: {result}")
    return {
        "month": f"{month:%Y-%m}",
        "messages": rows,
        "partitions": len(dropped),
        "drop_seconds": seconds,
        "attempts": attempts,
        "message_keys": result.message_keys,
        "message_keys_seconds": tidied.seconds(),
    }


async def _drop(session: AsyncSession, month: date) -> tuple[Sequence[str], int]:
    """The drop waits a second for its locks, and an autovacuum may hold them: the product tries again later too."""
    for attempt in range(1, 11):
        try:
            dropped = await conversations.drop_partition_month(session, conversations.KIND_CHAT, month)
            await session.commit()
        except DBAPIError:
            await session.rollback()
            await asyncio.sleep(5)
        else:
            return dropped, attempt
    raise RuntimeError(f"{month:%Y-%m} could not be dropped")


@contextmanager
def _chats_keep(months: int) -> Iterator[None]:
    """The instance keeps the messages of chats for *months*; 0: for good."""
    settings = get_settings()
    before = settings.conversation_retention_chat_months
    settings.conversation_retention_chat_months = months
    try:
        yield
    finally:
        settings.conversation_retention_chat_months = before


async def retention(_plan: Plan) -> dict[str, Any]:
    """The retention run with one chat that keeps 90 days, the largest: its messages go in batches of 5,000."""
    async with get_session_factory()() as session:
        largest = await session.scalar(select(Conversation.id).order_by(Conversation.passage_sequence.desc()).limit(1))
        await session.execute(
            update(Conversation).where(Conversation.id == largest).values(conversation_retention_days=KEPT_DAYS)
        )
        await session.commit()
        with _chats_keep(0):
            result, seconds = await _retention_run(session)
            if result.failures or set(result.messages) - {largest}:
                raise RuntimeError(f"The retention run did something else: {result}")
            # Again, with nothing left to delete: what a run costs before the first message goes.
            _idle, idle_seconds = await _retention_run(session)
    gone, busy = sum(result.messages.values()), max(seconds - idle_seconds, 0.001)
    return {
        "messages": gone,
        "run_seconds": seconds,
        "idle_run_seconds": idle_seconds,
        "messages_per_second": round(gone / busy),
    }


async def _retention_run(session: AsyncSession) -> tuple[conversations.RetentionResult, float]:
    watch, result = Stopwatch(), conversations.RetentionResult()
    await conversations.apply_retention(session, datetime.now(UTC), result)
    return result, watch.seconds()
