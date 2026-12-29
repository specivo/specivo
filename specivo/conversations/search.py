"""Searching what was said in meetings and written in chats.

Two ranked lists over ``passage_chunks``, by words (:func:`by_words`) and by
meaning (:func:`by_meaning`), which core fuses with its own results, and
:func:`details` of the hits a page shows. This module names no core table:
the words arrive parsed (:class:`Words`), the query's vector computed
(:class:`Meaning`).

**Who sees what.** Every statement joins ``conversations`` under
:func:`~specivo.conversations.access.visible_conversations_clause`, so a chunk
of a conversation the reader may not open is never a hit, a count or a
candidate. The details of a page apply the rule again.

**Filters** (:class:`Filters`) are resolved once (:func:`resolve`) into ids:

- ``speaker``: ``me`` (the reader, or the person an agent acts for), the login
  or name of a user the reader may list, the name of an external participant
  they may see, or the label the speaker has in the conversation. Who a speaker is, is read
  from ``speakers`` now, not from the index;
- ``client``: chats of the client, and meetings one of its people took part in
  (listed as a participant, or a speaker of the transcript), in projects it is
  linked to now and where the reader sees its clients;
- ``conversation``, ``thread``, ``projects``, ``kinds``;
- ``since``, ``until``: when it was said. Without both, the last 12 months
  (:data:`DEFAULT_WINDOW`).

A filter that names nothing the reader can see finds nothing; it is no
error, which would tell the two apart.

**Cost.** Ranking by words reads the newest :data:`Limits.candidates` matches
per kind and language, as core's keyword search does. For a chat the times
also bound the ids, so whole months are never opened; a meeting can be
rescheduled after its passages were stored, so only its times count. Ranking
by meaning is exact while the reader's chunks in the window are few, else it
walks the model's index in rounds, within the reader's projects, and its total
is a lower bound unless a round saw every match.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pgvector.sqlalchemy import HALFVEC
from sqlalchemy import (
    CTE,
    ColumnElement,
    Integer,
    Select,
    String,
    and_,
    func,
    literal,
    literal_column,
    or_,
    select,
    true,
    union_all,
)
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects.postgresql import OID, REGCONFIG, TSQUERY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from specivo.conversations import ports
from specivo.conversations.access import acts_for_person, visible_conversations_clause
from specivo.conversations.ids import id_lower_bound
from specivo.conversations.models.conversation import KIND_MEETING, KINDS, Conversation, Thread
from specivo.conversations.models.passage import Speaker, normalize_label
from specivo.conversations.models.search import PassageChunk, PassageEmbedding
from specivo.conversations.services.chunking import TURN_MAX
from specivo.conversations.services.file_messages import in_chunk
from specivo.conversations.services.speaker_names import names_of_speakers
from specivo.core.constants import SEMANTIC_EXHAUSTED_SCORE_MARGIN
from specivo.core.sql_ids import id_in, values_in
from specivo.core.vector_partitions import vector_cast

if TYPE_CHECKING:
    from specivo.models.user import User

#: What a search without dates covers, as an answer says it: the last 12 months.
DEFAULT_WINDOW = "12m"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_ALWAYS = datetime.min.replace(tzinfo=UTC)
#: Up to so many readable conversations, a search names them instead of leaving the planner to guess.
_FEW_CONVERSATIONS = 1000
#: The speaker filter's word for the reader.
ME = "me"


@dataclass(frozen=True, slots=True)
class Language:
    """A full-text configuration (its OID), and the projects it indexes; None: every project searched."""

    config: int | None
    project_ids: tuple[int, ...] | None = None


@dataclass(frozen=True, slots=True)
class Words:
    """A parsed query: free text, issue keys as a tsquery of whole lexemes, and the languages to read them in."""

    text: str
    identifiers: str
    languages: tuple[Language, ...]


@dataclass(frozen=True, slots=True)
class Meaning:
    """A query's vector (a pgvector literal) and the model that made it; hits below ``at_least`` are none."""

    model_id: int
    dimensions: int
    vector: str
    at_least: float | None


@dataclass(frozen=True, slots=True)
class Limits:
    """How far a list goes: matches ranked by words, chunks ranked exactly, and the rounds of the vector index."""

    candidates: int
    exact: int
    rounds: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class Filters:
    """What narrows a search; see the module docstring. Times are timezone-aware, ``until`` is exclusive."""

    kinds: frozenset[str] = frozenset(KINDS)
    project_ids: frozenset[int] | None = None
    speaker: str | None = None
    client: str | None = None
    #: Kind, project id and number.
    conversation: tuple[str, int, int] | None = None
    thread_id: int | None = None
    since: datetime | None = None
    until: datetime | None = None


