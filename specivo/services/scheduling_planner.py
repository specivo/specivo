"""Planning a scheduling cascade: pure functions over plain data, no database.

:func:`plan_cascade` takes issues (:class:`Node`: dates, parent, closed or
not), ``precedes`` relations (:class:`Link`, with their delay) and the
requested date changes, and returns the moves that keep every successor after
its predecessor (:class:`Draft`). The database layer is
:mod:`specivo.services.scheduling_service`.

Rules (wiki "Knowledge Meetings and Scheduling - Calendar and Scheduling",
section "1. Scheduling cascade"):

1. A ``precedes`` relation asks ``successor.start >= predecessor.due + delay +
   1`` calendar days (a NULL delay counts as 0).
2. ``push`` (default): a successor moves only when a predecessor that changed
   in this plan leaves the constraint violated, and then to the earliest
   allowed start, never earlier. ``shift``: every downstream issue moves by
   the same number of days as the issue before it, earlier or later.
3. Duration is kept: start and due move by the same days. An issue with a due
   date only is a one-day issue ending on it; an issue with neither date gets
   a start only (``push``) and passes nothing on.
4. A predecessor without a due date constrains nothing.
5. A parent's dates are derived from its children: moving a parent moves its
   descendant leaves by the same days, and a parent whose derived due date
   changed passes that on to its own successors.
6. Closed issues are never moved and pass nothing on to successors or
   children; a requested change of one is applied but goes no further. Their
   dates still count where they are read: a closed parent is derived from its
   children like any other, and a closed child's dates feed its parent's.
7. The walk is topological over start and due "ports" of every issue: a leaf's
   start feeds its due, a parent's start feeds its children's, a child's due
   feeds its parent's, a predecessor's due feeds its successor's start. A
   cycle (``precedes`` alone cannot make one, but with parent and child it
   can), or an issue that would have to move both earlier and later, raises
   :class:`PlanningError` ``scheduling_cycle``; more than :data:`MAX_MOVES`
   moves raise ``cascade_too_large``.

A requested change sets the given dates exactly (a requested issue is not
moved again by the cascade); ``None`` keeps a date. A change that gives no
date at all only starts the walk there (a new relation does that).
"""

from __future__ import annotations

import heapq
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum

#: Most issues one plan may move.
MAX_MOVES = 500

CODE_CYCLE = "scheduling_cycle"
CODE_TOO_LARGE = "cascade_too_large"

BECAUSE_REQUESTED = "requested"
BECAUSE_FOLLOWS = "follows"
BECAUSE_PARENT = "parent"

_START = 0
_DUE = 1
Port = tuple[int, int]


class Mode(StrEnum):
    """How successors move: only when they would overlap (``push``), or always by the same days (``shift``)."""

    PUSH = "push"
    SHIFT = "shift"


@dataclass(frozen=True, slots=True)
class Node:
    """An issue as the planner sees it."""

    id: int
    start: date | None = None
    due: date | None = None
    parent_id: int | None = None
    closed: bool = False


@dataclass(frozen=True, slots=True)
class Link:
    """A ``precedes`` relation: the successor starts at least ``delay + 1`` days after the predecessor's due date."""

    predecessor_id: int
    successor_id: int
    delay: int | None = None

    @property
    def gap(self) -> int:
        return (self.delay or 0) + 1


@dataclass(frozen=True, slots=True)
class Change:
    """A requested change of one issue's dates; ``None`` keeps a date."""

    issue_id: int
    start: date | None = None
    due: date | None = None


@dataclass(frozen=True, slots=True)
class Because:
    """Why an issue moves: ``requested``, ``follows`` a predecessor (with its delay), or its ``parent`` moved."""

    kind: str
    issue_id: int | None = None
    delay: int | None = None


@dataclass(frozen=True, slots=True)
class Move:
    """One issue's dates before and after."""

    issue_id: int
    old_start: date | None
    old_due: date | None
    new_start: date | None
    new_due: date | None
    because: Because

    @property
    def delta_days(self) -> int:
        """Days the issue moves: by its start, else by its due date (0 when a date only appears)."""
        if self.old_start is not None and self.new_start is not None:
            return (self.new_start - self.old_start).days
        if self.old_due is not None and self.new_due is not None:
            return (self.new_due - self.old_due).days
        return 0


