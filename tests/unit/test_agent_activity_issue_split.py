"""The split of a session's work activity by issue: the summary, the REST shape and the page's view."""

from __future__ import annotations

from datetime import UTC, date, datetime
from itertools import count
from typing import Any

import pytest

from specivo.models.agent_work_activity import AgentWorkActivity
from specivo.schemas.agent_session import session_work_activity_out
from specivo.services.agent_work_summary import block_activity, issue_split
from specivo.web.pages.agent_activity_view import activity_view

pytestmark = pytest.mark.unit

_ids = count(1)
_DAY = date(2026, 11, 20)
_START = datetime(2026, 11, 20, 8, tzinfo=UTC)
_END = datetime(2026, 11, 20, 9, tzinfo=UTC)


def _row(entry: int, seconds: int, **kw: Any) -> AgentWorkActivity:
    values: dict[str, Any] = {
        "files_changed": 0,
        "lines_added": 0,
        "lines_removed": 0,
        "subagents_spawned": 0,
        "test_runs": 0,
        "test_runs_failed": 0,
        "categories": {"edit": {"count": 1, "seconds": seconds}},
        "timeline": [],
        "details": {},
        "thread": None,
        "thread_kind": "main",
        "usage_date": _DAY,
    }
    values.update(kw)
    return AgentWorkActivity(id=next(_ids), usage_entry_id=entry, level="counts", **values)


def _activity() -> Any:
    rows = [_row(1, 10, lines_added=1), _row(2, 500, lines_added=2), _row(3, 900, lines_added=4), _row(2, 5)]
    act = block_activity(rows, _START, _END)
    act.issues = issue_split(rows, {1: 11, 2: 22, 3: None})
    return act


def test_split_sums_per_issue_most_time_first_no_issue_last() -> None:
    parts = _activity().issues
    assert [(p.issue_id, p.totals.seconds, p.totals.lines_added) for p in parts] == [
        (22, 505, 2),
        (11, 10, 1),
        (None, 900, 4),
    ]


def test_each_row_counts_once() -> None:
    row = _row(1, 10)
    [part] = issue_split([row, row], {1: 11})
    assert part.totals.rows == 1


def test_rest_withholds_an_issue_without_a_key() -> None:
    out = session_work_activity_out(_activity(), {22: "ACME-2"})
    assert out is not None
    assert [(i.issue_id, i.issue_key, i.hidden) for i in out.issues] == [
        (22, "ACME-2", False),
        (None, None, True),
        (None, None, False),
    ]


def test_view_labels_parts_and_skips_a_single_issue() -> None:
    view = activity_view(_activity(), "en", {22: ("ACME-2", "Count the otters")})
    assert view is not None
    assert [(p["kind"], p["key"], p["subject"]) for p in view["by_issue"]] == [
        ("issue", "ACME-2", "Count the otters"),
        ("hidden", "", ""),
        ("none", "", ""),
    ]
    single = block_activity([_row(1, 10)], _START, _END)
    single.issues = issue_split([_row(1, 10)], {1: 11})
    view = activity_view(single, "en", {11: ("ACME-1", "x")})
    assert view is not None and view["by_issue"] == []