@dataclass(frozen=True, slots=True)
class Hit:
    kind: str
    chunk_id: uuid.UUID
    score: float


@dataclass(frozen=True, slots=True)
class Ranked:
    """The best hits, how many match per kind, and whether the count stopped before it saw every match."""

    hits: list[Hit] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    is_lower_bound: bool = False


@dataclass(frozen=True, slots=True)
class HitDetails:
    """What a result row shows. ``snippet`` marks the words with ``<mark>``; it is not escaped."""

    conversation_id: int
    project_id: int
    kind: str
    number: int
    title: str | None
    passage_number: int
    thread_id: int | None
    speaker: str | None
    occurred_at: datetime
    start_ms: int | None
    snippet: str
    #: Whether part of the turn is known only from an export file somebody imported (``services.file_messages``).
    imported: bool


@dataclass(frozen=True, slots=True)
class Scope:
    """Filters resolved for one reader; ``conversations`` holds the visibility rule."""

    kinds: tuple[str, ...]
    conversations: ColumnElement[bool]
    #: The conversations themselves while they are few: the planner cannot tell from the rule how few they are.
    conversation_ids: tuple[int, ...] | None
    #: Projects outside which nothing is visible.
    project_ids: tuple[int, ...]
    speaker_ids: tuple[int, ...] | None
    thread_id: int | None
    since: datetime
    until: datetime | None
    #: Whether no dates were asked for, so only the last 12 months were searched.
    default_window: bool


# ---------------------------------------------------------------------------
# Resolving the filters
# ---------------------------------------------------------------------------


def _a_year_before(now: datetime) -> datetime:
    leap_day = (now.month, now.day) == (2, 29)
    return now.replace(year=now.year - 1, day=28 if leap_day else now.day)


async def _searchable_projects(session: AsyncSession, reader: User, filters: Filters) -> set[int]:
    """The projects in whose conversations of the filters' kinds *reader* (and an agent's person) may search."""
    found: set[int] = set()
    for kind in sorted(filters.kinds):
        grants = await ports.access().grants(session, reader, kind)
        found |= frozenset.intersection(*(grant.project_ids for grant in grants)) if grants else frozenset()
    return found if filters.project_ids is None else found & filters.project_ids


async def _readable(session: AsyncSession, reader: User, filters: Filters) -> list[ColumnElement[bool]] | None:
    """The conversations of *filters* that *reader* may open, as clauses; None for a client they may not see."""
    where = [await visible_conversations_clause(session, reader, kinds=sorted(filters.kinds))]
    if filters.project_ids is not None:
        where.append(id_in(Conversation.project_id, filters.project_ids))
    if filters.conversation is not None:
        kind, project_id, number = filters.conversation
        where += [Conversation.kind == kind, Conversation.project_id == project_id, Conversation.number == number]
    if filters.client is not None:
        client = await ports.clients().find(session, reader, filters.client)
        if client is None:
            return None
        where += [await _of_client(session, *client), id_in(Conversation.project_id, client[1])]
    if filters.thread_id is not None:
        where.append(Conversation.id.in_(select(Thread.conversation_id).where(Thread.id == filters.thread_id)))
    return where


async def _of_client(session: AsyncSession, client_id: int, project_ids: set[int]) -> ColumnElement[bool]:
    """The client's own conversations, and the meetings its people took part in."""
    attended = await ports.clients().attended(session, client_id, project_ids)
    spoken_in = select(Speaker.conversation_id).where(id_in(Speaker.external_participant_id, attended.people))
    return or_(
        Conversation.client_id == client_id,
        and_(
            Conversation.kind == KIND_MEETING,
            or_(id_in(Conversation.id, attended.conversations), Conversation.id.in_(spoken_in)),
        ),
    )


async def resolve(session: AsyncSession, reader: User, filters: Filters) -> Scope | None:
    """*filters* as ids and clauses for *reader*; None when nothing can match.

    What the reader may not see takes the statements of what does not exist: how long
    the answer takes, or whether the query was embedded, tells them no more than the answer.
    """
    where = await _readable(session, reader, filters)
    if where is None:
        return None
    found = tuple(await session.scalars(select(Conversation.id).where(*where).limit(_FEW_CONVERSATIONS + 1)))
    if not found:
        return None
    few = found if len(found) <= _FEW_CONVERSATIONS else None
    if few is not None:
        where.append(id_in(Conversation.id, few))
    speakers = None
    if filters.speaker is not None:
        speakers = await _speaker_ids(session, await _named(session, reader, filters.speaker), where)
        if not speakers:
            return None
    default_window = filters.since is None and filters.until is None
    return Scope(
        kinds=tuple(sorted(filters.kinds)),
        conversations=and_(*where),
        conversation_ids=few,
        project_ids=tuple(sorted(await _searchable_projects(session, reader, filters))),
        speaker_ids=speakers,
        thread_id=filters.thread_id,
        since=_a_year_before(datetime.now(UTC)) if default_window else filters.since or _ALWAYS,
        until=filters.until,
        default_window=default_window,
    )


