"""The rounds of semantic search: how many candidates and tuples the next index round reads, and when they stop."""

from __future__ import annotations

from typing import Any

import pytest

from specivo.core.config import get_settings
from specivo.search import vectors
from specivo.services import search_semantic_scan as scan_module
from specivo.services.search_keyword import SearchTimeoutError
from specivo.services.search_semantic_scan import VectorScan, next_candidates, run_rounds, scan_params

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
    assert scan_params(VectorScan(None, exact=False)) == {}
    assert scan_params(VectorScan([3, 5], exact=True)) == {"vector_projects": [3, 5]}
    assert VectorScan([], exact=True).by_project


# ---------------------------------------------------------------------------
# Rounds, with a fake statement
# ---------------------------------------------------------------------------


class _Row:
    def __init__(self, **values: Any) -> None:
        self._mapping = values


def _answer(candidate_count: int, visible: int, lowest: float = 0.5) -> list[_Row]:
    """The rows of one round: *visible* results, or the one empty row when none is visible."""
    rows = [_Row(candidate_count=candidate_count, lowest_score=lowest, result_type="issue") for _ in range(visible)]
    return rows or [_Row(candidate_count=candidate_count, lowest_score=lowest, result_type=None)]


async def _rounds(
    monkeypatch: pytest.MonkeyPatch,
    scan: VectorScan,
    answers: list[list[_Row] | None],
    min_similarity: float | None = None,
) -> tuple[int, list[Any], list[int]]:
    """Run the rounds against *answers* (None: the round times out).

    The visible count (negative when incomplete), the candidates asked (None for an exact round) and the tuple
    limits set.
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

    monkeypatch.setattr(scan_module.vectors, "set_max_scan_tuples", set_limit)
    monkeypatch.setattr(get_settings(), "search_semantic_overfetch", 4)
    ranked = await run_rounds(None, scan, {}, 10, min_similarity, run)  # type: ignore[arg-type]
    return (len(ranked.rows) if ranked.complete else -len(ranked.rows)), asked, limits


async def test_an_exact_scan_runs_once(monkeypatch: pytest.MonkeyPatch) -> None:
    assert await _rounds(monkeypatch, VectorScan([1], exact=True), [_answer(5, 3)]) == (3, [None], [])


async def test_a_filtered_scan_that_stops_short_may_visit_more_tuples(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = [_answer(12, 2), _answer(30, 6), _answer(40, 10)]
    found, asked, limits = await _rounds(monkeypatch, VectorScan([1], exact=False), answers)
    assert (found, asked) == (10, [40, 40, 40])
    assert limits == [vectors.MAX_SCAN_TUPLES * 4, vectors.MAX_SCAN_TUPLES * 16]


async def test_past_the_tuple_ceiling_one_exact_round_follows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scan_module, "SEMANTIC_MAX_SCAN_TUPLES", vectors.MAX_SCAN_TUPLES * 4)
    answers = [_answer(3, 1), _answer(5, 2), _answer(9, 7)]
    found, asked, limits = await _rounds(monkeypatch, VectorScan([1], exact=False), answers)
    assert (found, asked, limits) == (7, [40, 40, None], [vectors.MAX_SCAN_TUPLES * 4])


async def test_an_unfiltered_scan_that_stops_short_has_read_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    assert await _rounds(monkeypatch, VectorScan(None, exact=False), [_answer(12, 2)]) == (2, [40], [])


async def test_rounds_widen_up_to_the_candidate_cap_then_one_exact_round(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scan_module, "SEMANTIC_MAX_INDEX_CANDIDATES", 1000)
    answers = [_answer(40, 0), _answer(640, 1), _answer(1000, 2), _answer(4000, 6)]
    found, asked, limits = await _rounds(monkeypatch, VectorScan([1], exact=False), answers)
    assert (found, asked, limits) == (6, [40, 640, 1000, None], [])


async def test_an_unfiltered_scan_at_the_cap_also_ends_with_an_exact_round(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scan_module, "SEMANTIC_MAX_INDEX_CANDIDATES", 100)
    answers = [_answer(40, 0), _answer(100, 1), _answer(5000, 3)]
    assert await _rounds(monkeypatch, VectorScan(None, exact=False), answers) == (3, [40, 100, None], [])


async def test_a_timed_out_exact_round_leaves_the_index_rows_marked_incomplete(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scan_module, "SEMANTIC_MAX_INDEX_CANDIDATES", 100)
    answers = [_answer(40, 0), _answer(100, 2), None]
    assert await _rounds(monkeypatch, VectorScan([1], exact=False), answers) == (-2, [40, 100, None], [])


async def test_the_first_round_never_asks_for_more_than_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scan_module, "SEMANTIC_MAX_INDEX_CANDIDATES", 25)
    answers = [_answer(25, 10)]
    assert await _rounds(monkeypatch, VectorScan(None, exact=False), answers) == (10, [25], [])


async def test_a_round_below_the_cut_off_ends_the_rounds(monkeypatch: pytest.MonkeyPatch) -> None:
    found, asked, _ = await _rounds(monkeypatch, VectorScan([1], exact=False), [_answer(40, 1, lowest=0.2)], 0.8)
    assert (found, asked) == (1, [40])
