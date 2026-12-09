"""The scheduling cascade planner: pure rules over plain issues and relations, no database.

Every case asserts start **and** due of each moved issue: the bug the cascade
fixes is a due date that never moved.
"""

from __future__ import annotations

import random
from datetime import date, timedelta

import pytest

from specivo.services.scheduling_planner import (
    BECAUSE_FOLLOWS,
    BECAUSE_PARENT,
    BECAUSE_REQUESTED,
    CODE_CYCLE,
    CODE_TOO_LARGE,
    MAX_MOVES,
    Change,
    Link,
    Mode,
    Node,
    PlanningError,
    depending_on,
    plan_cascade,
    reached,
    violations,
)

pytestmark = pytest.mark.unit

A, B, C, D, P, Q = 1, 2, 3, 4, 10, 11


def dec(day: int) -> date:
    return date(2026, 12, day)


def dates(draft, issue_id: int) -> tuple[date | None, date | None] | None:
    """The new (start, due) of *issue_id* in the plan, None when it does not move."""
    found = [m for m in draft.moves if m.issue_id == issue_id]
    assert len(found) <= 1, f"issue {issue_id} moves twice"
    return (found[0].new_start, found[0].new_due) if found else None


def moved(draft) -> list[int]:
    return [m.issue_id for m in draft.moves]


# ---------------------------------------------------------------------------
# The table of the acceptance criteria
# ---------------------------------------------------------------------------

_AB = [Node(A, dec(1), dec(5)), Node(B, dec(6), dec(10))]
_ABC = [*_AB, Node(C, dec(11), dec(12))]

CASES = [
    # (name, nodes, links, changes, mode, expected {issue: (start, due)}, not moved)
    (
        "push moves start and due of the successor",
        _AB,
        [Link(A, B, 0)],
        [Change(A, due=dec(8))],
        Mode.PUSH,
        {A: (dec(1), dec(8)), B: (dec(9), dec(13))},
        [],
    ),
    (
        "a delay of two days",
        _AB,
        [Link(A, B, 2)],
        [Change(A, due=dec(8))],
        Mode.PUSH,
        {A: (dec(1), dec(8)), B: (dec(11), dec(15))},
        [],
    ),
    (
        "a chain moves the third issue as well",
        _ABC,
        [Link(A, B, 0), Link(B, C, 0)],
        [Change(A, due=dec(8))],
        Mode.PUSH,
        {B: (dec(9), dec(13)), C: (dec(14), dec(15))},
        [],
    ),
    (
        "moving earlier in push moves nothing",
        _ABC,
        [Link(A, B, 0), Link(B, C, 0)],
        [Change(A, due=dec(3))],
        Mode.PUSH,
        {A: (dec(1), dec(3))},
        [B, C],
    ),
    (
        "moving earlier in shift moves the followers earlier by the same days",
        _ABC,
        [Link(A, B, 0), Link(B, C, 0)],
        [Change(A, due=dec(3))],
        Mode.SHIFT,
        {B: (dec(4), dec(8)), C: (dec(9), dec(10))},
        [],
    ),
    (
        "shift moves a follower with slack too",
        [Node(A, dec(1), dec(5)), Node(B, dec(20), dec(22))],
        [Link(A, B, 0)],
        [Change(A, due=dec(7))],
        Mode.SHIFT,
        {B: (dec(22), dec(24))},
        [],
    ),
    (
        "a closed issue is not moved and does not pass the cascade on",
        [Node(A, dec(1), dec(5)), Node(B, dec(6), dec(10), closed=True), Node(C, dec(11), dec(12))],
        [Link(A, B, 0), Link(B, C, 0)],
        [Change(A, due=dec(8))],
        Mode.PUSH,
        {A: (dec(1), dec(8))},
        [B, C],
    ),
    (
        "a successor already later than needed stays",
        [Node(A, dec(1), dec(5)), Node(B, dec(20), dec(22))],
        [Link(A, B, 0)],
        [Change(A, due=dec(8))],
        Mode.PUSH,
        {A: (dec(1), dec(8))},
        [B],
    ),
    (
        "a successor with a start only gets a new start",
        [Node(A, dec(1), dec(5)), Node(B, dec(6), None)],
        [Link(A, B, 0)],
        [Change(A, due=dec(8))],
        Mode.PUSH,
        {B: (dec(9), None)},
        [],
    ),
    (
        "a successor with a due date only is a one-day issue",
        [Node(A, dec(1), dec(5)), Node(B, None, dec(7))],
        [Link(A, B, 0)],
        [Change(A, due=dec(8))],
        Mode.PUSH,
        {B: (None, dec(9))},
        [],
    ),
    (
        "a due-only successor that still fits stays",
        [Node(A, dec(1), dec(5)), Node(B, None, dec(9))],
        [Link(A, B, 0)],
        [Change(A, due=dec(8))],
        Mode.PUSH,
        {A: (dec(1), dec(8))},
        [B],
    ),
    (
        "a successor without dates gets a start only and passes nothing on",
        [Node(A, dec(1), dec(5)), Node(B), Node(C, dec(6), dec(7))],
        [Link(A, B, 0), Link(B, C, 0)],
        [Change(A, due=dec(8))],
        Mode.PUSH,
        {B: (dec(9), None)},
        [C],
    ),
    (
        "a predecessor without a due date constrains nothing",
        [Node(A, dec(1), None), Node(B, dec(2), dec(3))],
        [Link(A, B, 0)],
        [Change(A, start=dec(10))],
        Mode.PUSH,
        {A: (dec(10), None)},
        [B],
    ),
    (
        "a negative delay lets the successor overlap",
        _AB,
        [Link(A, B, -3)],
        [Change(A, due=dec(10))],
        Mode.PUSH,
        {B: (dec(8), dec(12))},
        [],
    ),
    (
        "across a month and a year end",
        [Node(A, date(2026, 12, 20), date(2026, 12, 30)), Node(B, date(2026, 12, 31), date(2027, 1, 2))],
        [Link(A, B, 0)],
        [Change(A, due=date(2027, 1, 30))],
        Mode.PUSH,
        {B: (date(2027, 1, 31), date(2027, 2, 2))},
        [],
    ),
]


