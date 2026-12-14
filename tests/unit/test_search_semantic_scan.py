"""The rounds of semantic search: the candidates and tuples each index round reads, when they stop, and the total.

The total rule (``search_semantic_scan``): exact from an exact round or from an
index round that read every candidate there is (below the cut-off, or an
unfiltered index that ran dry); otherwise a lower bound, counted over the
widest window when the page filled before it. The last exact round runs only
over a scope of at most ``SEMANTIC_EXACT_PASS_MAX_CHUNKS`` chunks.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from specivo.core.config import get_settings
from specivo.core.constants import SEMANTIC_EXACT_PASS_MAX_CHUNKS
from specivo.search import vectors
from specivo.services import search_semantic_scan as scan_module
from specivo.services.search_keyword import SearchTimeoutError
from specivo.services.search_semantic_scan import (
    Ranked,
    VectorScan,
    choose_scan,
    next_candidates,
    run_rounds,
    scan_params,
)
from specivo.services.search_semantic_sql import Prefilter

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("candidates", "visible", "needed", "expected"),
    [
        (40, 0, 10, 640),  # nothing visible: sixteen times as many
        (40, 5, 10, 160),  # half found: at least four times
        (40, 1, 10, 800),  # a tenth found: twice the share still missing
        (400, 99, 100, 1600),
    ],
)
def test_next_round_widens_by_the_missing_share(candidates: int, visible: int, needed: int, expected: int) -> None:
    assert next_candidates(candidates, visible, needed) == expected


def test_only_a_scan_limited_to_projects_binds_them() -> None:
    assert scan_params(VectorScan(None, exact=False, model_id=1)) == {}
    assert scan_params(VectorScan([3, 5], exact=True, model_id=1)) == {"vector_projects": [3, 5]}
    assert VectorScan([], exact=True, model_id=1).by_project


# ---------------------------------------------------------------------------
# Rounds, with a fake statement
# ---------------------------------------------------------------------------


class _Row:
    def __init__(self, **values: Any) -> None:
        self._mapping = values


def _answer(candidate_count: int, visible: int, lowest: float = 0.5, matches: int | None = None) -> list[_Row]:
    """The rows of one round: *visible* results of *matches* (default: as many), or the one empty row."""
    shown = matches if matches is not None else visible
    rows = [
        _Row(candidate_count=candidate_count, lowest_score=lowest, result_type="issue", match_count=shown)
        for _ in range(visible)
    ]
    return rows or [_Row(candidate_count=candidate_count, lowest_score=lowest, result_type=None, match_count=None)]


@dataclass
class _Outcome:
    rows: int
    matches: int
    exhaustive: bool
    asked: list[Any] = field(default_factory=list)
    limits: list[int] = field(default_factory=list)


async def _rounds(
    monkeypatch: pytest.MonkeyPatch,
    scan: VectorScan,
    answers: list[list[_Row] | None],
    min_similarity: float | None = None,
    *,
    scope_chunks: int = 0,
    count: bool = True,
) -> _Outcome:
    """Run the rounds against *answers* (None: the round times out); the scope holds *scope_chunks* chunks.

    The outcome holds the candidates asked (None for an exact round) and the tuple limits set.
    """
    asked: list[Any] = []
    limits: list[int] = []

    async def run(params: dict[str, Any], exact: bool) -> list[_Row]:
        assert exact == (params["candidates"] is None)
        asked.append(params["candidates"])
        answer = answers[len(asked) - 1]
        if answer is None:
            raise SearchTimeoutError
        return answer

    async def set_limit(_session: Any, tuples: int) -> None:
        limits.append(tuples)

    async def count_in_scope(_session: Any, model_id: int, projects: Any, cap: int) -> int:
        assert (model_id, projects, cap) == (scan.model_id, scan.projects, SEMANTIC_EXACT_PASS_MAX_CHUNKS + 1)
        return min(scope_chunks, cap)

    monkeypatch.setattr(scan_module.vectors, "set_max_scan_tuples", set_limit)
    monkeypatch.setattr(scan_module.vectors, "count_in_scope", count_in_scope)
    monkeypatch.setattr(get_settings(), "search_semantic_overfetch", 4)
    ranked = await run_rounds(None, scan, {}, 10, min_similarity, run, count=count)  # type: ignore[arg-type]
    return _Outcome(len(ranked.rows), ranked.matches, ranked.exhaustive, asked, limits)


def _scan(projects: list[int] | None, *, exact: bool = False) -> VectorScan:
    return VectorScan(projects, exact=exact, model_id=7)


async def test_an_exact_scan_runs_once_and_counts_every_match(monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = await _rounds(monkeypatch, _scan([1], exact=True), [_answer(5000, 10, matches=321)])
    assert (outcome.rows, outcome.matches, outcome.exhaustive, outcome.asked) == (10, 321, True, [None])


async def test_a_filtered_scan_that_stops_short_may_visit_more_tuples(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = [_answer(12, 2), _answer(30, 6), _answer(40, 10, matches=12), _answer(10_000, 10, matches=50)]
    outcome = await _rounds(monkeypatch, _scan([1]), answers)
    assert (outcome.rows, outcome.asked) == (10, [40, 40, 40, 10_000])
    assert outcome.limits == [vectors.MAX_SCAN_TUPLES * 4, vectors.MAX_SCAN_TUPLES * 16]
    # The count round read the widest window, which still held more candidates: a lower bound.
    assert (outcome.matches, outcome.exhaustive) == (50, False)


async def test_past_the_tuple_ceiling_one_exact_round_follows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scan_module, "SEMANTIC_MAX_SCAN_TUPLES", vectors.MAX_SCAN_TUPLES * 4)
    answers = [_answer(3, 1), _answer(5, 2), _answer(9, 7)]
    outcome = await _rounds(monkeypatch, _scan([1]), answers, scope_chunks=60_000)
    assert (outcome.rows, outcome.matches, outcome.exhaustive) == (7, 7, True)
    assert (outcome.asked, outcome.limits) == ([40, 40, None], [vectors.MAX_SCAN_TUPLES * 4])


async def test_an_unfiltered_scan_that_stops_short_has_read_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = await _rounds(monkeypatch, _scan(None), [_answer(12, 2)])
    assert (outcome.rows, outcome.matches, outcome.exhaustive, outcome.asked) == (2, 2, True, [40])


async def test_rounds_widen_up_to_the_candidate_cap_then_one_exact_round(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scan_module, "SEMANTIC_MAX_INDEX_CANDIDATES", 1000)
    answers = [_answer(40, 0), _answer(640, 1), _answer(1000, 2), _answer(4000, 6)]
    outcome = await _rounds(monkeypatch, _scan([1]), answers, scope_chunks=60_000)
    assert (outcome.rows, outcome.matches, outcome.exhaustive, outcome.asked) == (6, 6, True, [40, 640, 1000, None])


async def test_an_unfiltered_scan_at_the_cap_also_ends_with_an_exact_round(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scan_module, "SEMANTIC_MAX_INDEX_CANDIDATES", 100)
    answers = [_answer(40, 0), _answer(100, 1), _answer(5000, 3)]
    outcome = await _rounds(monkeypatch, _scan(None), answers, scope_chunks=5000)
    assert (outcome.rows, outcome.exhaustive, outcome.asked) == (3, True, [40, 100, None])


async def test_a_timed_out_exact_round_leaves_the_index_rows_as_a_lower_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scan_module, "SEMANTIC_MAX_INDEX_CANDIDATES", 100)
    answers = [_answer(40, 0), _answer(100, 2), None]
    outcome = await _rounds(monkeypatch, _scan([1]), answers, scope_chunks=60_000)
    assert (outcome.rows, outcome.matches, outcome.exhaustive, outcome.asked) == (2, 2, False, [40, 100, None])


@pytest.mark.parametrize("projects", [None, [1]])
async def test_no_exact_round_over_a_scope_past_the_bound(
    monkeypatch: pytest.MonkeyPatch, projects: list[int] | None
) -> None:
    """The widest round found too few, but scoring the scope would grow with the store: stop, as a lower bound."""
    monkeypatch.setattr(scan_module, "SEMANTIC_MAX_INDEX_CANDIDATES", 100)
    answers = [_answer(40, 0), _answer(100, 2)]
    outcome = await _rounds(monkeypatch, _scan(projects), answers, scope_chunks=SEMANTIC_EXACT_PASS_MAX_CHUNKS + 1)
    assert (outcome.rows, outcome.matches, outcome.exhaustive, outcome.asked) == (2, 2, False, [40, 100])


# ---------------------------------------------------------------------------
# The prefilter count, under the search's time limit
# ---------------------------------------------------------------------------

_PREFILTER = "SELECT sc.id FROM search_chunks sc WHERE sc.source_type = 'issue'"


def _bounded(monkeypatch: pytest.MonkeyPatch, counted: int | None) -> list[str]:
    """The bounded runner answers the prefilter count with *counted* (None: it times out); the statements it ran."""
    ran: list[str] = []

    async def run_bounded(_session: Any, sql: str, params: dict[str, Any]) -> list[tuple[int]]:
        ran.append(sql)
        if counted is None:
            raise SearchTimeoutError
        return [(min(counted, params["count_cap"]),)]

    monkeypatch.setattr(scan_module, "run_bounded", run_bounded)
    return ran


async def _choose(monkeypatch: pytest.MonkeyPatch) -> VectorScan | None:
    async def index_scans(_session: Any) -> bool:
        return True

    monkeypatch.setattr(scan_module.vectors, "prepare_index_scan", index_scans)
    model = type("Model", (), {"id": 7})()
    return await choose_scan(None, model, [1], Prefilter(("issue",)), {})  # type: ignore[arg-type]


@pytest.mark.parametrize(("counted", "exact"), [(10, True), (scan_module.SEMANTIC_EXACT_MAX_CHUNKS + 1, False)])
async def test_a_prefilter_within_the_bound_is_ranked_exactly(
    monkeypatch: pytest.MonkeyPatch, counted: int, exact: bool
) -> None:
    ran = _bounded(monkeypatch, counted)
    scan = await _choose(monkeypatch)
    assert scan is not None and scan.chunks_in is not None
    assert scan.exact is exact
    assert len(ran) == 1 and "ce.chunk_id IN (" in ran[0]


async def test_a_prefilter_count_that_times_out_falls_back_to_index_rounds(monkeypatch: pytest.MonkeyPatch) -> None:
    """A filter whose matching chunks are too costly to count is treated as too large: no exact path."""
    ran = _bounded(monkeypatch, None)
    scan = await _choose(monkeypatch)
    assert scan is not None and scan.chunks_in is not None
    assert (scan.exact, len(ran)) == (False, 1)


async def test_a_prefilter_count_that_times_out_keeps_the_index_rows_as_a_lower_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past the candidate cap the count of the filtered chunks times out: no exact round, the rows found so far."""
    monkeypatch.setattr(scan_module, "SEMANTIC_MAX_INDEX_CANDIDATES", 100)
    ran = _bounded(monkeypatch, None)
    scan = VectorScan([1], exact=False, model_id=7, chunks_in=_PREFILTER)
    outcome = await _rounds(monkeypatch, scan, [_answer(40, 0), _answer(100, 2)])
    assert (outcome.rows, outcome.matches, outcome.exhaustive, outcome.asked) == (2, 2, False, [40, 100])
    assert len(ran) == 1