async def _named(session: AsyncSession, reader: User, wanted: str) -> ColumnElement[bool]:
    """The speakers *wanted* names now, for *reader*; :func:`_speaker_ids` keeps to conversations they may read."""
    wanted = wanted.strip()
    if wanted.lower() == ME:
        return Speaker.user_id == (acts_for_person(reader) or reader.id)
    viewers = await ports.access().viewers(session, reader)
    people = ports.people()
    user_ids = await people.users_named(session, viewers, wanted)
    external_ids = await people.externals_named(session, viewers, wanted)
    return or_(
        Speaker.label_normalized == normalize_label(wanted),
        id_in(Speaker.user_id, user_ids),
        id_in(Speaker.external_participant_id, external_ids),
    )


async def _speaker_ids(
    session: AsyncSession, named: ColumnElement[bool], where: Sequence[ColumnElement[bool]]
) -> tuple[int, ...]:
    speakers = select(Speaker.id).join(Conversation, Conversation.id == Speaker.conversation_id)
    return tuple(await session.scalars(speakers.where(named, *where)))


# ---------------------------------------------------------------------------
# Matching chunks
# ---------------------------------------------------------------------------


def _in_window(scope: Scope, kind: str) -> Iterator[ColumnElement[bool]]:
    if scope.since > _ALWAYS:
        yield PassageChunk.occurred_to >= scope.since
    if scope.until is not None:
        yield PassageChunk.occurred_from < scope.until
    yield from _in_months(scope, kind, PassageChunk.id)


def _in_months(scope: Scope, kind: str, chunk_id: Any) -> Iterator[ColumnElement[bool]]:
    """The window as bounds of a chat's chunk ids, which hold the time of the first message and choose partitions."""
    if kind == KIND_MEETING:  # its ids stay when it is rescheduled
        return
    if scope.since > _ALWAYS:
        yield chunk_id >= id_lower_bound(max(scope.since, _EPOCH + TURN_MAX) - TURN_MAX)
    if scope.until is not None:
        yield chunk_id <= id_lower_bound(max(scope.until, _EPOCH))


def _eligible(scope: Scope, kind: str, *columns: Any) -> Select[Any]:
    """The chunks of *kind* the reader may search, within the filters."""
    stmt = (
        select(*columns)
        .select_from(PassageChunk)
        .join(
            Conversation,
            and_(Conversation.id == PassageChunk.conversation_id, Conversation.kind == PassageChunk.kind),
        )
        .where(PassageChunk.kind == kind, scope.conversations, *_in_window(scope, kind))
    )
    if scope.conversation_ids is not None:
        stmt = stmt.where(id_in(PassageChunk.conversation_id, scope.conversation_ids))
    if scope.speaker_ids is not None:
        stmt = stmt.where(id_in(PassageChunk.speaker_id, scope.speaker_ids))
    if scope.thread_id is not None:
        stmt = stmt.where(PassageChunk.thread_id == scope.thread_id)
    return stmt


def _config(language: Language) -> ColumnElement[Any]:
    return sql_cast(sql_cast(literal(language.config, Integer), OID), REGCONFIG)


def _tsquery(words: Words, language: Language) -> ColumnElement[Any]:
    """One constant query per language, so the full-text index serves it."""
    keys = sql_cast(literal(words.identifiers, String), TSQUERY)
    if language.config is None:
        return keys
    said = func.plainto_tsquery(_config(language), func.specivo_fts_text(literal(words.text, String)))
    return said.op("&&")(keys) if words.identifiers else said


