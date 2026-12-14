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

- **exact** when the reader's projects, or the chunks the search's filters
  leave, hold at most ``SEMANTIC_EXACT_MAX_CHUNKS`` embedded chunks (counted
  up to that cap): every one of them is scored, which is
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
only), one exact round scores every chunk the search may rank, so the pages
and the count agree; but only while there are at most
``SEMANTIC_EXACT_PASS_MAX_CHUNKS`` of them. Those are the chunks the search's
own filters leave when they narrow its sources (a status, a tracker, a tag, a
scope: :class:`~specivo.services.search_semantic_sql.Prefilter`), else every
chunk of the reader's projects. Past the bound the rows of the widest index
round are the result. A prefiltered search whose filters leave at most
``SEMANTIC_EXACT_MAX_CHUNKS`` chunks skips the index and ranks them exactly
from the start: a selective filter gets the true nearest results and an exact
total however large the instance. Every round runs under keyword search's
statement timeout (``search_keyword.run_bounded``); when that exact round runs
out of time the rounds' rows are the result too.

The total comes from the rounds, never from a count of every embedding: each
round's statement also reports how many visible entities its candidates hold
(``match_count``, before the page's ``LIMIT``). The rule (:class:`Ranked`):

- an exact round (the exact scan, or the last exact round) saw every match:
  its count is the total;
- an index round that read every candidate there is saw every match too: its
  lowest score is clearly below the minimum similarity
  (``SEMANTIC_EXHAUSTED_SCORE_MARGIN`` under it; the chunks after it are
  further away), or, unfiltered, it returned fewer candidates than it asked
  for (the index holds no more). Its count is the total;
- any other round only saw the closest candidates: its count is a lower
  bound (``total_is_lower_bound``). When that round filled the page before
  the widest window, one count round reads the widest window
  (``SEMANTIC_MAX_INDEX_CANDIDATES``) for a better bound, or for the exact
  total when that window turns out to hold every candidate. A filtered round
  that comes back short stopped at ``hnsw.max_scan_tuples`` (the reader's
  projects hold more chunks than the window, or the scan would be exact):
  a lower bound.

So a search reads at most the widest index window plus, for a scope of at
most ``SEMANTIC_EXACT_PASS_MAX_CHUNKS`` chunks, one exact round: its cost
does not grow with the model's store. The pages reach an exact total: rows
past the first page come from the same rounds, up to the window that counted
them, or from the same exact round.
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
    SEMANTIC_EXACT_PASS_MAX_CHUNKS,
    SEMANTIC_EXHAUSTED_SCORE_MARGIN,
    SEMANTIC_MAX_INDEX_CANDIDATES,
    SEMANTIC_MAX_SCAN_TUPLES,
)
from specivo.models.search import EmbeddingModel
from specivo.search import vectors
from specivo.services.search_keyword import SearchTimeoutError, run_bounded
from specivo.services.search_semantic_sql import Prefilter

logger = logging.getLogger(__name__)

__all__ = [
    "Ranked",
    "RunRound",
    "SemanticPage",
    "VectorScan",
    "choose_scan",
    "nearest_cte",
    "next_candidates",
    "rank",
    "run_rounds",
]


@dataclass(frozen=True, slots=True)
class VectorScan:
    """How one semantic search reads its candidates."""

    #: The projects whose chunks are candidates; None for every project (an administrator's global search).
    projects: list[int] | None
    #: Score every candidate chunk exactly instead of reading the index.
    exact: bool
    #: The embedding model searched.
    model_id: int
    #: A ``SELECT`` of the chunk ids the search's own filters leave (``search_semantic_sql.Prefilter``), or None.
    #: The exact rounds score only those; index rounds read the index as usual.
    chunks_in: str | None = None

    @property
    def by_project(self) -> bool:
        return self.projects is not None


