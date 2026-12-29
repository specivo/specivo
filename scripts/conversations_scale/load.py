"""Filling the database: projects, chats of very different sizes, and month after month of messages with their index.

The rows are made on the server, one month at a time. A month is first a table of *turns* (one speaker, one to three
messages within a minute); the messages and the search chunks are both made of it, so a chunk covers the messages the
product's own rules would put into it. The texts are drawn from a pool of phrases whose words are as unevenly common
as in a language, and the vectors are a topic plus a little noise: a stress case for the search by meaning, which says
nothing about what it finds. Two assumptions decide the bytes a message takes: two messages in a chunk and about twelve
words in a message. There are no replies, attachments, reactions or edits.
"""

from __future__ import annotations

import random
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from scripts.conversations_scale.plan import Plan, Stopwatch, required
from specivo.conversations import api as conversations
from specivo.conversations.ids import month_bounds
from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.source import Source
from specivo.conversations.services.index import search_vector_sql
from specivo.core.database import get_engine, get_session_factory
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.search import EmbeddingModel
from specivo.models.user import User

PROJECTS = 20
SPEAKERS = 4
VOCABULARY = 20_000
PHRASES = 100_000
TOPICS = 500
NOISES = 5_000
DIMENSIONS = 384
MODEL = "scale-test"
READER = "scale-reader"
BOT = "scale-bot"
#: The rank of a word in the vocabulary decides how common it is.
WORDS = {"common": 20, "uncommon": 1_000, "rare": 12_000}

_ID = (
    "(lpad(to_hex((extract(epoch FROM {at}) * 1000)::bigint), 12, '0') || '7' || substr(md5(random()::text), 1, 3)"
    " || '8' || substr(md5(random()::text), 1, 15))::uuid"
)


def word(rank: int) -> str:
    """The word of a rank: made up, pronounceable, and different for every rank."""
    syllables = [a + b for a in "bdfgklmnprstvz" for b in "aeiou"]
    out = ""
    rank += len(syllables)
    while rank:
        rank, at = divmod(rank, len(syllables))
        out += syllables[at]
    return f"{out}x"


async def run(plan: Plan) -> dict[str, Any]:
    async with get_session_factory()() as session:
        await _people_and_chats(session, plan)
        await _pools(session)
        rows, chunks, watch = 0, 0, Stopwatch()
        for month in plan.months:
            made = await _month(session, plan, month)
            rows, chunks = rows + made[0], chunks + made[1]
            print(f"loaded {month:%Y-%m}: {rows} messages after {watch.seconds():.0f} s", flush=True)
        await _totals(session)
        loaded = watch.seconds()
        vectors, vector_seconds = await _vectors(session, plan)
        index = Stopwatch()
        model = await session.scalar(select(EmbeddingModel.id).where(EmbeddingModel.name == MODEL))
        await conversations.ensure_vector_index(session, required(model), DIMENSIONS)
        await session.commit()
        index_seconds, analyze = index.seconds(), Stopwatch()
        await _vacuum()
    return {
        "messages": rows,
        "chunks": chunks,
        "vectors": vectors,
        "messages_seconds": loaded,
        "vectors_seconds": vector_seconds,
        "vector_index_seconds": index_seconds,
        "vacuum_seconds": analyze.seconds(),
    }