@dataclass(frozen=True, slots=True)
class Violation:
    """A ``precedes`` constraint broken: the successor starts before ``earliest_start``."""

    predecessor_id: int
    successor_id: int
    delay: int | None
    earliest_start: date
    start: date


@dataclass(frozen=True, slots=True)
class Draft:
    """A computed plan: the moves to write (in order), parents whose derived dates follow, and what stays broken."""

    moves: tuple[Move, ...]
    derived: tuple[Move, ...]
    violations: tuple[Violation, ...]


class PlanningError(Exception):
    """The cascade cannot be planned: ``scheduling_cycle`` (with the issues involved) or ``cascade_too_large``."""

    def __init__(self, code: str, issue_ids: Iterable[int] = ()) -> None:
        self.code = code
        self.issue_ids = tuple(sorted(set(issue_ids)))
        super().__init__(f"{code}: {list(self.issue_ids)}")


def _shift(value: date | None, days: int) -> date | None:
    return value + timedelta(days=days) if value is not None else None


def _effective_start(start: date | None, due: date | None) -> date | None:
    """Rule 3: an issue with a due date only is a one-day issue ending on it."""
    return start if start is not None else due


def violations(nodes: Iterable[Node], links: Iterable[Link]) -> list[Violation]:
    """The ``precedes`` constraints among *nodes* that their current dates break (closed successors excluded)."""
    by_id = {node.id: node for node in nodes}
    found: list[Violation] = []
    for link in links:
        pred, succ = by_id.get(link.predecessor_id), by_id.get(link.successor_id)
        if pred is None or succ is None or pred.due is None or succ.closed:
            continue
        start = _effective_start(succ.start, succ.due)
        earliest = pred.due + timedelta(days=link.gap)
        if start is not None and start < earliest:
            found.append(Violation(link.predecessor_id, link.successor_id, link.delay, earliest, start))
    return found


class _Graph:
    """The issues and relations of one plan, with the port edges of rule 7."""

    def __init__(self, nodes: Iterable[Node], links: Iterable[Link]) -> None:
        self.nodes: dict[int, Node] = {node.id: node for node in nodes}
        self.children: dict[int, list[int]] = defaultdict(list)
        for node in sorted(self.nodes.values(), key=lambda n: n.id):
            if node.parent_id in self.nodes:
                self.children[node.parent_id].append(node.id)
        self.links = [ln for ln in links if ln.predecessor_id in self.nodes and ln.successor_id in self.nodes]
        self.preds: dict[int, list[Link]] = defaultdict(list)
        self.succs: dict[int, list[Link]] = defaultdict(list)
        for link in self.links:
            self.preds[link.successor_id].append(link)
            self.succs[link.predecessor_id].append(link)

    def is_leaf(self, issue_id: int) -> bool:
        return not self.children.get(issue_id)

    def parent_of(self, issue_id: int) -> int | None:
        parent = self.nodes[issue_id].parent_id
        return parent if parent in self.nodes else None

    def edges(self, port: Port) -> list[Port]:
        issue_id, kind = port
        if self.nodes[issue_id].closed:
            # Read, never pushed on (rule 6): a leaf's start feeds its own due, a due its parent's.
            if kind == _START:
                return [(issue_id, _DUE)] if self.is_leaf(issue_id) else []
            parent = self.parent_of(issue_id)
            return [(parent, _DUE)] if parent is not None else []
        if kind == _START:
            children = self.children.get(issue_id)
            return [(child, _START) for child in children] if children else [(issue_id, _DUE)]
        out = [(link.successor_id, _START) for link in self.succs.get(issue_id, [])]
        parent = self.parent_of(issue_id)
        if parent is not None:
            out.append((parent, _DUE))
        return out

    def reachable(self, seeds: Iterable[Port]) -> set[Port]:
        seen: set[Port] = set()
        stack = list(seeds)
        while stack:
            port = stack.pop()
            if port in seen:
                continue
            seen.add(port)
            stack.extend(self.edges(port))
        return seen

    def _inside(self, port: Port, ports: set[Port]) -> list[Port]:
        return [target for target in self.edges(port) if target in ports]

    def order(self, ports: set[Port]) -> list[Port]:
        """*ports* in topological order (ties by issue id); a cycle raises ``scheduling_cycle``."""
        indegree = dict.fromkeys(ports, 0)
        for port in ports:
            for target in self._inside(port, ports):
                indegree[target] += 1
        ready = [port for port, count in indegree.items() if count == 0]
        heapq.heapify(ready)
        ordered: list[Port] = []
        while ready:
            port = heapq.heappop(ready)
            ordered.append(port)
            for target in self._inside(port, ports):
                indegree[target] -= 1
                if indegree[target] == 0:
                    heapq.heappush(ready, target)
        if len(ordered) < len(ports):
            raise PlanningError(CODE_CYCLE, self._on_cycles(ports - set(ordered)))
        return ordered

    def _on_cycles(self, left: set[Port]) -> set[int]:
        """The issues on a cycle: what Kahn's walk left, without the ports that only lead out of it."""
        remaining = set(left)
        changed = True
        while changed:
            sinks = {port for port in remaining if not any(t in remaining for t in self.edges(port))}
            remaining -= sinks
            changed = bool(sinks)
        return {issue_id for issue_id, _kind in remaining}


