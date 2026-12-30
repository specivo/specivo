"""What reading costs: the bytes on disk, a page of a chat, and searches; and that a date keeps to its months.

The reader is a member of every project and no administrator, so every read has the visibility rule in it.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from scripts.conversations_scale.load import DIMENSIONS, MODEL, READER, WORDS, word
from scripts.conversations_scale.plan import Plan, required, timed
from specivo.conversations import api as conversations
from specivo.conversations.ids import add_months
from specivo.conversations.models.conversation import Conversation
from specivo.core.constants import (
    SEARCH_HYBRID_PREFETCH_LIMIT,
    SEMANTIC_EXACT_MAX_CHUNKS,
    SEMANTIC_MAX_INDEX_CANDIDATES,
)
from specivo.core.database import get_session_factory
from specivo.models.project import Project
from specivo.models.search import EmbeddingModel
from specivo.models.user import User
from specivo.search import vectors
from specivo.services import search_keyword
from specivo.services.search_passages import PassageFilters, PassageSearch

_LIMITS = conversations.SearchLimits(
    candidates=0,
    exact=SEMANTIC_EXACT_MAX_CHUNKS,
    rounds=(SEMANTIC_MAX_INDEX_CANDIDATES // 5, SEMANTIC_MAX_INDEX_CANDIDATES),
)
#: How many hits a page of results shows.
SHOWN = 20
_LEAF = re.compile(r"_chat_(default|\d{4}_\d{2})$")

_SIZES = """
SELECT parent.relname, sum(pg_table_size(leaf.oid)), sum(pg_indexes_size(leaf.oid)), sum(greatest(leaf.reltuples, 0))
FROM pg_class parent JOIN pg_namespace n ON n.oid = parent.relnamespace AND n.nspname = 'conv'
CROSS JOIN LATERAL pg_partition_tree(parent.oid) t JOIN pg_class leaf ON leaf.oid = t.relid
WHERE t.isleaf AND parent.relname IN ('passages', 'message_keys', 'passage_chunks', 'passage_embeddings')
GROUP BY 1
"""
_FULL_TEXT = """
SELECT sum(pg_relation_size(i.indexrelid)) FROM pg_index i
JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_am am ON am.oid = c.relam AND am.amname = 'gin'
JOIN pg_partition_tree('conv.passage_chunks') t ON t.relid = i.indrelid AND t.isleaf
"""


async def sizes(_plan: Plan) -> dict[str, Any]:
    async with get_session_factory()() as session:
        rows = (await session.execute(text(_SIZES))).all()
        tables = {name: {"table": int(t), "indexes": int(i), "rows": int(r)} for name, t, i, r in rows}
        gin = int(await session.scalar(text(_FULL_TEXT)) or 0)
        messages = await session.scalar(text("SELECT count(*) FROM conv.passages")) or 1
        words = await session.scalar(text("SELECT avg(octet_length(text)) FROM conv.passages TABLESAMPLE SYSTEM (1)"))
        whole = await session.scalar(text("SELECT pg_database_size(current_database())"))
    total = {name: entry["table"] + entry["indexes"] for name, entry in tables.items()}
    vectors_made = max(tables["passage_embeddings"]["rows"], 1)
    return {
        "tables": tables,
        "full_text_index": gin,
        "database": whole,
        "bytes_per_message": {
            "rows": round((total["passages"] + total["message_keys"]) / messages),
            "full_text": round(total["passage_chunks"] / messages),
            "vectors_of_all_months": round(
                total["passage_embeddings"] / vectors_made * tables["passage_chunks"]["rows"] / messages
            ),
        },
        "bytes_of_text_per_message": round(words or 0),
        "chunks_per_message": round(tables["passage_chunks"]["rows"] / messages, 2),
        "bytes_per_chunk": round(total["passage_chunks"] / max(tables["passage_chunks"]["rows"], 1)),
        "bytes_per_vector": round(total["passage_embeddings"] / vectors_made),
    }


@asynccontextmanager
async def reading() -> AsyncIterator[tuple[AsyncSession, User]]:
    async with get_session_factory()() as session:
        reader = await session.scalar(select(User).where(User.login == READER))
        yield session, required(reader)


async def _chats(session: AsyncSession) -> dict[str, Conversation]:
    """The largest chat and one in the middle."""
    rows = list(await session.scalars(select(Conversation).order_by(Conversation.passage_sequence.desc())))
    return {"largest": rows[0], "median": rows[len(rows) // 2]}


async def pages(plan: Plan) -> dict[str, Any]:
    """The last messages, those before one far back, and those from a day in the middle of the chat."""
    found: dict[str, Any] = {}
    middle = datetime.combine(plan.months[len(plan.months) // 2], time(), UTC)
    async with reading() as (session, reader):
        for size, chat in (await _chats(session)).items():
            step = max(chat.passage_sequence // (plan.repeat + 1), 1)

            def asked(turn: int, step: int = step) -> dict[str, conversations.WindowAsk]:
                since = conversations.MessageFilters(since=middle + timedelta(days=turn))
                return {
                    "latest": conversations.WindowAsk(),
                    "far_back": conversations.WindowAsk(before=step * (turn + 1)),
                    "from_a_day": conversations.WindowAsk(after=1, filters=since),
                }

            for name in asked(0):

                async def read(
                    turn: int,
                    name: str = name,
                    chat: Conversation = chat,
                    asked: Callable[[int], dict[str, conversations.WindowAsk]] = asked,
                ) -> None:
                    await conversations.read_window(session, chat, reader, asked(turn)[name])
                    await session.commit()

                found[f"{size}.{name}"] = await timed(plan.repeat, read)
            found[f"{size}.messages"] = chat.passage_sequence
    return found


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

type Search = Callable[[AsyncSession, User, int], Awaitable[dict[str, Any]]]


def _windows(plan: Plan) -> dict[str, PassageFilters]:
    return {
        "no_dates": PassageFilters(),
        "one_month": _month_of(plan.months[-3]),
        "all_time": PassageFilters(since=_midnight(plan.months[0])),
    }


def _midnight(day: date) -> datetime:
    return datetime.combine(day, time(), UTC)


def _month_of(month: date) -> PassageFilters:
    return PassageFilters(since=_midnight(month), until=_midnight(add_months(month, 1)))


def _by_words(rank: int, filters: PassageFilters) -> Search:
    """The ranking and the rows of the first hits, with another word about as common at every turn."""

    async def search(session: AsyncSession, reader: User, turn: int) -> dict[str, Any]:
        found = required(await PassageSearch.of(session, reader, word(rank + turn), "chats", filters, None))
        ranked = await found.by_words(session, SEARCH_HYBRID_PREFETCH_LIMIT)
        rows = await found.rows(session, [(hit.kind, hit.chunk_id) for hit in ranked.hits[:SHOWN]])
        return {"hits": len(rows), "counted": ranked.counts, "more": ranked.is_lower_bound}

    return search


def _by_meaning(topics: list[str], filters: PassageFilters) -> Search:
    """The ranking alone: a search by meaning also embeds the query and reads the rows of its hits."""

    async def search(session: AsyncSession, reader: User, turn: int) -> dict[str, Any]:
        kinds = frozenset({conversations.KIND_CHAT})
        wanted = conversations.SearchFilters(kinds=kinds, since=filters.since, until=filters.until)
        scope = required(await conversations.resolve_search(session, reader, wanted))
        model = await session.scalar(select(EmbeddingModel.id).where(EmbeddingModel.name == MODEL))
        meaning = conversations.SearchMeaning(required(model), DIMENSIONS, topics[turn % len(topics)], 0.5)
        async with search_keyword.bounded(session):
            if not await vectors.prepare_index_scan(session):
                raise RuntimeError("The vector index cannot be scanned here")
            ranked = await conversations.search_by_meaning(
                session, scope, meaning, _LIMITS, SEARCH_HYBRID_PREFETCH_LIMIT
            )
        return {"hits": len(ranked.hits), "counted": ranked.counts, "more": ranked.is_lower_bound}

    return search


async def _topics(session: AsyncSession, many: int) -> list[str]:
    stmt = text("SELECT v::text FROM scale.points WHERE kind = 'topic' ORDER BY id LIMIT :many")
    return list(await session.scalars(stmt, {"many": many}))


async def _searches(session: AsyncSession, plan: Plan) -> dict[str, Search]:
    windows = _windows(plan)
    made = {
        f"{how}_word.{name}": _by_words(rank, window) for how, rank in WORDS.items() for name, window in windows.items()
    }
    for size, chat in (await _chats(session)).items():
        key = await session.scalar(select(Project.key).where(Project.id == chat.project_id))
        one = PassageFilters(conversation=(chat.kind, str(key), chat.number), since=windows["all_time"].since)
        made[f"{size}_chat.uncommon_word"] = _by_words(WORDS["uncommon"], one)
    # No vectors before the default window of a year, so nothing is asked of all time.
    topics = await _topics(session, plan.repeat)
    return made | {f"meaning.{name}": _by_meaning(topics, windows[name]) for name in ("no_dates", "one_month")}


async def _time(session: AsyncSession, reader: User, one: Search, times: int) -> dict[str, Any]:
    """The times of a search and what its last turn found; one past the product's time limit is counted."""
    seen: dict[str, Any] = {"timed_out": 0}

    async def look(turn: int) -> None:
        try:
            seen.update(await one(session, reader, turn))
        except search_keyword.SearchTimeoutError:
            seen["timed_out"] += 1
        await session.commit()

    return {**await timed(times, look), **seen}


