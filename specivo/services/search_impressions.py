"""Search impressions: store what each signed-in search returned, and the results its searcher opened.

A search over the web page, ``GET /api/v1/search/`` or the MCP search tool
gets a search id (:func:`new_search_id`, a UUIDv7). The caller writes the
search's ``search_query`` audit row under that id (its ``event_id``: the row
that holds the query text) and then calls :func:`record`, which stores the
page of results as refs, ranks, scores and sources, with the embedding model
and ranking set-up that produced it. No text: no query, titles, slugs or
snippets. Design: wiki "Search Impressions and Offline Evaluation Design".

What is stored, and when:

- Nothing when ``SEARCH_IMPRESSIONS_ENABLED`` is false, for an anonymous
  visitor, or when the search is scoped to a project that does not allow it.
- A project allows impressions when its ``search_impressions`` setting is
  ``true``, or when it is public and the setting is not ``false``: a private
  project stores none unless it opts in (:func:`project_allows`).
- A search over several projects keeps the results of the projects that
  allow it, at their original ranks; when it returned results and none of
  them may be kept, no row is stored.
- The write is one INSERT in a savepoint of the request's transaction; a
  failure is logged and never fails the search.

Opens: the web search page puts the search id and the rank on each result
link (``sid``, ``sr``); the item views call :func:`record_open`, which adds the
rank to ``opened`` only on the searcher's own row and only for a rank the row
holds. Agents' opens are not recorded: the replay derives them from the audit
rows of their reads (``specivo.services.search_eval``).

Rows are read only by the offline replay; the daily purge
(``specivo.services.search_impression_retention``) removes them after
``SEARCH_IMPRESSION_RETENTION_DAYS``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel
from sqlalchemy import ColumnElement, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.constants import RRF_K, SEARCH_HYBRID_PREFETCH_LIMIT
from specivo.core.error_text import describe_error
from specivo.models.project import Project
from specivo.models.search_impression import ACTOR_AGENT, ACTOR_PERSON, SearchImpression
from specivo.models.user import User
from specivo.schemas.search import SearchResult
from specivo.services.search_trace import SearchTrace

logger = logging.getLogger(__name__)

#: The key of ``projects.settings`` that opts a project in (``true``) or out (``false``).
PROJECT_SETTING_KEY = "search_impressions"
#: The highest rank an open may name (a page never goes deeper than the search's offset cap plus a page).
MAX_OPEN_RANK = 20_000
#: Opens kept per impression: enough for anyone working through a page, bounded against a scripted loop.
MAX_OPENS = 100

SOURCE_KEYWORD = "keyword"
SOURCE_SEMANTIC = "semantic"
SOURCE_BOTH = "both"


def new_search_id() -> uuid.UUID:
    """A new search id: the impression's key and its audit row's ``event_id``."""
    return uuid.uuid7()


def project_allows(is_public: bool, settings: Mapping[str, Any] | None) -> bool:
    """Whether a project's searches and results may be stored: opted in, or public and not opted out.

    The setting is ``true``, ``false``, or absent/``null`` (follow the visibility); any other value
    stores nothing.
    """
    value = (settings or {}).get(PROJECT_SETTING_KEY)
    if value is None:
        return is_public
    return value is True


def project_setting(settings: Mapping[str, Any] | None) -> bool | None:
    """The project's own choice (``True``/``False``), or None when it follows the default for its visibility."""
    value = (settings or {}).get(PROJECT_SETTING_KEY)
    return value if isinstance(value, bool) else None


def actor_kind(user: User) -> str:
    """``agent`` for an account that works for a person or a service account, else ``person``."""
    return ACTOR_AGENT if user.works_for_id is not None or user.is_service_account else ACTOR_PERSON


def ref_of(result: SearchResult) -> str:
    """The stable ref of a result: its type and id (``issue:12``), a passage's own ref; never its title."""
    if result.ref is not None:
        return result.ref
    return f"{result.result_type}:{result.id}"


def source_of(result: SearchResult, mode: str) -> str:
    """Which side found *result*: keyword, semantic, or both (a hybrid hit on both lists)."""
    if mode == "semantic":
        return SOURCE_SEMANTIC
    if mode != "hybrid":
        return SOURCE_KEYWORD
    if result.fts_rank is not None and result.sem_rank is not None:
        return SOURCE_BOTH
    return SOURCE_SEMANTIC if result.sem_rank is not None else SOURCE_KEYWORD


def ranking_hash(mode: str, min_similarity: float | None) -> str:
    """A short hash of what ranked the results besides the model: the mode, RRF k, prefetch and threshold."""
    config = {
        "mode": mode,
        "rrf_k": RRF_K,
        "prefetch": SEARCH_HYBRID_PREFETCH_LIMIT,
        "min_similarity": min_similarity,
    }
    return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()[:16]


@dataclass(slots=True)
class SearchRecord:
    """One search to store: where it came from, what it asked, and the page it returned."""

    search_id: uuid.UUID
    channel: str
    mode: str
    scope: str
    results: Sequence[SearchResult]
    total: int
    offset: int = 0
    project_id: int | None = None
    #: The names of the filters in use (never their values).
    filters: list[str] = field(default_factory=list)
    trace: SearchTrace = field(default_factory=SearchTrace)
    agent_session_id: int | None = None


def enabled() -> bool:
    """Whether the instance stores impressions at all (``SEARCH_IMPRESSIONS_ENABLED``)."""
    return get_settings().search_impressions_enabled