async def _people_and_chats(session: AsyncSession, plan: Plan) -> None:
    """A reader who is a member of every project and administers nothing, a bot, and the chats."""
    reader = _user(READER)
    bot = _user(BOT, is_service_account=True)
    role = Role(name="Scale", permissions=["view_conversations", "ingest_conversations"], issues_visibility="default")
    projects = [
        Project(key=f"SCALE{n}", identifier=f"scale-{n}", path=f"scale_{n}", name=f"Scale {n}") for n in range(PROJECTS)
    ]
    session.add_all([reader, bot, role, *projects])
    await session.flush()
    for project in projects:
        session.add(EnabledModule(project_id=project.id, name="conversations"))
        for user in (reader, bot):
            member = Member(user_id=user.id, project_id=project.id)
            session.add(member)
            await session.flush()
            session.add(MemberRole(member_id=member.id, role_id=role.id))
    source = Source(kind="telegram", name="Scale", service_account_id=bot.id, settings={"require_notice": False})
    session.add_all([source, EmbeddingModel(name=MODEL, provider="mock", model_name=MODEL, dimensions=DIMENSIONS)])
    await session.flush()
    chats = [
        {
            "project_id": projects[n % PROJECTS].id,
            "kind": "chat",
            "number": n // PROJECTS + 1,
            "title": f"Chat {n}",
            "source_id": source.id,
            "external_chat_id": f"-{1000 + n}",
        }
        for n in range(plan.conversations)
    ]
    await session.execute(insert(Conversation), chats)
    await session.commit()
    for month in plan.months:
        await conversations.ensure_partitions(session, months_ahead=0, today=month, commit=True)
    await conversations.ensure_partitions(session, commit=True)


def _user(login: str, **fields: Any) -> User:
    return User(login=login, email=f"{login}@example.invalid", display_name=login, status="active", **fields)


async def _pools(session: AsyncSession) -> None:
    """Tables in a schema of their own: the phrases, the topics and noises, the size of each chat, and its speakers."""
    for statement in (
        "SELECT setseed(0.2)",
        "CREATE SCHEMA scale",
        "CREATE UNLOGGED TABLE scale.phrases (id int PRIMARY KEY, words text NOT NULL)",
        "CREATE UNLOGGED TABLE scale.speakers (conversation_id bigint, n int, id bigint)",
        "CREATE UNLOGGED TABLE scale.chats (n int PRIMARY KEY, conversation_id bigint, project_id int, share float8)",
        "CREATE UNLOGGED TABLE scale.points (kind text, id int, v halfvec(384), PRIMARY KEY (kind, id))",
    ):
        await session.execute(text(statement))
    rng = random.Random(20)  # noqa: S311 - sample data, the same in every run
    vocabulary = [word(rank) for rank in range(VOCABULARY)]
    weights = [1 / (rank + 3) for rank in range(VOCABULARY)]
    lengths = [rng.randint(2, 14) for _ in range(PHRASES)]
    drawn = iter(rng.choices(vocabulary, weights, k=sum(lengths)))
    phrases = [{"id": n, "words": " ".join(next(drawn) for _ in range(length))} for n, length in enumerate(lengths)]
    await session.execute(text("INSERT INTO scale.phrases VALUES (:id, :words)"), phrases)
    # The chat of rank n has a share that falls with n: a few chats hold most of the messages.
    await session.execute(
        text(
            "INSERT INTO scale.chats SELECT n, id, project_id, w / sum(w) OVER () FROM (SELECT row_number() OVER"
            " (ORDER BY id) AS n, id, project_id, 1 / power(row_number() OVER (ORDER BY id) + 5, 0.7) AS w"
            " FROM conv.conversations) c"
        )
    )
    await session.execute(
        text(
            "WITH made AS (INSERT INTO conv.speakers (conversation_id, label, label_normalized, external_user_id)"
            " SELECT conversation_id, 'Person ' || s, 'person ' || s, (c.n * 10 + s)::text"
            " FROM scale.chats c, generate_series(1, :speakers) s RETURNING conversation_id, label, id)"
            " INSERT INTO scale.speakers SELECT conversation_id, substr(label, 8)::int, id FROM made"
        ),
        {"speakers": SPEAKERS},
    )
    await session.execute(
        text(
            "INSERT INTO scale.points SELECT kind, id, l2_normalize(array_agg(random() - 0.5)::halfvec(384))"
            " FROM (VALUES ('topic', CAST(:topics AS int)), ('noise', CAST(:noises AS int))) k (kind, many),"
            " LATERAL generate_series(0, many - 1) id, generate_series(1, 384) d GROUP BY kind, id"
        ),
        {"topics": TOPICS, "noises": NOISES},
    )
    await session.commit()
    await _autocommit("ANALYZE scale.phrases", "ANALYZE scale.chats", "ANALYZE scale.speakers", "ANALYZE scale.points")


