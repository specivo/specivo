"""Pydantic schemas for full-text search (M2.3, M7.3)."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from specivo.core.constants import SEARCH_COUNT_CAP
from specivo.schemas.common import PaginatedResponse
from specivo.schemas.links import LinkGraphOut


class SearchResultType(StrEnum):
    """Canonical display types for search results.

    These are the types used in RRF keys, templates, and API responses.
    Storage types in ``search_sources.source_type`` may differ (e.g.
    ``wiki_page`` in DB → ``wiki`` for display). See :class:`SearchSourceType`
    for the storage-layer values.
    """

    ISSUE = "issue"
    WIKI = "wiki"
    COMMENT = "comment"
    ATTACHMENT = "attachment"
    DECISION = "decision"


class SearchSourceType(StrEnum):
    """Storage-layer source_type values as written to ``search_sources.source_type``.

    These are the raw DB values. They differ from :class:`SearchResultType`
    for wiki (``wiki_page`` vs ``wiki``) and comments (``journal`` vs
    ``comment``). Use this enum wherever raw SQL references ``source_type``
    column values or where ``EmbeddingService`` / backfill code writes to
    ``SearchSource.source_type``.
    """

    ISSUE = "issue"
    WIKI_PAGE = "wiki_page"
    JOURNAL = "journal"
    ATTACHMENT = "attachment"
    DECISION = "decision"


#: Map DB source_type values to canonical display types.
SOURCE_TYPE_TO_DISPLAY: dict[str, SearchResultType] = {
    SearchSourceType.ISSUE.value: SearchResultType.ISSUE,
    SearchSourceType.WIKI_PAGE.value: SearchResultType.WIKI,
    "wiki": SearchResultType.WIKI,
    SearchSourceType.JOURNAL.value: SearchResultType.COMMENT,
    "comment": SearchResultType.COMMENT,
    SearchSourceType.ATTACHMENT.value: SearchResultType.ATTACHMENT,
    SearchSourceType.DECISION.value: SearchResultType.DECISION,
}


class SearchResult(BaseModel):
    """A single search result: an issue, a wiki page, a comment, an attachment or a decision.

    A decision's ``title`` is its ref (``decision:ACME/12``), ``subtitle`` its
    title, and ``status`` its status (``proposed``, ``accepted``,
    ``superseded`` or ``rejected``), read when the search runs.
    """

    result_type: str
    id: int
    title: str
    subtitle: str | None = None
    snippet: str | None = None
    score: float
    project_key: str
    status: str | None = Field(default=None, description="A decision's status; null for the other result types.")
    fts_rank: int | None = None
    sem_rank: int | None = None
    links: LinkGraphOut | None = Field(
        default=None,
        description=(
            "With expand=1, on the top 5 issue and wiki page hits: their neighbours in the link graph, one hop "
            "(links, backlinks, relations, parent, children, tags, version, sprint, assignee, commits), at most "
            "10, only what you may see. Tags, versions and other structured nodes are leaves with a degree."
        ),
    )


class SearchResponse(PaginatedResponse[SearchResult]):
    """Paginated search results."""

    total_is_lower_bound: bool = Field(
        default=False,
        description=(
            f"True when keyword search stopped counting at {SEARCH_COUNT_CAP} matches: "
            f"total_count is then {SEARCH_COUNT_CAP} and there are more (shown as {SEARCH_COUNT_CAP}+). "
            "Also true when semantic or hybrid search stopped before it saw every match (shown as N+): "
            "total_count is then the number of matches it saw, and there may be more. Semantic search "
            "counts the matches among the closest candidates the vector index returns (up to 10,000); "
            "hybrid search counts the fused results of its two prefetched lists."
        ),
    )


def count_is_lower_bound(count: int) -> bool:
    """Whether a keyword-search count stopped at the cap, so there are more matches than it says."""
    return count > SEARCH_COUNT_CAP


def count_label(count: int, *, capped: bool) -> str:
    """A search count as shown: ``1000+`` past the cap when keyword search made it (*capped*), else the number.

    Only keyword search stops counting at the cap; filter and tag listings
    count exactly. Semantic and hybrid search say themselves when their count
    is a lower bound (shown ``N+``, see ``total_is_lower_bound``).
    """
    return f"{SEARCH_COUNT_CAP}+" if capped and count_is_lower_bound(count) else str(count)


class SearchFilters(BaseModel):
    """Metadata filters for issue search results."""

    tracker_id: int | None = None
    status_id: int | None = None
    priority_id: int | None = None
    assigned_to_id: int | None = None
    author_id: int | None = None
    category_id: int | None = None
    fixed_version_id: int | None = None
    created_after: datetime | None = None
    created_before: datetime | None = None
    updated_after: datetime | None = None
    updated_before: datetime | None = None
    metadata: dict[str, Any] | None = None
    #: Real-tag names to filter by (case-insensitive). Multiple names combine
    #: with AND logic (the entity must carry every named tag). Tags are matched
    #: by name, not id, so the filter spans projects.
    tag_names: list[str] | None = None