@pytest.mark.parametrize(
    ("nodes", "links", "changes", "mode", "expected", "unmoved"), [c[1:] for c in CASES], ids=[c[0] for c in CASES]
)
def test_cascade_table(nodes, links, changes, mode, expected, unmoved):
    draft = plan_cascade(nodes, links, changes, mode)
    for issue_id, want in expected.items():
        assert dates(draft, issue_id) == want
    for issue_id in unmoved:
        assert dates(draft, issue_id) is None


def test_delay_null_counts_as_zero():
    with_null = plan_cascade(_AB, [Link(A, B, None)], [Change(A, due=dec(8))])
    with_zero = plan_cascade(_AB, [Link(A, B, 0)], [Change(A, due=dec(8))])
    assert dates(with_null, B) == dates(with_zero, B) == (dec(9), dec(13))


def test_moves_say_why():
    draft = plan_cascade(_ABC, [Link(A, B, 2), Link(B, C, 0)], [Change(A, due=dec(8))])
    by_id = {m.issue_id: m for m in draft.moves}
    assert moved(draft) == [A, B, C]  # topological order
    assert by_id[A].because.kind == BECAUSE_REQUESTED
    assert (by_id[B].because.kind, by_id[B].because.issue_id, by_id[B].because.delay) == (BECAUSE_FOLLOWS, A, 2)
    assert (by_id[C].because.kind, by_id[C].because.issue_id) == (BECAUSE_FOLLOWS, B)
    assert (by_id[B].delta_days, by_id[C].delta_days) == (5, 5)


# ---------------------------------------------------------------------------
# Fan-out, fan-in, several requested changes
# ---------------------------------------------------------------------------


def test_diamond_moves_the_join_once_to_the_later_requirement():
    nodes = [Node(A, dec(1), dec(5)), Node(B, dec(6), dec(7)), Node(C, dec(6), dec(10)), Node(D, dec(11), dec(12))]
    links = [Link(A, B, 0), Link(A, C, 0), Link(B, D, 0), Link(C, D, 0)]
    draft = plan_cascade(nodes, links, [Change(A, due=dec(8))])
    assert dates(draft, B) == (dec(9), dec(10))
    assert dates(draft, C) == (dec(9), dec(13))
    # B now ends on the 10th, C on the 13th: D follows the later one.
    assert dates(draft, D) == (dec(14), dec(15))
    assert [m.because.issue_id for m in draft.moves if m.issue_id == D] == [C]