async def test_a_counted_prefilter_within_the_bound_gets_its_exact_round(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scan_module, "SEMANTIC_MAX_INDEX_CANDIDATES", 100)
    _bounded(monkeypatch, 500)
    scan = VectorScan([1], exact=False, model_id=7, chunks_in=_PREFILTER)
    outcome = await _rounds(monkeypatch, scan, [_answer(40, 0), _answer(100, 2), _answer(500, 4)])
    assert (outcome.rows, outcome.exhaustive, outcome.asked) == (4, True, [40, 100, None])


async def test_an_exact_round_runs_at_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scan_module, "SEMANTIC_MAX_INDEX_CANDIDATES", 100)
    answers = [_answer(40, 0), _answer(100, 2), _answer(9, 4)]
    outcome = await _rounds(monkeypatch, _scan(None), answers, scope_chunks=SEMANTIC_EXACT_PASS_MAX_CHUNKS)
    assert (outcome.rows, outcome.exhaustive, outcome.asked) == (4, True, [40, 100, None])


async def test_the_first_round_never_asks_for_more_than_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scan_module, "SEMANTIC_MAX_INDEX_CANDIDATES", 25)
    outcome = await _rounds(monkeypatch, _scan(None), [_answer(25, 10, matches=18)])
    # The full page came from the widest window: no count round, its matches are a lower bound.
    assert (outcome.rows, outcome.matches, outcome.exhaustive, outcome.asked) == (10, 18, False, [25])