class _Planner:
    """One evaluation of the port graph in topological order."""

    def __init__(self, graph: _Graph, changes: Sequence[Change], mode: Mode) -> None:
        self.graph = graph
        self.mode = mode
        self.requested = {change.issue_id: change for change in changes}
        self.start = {node.id: node.start for node in graph.nodes.values()}
        self.due = {node.id: node.due for node in graph.nodes.values()}
        self.due_changed: dict[int, int] = {}  # issue -> days its due date moved (0 when it only appeared)
        self.pushed: dict[int, int] = {}  # parent -> days its descendants move
        self.because: dict[int, Because] = {}
        self.moved: list[int] = []

    def run(self) -> Draft:
        seeds = [(cid, kind) for cid in self.requested if cid in self.graph.nodes for kind in (_START, _DUE)]
        reached = self.graph.reachable(seeds)
        for issue_id, kind in self.graph.order(reached):
            if kind == _START:
                self._start_port(issue_id)
            else:
                self._due_port(issue_id)
        touched = {issue_id for issue_id, _kind in reached}
        return Draft(tuple(self._moves()), tuple(self._derived(touched)), tuple(self._violations(touched)))

    # -- ports --------------------------------------------------------------

    def _start_port(self, issue_id: int) -> None:
        node = self.graph.nodes[issue_id]
        if issue_id in self.requested:
            self._apply_request(issue_id)
        elif node.closed:
            return
        elif self.graph.is_leaf(issue_id):
            self._move_leaf(issue_id)
        else:
            days, because = self._needed_shift(issue_id)
            if days:
                self.pushed[issue_id] = days
                self.because[issue_id] = because

    def _due_port(self, issue_id: int) -> None:
        node = self.graph.nodes[issue_id]
        if not self.graph.is_leaf(issue_id):
            self._derive(issue_id)
        new_due = self.due[issue_id]
        if new_due != node.due and new_due is not None and not node.closed:
            self.due_changed[issue_id] = (new_due - node.due).days if node.due is not None else 0

    def _derive(self, parent_id: int) -> None:
        """A parent's dates as ``recalculate_parent_attributes`` sets them: earliest start, latest due of children."""
        node = self.graph.nodes[parent_id]
        children = self.graph.children[parent_id]
        starts = [d for d in (self.start[c] for c in children) if d is not None]
        dues = [d for d in (self.due[c] for c in children) if d is not None]
        self.start[parent_id] = min(starts) if starts else node.start
        self.due[parent_id] = max(dues) if dues else node.due

    def _apply_request(self, issue_id: int) -> None:
        change = self.requested[issue_id]
        self.because[issue_id] = Because(BECAUSE_REQUESTED)
        if change.start is None and change.due is None and self.due[issue_id] is not None:
            self.due_changed[issue_id] = 0  # a trigger only (a new relation): its successors are judged again
        if not self.graph.is_leaf(issue_id):
            days = self._parent_request_days(issue_id, change)
            if days:
                self.pushed[issue_id] = days
            return
        new_start = change.start if change.start is not None else self.start[issue_id]
        new_due = change.due if change.due is not None else self.due[issue_id]
        self._set(issue_id, new_start, new_due)

    def _parent_request_days(self, issue_id: int, change: Change) -> int:
        """Rule 5: a requested parent moves its leaves by the days its derived start (else due) moves."""
        node = self.graph.nodes[issue_id]
        if change.start is not None and node.start is not None:
            return (change.start - node.start).days
        if change.due is not None and node.due is not None:
            return (change.due - node.due).days
        return 0

    def _move_leaf(self, issue_id: int) -> None:
        start, due = self.start[issue_id], self.due[issue_id]
        if start is None and due is None:
            self._date_a_dateless_leaf(issue_id)
            return
        days, because = self._needed_shift(issue_id)
        if days:
            self.because[issue_id] = because
            self._set(issue_id, _shift(start, days), _shift(due, days))

    def _date_a_dateless_leaf(self, issue_id: int) -> None:
        """Rule 3: an issue without dates gets a start only, in ``push``, when a changed predecessor asks for one."""
        if self.mode != Mode.PUSH:
            return
        earliest, link = self._earliest_start(issue_id)
        if earliest is not None and link is not None:
            self.because[issue_id] = Because(BECAUSE_FOLLOWS, link.predecessor_id, link.delay)
            self._set(issue_id, earliest, None)

    # -- how far ------------------------------------------------------------

    def _needed_shift(self, issue_id: int) -> tuple[int, Because]:
        """Days *issue_id* (a leaf, or a parent through its leaves) has to move, and why."""
        parent = self.graph.parent_of(issue_id)
        parent_days = self.pushed.get(parent) if parent is not None else None
        if self.mode == Mode.SHIFT:
            return self._shift_days(issue_id, parent, parent_days)
        candidates: list[tuple[int, Because]] = []
        if parent_days is not None and parent is not None:
            candidates.append((parent_days, Because(BECAUSE_PARENT, parent)))
        earliest, link = self._earliest_start(issue_id)
        current = self._current_start(issue_id)
        if earliest is not None and link is not None and current is not None and current < earliest:
            candidates.append(((earliest - current).days, Because(BECAUSE_FOLLOWS, link.predecessor_id, link.delay)))
        if not candidates:
            return 0, Because(BECAUSE_REQUESTED)
        return max(candidates, key=lambda c: c[0])

    def _shift_days(self, issue_id: int, parent: int | None, parent_days: int | None) -> tuple[int, Because]:
        """``shift``: the days of the changed predecessors and the parent; opposite directions are a cycle."""
        candidates = self._predecessor_days(issue_id)
        if parent_days and parent is not None:
            candidates.append((parent_days, Because(BECAUSE_PARENT, parent)))
        if not candidates:
            return 0, Because(BECAUSE_REQUESTED)
        days = [c[0] for c in candidates]
        if min(days) < 0 < max(days):
            raise PlanningError(CODE_CYCLE, [issue_id, *(c[1].issue_id or issue_id for c in candidates)])
        pick = max if days[0] > 0 else min
        return pick(candidates, key=lambda c: c[0])

    def _predecessor_days(self, issue_id: int) -> list[tuple[int, Because]]:
        """``shift``: the days each changed predecessor's due date moved (none for a date that only appeared)."""
        return [
            (self.due_changed[link.predecessor_id], Because(BECAUSE_FOLLOWS, link.predecessor_id, link.delay))
            for link in self.graph.preds.get(issue_id, [])
            if self.due_changed.get(link.predecessor_id)
        ]

    def _earliest_start(self, issue_id: int) -> tuple[date | None, Link | None]:
        """The earliest start the predecessors allow, when one of them changed, and the changed one that binds."""
        links = [ln for ln in self.graph.preds.get(issue_id, []) if self.due[ln.predecessor_id] is not None]
        changed = [ln for ln in links if ln.predecessor_id in self.due_changed]
        if not changed:
            return None, None
        earliest = max(self._after(ln) for ln in links)
        binding = max(changed, key=lambda ln: (self._after(ln), -ln.predecessor_id))
        return earliest, binding

    def _after(self, link: Link) -> date:
        due = self.due[link.predecessor_id]  # never None: the callers filter
        return (due or date.min) + timedelta(days=link.gap)

    def _current_start(self, issue_id: int) -> date | None:
        return _effective_start(self.start[issue_id], self.due[issue_id])

    # -- results ------------------------------------------------------------

    def _set(self, issue_id: int, start: date | None, due: date | None) -> None:
        node = self.graph.nodes[issue_id]
        self.start[issue_id], self.due[issue_id] = start, due
        if (start, due) != (node.start, node.due) and issue_id not in self.moved:
            self.moved.append(issue_id)
            if len(self.moved) > MAX_MOVES:
                raise PlanningError(CODE_TOO_LARGE)

    def _move(self, issue_id: int) -> Move:
        node = self.graph.nodes[issue_id]
        because = self.because.get(issue_id, Because(BECAUSE_REQUESTED))
        return Move(issue_id, node.start, node.due, self.start[issue_id], self.due[issue_id], because)

    def _moves(self) -> list[Move]:
        return [
            self._move(issue_id)
            for issue_id in self.moved
            if (self.start[issue_id], self.due[issue_id])
            != (self.graph.nodes[issue_id].start, self.graph.nodes[issue_id].due)
        ]

    def _derived(self, touched: set[int]) -> list[Move]:
        out = []
        for issue_id in sorted(touched):
            node = self.graph.nodes[issue_id]
            now = (self.start[issue_id], self.due[issue_id])
            if not self.graph.is_leaf(issue_id) and now != (node.start, node.due):
                out.append(self._move(issue_id))
        return out

    def _violations(self, touched: set[int]) -> list[Violation]:
        now = [Node(n.id, self.start[n.id], self.due[n.id], n.parent_id, n.closed) for n in self.graph.nodes.values()]
        relevant = [ln for ln in self.graph.links if ln.predecessor_id in touched or ln.successor_id in touched]
        return violations(now, relevant)