async def _month(session: AsyncSession, plan: Plan, month: date) -> tuple[int, int]:
    """The messages, keys and chunks of one month; how many messages and chunks."""
    # Rows without foreign key checks: the ids come from the rows made above.
    await session.execute(text("SET LOCAL session_replication_role = replica"))
    # A row of its own for every turn: a cached one would repeat its random values.
    await session.execute(text("SET LOCAL enable_memoize = off"))
    await session.execute(text("DROP TABLE IF EXISTS scale.turns, scale.said"))
    months = len(plan.months)
    values = {"month": month, "per_month": plan.messages / months / 2, "speakers": SPEAKERS, "span": _span(month)}
    await session.execute(text(_with_ids(_TURNS)), values)
    await session.execute(text("ANALYZE scale.turns"))
    await session.execute(text(_with_ids(_SAID)), {"phrases": PHRASES})
    await session.execute(text("ANALYZE scale.said"))
    messages = await session.execute(text(_PASSAGES))
    await session.execute(text(_KEYS))
    words = str(search_vector_sql("english", text("content")).compile(compile_kwargs={"literal_binds": True}))
    chunks = await session.execute(text(_CHUNKS.replace("{words}", words)))
    await session.execute(
        text(
            "UPDATE conv.conversations c SET passage_sequence = s.last FROM (SELECT conversation_id, max(number) last"
            " FROM scale.said GROUP BY 1) s WHERE s.conversation_id = c.id"
        )
    )
    await session.commit()
    return messages.rowcount, chunks.rowcount  # type: ignore[attr-defined]


def _span(month: date) -> timedelta:
    """The part of the month that messages are spread over: 27 days, or until now in the current month."""
    return min(timedelta(days=27), max(datetime.now(UTC) - datetime.combine(month, time(), UTC), timedelta(hours=1)))


def _with_ids(statement: str) -> str:
    """*statement* with the ids a message of each time gets (``conversations.ids.uuid7_at``, in SQL)."""
    for at in ("t.at", "m.at"):
        statement = statement.replace(f"{{id of {at}}}", _ID.replace("{at}", at))
    return statement


#: A turn starts in the span of the month (``_span``), so none reaches into the next one.
_TURNS = """
CREATE UNLOGGED TABLE scale.turns AS
SELECT row_number() OVER () AS turn, c.conversation_id, c.project_id, s.id AS speaker_id, t.at, t.size,
       {id of t.at} AS chunk_id
FROM scale.chats c
CROSS JOIN LATERAL generate_series(1, greatest(1, round(c.share * CAST(:per_month AS float8)))::int) g
CROSS JOIN LATERAL (
  -- g only makes this run for every turn
  SELECT g, CAST(:month AS date)::timestamp AT TIME ZONE 'UTC'
         + random() * CAST(:span AS interval) AS at,
         1 + floor(random() * 3)::int AS size, 1 + floor(random() * :speakers)::int AS who
) t
JOIN scale.speakers s ON s.conversation_id = c.conversation_id AND s.n = t.who
"""
_SAID = """
CREATE UNLOGGED TABLE scale.said AS
SELECT m.*, {id of m.at} AS id,
       c.passage_sequence + row_number() OVER (PARTITION BY m.conversation_id ORDER BY m.at, m.turn) AS number,
       a.words || CASE WHEN m.longer THEN ' ' || b.words ELSE '' END
         -- A name, a number or a link that is said once: every fourth message has one.
         || CASE WHEN m.named THEN ' ref' || substr(md5(random()::text), 1, 8) ELSE '' END AS words
FROM (
  SELECT t.turn, t.conversation_id, t.project_id, t.speaker_id, t.chunk_id, t.at + k * interval '20 seconds' AS at,
         floor(random() * :phrases)::int AS one, floor(random() * :phrases)::int AS two, random() < 0.5 AS longer,
         random() < 0.25 AS named
  FROM scale.turns t CROSS JOIN LATERAL generate_series(0, t.size - 1) k
) m
JOIN conv.conversations c ON c.id = m.conversation_id
JOIN scale.phrases a ON a.id = m.one JOIN scale.phrases b ON b.id = m.two
"""
_PASSAGES = """
INSERT INTO conv.passages
  (kind, id, conversation_id, project_id, number, speaker_id, occurred_at, text_origin, external_id,
   ingest_batch_id, text, lock_version)
SELECT 'chat', id, conversation_id, project_id, number, speaker_id, at, 'typed', (10000000 + number)::text,
       1 + number / 200, words, 1
FROM scale.said ORDER BY id
"""
#: The messages of every tenth chat came with an imported file.
_KEYS = """
INSERT INTO conv.message_keys (conversation_id, external_id, passage_id, number, imported)
SELECT conversation_id, (10000000 + number)::text, id, number, conversation_id % 10 = 0 FROM scale.said ORDER BY id
"""
_CHUNKS = """
INSERT INTO conv.passage_chunks
  (kind, id, conversation_id, project_id, speaker_id, passage_ids, first_number, last_number,
   occurred_from, occurred_to, content, search_vector)
SELECT 'chat', chunk_id, conversation_id, project_id, speaker_id, ids, first, last, since, until, content, {words}
FROM (
  SELECT chunk_id, conversation_id, project_id, speaker_id, array_agg(id ORDER BY number) AS ids, min(number) AS first,
         max(number) AS last, min(at) AS since, max(at) AS until, string_agg(words, E'\\n' ORDER BY number) AS content
  FROM scale.said GROUP BY 1, 2, 3, 4
) turns ORDER BY chunk_id
"""


