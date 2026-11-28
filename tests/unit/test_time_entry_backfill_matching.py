"""The pure matcher of the time entry source backfill: pairs, windows, details and ambiguity."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from specivo.services.time_entry_backfill import (
    AuditFacts,
    EntryFacts,
    Outcome,
    details_agree,
    match_entries,
)

pytestmark = pytest.mark.unit

T0 = datetime(2026, 11, 12, 9, 30, tzinfo=UTC)


def _entry(
    entry_id: int, *, user: int = 1, at: datetime = T0, hours: str = "1.50", issue: str | None = None
) -> EntryFacts:
    refs = frozenset({issue, "77"}) if issue else frozenset()
    return EntryFacts(
        id=entry_id,
        user_id=user,
        created_at=at,
        hours=Decimal(hours),
        has_issue=issue is not None,
        issue_refs=refs,
        project_keys=frozenset({"ACME", "OLDACME"}),
    )


def _audit(audit_id: int, *, user: int = 1, at: datetime = T0, **details: Any) -> AuditFacts:
    return AuditFacts(id=audit_id, user_id=user, created_at=at, agent_session_id=10 + audit_id, details=details)


def _log_time(audit_id: int, **kw: Any) -> AuditFacts:
    details = {"tool": "log_time", "source": "mcp", "project_key": "ACME", "hours": "1.5", "issue_ref": None}
    details.update(kw.pop("details", {}))
    return _audit(audit_id, **kw, **details)


def test_unique_pair_matches() -> None:
    audit = _log_time(1)
    decisions = match_entries([_entry(5)], [_entry(5)], [audit])
    assert decisions[5].outcome is Outcome.MATCHED
    assert decisions[5].audit == audit


def test_no_audit_row_near_the_entry() -> None:
    decisions = match_entries([_entry(5)], [], [_log_time(1, at=T0 + timedelta(seconds=2))])
    assert decisions[5].outcome is Outcome.WITHOUT_AUDIT_ROW


def test_window_edge_is_inclusive() -> None:
    decisions = match_entries([_entry(5)], [_entry(5)], [_log_time(1, at=T0 + timedelta(seconds=1))])
    assert decisions[5].outcome is Outcome.MATCHED


def test_other_users_audit_row_does_not_count() -> None:
    decisions = match_entries([_entry(5)], [_entry(5)], [_log_time(1, user=2)])
    assert decisions[5].outcome is Outcome.WITHOUT_AUDIT_ROW


def test_two_audit_rows_for_one_entry_are_ambiguous() -> None:
    decisions = match_entries([_entry(5)], [_entry(5)], [_log_time(1), _log_time(2, at=T0 + timedelta(seconds=1))])
    assert decisions[5].outcome is Outcome.AMBIGUOUS


def test_one_audit_row_fitting_two_entries_is_ambiguous_for_both() -> None:
    entries = [_entry(5), _entry(6)]
    decisions = match_entries(entries, entries, [_log_time(1)])
    assert decisions[5].outcome is Outcome.AMBIGUOUS
    assert decisions[6].outcome is Outcome.AMBIGUOUS


def test_an_unexamined_neighbour_still_makes_it_ambiguous() -> None:
    # Entry 6 is not examined (already marked, or outside the date range), but it fits the row too.
    decisions = match_entries([_entry(5)], [_entry(5), _entry(6)], [_log_time(1)])
    assert decisions[5].outcome is Outcome.AMBIGUOUS


def test_parallel_entries_told_apart_by_details_both_match() -> None:
    entries = [_entry(5, hours="1.50"), _entry(6, hours="0.25", issue="ACME-3")]
    audits = [_log_time(1), _log_time(2, details={"hours": "0.25", "issue_ref": "acme-3"})]
    decisions = match_entries(entries, entries, audits)
    assert decisions[5].audit == audits[0]
    assert decisions[6].audit == audits[1]


def test_details_disagree_when_hours_differ() -> None:
    decisions = match_entries([_entry(5, hours="2.00")], [_entry(5, hours="2.00")], [_log_time(1)])
    assert decisions[5].outcome is Outcome.DISAGREEING


@pytest.mark.parametrize(
    ("details", "entry_issue", "agrees"),
    [
        ({"issue_ref": None}, None, True),
        ({"issue_ref": ""}, None, True),
        ({"issue_ref": None}, "ACME-3", False),
        ({"issue_ref": "ACME-3"}, None, False),
        ({"issue_ref": " acme-3 "}, "ACME-3", True),
        ({"issue_ref": "77"}, "ACME-3", True),
        ({"issue_ref": "ACME-4"}, "ACME-3", False),
        ({"issue_ref": 3}, "ACME-3", False),
        ({"project_key": "oldacme"}, None, True),
        ({"project_key": "OTHER"}, None, False),
        ({"hours": "1.50"}, None, True),
        ({"hours": "abc"}, None, False),
        ({"hours": None}, None, False),
        ({"hours": "NaN"}, None, False),
        ({}, None, True),
    ],
)
def test_details_agree(details: dict[str, Any], entry_issue: str | None, agrees: bool) -> None:
    assert details_agree(_audit(1, **details), _entry(5, issue=entry_issue)) is agrees


def test_timer_row_without_issue_ref_is_not_checked_on_the_issue() -> None:
    audit = _audit(1, tool="timer", op="stop", project_key="ACME", hours="1.50")
    assert details_agree(audit, _entry(5, issue="ACME-3"))