async def choose_scan(
    session: AsyncSession,
    model: EmbeddingModel,
    projects: Sequence[int] | None,
    prefilter: Prefilter | None = None,
    params: dict[str, Any] | None = None,
) -> VectorScan | None:
    """The scan for a reader of *projects* (None: every project); None when there is no project to read.

    With a *prefilter* (the search's filters narrow its sources; *params*
    binds them), the scan is exact when the chunks it leaves number at most
    ``SEMANTIC_EXACT_MAX_CHUNKS``, whatever the size of the projects; a
    count that outlasts the search's time limit counts as too many. Sets
    this transaction up for index scans (:func:`vectors.prepare_index_scan`).
    """
    if projects is not None and not projects:
        return None
    scope = None if projects is None else sorted(set(projects))
    chunks_in = None if prefilter is None else prefilter.sql(by_project=scope is not None)
    if not await vectors.prepare_index_scan(session):
        return VectorScan(scope, exact=True, model_id=model.id, chunks_in=chunks_in)
    if chunks_in is not None:
        matching = await _count_matching(
            session, model.id, scope, chunks_in, params or {}, SEMANTIC_EXACT_MAX_CHUNKS + 1
        )
        exact = matching is not None and matching <= SEMANTIC_EXACT_MAX_CHUNKS
        return VectorScan(scope, exact=exact, model_id=model.id, chunks_in=chunks_in)
    if scope is None:
        return VectorScan(None, exact=False, model_id=model.id)
    chunks = await vectors.count_in_projects(session, model.id, scope, cap=SEMANTIC_EXACT_MAX_CHUNKS + 1)
    return VectorScan(scope, exact=chunks <= SEMANTIC_EXACT_MAX_CHUNKS, model_id=model.id)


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
                FROM ({vectors.scored_sql(model, by_project=scan.by_project, chunks_in=scan.chunks_in)}) ce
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
    """The visible ranked rows of a search, how many visible matches the deciding round saw, and whether that is all.

    *matches* is at least the number of rows. *exhaustive* is False when the
    rounds stopped before they saw every match (a lower bound): the window
    held more candidates than it read, or the exact round could not run or
    ran out of time.
    """

    rows: list[Any]
    matches: int = 0
    exhaustive: bool = True

    def missing_rows(self, needed: int) -> bool:
        """Whether fewer than *needed* rows were ranked although more may match (the rounds stopped short)."""
        return len(self.rows) < needed and not self.exhaustive

    def page[T](self, results: list[T], needed: int, pinned: int, *, counted: bool) -> SemanticPage[T]:
        """The page of *results* with the total: the matches seen and the *pinned* issues.

        Not *counted* (hybrid search reports its own total): a total of 0, and
        as the lower-bound flag whether rows are missing from the *needed*.
        """
        if not counted:
            return SemanticPage(results, 0, self.missing_rows(needed))
        return SemanticPage(results, self.matches + pinned, not self.exhaustive)


class SemanticPage[T](NamedTuple):
    """A page of semantic results, the total, and whether the total is only a lower bound.

    It is a lower bound when the rounds stopped before they saw every match
    (see the module docstring): the total is then the number of matches they
    saw, so the pages never promise more than they can show.
    """

    results: list[T]
    total: int
    total_is_lower_bound: bool = False


#: A function running the search statement with its parameters; True runs the exact form.
RunRound = Callable[[dict[str, Any], bool], Awaitable[Sequence[Any]]]