async def test_a_round_below_the_cut_off_ends_the_rounds(monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = await _rounds(monkeypatch, _scan([1]), [_answer(40, 1, lowest=0.2)], 0.8)
    assert (outcome.rows, outcome.matches, outcome.exhaustive, outcome.asked) == (1, 1, True, [40])


# ---------------------------------------------------------------------------
# The total of an index scan
# ---------------------------------------------------------------------------


async def test_a_full_page_below_the_cut_off_counts_exactly_without_another_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outcome = await _rounds(monkeypatch, _scan(None), [_answer(40, 10, lowest=0.7, matches=23)], 0.8)
    assert (outcome.rows, outcome.matches, outcome.exhaustive, outcome.asked) == (10, 23, True, [40])


async def test_a_full_page_is_counted_over_the_widest_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """The window ends below the cut-off: it held every match, and the count is exact."""
    answers = [_answer(40, 10, lowest=0.9, matches=31), _answer(10_000, 10, lowest=0.7, matches=420)]
    outcome = await _rounds(monkeypatch, _scan(None), answers, 0.8)
    assert (outcome.rows, outcome.matches, outcome.exhaustive, outcome.asked) == (10, 420, True, [40, 10_000])


async def test_an_index_that_holds_no_more_than_the_window_counts_exactly(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = [_answer(40, 10, matches=12), _answer(2_500, 10, matches=900)]
    outcome = await _rounds(monkeypatch, _scan(None), answers)
    assert (outcome.matches, outcome.exhaustive) == (900, True)


async def test_a_full_window_is_a_lower_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = [_answer(40, 10, lowest=0.9, matches=12), _answer(10_000, 10, lowest=0.85, matches=4_000)]
    outcome = await _rounds(monkeypatch, _scan(None), answers, 0.8)
    assert (outcome.matches, outcome.exhaustive) == (4_000, False)


async def test_a_timed_out_count_round_keeps_the_pages_matches_as_a_lower_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outcome = await _rounds(monkeypatch, _scan(None), [_answer(40, 10, matches=12), None])
    assert (outcome.rows, outcome.matches, outcome.exhaustive, outcome.asked) == (10, 12, False, [40, 10_000])


async def test_without_a_count_no_count_round_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = await _rounds(monkeypatch, _scan(None), [_answer(40, 10, matches=12)], count=False)
    assert (outcome.rows, outcome.exhaustive, outcome.asked) == (10, False, [40])


def test_rows_are_missing_only_when_the_rounds_stopped_short() -> None:
    assert Ranked([1, 2], 2, exhaustive=False).missing_rows(10)
    assert not Ranked([1, 2], 2).missing_rows(10)
    assert not Ranked(list(range(10)), 50, exhaustive=False).missing_rows(10)
