"""One search over core content and conversations: the entry point of the REST API, the web page and the MCP tool.

Core content (issues, wiki pages, comments, attachments, decisions) is ranked
by :class:`~specivo.services.search_service.SearchService`, passages of
meetings and chats by :class:`~specivo.services.search_passages.PassageSearch`:
two schemas, never joined. The two ranked lists are merged by score, which
both sides compute alike: ``ts_rank_cd`` for keywords, cosine similarity for
meaning, reciprocal rank for hybrid. Issues the query names by reference stay
first.

- Scope ``all`` searches both sides, ``conversations``, ``meetings`` and
  ``chats`` only passages, any other scope only core content.
- A passage filter (``speaker``, ``client``, dates, ...) leaves only passages
  in the results; an issue or tag filter leaves only core content. Both
  together, or a filter that does not fit the scope, are refused.
- The counts per type hold only types that were counted: one that the scope
  left out has no count, not zero.
- ``window`` says that passages were searched for the last 12 months only,
  because no date was given.

Callers that use search for something else (``who_knows``, the evaluations)
keep calling ``SearchService`` and get no passages.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.exceptions import ValidationError
from specivo.models.user import User
from specivo.schemas.search import SearchFilters, SearchResult
from specivo.services.search_hybrid import rrf_scores
from specivo.services.search_passages import (
    COUNT_KEYS,
    KINDS_OF_SCOPE,
    PREFETCH,
    PassageFilters,
    PassageSearch,
    RankedPassages,
)
from specivo.services.search_service import SearchService

_core = SearchService()
_NO_PASSAGES = {"meetings": 0, "chats": 0, "all": 0}


@dataclass(frozen=True, slots=True)
class SearchRequest:
    """One search. *project_ids*: None for every project the reader can open."""

    query: str
    mode: str = "keyword"
    scope: str = "all"
    project_ids: list[int] | None = None
    offset: int = 0
    limit: int = 25
    filters: SearchFilters | None = None
    passages: PassageFilters = field(default_factory=PassageFilters)


@dataclass(frozen=True, slots=True)
class SearchPage:
    """A page of results, the total, the counts per type (none for semantic search), and what the total leaves out."""

    results: list[SearchResult]
    total: int
    type_counts: dict[str, int]
    total_is_lower_bound: bool = False
    window: str | None = None


def check_filters(scope: str, passages: PassageFilters, filters: SearchFilters | None) -> None:
    """422 for filters that no result of *scope* could satisfy together."""
    names = passages.names()
    if names and scope != "all" and scope not in KINDS_OF_SCOPE:
        raise ValidationError(
            f"{names[0]} filters meetings and chats; it does not go with scope={scope}", field=names[0]
        )
    if filters is not None and (names or scope in KINDS_OF_SCOPE):
        raise ValidationError("Issue and tag filters do not apply to meetings and chats", field=(names or ["scope"])[0])


async def search(session: AsyncSession, user: User, request: SearchRequest) -> SearchPage:
    """Run *request* for *user*; see the module docstring."""
    check_filters(request.scope, request.passages, request.filters)
    only_passages = request.scope in KINDS_OF_SCOPE or bool(request.passages.names())
    passages = None
    if only_passages or (request.scope == "all" and request.filters is None):
        passages = await PassageSearch.of(
            session, user, request.query, request.scope, request.passages, request.project_ids
        )
    if passages is None:
        if only_passages:
            return SearchPage([], 0, _sought(_NO_PASSAGES, request), window=_window_asked(request))
        return await _only_core(session, user, request)

    # Each side gives every row up to the end of the page: which of them are on it is known after the merge.
    needed = request.offset + request.limit
    core = SearchPage([], 0, {})
    if not only_passages:
        core = await _core_page(session, user, request, 0, 3 * PREFETCH if request.mode == "hybrid" else needed)
    found = await _ranked(session, passages, request, needed)
    page = await _merged(session, passages, core.results, found, request)
    counts = _all_of({**core.type_counts, **_NO_PASSAGES, **found.counts})
    return SearchPage(
        page,
        core.total + sum(found.counts.values()),
        {} if request.mode == "semantic" else _sought(counts, request),
        core.total_is_lower_bound or found.is_lower_bound,
        conversations.SEARCH_DEFAULT_WINDOW if passages.default_window else None,
    )


async def _only_core(session: AsyncSession, user: User, request: SearchRequest) -> SearchPage:
    page = await _core_page(session, user, request, request.offset, request.limit)
    if request.scope == "all" and request.filters is None:
        return replace(page, type_counts=_with_passages(page.type_counts))
    if request.scope == "all":  # with a filter that passages cannot match, so they were not searched
        return page
    if request.mode == "hybrid":  # both of its lists were fetched within the scope
        return replace(page, type_counts=_sought(page.type_counts, request))
    if request.filters is not None:
        return page
    # Without the passages, which were not searched, there is no count of everything.
    return replace(page, type_counts={name: count for name, count in page.type_counts.items() if name != "all"})


def _sought(counts: dict[str, int], request: SearchRequest) -> dict[str, int]:
    """*counts* without the types that the scope, or the filter for one kind of conversation, left out."""
    if request.scope not in ("all", "conversations"):
        return {name: count for name, count in counts.items() if name == request.scope}
    if request.passages.kind is not None:
        return {name: count for name, count in counts.items() if name in ("all", COUNT_KEYS[request.passages.kind])}
    return counts


def _window_asked(request: SearchRequest) -> str | None:
    dated = request.passages.since is not None or request.passages.until is not None
    return None if dated else conversations.SEARCH_DEFAULT_WINDOW


def _with_passages(counts: dict[str, int]) -> dict[str, int]:
    """The counts say zero, not nothing, when the reader has no conversations; semantic search has no counts."""
    return {**counts, "meetings": 0, "chats": 0} if counts else counts


def _all_of(counts: dict[str, int]) -> dict[str, int]:
    return {**counts, "all": sum(count for name, count in counts.items() if name != "all")}


async def _core_page(session: AsyncSession, user: User, request: SearchRequest, offset: int, limit: int) -> SearchPage:
    common: dict[str, Any] = {
        "user": user,
        "project_ids": request.project_ids,
        "scope": request.scope,
        "offset": offset,
        "limit": limit,
        "filters": request.filters,
    }
    if request.mode == "semantic":
        page = await _core.semantic_search(session, request.query, **common)
        return SearchPage(page.results, page.total, {}, page.total_is_lower_bound)
    if request.mode == "hybrid":
        return SearchPage(*await _core.hybrid_page(session, request.query, **common))
    return SearchPage(*await _core.search(session, request.query, **common))


@dataclass(frozen=True, slots=True)
class _Found:
    """The passages of one search, best first: their score and their rank on each side."""

    scores: dict[conversations.ChunkKey, float]
    counts: dict[str, int]
    is_lower_bound: bool = False
    fts_ranks: dict[conversations.ChunkKey, int] = field(default_factory=dict)
    sem_ranks: dict[conversations.ChunkKey, int] = field(default_factory=dict)


def _keys(ranked: RankedPassages) -> list[conversations.ChunkKey]:
    return [(hit.kind, hit.chunk_id) for hit in ranked.hits]


async def _ranked(session: AsyncSession, passages: PassageSearch, request: SearchRequest, needed: int) -> _Found:
    if request.mode != "hybrid":
        if request.mode == "semantic":
            ranked = await passages.by_meaning(session, request.query, needed)
        else:
            ranked = await passages.by_words(session, needed)
        # Keyword counts say themselves when they stopped at the cap, as those of core content do.
        bound = ranked.is_lower_bound and request.mode == "semantic"
        return _Found({(hit.kind, hit.chunk_id): hit.score for hit in ranked.hits}, ranked.counts, bound)
    words = await passages.by_words(session, PREFETCH)
    meaning = await passages.by_meaning(session, request.query, PREFETCH, counted=False)
    scores = rrf_scores(_keys(words), _keys(meaning))
    counts: dict[str, int] = {}
    for kind, _chunk_id in scores:
        name = "meetings" if kind == conversations.KIND_MEETING else "chats"
        counts[name] = counts.get(name, 0) + 1
    return _Found(
        scores=scores,
        counts=counts,
        is_lower_bound=max(len(words.hits), len(meaning.hits)) >= PREFETCH,
        fts_ranks={key: rank for rank, key in enumerate(_keys(words), start=1)},
        sem_ranks={key: rank for rank, key in enumerate(_keys(meaning), start=1)},
    )


async def _merged(
    session: AsyncSession, passages: PassageSearch, core: list[SearchResult], found: _Found, request: SearchRequest
) -> list[SearchResult]:
    """The requested page of both lists by score, core content first among equals, and pinned issues before all."""
    ranked: list[tuple[bool, float, SearchResult | conversations.ChunkKey]] = [
        (not result.pinned, -result.score, result) for result in core
    ]
    ranked += [(True, -score, key) for key, score in found.scores.items()]
    ranked.sort(key=lambda item: item[:2])
    page = [item for _late, _score, item in ranked[request.offset : request.offset + request.limit]]
    rows = await passages.rows(session, [item for item in page if not isinstance(item, SearchResult)])
    results: list[SearchResult] = []
    for item in page:
        if isinstance(item, SearchResult):
            results.append(item)
        elif item in rows:
            ranks = {"fts_rank": found.fts_ranks.get(item), "sem_rank": found.sem_ranks.get(item)}
            results.append(rows[item].model_copy(update={"score": found.scores[item], **ranks}))
    return results
