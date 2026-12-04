"""Unit tests for the assignee rotation helper.

Pure logic — no DB, no fixtures.
"""

from __future__ import annotations

import pytest

from specivo.services.recurrence.rotation import RotationPick, next_assignable, rotation_user_ids

pytestmark = pytest.mark.unit


def next_assignee(cfg: dict | None, index: int) -> tuple[int | None, int]:
    """Plain round robin: :func:`next_assignable` with every roster entry assignable."""
    pick = next_assignable(cfg, index, set(rotation_user_ids(cfg)))
    return pick.user_id, pick.next_index


class TestRoundRobin:
    def test_round_robin_basic(self):
        cfg = {"user_ids": [3, 7, 9], "strategy": "round_robin"}
        assert next_assignee(cfg, 0) == (3, 1)
        assert next_assignee(cfg, 1) == (7, 2)
        assert next_assignee(cfg, 2) == (9, 3)

    def test_round_robin_wraps(self):
        cfg = {"user_ids": [3, 7, 9]}
        assert next_assignee(cfg, 3) == (3, 4)
        assert next_assignee(cfg, 4) == (7, 5)
        assert next_assignee(cfg, 5) == (9, 6)

    def test_large_index_wraps_by_modulo(self):
        cfg = {"user_ids": [10, 20]}
        assert next_assignee(cfg, 100) == (10, 101)
        assert next_assignee(cfg, 101) == (20, 102)

    def test_single_user(self):
        cfg = {"user_ids": [42]}
        assert next_assignee(cfg, 0) == (42, 1)
        assert next_assignee(cfg, 99) == (42, 100)

    def test_none_cfg_returns_none_and_unchanged_index(self):
        assert next_assignee(None, 4) == (None, 4)

    def test_empty_cfg_returns_none_and_unchanged_index(self):
        assert next_assignee({}, 7) == (None, 7)

    def test_missing_user_ids_returns_none_and_unchanged_index(self):
        assert next_assignee({"strategy": "round_robin"}, 2) == (None, 2)

    def test_empty_user_ids_returns_none_and_unchanged_index(self):
        assert next_assignee({"user_ids": []}, 5) == (None, 5)

    def test_unknown_strategy_defaults_to_round_robin(self):
        cfg = {"user_ids": [1, 2, 3], "strategy": "weighted_magic"}
        assert next_assignee(cfg, 0) == (1, 1)
        assert next_assignee(cfg, 1) == (2, 2)

    def test_index_always_advances_by_one(self):
        cfg = {"user_ids": [1, 2]}
        _, idx = next_assignee(cfg, 0)
        _, idx = next_assignee(cfg, idx)
        _, idx = next_assignee(cfg, idx)
        assert idx == 3


class TestNextAssignable:
    """The next roster entry that may be assigned now; a skipped member loses the turn."""

    CFG = {"user_ids": [3, 7, 9]}

    def test_everyone_assignable_is_plain_round_robin(self):
        assert next_assignable(self.CFG, 4, {3, 7, 9}) == RotationPick(user_id=7, next_index=5, passed_over=())

    def test_an_unassignable_member_is_passed_over(self):
        assert next_assignable(self.CFG, 1, {3, 9}) == RotationPick(user_id=9, next_index=3, passed_over=(7,))

    def test_the_search_wraps_around_the_roster(self):
        assert next_assignable(self.CFG, 2, {7}) == RotationPick(user_id=7, next_index=5, passed_over=(9, 3))

    def test_nobody_assignable_keeps_the_cursor(self):
        assert next_assignable(self.CFG, 5, set()) == RotationPick(user_id=None, next_index=5, passed_over=(9, 3, 7))

    def test_the_order_over_several_occurrences(self):
        index, assignees = 0, []
        for assignable in ({3, 9}, {3, 9}, {3, 7, 9}, {3, 7, 9}, {3, 7, 9}):
            pick = next_assignable(self.CFG, index, assignable)
            assignees.append(pick.user_id)
            index = pick.next_index
        # 7 is skipped once (loses that turn), then rejoins in its own place.
        assert assignees == [3, 9, 3, 7, 9]

    @pytest.mark.parametrize("cfg", [None, {}, {"user_ids": []}])
    def test_no_rotation_picks_nobody(self, cfg):
        assert next_assignable(cfg, 2, {1}) == RotationPick(user_id=None, next_index=2, passed_over=())
        assert rotation_user_ids(cfg) == []
