"""The timeline's pure layout rules: shapes, group order, trees listed whole with parents first."""

from __future__ import annotations

from datetime import date

import pytest

from specivo.services.timeline_layout import (
    BAR,
    MILESTONE,
    OPEN,
    Group,
    all_group,
    arrange,
    issue_group,
    none_group,
    other_group,
    person_group,
    shape_of,
    version_group,
)

pytestmark = pytest.mark.unit

D1, D2 = date(2026, 12, 1), date(2026, 12, 9)


@pytest.mark.parametrize(
    ("start", "due", "shape"),
    [(D1, D2, BAR), (None, D2, MILESTONE), (D1, None, OPEN), (None, None, None), (D1, D1, BAR)],
)
def test_shape_of(start, due, shape) -> None:
    assert shape_of(start, due) == shape


def _layout(ids, parents, groups, has_children_seen=None):
    def group_of(top, has_children, index):
        if has_children_seen is not None:
            has_children_seen[top] = has_children
        return groups[top]

    return [(p.id, p.group.key) for p in arrange(ids, parents.get, group_of)]


def test_groups_are_ordered_by_their_key_with_other_and_none_last() -> None:
    v_late = version_group(1, "2.0", D2)
    v_early = version_group(2, "1.9", D1)
    undated = version_group(3, "Backlog", None)
    groups = {10: none_group(), 11: undated, 12: v_late, 13: v_early, 14: other_group()}
    assert _layout([10, 11, 12, 13, 14], {}, groups) == [
        (13, "version:2"),
        (12, "version:1"),
        (11, "version:3"),
        (14, "other"),
        (10, "none"),
    ]


def test_people_are_ordered_by_name_case_blind() -> None:
    groups = {1: person_group("zed", "zed Young", 5), 2: person_group("amy", "Amy Low", 9)}
    assert [key for _id, key in _layout([1, 2], {}, groups)] == ["user:amy", "user:zed"]


def test_rows_of_one_group_keep_their_date_order() -> None:
    groups = dict.fromkeys([3, 1, 2], all_group())
    assert [i for i, _g in _layout([3, 1, 2], {}, groups)] == [3, 1, 2]


def test_a_tree_is_listed_whole_in_its_top_rows_group() -> None:
    # Date order: child 2 (group A) comes before its parent 1 (group B), grandchild 3 after.
    group_a, group_b = version_group(1, "A", D1), version_group(2, "B", D2)
    groups = {2: group_a, 1: group_b, 3: group_a, 4: group_a}
    parents = {2: 1, 3: 2}
    seen: dict[int, bool] = {}
    assert _layout([2, 4, 1, 3], parents, groups, seen) == [
        (4, "version:1"),
        (1, "version:2"),
        (2, "version:2"),
        (3, "version:2"),
    ]
    # Only tops are asked for their group, with whether they have child rows.
    assert seen == {4: False, 1: True}


def test_siblings_keep_date_order_under_their_parent() -> None:
    groups = dict.fromkeys([1, 2, 3, 4], all_group())
    parents = {3: 1, 2: 1, 4: 3}
    assert [i for i, _g in _layout([1, 3, 2, 4], parents, groups)] == [1, 3, 4, 2]


def test_a_parent_that_is_no_row_does_not_link() -> None:
    groups = dict.fromkeys([5, 6], all_group())
    assert [i for i, _g in _layout([5, 6], {5: 99, 6: 99}, groups)] == [5, 6]


def test_rows_in_a_parent_cycle_are_listed_once_at_the_end() -> None:
    groups = {3: all_group()}
    out = _layout([1, 2, 3], {1: 2, 2: 1}, groups)
    assert [i for i, _g in out] == [3, 1, 2]
    assert [g for _i, g in out] == ["all", "none", "none"]


def test_issue_groups_order_by_first_tree() -> None:
    first, second = issue_group("ACME-2", "Second epic", 1), issue_group("ACME-1", "First epic", 0)
    groups = {7: first, 8: second, 9: none_group()}
    assert [g for _i, g in _layout([9, 7, 8], {}, groups)] == ["ACME-1", "ACME-2", "none"]


def test_group_equality_is_by_value() -> None:
    assert version_group(1, "A", D1) == version_group(1, "A", D1)
    assert isinstance(none_group(), Group) and none_group() == none_group()