async def by_words(session: AsyncSession, scope: Scope, words: Words, limits: Limits, limit: int) -> Ranked:
    """The best *limit* chunks that have the words, and how many match of each kind (up to the candidates)."""
    parts = []
    for kind in scope.kinds:
        for language in words.languages:
            query = _tsquery(words, language)
            part = _eligible(
                scope,
                kind,
                PassageChunk.kind,
                PassageChunk.id,
                PassageChunk.search_vector.label("said"),
                query.label("query"),
            ).where(PassageChunk.search_vector.op("@@")(query))
            if language.project_ids is not None:
                part = part.where(id_in(PassageChunk.project_id, language.project_ids))
            parts.append(part.order_by(PassageChunk.id.desc()).limit(limits.candidates).subquery())
    if not parts:
        return Ranked()
    found = union_all(*(select(part) for part in parts)).cte("found").prefix_with("MATERIALIZED")
    rank = func.ts_rank_cd(found.c.said, found.c.query)
    best = select(found.c.kind, found.c.id, rank, _per_kind(found))
    rows = (await session.execute(best.order_by(rank.desc(), found.c.id.desc()).limit(limit))).all()
    counts = dict(rows[0][3]) if rows else {}
    hits = [Hit(kind, chunk_id, float(score)) for kind, chunk_id, score, _counts in rows]
    return Ranked(hits, counts, any(count >= limits.candidates for count in counts.values()))


def _per_kind(found: CTE) -> ColumnElement[Any]:
    """How many rows of *found* there are of each kind, as one JSON object: the same scan as the hits."""
    counted = select(found.c.kind, func.count().label("n")).group_by(found.c.kind).subquery()
    return select(func.jsonb_object_agg(counted.c.kind, counted.c.n)).scalar_subquery()


def _counted(hits: Sequence[Hit]) -> dict[str, int]:
    kinds = [hit.kind for hit in hits]
    return {kind: kinds.count(kind) for kind in dict.fromkeys(kinds)}


# ---------------------------------------------------------------------------
# Meaning
# ---------------------------------------------------------------------------

_near = aliased(PassageEmbedding, name="near")


def _closeness(meaning: Meaning) -> ColumnElement[Any]:
    """The distance, written as the model's index has it."""
    vector = sql_cast(literal(meaning.vector, String), HALFVEC(meaning.dimensions))
    return literal_column(f"({vector_cast('near.embedding', meaning.dimensions)})").op("<=>")(vector)


async def by_meaning(
    session: AsyncSession, scope: Scope, meaning: Meaning, limits: Limits, limit: int, *, counted: bool = True
) -> Ranked:
    """The best *limit* chunks near the query's vector, and how many are near enough.

    The caller prepared the transaction for scans of the vector index
    (*limits* without rounds: it cannot be scanned, every chunk is compared).
    A scan that may have missed matches is repeated in the widest round, so
    every page has the same hits and total; not *counted*, only while hits
    are missing.
    """
    eligible = union_all(
        *(_eligible(scope, kind, PassageChunk.kind, PassageChunk.id) for kind in scope.kinds)
    ).subquery("eligible")
    some = select(eligible.c.id).limit(limits.exact + 1).subquery()
    reach = int(await session.scalar(select(func.count()).select_from(some)) or 0)
    if reach == 0:
        return Ranked()
    if reach <= limits.exact or not limits.rounds:
        return await _exact(session, meaning, eligible, limit)
    ranked = Ranked()
    for candidates in limits.rounds:
        ranked = await _scan(session, scope, meaning, candidates, limit)
        if not ranked.is_lower_bound or (not counted and len(ranked.hits) >= limit):
            break
    return ranked


async def _exact(session: AsyncSession, meaning: Meaning, eligible: Any, limit: int) -> Ranked:
    chunks = select(eligible).cte("chunks").prefix_with("MATERIALIZED")
    # Each chunk's vector by its key, whatever the planner thinks of how many there are: OFFSET 0 keeps it from
    # joining all the vectors of the model instead.
    own = (
        select(_closeness(meaning).label("distance"))
        .select_from(_near)
        .where(_near.kind == chunks.c.kind, _near.chunk_id == chunks.c.id, _near.model_id == meaning.model_id)
        .offset(0)
        .correlate(chunks)
        .lateral("own")
    )
    close = select(chunks.c.kind, chunks.c.id.label("chunk_id"), own.c.distance).select_from(chunks.join(own, true()))
    if meaning.at_least is not None:
        close = close.where(1 - own.c.distance >= meaning.at_least)
    scored = close.cte("scored").prefix_with("MATERIALIZED")
    stmt = select(scored.c.kind, scored.c.chunk_id, scored.c.distance, _per_kind(scored))
    rows = (await session.execute(stmt.order_by(scored.c.distance, scored.c.chunk_id).limit(limit))).all()
    hits = [Hit(kind, chunk_id, 1 - float(distance)) for kind, chunk_id, distance, _counts in rows]
    return Ranked(hits, dict(rows[0][3]) if rows else {})