async def _allowed_keys(session: AsyncSession, keys: set[str], project_id: int | None) -> tuple[set[str], bool]:
    """The project keys among *keys* that allow impressions, and whether the scope project does."""
    conditions: list[ColumnElement[bool]] = []
    if keys:
        conditions.append(Project.key.in_(keys))
    if project_id is not None:
        conditions.append(Project.id == project_id)
    if not conditions:
        return set(), True
    rows = (
        await session.execute(
            select(Project.id, Project.key, Project.is_public, Project.settings).where(or_(*conditions))
        )
    ).all()
    allowed = {row.key for row in rows if project_allows(row.is_public, row.settings)}
    scope_ok = project_id is None or any(row.id == project_id and row.key in allowed for row in rows)
    return allowed, scope_ok


def _entries(record: SearchRecord, allowed: set[str]) -> list[dict[str, Any]]:
    return [
        {
            "ref": ref_of(result),
            "rank": record.offset + index,
            "score": round(float(result.score), 6),
            "source": source_of(result, record.mode),
        }
        for index, result in enumerate(record.results, start=1)
        if result.project_key in allowed
    ]


async def record(session: AsyncSession, user: User, search: SearchRecord) -> bool:
    """Store *search* for *user* when the settings allow it; True when a row was written.

    Best effort: a failure is logged (its class only) and leaves the caller's transaction usable.
    """
    if not enabled() or user.is_anonymous or search.trace.failed:
        return False
    # The caller's pending rows (the search's audit row) flush here, outside the guard, so their
    # failure surfaces as itself instead of as a lost impression.
    await session.flush()
    try:
        async with session.begin_nested():
            allowed, scope_ok = await _allowed_keys(
                session, {result.project_key for result in search.results}, search.project_id
            )
            entries = _entries(search, allowed)
            if not scope_ok or (search.results and not entries):
                return False
            session.add(
                SearchImpression(
                    id=search.search_id,
                    user_id=user.id,
                    agent_session_id=search.agent_session_id,
                    project_id=search.project_id,
                    model_id=search.trace.model_id,
                    model_fingerprint=search.trace.model_fingerprint,
                    actor_kind=actor_kind(user),
                    channel=search.channel,
                    mode=search.mode,
                    scope=search.scope,
                    filters=sorted(search.filters)[:20],
                    page_offset=search.offset,
                    total=search.total if len(entries) == len(search.results) else None,
                    ranking_hash=ranking_hash(search.mode, search.trace.min_similarity),
                    results=entries,
                )
            )
    except Exception as exc:  # noqa: BLE001 - best effort: an impression never fails the search it records
        logger.warning("Could not store a search impression: %s", describe_error(exc))
        return False
    return True


def filter_names(filters: BaseModel | None) -> list[str]:
    """The names of the filters in use (never their values)."""
    if filters is None:
        return []
    return [name for name, value in filters.model_dump().items() if value is not None]


async def log_search(
    session: AsyncSession,
    user: User,
    query: str,
    audit: Callable[[uuid.UUID], Awaitable[None]],
    build: Callable[[uuid.UUID], SearchRecord],
) -> uuid.UUID | None:
    """The audit row of a signed-in user's search and, for a ranked one, its impression under one id.

    *audit* writes the channel's ``search_query`` audit row with the id as its
    ``event_id`` (the row that holds the query text); *build* makes the record
    to store. A filter listing (no *query*) is audited but is no impression.
    Returns the search id when an impression was stored, else None.
    """
    search_id = new_search_id()
    await audit(search_id)
    if not query.strip():
        return None
    return search_id if await record(session, user, build(search_id)) else None


def _parse_open(sid: str | None, rank: str | None) -> tuple[uuid.UUID, int] | None:
    if not sid or not rank or len(sid) > 36 or len(rank) > 6:
        return None
    try:
        search_id = uuid.UUID(sid)
        position = int(rank)
    except ValueError:
        return None
    if not 1 <= position <= MAX_OPEN_RANK:
        return None
    return search_id, position


_RECORD_OPEN = text(
    """
    UPDATE search_impressions
    SET opened = array_append(opened, CAST(:rank AS smallint))
    WHERE id = :search_id
      AND user_id = :user_id
      AND NOT (CAST(:rank AS smallint) = ANY (opened))
      AND cardinality(opened) < :max_opens
      AND EXISTS (
          SELECT 1 FROM jsonb_array_elements(results) AS entry
          WHERE (entry ->> 'rank')::int = :rank
            AND (entry ->> 'ref' = ANY (CAST(:refs AS text[]))
                 OR split_part(entry ->> 'ref', ':', 1) = ANY (CAST(:kinds AS text[])))
      )
    """
)


async def record_open(
    session: AsyncSession,
    user: User,
    sid: str | None,
    rank: str | None,
    *,
    refs: Sequence[str],
    kinds: Sequence[str] = (),
) -> bool:
    """Note that *user* opened the result at *rank* of their search *sid*; True when it was recorded.

    *sid* and *rank* come from the result link's query string as given: anything
    malformed, a search of somebody else, or a rank the stored page does not hold
    records nothing. The entry at *rank* must also be the item the page shows:
    one of *refs* (``issue:12``), or of the ref types in *kinds* (a comment opens
    its issue's page). Best effort, like :func:`record`.
    """
    parsed = _parse_open(sid, rank)
    if parsed is None or not enabled() or user.is_anonymous:
        return False
    search_id, position = parsed
    await session.flush()
    try:
        async with session.begin_nested():
            result = await session.execute(
                _RECORD_OPEN,
                {
                    "search_id": search_id,
                    "user_id": user.id,
                    "rank": position,
                    "max_opens": MAX_OPENS,
                    "refs": list(refs),
                    "kinds": list(kinds),
                },
            )
    except Exception as exc:  # noqa: BLE001 - best effort: an open never fails the page it was seen on
        logger.warning("Could not record a search open: %s", describe_error(exc))
        return False
    return bool(getattr(result, "rowcount", 0))