async def _totals(session: AsyncSession) -> None:
    await session.execute(text("DROP TABLE IF EXISTS scale.turns, scale.said"))
    await session.execute(
        text(
            "UPDATE conv.conversations c SET search_index_version = 1, last_message_at = (SELECT occurred_at FROM"
            " conv.passages p WHERE p.kind = 'chat' AND p.conversation_id = c.id AND p.number = c.passage_sequence)"
        )
    )
    await session.commit()


async def _vectors(session: AsyncSession, plan: Plan) -> tuple[int, float]:
    watch, made = Stopwatch(), 0
    model = await session.scalar(select(EmbeddingModel.id).where(EmbeddingModel.name == MODEL))
    for month in plan.with_vectors:
        lower, upper = month_bounds(month)
        await session.execute(text("SET LOCAL session_replication_role = replica"))
        done = await session.execute(
            text(
                "INSERT INTO conv.passage_embeddings (kind, chunk_id, model_id, project_id, embedding)"
                " SELECT 'chat', c.id, :model, c.project_id, l2_normalize(t.v + n.v * w.noise) FROM"
                " (SELECT id, project_id, floor(random() * :topics)::int AS topic, floor(random() * :noises)::int AS"
                "  noise FROM conv.passage_chunks WHERE kind = 'chat' AND id >= :lower AND id < :upper) c"
                " JOIN scale.points t ON t.kind = 'topic' AND t.id = c.topic"
                " JOIN scale.points n ON n.kind = 'noise' AND n.id = c.noise"
                " CROSS JOIN (SELECT array_fill(0.6::real, ARRAY[384])::halfvec(384) AS noise) w"
            ),
            {"model": model, "topics": TOPICS, "noises": NOISES, "lower": lower, "upper": upper},
        )
        await session.commit()
        made += done.rowcount  # type: ignore[attr-defined]
    return made, watch.seconds()


async def _vacuum() -> None:
    tables = ("conversations", "speakers", "passages", "message_keys", "passage_chunks", "passage_embeddings")
    # The checkpoint too, so that the pages of the load are not written while the reads are timed.
    await _autocommit(*(f"VACUUM (ANALYZE) conv.{table}" for table in tables), "CHECKPOINT")


async def _autocommit(*statements: str) -> None:
    """Statements that take no transaction around them."""
    async with get_engine().connect() as connection:
        plain = await connection.execution_options(isolation_level="AUTOCOMMIT")
        for statement in statements:
            await plain.execute(text(statement))