async def _scan(session: AsyncSession, scope: Scope, meaning: Meaning, candidates: int, limit: int) -> Ranked:
    """The nearest *candidates* of the reader's projects and the window, then those the reader may see."""
    distance = _closeness(meaning)
    nearest = (
        select(_near.kind, _near.chunk_id, distance.label("distance"))
        # Written out: the planner matches it with the condition of the model's partial index.
        .where(
            _near.model_id == literal_column(str(int(meaning.model_id))),
            id_in(_near.project_id, scope.project_ids),
            or_(*(and_(_near.kind == kind, *_in_months(scope, kind, _near.chunk_id)) for kind in scope.kinds)),
        )
        .order_by(distance)
        .limit(candidates)
        .cte("nearest")
        .prefix_with("MATERIALIZED")
    )
    # Joined for each kind, so the chunks are read by the candidates' keys and not all that the reader may see.
    seen = union_all(
        *(
            _eligible(scope, kind, PassageChunk.kind, PassageChunk.id, nearest.c.distance).join(
                nearest, and_(nearest.c.kind == PassageChunk.kind, nearest.c.chunk_id == PassageChunk.id)
            )
            for kind in scope.kinds
        )
    ).subquery("seen")
    rows = (await session.execute(select(seen).order_by(seen.c.distance, seen.c.id))).all()
    hits = [Hit(kind, chunk_id, 1 - float(found)) for kind, chunk_id, found in rows]
    if meaning.at_least is None:
        return Ranked(hits[:limit], _counted(hits), is_lower_bound=True)
    near = [hit for hit in hits if hit.score >= meaning.at_least]
    # One seen that is clearly not near enough: everything nearer was read.
    beyond = meaning.at_least - SEMANTIC_EXHAUSTED_SCORE_MARGIN
    return Ranked(near[:limit], _counted(near), is_lower_bound=all(hit.score >= beyond for hit in hits))


# ---------------------------------------------------------------------------
# A page of hits
# ---------------------------------------------------------------------------


async def details(
    session: AsyncSession,
    reader: User,
    keys: Sequence[tuple[str, uuid.UUID]],
    words: Words,
    *,
    headline: str,
    snippet_chars: int,
) -> dict[tuple[str, uuid.UUID], HitDetails]:
    """What the result rows of the chunks *keys* show; one the reader may no longer open is left out."""
    if not keys:
        return {}
    visible = await visible_conversations_clause(session, reader)
    rows: list[Any] = []
    for kind in sorted({kind for kind, _id in keys}):
        ids = [chunk_id for found, chunk_id in keys if found == kind]
        for language in words.languages:
            stmt = (
                select(
                    PassageChunk,
                    Conversation.number,
                    Conversation.title,
                    _snippet(words, language, headline),
                    in_chunk(),
                )
                .join(
                    Conversation,
                    and_(Conversation.id == PassageChunk.conversation_id, Conversation.kind == PassageChunk.kind),
                )
                .where(PassageChunk.kind == kind, values_in(PassageChunk.id, ids), visible)
            )
            if language.project_ids is not None:
                stmt = stmt.where(id_in(PassageChunk.project_id, language.project_ids))
            rows += (await session.execute(stmt)).all()
    names = await names_of_speakers(
        session, reader, {row[0].speaker_id for row in rows if row[0].speaker_id is not None}
    )
    return {
        (chunk.kind, chunk.id): HitDetails(
            conversation_id=chunk.conversation_id,
            project_id=chunk.project_id,
            kind=chunk.kind,
            number=number,
            title=title,
            passage_number=chunk.first_number,
            thread_id=chunk.thread_id,
            speaker=names.get(chunk.speaker_id),
            occurred_at=chunk.occurred_from,
            start_ms=chunk.start_ms,
            snippet=snippet or chunk.content[:snippet_chars],
            imported=imported,
        )
        for chunk, number, title, snippet, imported in rows
    }


def _snippet(words: Words, language: Language, headline: str) -> ColumnElement[Any]:
    """The words where they are said; for a query of issue keys alone the text's beginning."""
    if language.config is None:
        return literal(None, String)
    return func.ts_headline(_config(language), PassageChunk.content, _tsquery(words, language), headline)


__all__ = [
    "DEFAULT_WINDOW",
    "Filters",
    "Hit",
    "HitDetails",
    "Language",
    "Limits",
    "Meaning",
    "Ranked",
    "Scope",
    "Words",
    "by_meaning",
    "by_words",
    "details",
    "resolve",
]
