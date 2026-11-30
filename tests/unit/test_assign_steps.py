"""Assigning the Specivo steps of a shared connection to the thread that made them (pure functions)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from specivo.services.agent_step_attribution import (
    BASIS_CONNECTION,
    BASIS_THREAD_TIME,
    STEP_SLACK_SECONDS,
    StepRow,
    assign_step,
    assign_steps,
    count_steps,
    has_timeline,
    link_of,
    named_pairs,
    parse_segments,
    threads_of,
    timeline,
)

pytestmark = pytest.mark.unit

T0 = datetime(2026, 11, 28, 9, 0, tzinfo=UTC)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def seg(start: float, end: float, category: str = "mcp") -> tuple[datetime, datetime, str]:
    return (at(start), at(end), category)


def step(row_id: int, seconds: float, issues: tuple[int, ...] = ()) -> StepRow:
    return StepRow(row_id, at(seconds), frozenset(issues), (1, issues[0]) if len(issues) == 1 else None)


MAIN_WAITS = timeline(None, [seg(0, 100), seg(100, 400, "subagent"), seg(400, 500)])


def test_one_thread_covering_the_step_gets_it() -> None:
    sub = timeline("s1", [seg(150, 160)])
    result = assign_step(step(1, 155), [MAIN_WAITS, sub])
    assert (result.thread, result.basis, result.contested) == ("s1", BASIS_THREAD_TIME, False)


def test_a_call_while_the_main_thread_waits_for_a_foreground_subagent_is_the_subagents() -> None:
    sub = timeline("s1", [seg(200, 210)])
    assert assign_step(step(1, 205), [MAIN_WAITS, sub]).thread == "s1"
    # The main thread's own work outside the wait is the main thread's.
    main = assign_step(step(2, 50), [MAIN_WAITS, sub])
    assert (main.thread, main.basis) == (None, BASIS_THREAD_TIME)


def test_a_call_at_the_start_of_a_wait_is_the_subagents_even_on_the_same_issue() -> None:
    # The slack of the main thread's work just before the wait reaches into it: the wait says it is not main's.
    main = timeline(None, [seg(0, 100, "edit"), seg(100, 400, "subagent")], issues=[11])
    sub = timeline("s1", [seg(101, 110)], issues=[11])
    result = assign_step(step(1, 102, (11,)), [main, sub])
    assert (result.thread, result.basis, result.contested) == ("s1", BASIS_THREAD_TIME, False)
    # Before the wait, within the main thread's own work, both still compete.
    assert assign_step(step(2, 99, (11,)), [main, timeline("s1", [seg(95, 110)], issues=[11])]).contested


def test_the_wait_segment_alone_covers_nothing() -> None:
    result = assign_step(step(1, 250), [MAIN_WAITS])
    assert (result.thread, result.basis, result.contested) == (None, BASIS_CONNECTION, False)


def test_a_subagent_thread_keeps_its_own_subagent_segments() -> None:
    nested = timeline("s1", [seg(0, 10, "subagent")])
    assert assign_step(step(1, 5), [nested]).thread == "s1"


def test_parallel_subagents_are_told_apart_by_the_issue() -> None:
    s1 = timeline("s1", [seg(100, 300)], issues=[11])
    s2 = timeline("s2", [seg(150, 350)], issues=[22])
    threads = [MAIN_WAITS, s1, s2]
    assert assign_step(step(1, 200, (11,)), threads).thread == "s1"
    assert assign_step(step(2, 200, (22,)), threads).thread == "s2"
    whoami = assign_step(step(3, 200), threads)
    assert (whoami.thread, whoami.basis, whoami.contested) == (None, BASIS_CONNECTION, True)


def test_parallel_subagents_on_the_same_issue_stay_on_the_parent() -> None:
    s1 = timeline("s1", [seg(100, 300)], issues=[11])
    s2 = timeline("s2", [seg(150, 350)], issues=[11])
    result = assign_step(step(1, 200, (11,)), [MAIN_WAITS, s1, s2])
    assert (result.thread, result.basis, result.contested) == (None, BASIS_CONNECTION, True)


def test_a_step_naming_an_issue_no_candidate_worked_on_stays_on_the_parent() -> None:
    s1 = timeline("s1", [seg(100, 300)], issues=[11])
    s2 = timeline("s2", [seg(150, 350)], issues=[22])
    assert assign_step(step(1, 200, (33,)), [s1, s2]).contested


def test_the_main_thread_and_a_subagent_both_covering_compete() -> None:
    main = timeline(None, [seg(0, 1000)], issues=[11])
    sub = timeline("s1", [seg(100, 200)], issues=[22])
    assert assign_step(step(1, 150, (22,)), [main, sub]).thread == "s1"
    assert assign_step(step(2, 150, (11,)), [main, sub]).thread is None
    assert assign_step(step(2, 150, (11,)), [main, sub]).basis == BASIS_THREAD_TIME
    assert assign_step(step(3, 150), [main, sub]).contested


@pytest.mark.parametrize(
    ("seconds", "covered"),
    [
        (100 - STEP_SLACK_SECONDS, True),
        (100 - STEP_SLACK_SECONDS - 1, False),
        (200 + STEP_SLACK_SECONDS, True),
        (200 + STEP_SLACK_SECONDS + 0.5, False),
    ],
)
def test_the_slack_is_five_seconds_inclusive(seconds: float, covered: bool) -> None:
    sub = timeline("s1", [seg(100, 200)])
    assert (assign_step(step(1, seconds), [sub]).thread == "s1") is covered


def test_segments_closer_than_twice_the_slack_merge() -> None:
    sub = timeline("s1", [seg(100, 110), seg(118, 130)])
    assert len(sub.spans) == 1
    assert sub.covers(at(114))
    apart = timeline("s1", [seg(100, 110), seg(130, 140)])
    assert len(apart.spans) == 2 and not apart.covers(at(120))


def test_a_timeline_cut_at_300_segments_still_assigns_by_its_merged_segments() -> None:
    # The reporter merges a thread's timeline above 300 segments: fewer, wider segments.
    many = [seg(n * 30, n * 30 + 10) for n in range(300)]
    sub = timeline("s1", many)
    assert assign_step(step(1, 299 * 30 + 5), [sub]).thread == "s1"
    assert assign_step(step(2, 299 * 30 + 20), [sub]).thread is None
    merged = timeline("s1", [seg(0, 9000)])
    assert assign_step(step(3, 4500), [merged]).thread == "s1"


def test_no_thread_covering_leaves_the_step_unassigned() -> None:
    result = assign_step(step(1, 10_000), [MAIN_WAITS, timeline("s1", [seg(0, 10)])])
    assert (result.thread, result.basis, result.contested) == (None, BASIS_CONNECTION, False)
    assert assign_step(step(1, 0), []).basis == BASIS_CONNECTION


def test_threads_of_reads_timeline_json_and_keeps_threads_without_one() -> None:
    iso = lambda s: at(s).isoformat().replace("+00:00", "Z")  # noqa: E731
    threads = threads_of(
        [
            (None, [[iso(0), iso(10), "edit"], [iso(10), iso(50), "subagent"]]),
            ("s1", [[iso(20), iso(30), "mcp"], ["bad"], [iso(40), "nope", "mcp"]]),
        ],
        {"s1": [7]},
        threads=[None, "s1", "s2"],
    )
    by = {t.thread: t for t in threads}
    assert set(by) == {None, "s1", "s2"}
    assert by["s1"].issues == frozenset({7}) and len(by["s1"].spans) == 1
    assert not by["s2"].spans and has_timeline(threads)
    assert not by[None].covers(at(40)) and by[None].covers(at(5))
    assert not has_timeline([by["s2"]])
    assert parse_segments(None) == []


def test_counts_per_thread_and_link() -> None:
    s1 = timeline("s1", [seg(100, 300)], issues=[11])
    s2 = timeline("s2", [seg(150, 350)], issues=[22])
    rows = [step(1, 200, (11,)), step(2, 210, (11,)), step(3, 200, (22,)), step(4, 200), step(5, 5000, (33,))]
    counts = count_steps(rows, assign_steps(rows, [MAIN_WAITS, s1, s2]))
    assert counts.by_thread == {"s1": 2, "s2": 1, None: 2}
    assert counts.contested == 1 and counts.unassigned == 2
    assert counts.by_link[("s1", 1, 11)].count == 2
    assert counts.by_link[("s1", 1, 11)].first_at == at(200) and counts.by_link[("s1", 1, 11)].last_at == at(210)
    # A step naming no issue counts on no link.
    assert set(counts.by_link) == {("s1", 1, 11), ("s2", 1, 22), (None, 1, 33)}


def test_a_step_counts_on_a_link_only_when_it_names_exactly_one_issue() -> None:
    assert link_of([(11, 3)]) == (3, 11)
    assert link_of([]) is None
    assert link_of([(11, 3), (12, 3)]) is None


def test_named_pairs_reads_the_jsonb_aggregate() -> None:
    assert named_pairs([[2, 9], [1, 9], [2, 9], ["x", 1], [3]]) == [(1, 9), (2, 9)]
    assert named_pairs(None) == []