def test_fan_in_follows_the_latest_predecessor_even_when_it_did_not_change():
    nodes = [Node(A, dec(1), dec(5)), Node(Q, dec(1), dec(12)), Node(B, dec(13), dec(14))]
    links = [Link(A, B, 0), Link(Q, B, 0)]
    draft = plan_cascade(nodes, links, [Change(A, due=dec(15))])
    assert dates(draft, B) == (dec(16), dec(17))
    nodes = [Node(A, dec(1), dec(5)), Node(Q, dec(1), dec(20)), Node(B, dec(13), dec(14))]
    draft = plan_cascade(nodes, links, [Change(A, due=dec(15))])
    # Q, unchanged, already asks for the 21st: the change of A moves B past both.
    assert dates(draft, B) == (dec(21), dec(22))


def test_two_requested_changes_affecting_one_successor():
    nodes = [Node(A, dec(1), dec(5)), Node(Q, dec(1), dec(5)), Node(B, dec(6), dec(8))]
    links = [Link(A, B, 0), Link(Q, B, 1)]
    draft = plan_cascade(nodes, links, [Change(A, due=dec(9)), Change(Q, due=dec(9))])
    assert dates(draft, B) == (dec(11), dec(13))
    assert moved(draft).count(B) == 1


def test_a_requested_issue_keeps_its_requested_dates():
    draft = plan_cascade(_AB, [Link(A, B, 0)], [Change(A, due=dec(8)), Change(B, start=dec(7), due=dec(9))])
    assert dates(draft, B) == (dec(7), dec(9))
    assert [(v.predecessor_id, v.successor_id) for v in draft.violations] == [(A, B)]


def test_shift_refuses_moving_one_issue_both_ways():
    nodes = [Node(A, dec(1), dec(5)), Node(Q, dec(1), dec(5)), Node(B, dec(6), dec(8))]
    links = [Link(A, B, 0), Link(Q, B, 0)]
    with pytest.raises(PlanningError) as caught:
        plan_cascade(nodes, links, [Change(A, due=dec(7)), Change(Q, due=dec(3))], Mode.SHIFT)
    assert caught.value.code == CODE_CYCLE
    assert B in caught.value.issue_ids


def test_a_change_without_dates_judges_the_successors_again():
    """What a new relation does: nothing about A changes, but B must now follow it."""
    nodes = [Node(A, dec(1), dec(5)), Node(B, dec(2), dec(4))]
    draft = plan_cascade(nodes, [Link(A, B, 1)], [Change(A)])
    assert moved(draft) == [B]
    assert dates(draft, B) == (dec(7), dec(9))
    assert plan_cascade(nodes, [Link(A, B, 1)], [Change(A)], Mode.SHIFT).moves == ()


def test_unchanged_dates_plan_nothing():
    draft = plan_cascade(_ABC, [Link(A, B, 0), Link(B, C, 0)], [Change(A, start=dec(1), due=dec(5))])
    assert draft.moves == ()


# ---------------------------------------------------------------------------
# Parents
# ---------------------------------------------------------------------------


def _family() -> list[Node]:
    return [
        Node(P, dec(1), dec(7)),
        Node(A, dec(1), dec(5), parent_id=P),
        Node(B, dec(3), dec(7), parent_id=P),
        Node(C, dec(8), dec(10)),
    ]


def test_a_child_growing_its_parent_pushes_the_parent_s_successor():
    draft = plan_cascade(_family(), [Link(P, C, 0)], [Change(B, start=dec(5), due=dec(9))])
    assert dates(draft, C) == (dec(10), dec(12))
    derived = {m.issue_id: (m.new_start, m.new_due) for m in draft.derived}
    assert derived == {P: (dec(1), dec(9))}


def test_a_pushed_parent_moves_all_its_leaves():
    nodes = [Node(Q, dec(1), dec(10)), *_family()]
    draft = plan_cascade(nodes, [Link(Q, P, 0), Link(P, C, 0)], [Change(Q, due=dec(12))])
    # P must start on the 13th: its leaves move by 12 days, keeping their durations.
    assert dates(draft, A) == (dec(13), dec(17))
    assert dates(draft, B) == (dec(15), dec(19))
    assert {m.because.kind for m in draft.moves if m.issue_id in (A, B)} == {BECAUSE_PARENT}
    # And the parent's own successor follows its new derived due date.
    assert dates(draft, C) == (dec(20), dec(22))