@dataclass(slots=True)
class _Rounds:
    """Where the rounds of one index scan stand: the candidates and tuples of the next round."""

    scan: VectorScan
    needed: int
    candidates: int
    min_similarity: float | None
    max_scan: int = vectors.MAX_SCAN_TUPLES

    def exhausted(self, first: Any) -> bool:
        """Whether the round whose first row is *first* read every candidate that could match.

        Its lowest score is below the cut-off by SEMANTIC_EXHAUSTED_SCORE_MARGIN
        (wider rounds would only add chunks further away; the margin covers the
        rough order of a relaxed scan), or, unfiltered, it got fewer candidates
        than it asked for (the index holds no more). A filtered round that came back
        short may have stopped at ``hnsw.max_scan_tuples``: not exhausted.
        """
        lowest = first._mapping["lowest_score"]
        cut_off = None if self.min_similarity is None else self.min_similarity - SEMANTIC_EXHAUSTED_SCORE_MARGIN
        if cut_off is not None and lowest is not None and lowest < cut_off:
            return True
        return not self.scan.by_project and first._mapping["candidate_count"] < self.candidates

    def widen(self, first: Any, visible: int) -> bool:
        """Set up the next round after one that found *visible* rows (*first* is its first row).

        False when the widest round has run.
        """
        if first._mapping["candidate_count"] < self.candidates:
            # A filtered scan stopped short: it may have reached max_scan_tuples while walking other
            # projects' vectors. Let it walk further.
            if self.max_scan >= SEMANTIC_MAX_SCAN_TUPLES:
                return False
            self.max_scan = min(self.max_scan * SEMANTIC_CANDIDATE_GROWTH, SEMANTIC_MAX_SCAN_TUPLES)
            return True
        if self.candidates >= SEMANTIC_MAX_INDEX_CANDIDATES:
            return False
        self.candidates = min(next_candidates(self.candidates, visible, self.needed), SEMANTIC_MAX_INDEX_CANDIDATES)
        return True


async def rank(
    session: AsyncSession,
    scan: VectorScan,
    params: dict[str, Any],
    needed: int,
    min_similarity: float | None,
    run: RunRound,
    *,
    count: bool = True,
) -> Ranked:
    """:func:`run_rounds` for *needed* rows, setting ``params["needed"]``; with *count*, at least one row.

    The rounds report the matches with the rows, so when the pinned issues
    fill the page one row is still ranked for the total.
    """
    params["needed"] = max(needed, 1 if count else 0)
    if not params["needed"]:
        return Ranked([])
    return await run_rounds(session, scan, params, params["needed"], min_similarity, run, count=count)


async def run_rounds(
    session: AsyncSession,
    scan: VectorScan,
    params: dict[str, Any],
    needed: int,
    min_similarity: float | None,
    run: RunRound,
    *,
    count: bool = True,
) -> Ranked:
    """The visible ranked rows, widening an index scan until *needed* rows are visible, and the matches seen.

    *run* executes the search statement with *params* (its exact form when
    asked) and returns its rows: a first row whose ``candidate_count`` and
    ``lowest_score`` describe the candidates read, ``match_count`` the visible
    entities among them, and ``result_type`` None when no candidate was
    visible. An exact scan runs once. An index round that finds too few
    visible rows is repeated with more candidates, up to
    SEMANTIC_MAX_INDEX_CANDIDATES; one whose filtered scan stopped short is
    repeated with four times the tuples, up to SEMANTIC_MAX_SCAN_TUPLES. When
    those are spent, one exact round if the scope is small enough
    (:func:`_last_exact_round`). With *count*, a page filled before the widest
    window is followed by one count round over that window (the module
    docstring has the rule). A timeout of an index round is the caller's
    (``SearchTimeoutError``).
    """
    if scan.exact:
        params["candidates"] = None
        first, rows = await _round(run, params, needed, exact=True)
        return Ranked(rows, _matches(first, rows))
    overfetch = get_settings().search_semantic_overfetch
    rounds = _Rounds(scan, needed, min(needed * overfetch, SEMANTIC_MAX_INDEX_CANDIDATES), min_similarity)
    while True:
        params["candidates"] = rounds.candidates
        first, rows = await _round(run, params, needed, exact=False)
        found = Ranked(rows, _matches(first, rows), exhaustive=rounds.exhausted(first))
        if found.exhaustive:
            return found
        if len(rows) >= needed:
            return await _count_round(run, params, rounds, found) if count else found
        max_scan = rounds.max_scan
        if not rounds.widen(first, len(rows)):
            return await _last_exact_round(session, run, params, scan, needed, found)
        if rounds.max_scan != max_scan:
            logger.debug("Semantic search scan: may visit %d tuples", rounds.max_scan)
            await vectors.set_max_scan_tuples(session, rounds.max_scan)


