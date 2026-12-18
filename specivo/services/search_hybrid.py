"""Hybrid search fusion: the keyword and semantic lists merged by Reciprocal Rank Fusion, and the page it gives.

``SearchService.hybrid_page`` fetches both lists; this module ranks them
together (:class:`Fused`) and holds the page type (:class:`HybridPage`).
"""

from __future__ import annotations

from collections.abc import Hashable, Sequence
from dataclasses import dataclass
from typing import NamedTuple

from specivo.core.constants import RRF_K
from specivo.schemas.search import SOURCE_TYPE_TO_DISPLAY, SearchResult, SearchResultType
from specivo.services import search_decisions


def rrf_scores[K: Hashable](fts_ids: Sequence[K], sem_ids: Sequence[K], k: int = RRF_K) -> dict[K, float]:
    """Reciprocal Rank Fusion scores of the items of two ranked lists, in order of first appearance.

    RRF score for item i = sum over lists L of: 1 / (k + rank_L(i))
    where rank_L(i) is the 1-based rank in list L (0 if absent).
    """
    scores: dict[K, float] = {}
    for rank_0, item_id in enumerate(fts_ids):
        scores[item_id] = scores.get(item_id, 0.0) + 1.0 / (k + rank_0 + 1)
    for rank_0, item_id in enumerate(sem_ids):
        scores[item_id] = scores.get(item_id, 0.0) + 1.0 / (k + rank_0 + 1)
    return scores


def rrf_fuse[K: Hashable](fts_ids: Sequence[K], sem_ids: Sequence[K], k: int = RRF_K) -> list[K]:
    """Merge two ranked ID lists using Reciprocal Rank Fusion (:func:`rrf_scores`), best first.

    Items with equal scores keep their order of first appearance.
    """
    scores = rrf_scores(fts_ids, sem_ids, k)
    return sorted(scores, key=lambda x: scores[x], reverse=True)


def empty_type_counts(*, include_all: bool = False) -> dict[str, int]:
    """Return a zeroed type_counts dict."""
    counts = {
        "issues": 0,
        "wiki": 0,
        "comments": 0,
        "attachments": 0,
        "decisions": 0,
    }
    if include_all:
        counts["all"] = 0
    return counts


class HybridPage(NamedTuple):
    """A page of hybrid results, the total and counts per type, and whether the total is only a lower bound."""

    results: list[SearchResult]
    total: int
    type_counts: dict[str, int]
    total_is_lower_bound: bool = False


#: The type_counts key of each displayed result type.
COUNT_KEY_OF_TYPE: dict[str, str] = {
    SearchResultType.ISSUE: "issues",
    SearchResultType.WIKI: "wiki",
    SearchResultType.COMMENT: "comments",
    SearchResultType.ATTACHMENT: "attachments",
    SearchResultType.DECISION: search_decisions.SCOPE,
}


def result_key(result: SearchResult) -> str:
    """The composite ``type:id`` key that tells results of different types apart."""
    return f"{result.result_type}:{result.id}"


@dataclass
class Fused:
    """The keyword and semantic lists of a hybrid search fused by RRF, pinned issues left out."""

    ranked_keys: list[str]
    scores: dict[str, float]
    results: dict[str, SearchResult]
    fts_ranks: dict[str, int]
    sem_ranks: dict[str, int]

    @classmethod
    def of(cls, fts_results: list[SearchResult], sem_results: list[SearchResult], pinned: list[SearchResult]) -> Fused:
        # The pinned issues lead; drop them from the fused lists.
        pinned_keys = {result_key(r) for r in pinned}
        fts = [r for r in fts_results if result_key(r) not in pinned_keys]
        sem = [r for r in sem_results if result_key(r) not in pinned_keys]
        fts_keys = [result_key(r) for r in fts]
        sem_keys = [result_key(r) for r in sem]
        # A result found by both sides is shown as the keyword side has it.
        results: dict[str, SearchResult] = {}
        for r in [*fts, *sem]:
            results.setdefault(result_key(r), r)
        scores = rrf_scores(fts_keys, sem_keys, RRF_K)
        return cls(
            ranked_keys=sorted(scores, key=lambda x: scores[x], reverse=True),
            scores=scores,
            results=results,
            fts_ranks={key: i + 1 for i, key in enumerate(fts_keys)},
            sem_ranks={key: i + 1 for i, key in enumerate(sem_keys)},
        )

    def _display_type(self, key: str) -> str | None:
        return SOURCE_TYPE_TO_DISPLAY.get(self.results[key].result_type)

    def type_counts(self) -> dict[str, int]:
        """Per-type counts of the fused results (not of the keyword side alone), without ``all``."""
        counts = empty_type_counts()
        for key in self.ranked_keys:
            count_key = COUNT_KEY_OF_TYPE.get(self._display_type(key) or "")
            if count_key:
                counts[count_key] += 1
        return counts

    def in_scope(self, scope: str) -> list[str]:
        """The ranked keys of *scope*'s type (all of them for ``all``)."""
        if scope == "all":
            return self.ranked_keys
        allowed = {key for key, count_key in COUNT_KEY_OF_TYPE.items() if count_key == scope}
        return [key for key in self.ranked_keys if self._display_type(key) in allowed]

    def result(self, key: str) -> SearchResult:
        """The result of *key* with its RRF score and its rank on each side."""
        r = self.results[key]
        return SearchResult(
            result_type=r.result_type,
            id=r.id,
            title=r.title,
            subtitle=r.subtitle,
            snippet=r.snippet,
            score=self.scores[key],
            project_key=r.project_key,
            fts_rank=self.fts_ranks.get(key),
            sem_rank=self.sem_ranks.get(key),
            status=r.status,
        )
