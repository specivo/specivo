"""agent_work_summary: folding work activity rows into a block's totals, threads and timeline."""

from __future__ import annotations

from datetime import UTC, date, datetime
from itertools import count
from typing import Any

import pytest

from specivo.models.agent_work_activity import AgentWorkActivity
from specivo.services.agent_work_summary import MAX_SEGMENTS, block_activity, totals_of

pytestmark = pytest.mark.unit

_ids = count(1)
_DAY = date(2026, 11, 20)


def _row(level: str = "counts", **kw: Any) -> AgentWorkActivity:
    defaults: dict[str, Any] = {
        "files_changed": 0,
        "lines_added": 0,
        "lines_removed": 0,
        "subagents_spawned": 0,
        "test_runs": 0,
        "test_runs_failed": 0,
        "categories": {},
        "timeline": [],
        "details": {},
        "thread": None,
        "thread_kind": "main",
        "usage_date": _DAY,
    }
    defaults.update(kw)
    return AgentWorkActivity(id=next(_ids), level=level, **defaults)


def _files(*paths: str) -> list[dict[str, Any]]:
    return [{"path": p, "edits": 1, "added": 2, "removed": 1} for p in paths]


def test_one_row_counts_distinct_files() -> None:
    totals = totals_of([_row(files_changed=4)])
    assert (totals.files_changed, totals.files_distinct) == (4, True)


def test_several_rows_with_complete_file_lists_count_distinct_paths() -> None:
    rows = [
        _row("names", files_changed=2, details={"files": _files("a.py", "b.py"), "files_outside": 0}),
        _row("names", files_changed=2, usage_date=date(2026, 11, 21), details={"files": _files("b.py", "c.py")}),
    ]
    totals = totals_of(rows)
    assert (totals.files_changed, totals.files_distinct) == (3, True)
    assert {f.path: f.edits for f in totals.files} == {"b.py": 2, "a.py": 1, "c.py": 1}


@pytest.mark.parametrize(
    "second",
    [
        {"level": "counts", "files_changed": 2},
        {"level": "names", "files_changed": 3, "details": {"files": _files("x.py", "y.py"), "files_outside": 1}},
        {"level": "names", "files_changed": 5, "details": {"files": _files("x.py")}},
    ],
    ids=["no-names", "files-outside", "truncated-list"],
)
def test_incomplete_file_lists_fall_back_to_a_sum(second: dict[str, Any]) -> None:
    first = _row("names", files_changed=1, details={"files": _files("a.py")})
    level = second.pop("level")
    totals = totals_of([first, _row(level, **second)])
    assert totals.files_distinct is False
    assert totals.files_changed == 1 + second["files_changed"]


def test_names_and_commits_are_read_only_at_their_level() -> None:
    details = {
        "commands": [{"name": "pytest", "count": 2, "failed": 1}],
        "files": _files("a.py"),
        "commits": [{"sha": "a" * 40, "subject": "feat: otters"}],
    }
    counts_totals = totals_of([_row("counts", details=details)])
    assert counts_totals.commands == [] and counts_totals.files == [] and counts_totals.commits == []
    names_totals = totals_of([_row("names", details=details)])
    assert [c.name for c in names_totals.commands] == ["pytest"]
    assert names_totals.commits == []
    commits_totals = totals_of([_row("commits", details=details)])
    assert [c.subject for c in commits_totals.commits] == ["feat: otters"]


def test_commits_are_deduplicated_and_newest_first() -> None:
    old = {"sha": "B" * 40, "subject": "old", "committed_at": "2026-11-20T08:00:00Z"}
    new = {"sha": "c" * 40, "subject": "new", "committed_at": "2026-11-20T09:00:00Z"}
    rows = [
        _row("commits", details={"commits": [old]}),
        _row("commits", thread="t2", details={"commits": [new, {"sha": "b" * 40}]}),
    ]
    totals = totals_of(rows)
    assert [c.subject for c in totals.commits] == ["new", "old"]


def test_commands_and_categories_merge_across_rows() -> None:
    rows = [
        _row(
            "names",
            categories={"shell": {"count": 2, "seconds": 10}, "bogus": {"count": 9, "seconds": 9}},
            details={"commands": [{"name": "make", "count": 2, "failed": 0}]},
        ),
        _row(
            "names",
            categories={"shell": {"count": 1, "seconds": 5}},
            details={"commands": [{"name": "make", "count": 1, "failed": 1}]},
        ),
    ]
    totals = totals_of(rows)
    assert [(c.category, c.count, c.seconds) for c in totals.categories] == [("shell", 3, 15)]
    assert [(c.name, c.count, c.failed) for c in totals.commands] == [("make", 3, 1)]


def test_block_groups_threads_and_days_and_widens_the_axis() -> None:
    seg = ["2026-11-20T07:00:00Z", "2026-11-20T07:30:00Z", "edit"]
    late = ["2026-11-20T12:00:00Z", "2026-11-20T12:10:00Z", "nonsense"]
    rows = [
        _row(thread="s1", thread_kind="subagent", timeline=[late]),
        _row(timeline=[seg]),
        _row(usage_date=date(2026, 11, 21)),
    ]
    start = datetime(2026, 11, 20, 8, tzinfo=UTC)
    end = datetime(2026, 11, 20, 10, tzinfo=UTC)
    act = block_activity(rows + rows[:1], start, end)
    assert act.totals.rows == 3
    assert [t.thread_kind for t in act.threads] == ["main", "subagent"]
    assert [d.usage_date for d in act.threads[0].days] == [_DAY, date(2026, 11, 21)]
    assert [s.category for s in act.timeline] == ["edit", "other"]
    assert act.axis_start == datetime(2026, 11, 20, 7, tzinfo=UTC)
    assert act.axis_end == datetime(2026, 11, 20, 12, 10, tzinfo=UTC)


def test_timeline_keeps_the_longest_segments() -> None:
    timeline = [
        [f"2026-11-20T{h:02d}:{m:02d}:00Z", f"2026-11-20T{h:02d}:{m:02d}:{10 + (h * 60 + m) % 40:02d}Z", "read"]
        for h in range(12)
        for m in range(60)
    ]
    act = block_activity(
        [_row(timeline=timeline)], datetime(2026, 11, 20, tzinfo=UTC), datetime(2026, 11, 20, tzinfo=UTC)
    )
    assert len(act.timeline) == MAX_SEGMENTS
    assert act.timeline == sorted(act.timeline, key=lambda s: s.start)


def test_rows_without_files_do_not_break_distinct_counting() -> None:
    rows = [
        _row("counts", files_changed=0),
        _row("names", files_changed=1, thread="t", details={"files": _files("a.py")}),
        _row("names", files_changed=1, thread="u", details={"files": _files("a.py")}),
    ]
    totals = totals_of(rows)
    assert (totals.files_changed, totals.files_distinct) == (1, True)


def test_omitted_segments_are_counted() -> None:
    timeline = [
        [f"2026-11-20T{h:02d}:{m:02d}:00Z", f"2026-11-20T{h:02d}:{m:02d}:30Z", "read"]
        for h in range(10)
        for m in range(60)
    ]
    act = block_activity(
        [_row(timeline=timeline)], datetime(2026, 11, 20, tzinfo=UTC), datetime(2026, 11, 20, tzinfo=UTC)
    )
    assert act.segments_omitted == 600 - MAX_SEGMENTS