def test_a_requested_parent_moves_its_leaves_by_the_same_days():
    draft = plan_cascade(_family(), [Link(P, C, 0)], [Change(P, start=dec(3))])
    assert dates(draft, A) == (dec(3), dec(7))
    assert dates(draft, B) == (dec(5), dec(9))
    assert dates(draft, P) is None  # a parent's dates are derived, never written
    assert dates(draft, C) == (dec(10), dec(12))


def test_mixed_cycle_through_a_parent_is_detected():
    nodes = [Node(A, dec(1), dec(5)), Node(B, dec(6), dec(9)), Node(C, dec(6), dec(9), parent_id=B)]
    links = [Link(A, B, 0), Link(C, A, 0)]
    with pytest.raises(PlanningError) as caught:
        plan_cascade(nodes, links, [Change(A, due=dec(8))])
    assert caught.value.code == CODE_CYCLE
    assert caught.value.issue_ids == (A, B, C)


def test_a_cycle_downstream_names_only_its_members():
    nodes = [Node(Q, dec(1), dec(2)), Node(A, dec(3), dec(5)), Node(B, dec(6), dec(9)), Node(C, None, None, B)]
    links = [Link(Q, A, 0), Link(A, B, 0), Link(C, A, 0)]
    with pytest.raises(PlanningError) as caught:
        plan_cascade(nodes, links, [Change(Q, due=dec(4))])
    assert caught.value.issue_ids == (A, B, C)


# ---------------------------------------------------------------------------
# The cap and violations
# ---------------------------------------------------------------------------


def _chain(length: int) -> tuple[list[Node], list[Link]]:
    nodes = [Node(i, date(2026, 1, 1), date(2026, 1, 1)) for i in range(1, length + 1)]
    links = [Link(i, i + 1, 0) for i in range(1, length)]
    return nodes, links


def test_a_chain_of_the_cap_is_allowed():
    nodes, links = _chain(MAX_MOVES)
    draft = plan_cascade(nodes, links, [Change(1, due=date(2026, 1, 2))])
    assert len(draft.moves) == MAX_MOVES
    # Each one-day issue now starts the day after the one before: issue n on 1 Jan + n days.
    last = draft.moves[-1]
    assert last.issue_id == MAX_MOVES
    assert last.new_start == last.new_due == date(2026, 1, 1) + timedelta(days=MAX_MOVES)


def test_one_move_over_the_cap_is_refused():
    nodes, links = _chain(MAX_MOVES + 1)
    with pytest.raises(PlanningError) as caught:
        plan_cascade(nodes, links, [Change(1, due=date(2026, 1, 2))])
    assert caught.value.code == CODE_TOO_LARGE


def test_violations_of_current_dates():
    nodes = [
        Node(A, dec(1), dec(5)),
        Node(B, dec(5), dec(6)),
        Node(C, None, dec(6)),
        Node(D, dec(1), dec(2), closed=True),
    ]
    found = violations(nodes, [Link(A, B, 0), Link(A, C, 0), Link(A, D, 0), Link(B, C, None)])
    # A-C holds (a due-only issue is a one-day issue on the 6th); a closed successor is not judged.
    assert [(v.predecessor_id, v.successor_id, v.earliest_start, v.start) for v in found] == [
        (A, B, dec(6), dec(5)),
        (B, C, dec(7), dec(6)),
    ]


# ---------------------------------------------------------------------------
# Hidden issues: what a change reaches, and whose dates can depend on whom
# ---------------------------------------------------------------------------


def test_reached_follows_successors_children_and_parents_but_not_past_a_closed_issue():
    nodes = [Node(A, dec(1), dec(5)), Node(B, dec(6), dec(9), closed=True), Node(C, dec(10), dec(12))]
    nodes += [Node(P, dec(1), dec(9)), Node(D, dec(1), dec(9), parent_id=P)]
    links = [Link(A, B), Link(B, C), Link(A, D)]
    assert reached(nodes, links, [A]) == {A, B, D, P}
    opened = [Node(n.id, n.start, n.due, n.parent_id) for n in nodes]
    assert reached(opened, links, [A]) == {A, B, C, D, P}


