"""Pickers list versions by version number, never by due date.

Open and locked versions first, ascending (the next release leads); closed
versions after them, newest version first. Due dates, present or not, change
nothing; names that are not version numbers sort with the same natural key;
equal names keep a stable order by id.
"""

from __future__ import annotations

import datetime

import pytest

from specivo.models.version import Version
from specivo.services.version_service import picker_order

pytestmark = pytest.mark.unit

_D = datetime.date


def _versions(rows: list[tuple[str, str, datetime.date | None]]) -> list[Version]:
    return [
        Version(id=index + 1, project_id=1, name=name, status=status, effective_date=due)
        for index, (name, status, due) in enumerate(rows)
    ]


def _names(rows: list[tuple[str, str, datetime.date | None]]) -> list[str]:
    return [v.name for v in picker_order(_versions(rows))]


def test_the_reference_project_order() -> None:
    """The release filter of a real project, with its incomplete and inconsistent due dates."""
    rows = [
        ("0.11.0", "open", None),
        ("0.14.0", "open", None),
        ("0.15.0", "open", None),
        ("0.16.0", "open", None),
        ("0.9.0", "closed", _D(2026, 11, 16)),
        ("0.13.0", "closed", _D(2026, 11, 8)),
        ("0.12.0", "closed", _D(2026, 10, 31)),
        ("0.1.9", "closed", _D(2026, 4, 20)),
        ("0.1.8", "closed", _D(2026, 4, 10)),
        ("0.10.0", "closed", None),
        ("0.8.0", "closed", None),
        ("0.7.0", "closed", None),
        ("0.3.0", "closed", None),
        ("0.2.0", "closed", None),
        ("0.1.10", "closed", None),
    ]
    assert _names(rows) == [
        "0.11.0", "0.14.0", "0.15.0", "0.16.0",
        "0.13.0", "0.12.0", "0.10.0", "0.9.0", "0.8.0", "0.7.0", "0.3.0", "0.2.0", "0.1.10", "0.1.9", "0.1.8",
    ]  # fmt: skip


def test_digit_runs_compare_as_numbers() -> None:
    rows = [("0.1.9", "closed", None), ("0.10.0", "closed", None), ("0.1.10", "closed", None)]
    assert _names(rows) == ["0.10.0", "0.1.10", "0.1.9"]
    open_rows = [(name, "open", None) for name, _status, _due in rows]
    assert _names(open_rows) == ["0.1.9", "0.1.10", "0.10.0"]


def test_due_dates_do_not_decide_the_order() -> None:
    rows = [
        ("2.0", "open", _D(2026, 1, 1)),
        ("1.0", "open", _D(2027, 1, 1)),
        ("3.0", "open", None),
        ("0.9", "closed", _D(2027, 6, 1)),
        ("0.8", "closed", None),
        ("0.10", "closed", _D(2020, 1, 1)),
    ]
    assert _names(rows) == ["1.0", "2.0", "3.0", "0.10", "0.9", "0.8"]


def test_open_and_locked_share_the_first_group_and_closed_follow() -> None:
    rows = [
        ("1.2", "closed", None),
        ("1.4", "locked", None),
        ("1.3", "open", None),
        ("1.5", "closed", None),
        ("1.1", "locked", None),
    ]
    assert _names(rows) == ["1.1", "1.3", "1.4", "1.5", "1.2"]


def test_names_that_are_not_version_numbers_sort_naturally() -> None:
    rows = [
        ("Sprint 10", "open", None),
        ("Backlog", "open", None),
        ("Sprint 9", "open", None),
        ("Sprint 2", "closed", None),
        ("Sprint 11", "closed", None),
    ]
    assert _names(rows) == ["Backlog", "Sprint 9", "Sprint 10", "Sprint 11", "Sprint 2"]


def test_equal_names_keep_a_stable_order_by_id() -> None:
    """Two projects may share versions with the same name; paging needs one fixed order."""
    versions = [
        Version(id=7, project_id=2, name="1.0", status="open"),
        Version(id=3, project_id=1, name="1.0", status="open"),
        Version(id=9, project_id=2, name="0.9", status="closed"),
        Version(id=4, project_id=1, name="0.9", status="closed"),
    ]
    assert [v.id for v in picker_order(versions)] == [3, 7, 9, 4]
    assert [v.id for v in picker_order(reversed(versions))] == [3, 7, 9, 4]