async def _count_round(run: RunRound, params: dict[str, Any], rounds: _Rounds, found: Ranked) -> Ranked:
    """The *found* rows with the matches of the widest window: exact when it holds every candidate, else a lower bound.

    Nothing more is read when the round that found them was already the
    widest, or when the count round runs out of time.
    """
    if rounds.candidates >= SEMANTIC_MAX_INDEX_CANDIDATES:
        return found
    rounds.candidates = SEMANTIC_MAX_INDEX_CANDIDATES
    params["candidates"] = rounds.candidates
    try:
        first, rows = await _round(run, params, rounds.needed, exact=False, what="count round")
    except SearchTimeoutError:
        logger.info("Semantic search: the count round timed out; %d matches reported as a lower bound", found.matches)
        return found
    return Ranked(found.rows, max(found.matches, _matches(first, rows)), rounds.exhausted(first))


async def _last_exact_round(
    session: AsyncSession, run: RunRound, params: dict[str, Any], scan: VectorScan, needed: int, found: Ranked
) -> Ranked:
    """Score every chunk the scan may rank, if there are at most SEMANTIC_EXACT_PASS_MAX_CHUNKS of them.

    Those are the chunks the search's filters leave (:attr:`VectorScan.chunks_in`)
    or else every chunk of the scan's projects. The rows *found* by the widest
    index round, as a lower bound, when there are more (scoring them would
    grow with the store), or counting them or the exact round times out.
    """
    cap = SEMANTIC_EXACT_PASS_MAX_CHUNKS + 1
    if scan.chunks_in is not None:
        chunks = await _count_matching(session, scan.model_id, scan.projects, scan.chunks_in, params, cap)
    else:
        chunks = await vectors.count_in_scope(session, scan.model_id, scan.projects, cap)
    if chunks is None:
        logger.info(
            "Semantic search: counting the filtered chunks timed out; %d matches reported as a lower bound",
            found.matches,
        )
        return found
    if chunks > SEMANTIC_EXACT_PASS_MAX_CHUNKS:
        logger.info(
            "Semantic search: over %d chunks to score, no exact round; %d matches reported as a lower bound",
            SEMANTIC_EXACT_PASS_MAX_CHUNKS,
            found.matches,
        )
        return found
    params["candidates"] = None
    try:
        first, rows = await _round(run, params, needed, exact=True)
    except SearchTimeoutError:
        logger.info("Semantic search: the exact round timed out; %d matches reported as a lower bound", found.matches)
        return found
    return Ranked(rows, _matches(first, rows))


async def _count_matching(
    session: AsyncSession,
    model_id: int,
    projects: Sequence[int] | None,
    chunks_in: str,
    params: dict[str, Any],
    cap: int,
) -> int | None:
    """The chunks the prefilter *chunks_in* leaves, counted up to *cap*; None when the count times out.

    The prefilter is as costly as the search's own filters, so it runs under
    the search's time limit (:func:`search_keyword.run_bounded`) like the
    search statement itself.
    """
    sql, bound = vectors.count_matching_sql(model_id, projects, chunks_in, params, cap)
    try:
        rows = await run_bounded(session, sql, bound)
    except SearchTimeoutError:
        return None
    return int(rows[0][0])


def _matches(first: Any, rows: list[Any]) -> int:
    """The visible matches among a round's candidates (``match_count``), at least its *rows*."""
    return max(int(first._mapping.get("match_count") or 0), len(rows))


async def _round(
    run: RunRound, params: dict[str, Any], needed: int, *, exact: bool, what: str = "round"
) -> tuple[Any, list[Any]]:
    """One round: its first row (what it read) and the visible rows."""
    fetched = list(await run(params, exact))
    rows = [row for row in fetched if row._mapping["result_type"] is not None]
    logger.debug(
        "Semantic search %s: %s candidates, %d of %d results",
        what,
        "all" if exact else params["candidates"],
        len(rows),
        needed,
    )
    return fetched[0], rows