async def search(plan: Plan) -> dict[str, Any]:
    async with reading() as (session, reader):
        searches = await _searches(session, plan)
        return {name: await _time(session, reader, one, plan.repeat) for name, one in searches.items()}


async def newest_month(plan: Plan) -> dict[str, Any]:
    """A search in the current month, for before and after an ingest: the index then has a list of pending entries."""
    async with reading() as (session, reader):
        return await _time(session, reader, _by_words(WORDS["uncommon"], _month_of(plan.months[-1])), plan.repeat)


# ---------------------------------------------------------------------------
# Which partitions a query reads
# ---------------------------------------------------------------------------


#: Dated reads that read every month today, at the cost of an index probe in each: the rows of a search's hits look up
#: imported messages by an array of ids, and a page's dates narrow the time of a message, not the key of the partitions.
KNOWN_UNPRUNED = frozenset({"words.rows", "page"})


async def pruning(plan: Plan) -> dict[str, Any]:
    """The months in the plans of each dated read, and those it really read (``EXPLAIN ANALYZE`` of what it sends).

    A search has to keep to its month and the edges of the two beside it: a turn may have begun an hour earlier, and
    the end is inclusive. Reads that go outside are ``known`` (:data:`KNOWN_UNPRUNED`) or ``unexpected``.
    """
    month = plan.months[-3]
    allowed = {f"{month:%Y-%m}", f"{plan.months[-4]:%Y-%m}", f"{plan.months[-2]:%Y-%m}"}
    read: dict[str, Any] = {}
    known: dict[str, list[str]] = {}
    unexpected: dict[str, list[str]] = {}
    async with reading() as (session, reader):
        for name, one in (await _dated(session, reader, plan)).items():
            planned, touched = await _months_read(session, reader, one)
            read[name] = {"planned": sorted(planned), "read": sorted(touched)}
            # The exact scan of few chunks is cut at run time, so its plan may name more than it reads.
            outside = (planned if name == "words.ranking" else touched) - allowed
            if outside:
                (known if name in KNOWN_UNPRUNED else unexpected)[name] = sorted(outside)
    return {"asked": f"{month:%Y-%m}", "months": read, "known": known, "unexpected": unexpected}


