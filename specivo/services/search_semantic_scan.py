"""How semantic search reads its candidate chunks: through the HNSW index, limited to the reader's projects, or exactly.

Semantic search ranks in two phases (``search_service.semantic_search``): a
``nearest`` CTE picks candidate chunks by cosine distance alone, then the
outer query joins them to their live owners, applies every visibility rule
and keeps the best chunk per entity. This module builds the first phase and
runs the rounds around it.

Each embedding carries its chunk's project (``chunk_embeddings.project_id``,
kept by triggers), so the candidates are limited to the projects the reader
can read something in before anything is ranked. That copy is a prefilter
only: the outer query checks every hit against its owner as it is now (an
issue just moved, a private issue, a private note, a page whose wiki is off),
exactly as it did when the candidates came from the whole instance.

:func:`choose_scan` picks one of three ways, per search:

- **exact** when the reader's projects hold at most
  ``SEMANTIC_EXACT_MAX_CHUNKS`` embedded chunks (counted up to that
  cap through the project index): every one of them is scored, which is
  cheap at that size and finds every match. Also the way for a database
  whose pgvector cannot run iterative index scans.
- **index, filtered** for a reader whose projects hold more: pgvector's
  iterative HNSW scan applies the project condition while it walks the graph.
- **index** for an administrator searching every project: no condition.

:func:`run_rounds` then widens an index scan until enough visible results are
found: more candidates when the visible share was too small, a higher
``hnsw.max_scan_tuples`` when a filtered scan stopped at it (the reader's
projects are a small share of the instance). When the widest round still
finds too few, which happens when most of the reader's candidates fail the
search's own filters (a status, a tag, comments only, their own issues
only), one exact round scores every chunk of the reader's projects, so the
pages and the count agree. Every round runs under keyword search's statement
timeout (``search_keyword.run_bounded``); when that exact round runs out of
time the rounds' rows are returned as incomplete and the caller reports
their number as a lower bound.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, NamedTuple

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.constants import (
    SEMANTIC_CANDIDATE_GROWTH,
    SEMANTIC_EXACT_MAX_CHUNKS,
    SEMANTIC_MAX_INDEX_CANDIDATES,
    SEMANTIC_MAX_SCAN_TUPLES,
)
from specivo.models.search import EmbeddingModel
from specivo.search import vectors
from specivo.services.search_keyword import SearchTimeoutError, run_bounded

logger = logging.getLogger(__name__)

__all__ = [
    "Ranked",
    "RunRound",
    "SemanticPage",
    "total",
    "VectorScan",
    "choose_scan",
    "nearest_cte",
    "next_candidates",
    "run_rounds",
]


@dataclass(frozen=True, slots=True)
class VectorScan:
    """How one semantic search reads its candidates."""

    #: The projects whose chunks are candidates; None for every project (an administrator's global search).
    projects: list[int] | None
    #: Score every candidate chunk exactly instead of reading the index.
    exact: bool

    @property
    def by_project(self) -> bool:
        return self.projects is not None


async def choose_scan(
    session: AsyncSession, model: EmbeddingModel, projects: Sequence[int] | None
) -> VectorScan | None:
    """The scan for a reader of *projects* (None: every project); None when there is no project to read.

    Sets this transaction up for index scans (:func:`vectors.prepare_index_scan`).
    """
    if projects is not None and not projects:
        return None
    scope = None if projects is None else sorted(set(projects))
    if not await vectors.prepare_index_scan(session):
        return VectorScan(scope, exact=True)
    if scope is None:
        return VectorScan(None, exact=False)
    chunks = await vectors.count_in_projects(session, model.id, scope, cap=SEMANTIC_EXACT_MAX_CHUNKS + 1)
    return VectorScan(scope, exact=chunks <= SEMANTIC_EXACT_MAX_CHUNKS)


def nearest_cte(
    model: EmbeddingModel, cte_prefix: str, scan: VectorScan, exact_score_filter: str, *, exact: bool | None = None
) -> str:
    """The ``WITH`` clause whose ``nearest`` CTE holds the candidate chunks, scored by cosine similarity.

    Exact: every chunk of the scan's projects that clears *exact_score_filter*
    (``AND ce.score >= ...`` or empty). Index: the closest ``:candidates``
    chunks (of the scan's projects, when it has them) through the model's HNSW index.
    *cte_prefix* is ``WITH user_visibility AS (...)``, or empty for an administrator.
    *exact* overrides the scan's own way (the last round of an index scan is exact).
    """
    if scan.exact if exact is None else exact:
        body = f"""nearest AS MATERIALIZED (
                SELECT ce.chunk_id, ce.score
                FROM ({vectors.scored_sql(model, by_project=scan.by_project)}) ce
                WHERE true
                {exact_score_filter}
            )"""  # noqa: S608
    else:
        body = f"""nearest AS MATERIALIZED (
                {vectors.nearest_sql(model, by_project=scan.by_project)}
            )"""
    return f"{cte_prefix},\n            {body}" if cte_prefix else f"WITH {body}"


def scan_params(scan: VectorScan) -> dict[str, Any]:
    """The bound parameters the scan's SQL reads besides the query vector."""
    return {vectors.PROJECTS_PARAM: scan.projects} if scan.by_project else {}


def next_candidates(candidates: int, visible: int, needed: int) -> int:
    """The candidate count for the next index round, after one that read *candidates* and found *visible*."""
    if visible:
        # Widen by at least the share still missing, twice over.
        return candidates * max(SEMANTIC_CANDIDATE_GROWTH, math.ceil(2 * needed / visible))
    return candidates * SEMANTIC_CANDIDATE_GROWTH**2


@dataclass(frozen=True, slots=True)
class Ranked:
    """The visible ranked rows of a search, and whether they are all there are (up to the rows asked for)."""

    rows: list[Any]
    complete: bool = True


class SemanticPage[T](NamedTuple):
    """A page of semantic results, the total, and whether the total is only a lower bound.

    It is a lower bound when the search ran out of time before it could rank
    or count every match: the total is then the number of matches found, so
    the pages never promise more than they can show.
    """

    results: list[T]
    total: int
    total_is_lower_bound: bool = False


async def total(
    session: AsyncSession, count_sql: str, params: dict[str, Any], ranked: Ranked, needed: int, pinned: int
) -> tuple[int, bool]:
    """The total of a search whose ranked rows are *ranked*, counted by *count_sql*; True when only a lower bound.

    Not counted when fewer than *needed* rows were ranked: they are every
    match, or, when the rounds ran out of time, the matches found (a lower
    bound). On a timeout of the count, too, the rows found are the total, as
    a lower bound.
    """
    found = len(ranked.rows) + pinned
    if len(ranked.rows) < needed or not ranked.complete:
        return found, not ranked.complete
    try:
        rows = await run_bounded(session, count_sql, params)
    except SearchTimeoutError:
        logger.info("Semantic search: the count timed out; %d results reported as a lower bound", found)
        return found, True
    return int(rows[0][0]) + pinned, False


#: A function running the search statement with its parameters; True runs the exact form.
RunRound = Callable[[dict[str, Any], bool], Awaitable[Sequence[Any]]]


@dataclass(slots=True)
class _Rounds:
    """Where the rounds of one index scan stand: the candidates and tuples of the next round."""

    scan: VectorScan
    needed: int
    candidates: int
    max_scan: int = vectors.MAX_SCAN_TUPLES

    def widen(self, first: Any, visible: int, min_similarity: float | None) -> bool | None:
        """Set up the next round after one that found *visible* rows (*first* is its first row).

        True: run it. False: stop, the rows found are all there are. None: the
        widest round has run and found too few; only an exact round can tell.
        """
        lowest = first._mapping["lowest_score"]
        if min_similarity is not None and lowest is not None and lowest < min_similarity:
            # The round already reached chunks below the cut-off; wider rounds would only add chunks further away.
            return False
        if first._mapping["candidate_count"] < self.candidates:
            # The scan stopped short. Unfiltered, the index holds no more rows. Filtered, it may have
            # reached max_scan_tuples while walking other projects' vectors: let it walk further.
            if not self.scan.by_project:
                return False
            if self.max_scan >= SEMANTIC_MAX_SCAN_TUPLES:
                return None
            self.max_scan = min(self.max_scan * SEMANTIC_CANDIDATE_GROWTH, SEMANTIC_MAX_SCAN_TUPLES)
            return True
        if self.candidates >= SEMANTIC_MAX_INDEX_CANDIDATES:
            return None
        self.candidates = min(next_candidates(self.candidates, visible, self.needed), SEMANTIC_MAX_INDEX_CANDIDATES)
        return True


async def run_rounds(
    session: AsyncSession,
    scan: VectorScan,
    params: dict[str, Any],
    needed: int,
    min_similarity: float | None,
    run: RunRound,
) -> Ranked:
    """The visible ranked rows, widening an index scan until *needed* rows are visible.

    *run* executes the search statement with *params* (its exact form when
    asked) and returns its rows: a first row whose ``candidate_count`` and
    ``lowest_score`` describe the candidates read, and ``result_type`` None
    when no candidate was visible. An exact scan runs once. An index round
    that finds too few visible rows is repeated with more candidates, up to
    SEMANTIC_MAX_INDEX_CANDIDATES (the last round reads exactly that many);
    one whose filtered scan stopped short (it reached ``hnsw.max_scan_tuples``,
    or the reader's projects hold no more chunks) is repeated with four times
    the tuples, up to SEMANTIC_MAX_SCAN_TUPLES. When those are spent, one
    exact round; if it times out, the rows found so far, marked incomplete.
    A timeout of any other round is the caller's (``SearchTimeoutError``).
    """
    if scan.exact:
        params["candidates"] = None
        return Ranked((await _round(run, params, needed, exact=True))[1])
    overfetch = get_settings().search_semantic_overfetch
    rounds = _Rounds(scan, needed, min(needed * overfetch, SEMANTIC_MAX_INDEX_CANDIDATES))
    while True:
        params["candidates"] = rounds.candidates
        fetched, rows = await _round(run, params, needed, exact=False)
        max_scan = rounds.max_scan
        step = True if len(rows) >= needed else rounds.widen(fetched[0], len(rows), min_similarity)
        if len(rows) >= needed or step is False:
            return Ranked(rows)
        if step is None:
            return await _last_exact_round(run, params, needed, rows)
        if rounds.max_scan != max_scan:
            logger.debug("Semantic search scan: may visit %d tuples", rounds.max_scan)
            await vectors.set_max_scan_tuples(session, rounds.max_scan)


async def _last_exact_round(run: RunRound, params: dict[str, Any], needed: int, found: list[Any]) -> Ranked:
    """Score every chunk of the scan's projects; the rows *found* by the index, incomplete, if that times out."""
    params["candidates"] = None
    try:
        return Ranked((await _round(run, params, needed, exact=True))[1])
    except SearchTimeoutError:
        logger.info(
            "Semantic search: the exact round timed out; %d of %d results, count is a lower bound", len(found), needed
        )
        return Ranked(found, complete=False)


async def _round(run: RunRound, params: dict[str, Any], needed: int, *, exact: bool) -> tuple[list[Any], list[Any]]:
    """One round: every row the statement returned, and the visible ones among them."""
    fetched = list(await run(params, exact))
    rows = [row for row in fetched if row._mapping["result_type"] is not None]
    logger.debug(
        "Semantic search round: %s candidates, %d of %d results",
        "all" if exact else params["candidates"],
        len(rows),
        needed,
    )
    return fetched, rows