def test_depending_on_covers_successors_children_and_parents_but_not_requested_dates():
    nodes = [Node(A, dec(1), dec(5)), Node(B, dec(6), dec(9)), Node(C, dec(10), dec(12))]
    nodes += [Node(P, dec(1), dec(12)), Node(D, dec(1), dec(4), parent_id=P), Node(Q, dec(13), dec(14))]
    links = [Link(A, C), Link(B, C), Link(P, Q)]
    # B (say hidden) feeds C's start; D (hidden child) feeds its parent P, and P its successor Q.
    assert depending_on(nodes, links, [B], [A]) == {B, C}
    assert depending_on(nodes, links, [D], [A]) == {D, P, Q}
    # A requested leaf takes its dates from the request, whatever precedes it.
    assert depending_on(nodes, links, [B], [C]) == {B}


def test_a_closed_parent_is_still_derived_and_feeds_its_open_parent_whatever_the_ids():
    top, closed, leaf, follower = 2, 5, 3, 9  # the open parent's id is lower than its closed child's
    nodes = [Node(top, dec(1), dec(5)), Node(closed, dec(1), dec(4), top, closed=True)]
    nodes += [Node(leaf, dec(1), dec(4), closed), Node(follower, dec(6), dec(8))]
    draft = plan_cascade(nodes, [Link(top, follower)], [Change(leaf, due=dec(10))])
    assert dates(draft, follower) == (dec(11), dec(13))
    # The closed issue's successors still get nothing from it (rule 6).
    draft = plan_cascade([*nodes, Node(7, dec(5), dec(6))], [Link(closed, 7)], [Change(leaf, due=dec(10))])
    assert dates(draft, 7) is None


def test_depending_on_reads_through_a_closed_parent():
    hidden_child, closed, top, follower = 1, 2, 3, 4
    nodes = [Node(top, dec(1), dec(5)), Node(closed, dec(1), dec(5), top, closed=True)]
    nodes += [Node(hidden_child, dec(1), dec(5), closed), Node(follower, dec(6), dec(8))]
    opened = [Node(n.id, n.start, n.due, n.parent_id) for n in nodes]
    assert depending_on(opened, [Link(top, follower)], [hidden_child], []) == {hidden_child, closed, top, follower}


def _random_case(rng: random.Random) -> tuple[list[Node], list[Link], set[int]]:
    ids = list(range(1, 9))
    order = rng.sample(ids, len(ids))  # parents come earlier in a random order, so ids say nothing
    nodes = []
    for position, issue_id in enumerate(order):
        parent = rng.choice([None, None, *order[:position]]) if position else None
        start = dec(rng.randint(1, 15))
        due = start + timedelta(days=rng.randint(0, 5))
        nodes.append(
            Node(
                issue_id,
                *rng.choice([(start, due), (start, due), (start, due), (None, due), (start, None)]),
                parent,
                rng.random() < 0.2,
            )
        )
    links = [Link(a, b, rng.choice([None, 0, 1, 2])) for a in ids for b in ids if a < b and rng.random() < 0.25]
    hidden = {issue_id for issue_id in ids if rng.random() < 0.3}
    return nodes, links, hidden


@pytest.mark.parametrize("mode", [Mode.PUSH, Mode.SHIFT])
def test_an_issue_that_depends_on_no_hidden_one_plans_the_same_without_them(mode):
    """The preview plans over the visible issues only: for every visible issue outside
    ``depending_on(hidden)`` that must give the dates the real plan gives, whatever the hidden dates and status."""
    rng = random.Random(20261209)
    checked = 0
    for _case in range(400):
        nodes, links, hidden = _random_case(rng)
        visible = {n.id for n in nodes} - hidden
        if not visible:
            continue
        picks = rng.sample(sorted(visible), min(len(visible), rng.randint(1, 3)))
        changes = []
        for pick in picks:
            node = next(n for n in nodes if n.id == pick)
            shift = timedelta(days=rng.randint(-3, 6))
            if node.due is not None and (node.start is None or node.start <= node.due + shift):
                changes.append(Change(pick, due=node.due + shift))
            else:
                changes.append(Change(pick))
        opened = [Node(n.id, n.start, n.due, n.parent_id) for n in nodes]
        sure = visible - depending_on(opened, links, hidden, picks)
        try:
            full = plan_cascade(nodes, links, changes, mode)
            seen = plan_cascade(
                [n for n in nodes if n.id in visible],
                [ln for ln in links if {ln.predecessor_id, ln.successor_id} <= visible],
                changes,
                mode,
            )
        except PlanningError:
            continue
        for issue_id in sure:
            assert dates(full, issue_id) == dates(seen, issue_id), (nodes, links, hidden, changes, issue_id)
            checked += 1
    assert checked > 500