def reached(nodes: Iterable[Node], links: Iterable[Link], requested: Iterable[int]) -> set[int]:
    """The issues a change of *requested* reaches along rule 7's edges, whatever the dates.

    A closed node passes nothing on to successors or children: the caller
    decides whose closed state may count (an issue the reader may not see is
    passed in as open).
    """
    graph = _Graph(nodes, links)
    seeds = [(issue_id, kind) for issue_id in requested if issue_id in graph.nodes for kind in (_START, _DUE)]
    return {issue_id for issue_id, _kind in graph.reachable(seeds)}


def depending_on(
    nodes: Iterable[Node], links: Iterable[Link], sources: Iterable[int], requested: Iterable[int]
) -> set[int]:
    """The issues whose planned dates can depend on the dates of *sources*, whatever those dates are.

    The walk follows rule 7's edges from both ports of every source: a
    successor's start reads every predecessor's due date, a child's start
    its parent's push, a parent's due date its children's. A requested leaf
    takes its dates from the request and a requested parent its push, so
    those ports take nothing in. *sources* are part of the result. Pass every
    node as open: a closed issue moves nothing on, but its dates are still
    read (a closed parent is derived from a hidden child), so whether a
    dependency exists must not depend on closed-ness.
    """
    graph = _Graph(nodes, links)
    fixed = set(requested)

    def takes_in(port: Port) -> bool:
        issue_id, kind = port
        return issue_id not in fixed or (kind == _DUE and not graph.is_leaf(issue_id))

    seen: set[Port] = set()
    stack = [(issue_id, kind) for issue_id in sources if issue_id in graph.nodes for kind in (_START, _DUE)]
    while stack:
        port = stack.pop()
        if port not in seen:
            seen.add(port)
            stack.extend(target for target in graph.edges(port) if takes_in(target))
    return {issue_id for issue_id, _kind in seen}


def plan_cascade(
    nodes: Iterable[Node], links: Iterable[Link], changes: Sequence[Change], mode: Mode = Mode.PUSH
) -> Draft:
    """Plan *changes* and their cascade over *nodes* and *links* (see the module rules).

    *nodes* must hold every issue the walk can reach with all of its
    children, and the predecessors of every issue that may move; an issue
    whose parent is not among *nodes* is treated as a root.
    """
    return _Planner(_Graph(nodes, links), changes, Mode(mode)).run()