async def _dated(session: AsyncSession, reader: User, plan: Plan) -> dict[str, Search]:
    """Reads of one month: a search in its two parts, one by meaning, and a page."""
    window = _windows(plan)["one_month"]
    found = required(await PassageSearch.of(session, reader, word(WORDS["uncommon"]), "chats", window, None))
    hits = (await found.by_words(session, SEARCH_HYBRID_PREFETCH_LIMIT)).hits[:SHOWN]
    if not hits:
        raise RuntimeError("The search found nothing: no plan to look at")
    chat = (await _chats(session))["largest"]
    asked = conversations.WindowAsk(
        after=1, filters=conversations.MessageFilters(since=window.since, until=window.until)
    )

    async def ranking(session: AsyncSession, _reader: User, _turn: int) -> dict[str, Any]:
        return {"hits": len((await found.by_words(session, SEARCH_HYBRID_PREFETCH_LIMIT)).hits)}

    async def rows(session: AsyncSession, _reader: User, _turn: int) -> dict[str, Any]:
        return {"hits": len(await found.rows(session, [(hit.kind, hit.chunk_id) for hit in hits]))}

    async def page(session: AsyncSession, reader: User, _turn: int) -> dict[str, Any]:
        await conversations.read_window(session, chat, reader, asked)
        return {}

    meaning = _by_meaning(await _topics(session, 1), window)
    return {"words.ranking": ranking, "words.rows": rows, "meaning": meaning, "page": page}


async def _months_read(session: AsyncSession, reader: User, search: Search) -> tuple[set[str], set[str]]:
    sent: list[tuple[str, Any]] = []

    def note(_conn: Any, _cursor: Any, statement: str, parameters: Any, _context: Any, _many: bool) -> None:
        if len(sent) >= 500:
            raise RuntimeError("One search sent 500 statements")
        if "conv.passage" in statement:
            sent.append((statement, parameters))

    connection = await session.connection()
    event.listen(connection.sync_connection, "before_cursor_execute", note)
    try:
        await search(session, reader, 0)
    finally:
        event.remove(connection.sync_connection, "before_cursor_execute", note)
    planned: set[str] = set()
    touched: set[str] = set()
    for statement, parameters in sent:
        plan = await connection.exec_driver_sql(f"EXPLAIN (ANALYZE, FORMAT JSON) {statement}", parameters)
        found = plan.scalar_one()
        _collect((json.loads(found) if isinstance(found, str) else found)[0]["Plan"], planned, touched)
    await session.commit()
    return planned, touched


def _collect(node: dict[str, Any], planned: set[str], touched: set[str]) -> None:
    """Add the months of the partitions *node* and those below it name, and of those that were run."""
    match = _LEAF.search(node.get("Relation Name", ""))
    if match:
        month = match.group(1).replace("_", "-")
        planned.add(month)
        if node["Actual Loops"]:
            touched.add(month)
    for child in node.get("Plans", ()):
        _collect(child, planned, touched)
