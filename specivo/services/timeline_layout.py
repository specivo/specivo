"""The order and grouping of a project timeline's rows: pure functions over plain values.

:mod:`specivo.services.timeline_service` reads the rows and their facts; this
module decides each row's shape and where it goes, so a table of cases tests
the rules without a database.

**Shape.** ``bar`` with a start and a due date, ``milestone`` with a due date
only, ``open`` with a start date only (an issue with neither is unscheduled).

**Trees first.** Rows whose parent is also a row form trees. A tree is listed
whole: its top row, then each child (and its children) right after its parent,
siblings in date order. So a parent always precedes its children, whatever
the grouping.

**Groups.** Every tree takes the group of its top row, so a child is listed in
its top row's group even when its own version or assignee differs. Groups are
ordered by a key the grouping gives (a version's date, a person's name, the
first tree's date), with "other" and "none" last. Rows of one group stay
together; trees within a group keep their date order.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Hashable, Sequence
from dataclasses import dataclass
from datetime import date

# Shapes of a row.
BAR = "bar"
MILESTONE = "milestone"
OPEN = "open"

# Groupings.
GROUP_VERSION = "version"
GROUP_PARENT = "parent"
GROUP_ASSIGNEE = "assignee"
GROUP_NONE = "none"
GROUPINGS = (GROUP_VERSION, GROUP_PARENT, GROUP_ASSIGNEE, GROUP_NONE)
DEFAULT_GROUPING = GROUP_VERSION

# Keys of the groups that name nothing.
KEY_NONE = "none"  # no version, no parent tree, unassigned
KEY_OTHER = "other"  # assigned to someone the reader may not list
KEY_ALL = "all"  # grouping "none": one group

# Ranks: named groups first, then "other", then "none".
_RANK_NAMED, _RANK_OTHER, _RANK_NONE = 0, 1, 2


def shape_of(start: date | None, due: date | None) -> str | None:
    """``bar``, ``milestone`` (due only), ``open`` (start only); None without dates (unscheduled)."""
    if start is not None and due is not None:
        return BAR
    if due is not None:
        return MILESTONE
    return OPEN if start is not None else None


@dataclass(frozen=True, slots=True)
class Group:
    """One group of rows: ``key`` (``version:12``, ``user:alex``, ``ACME-4``, ``none``, ``other``, ``all``).

    ``label`` is what a chart shows (a version or issue title, a person's
    name); None for the groups that name nothing. ``order`` sorts the groups.
    """

    key: str
    label: str | None = None
    order: tuple[object, ...] = (_RANK_NAMED,)


def none_group() -> Group:
    """The last group: rows without a version, a parent tree or an assignee."""
    return Group(KEY_NONE, order=(_RANK_NONE,))


def other_group() -> Group:
    """Rows assigned to someone the reader may not list (before ``none``)."""
    return Group(KEY_OTHER, order=(_RANK_OTHER,))


def all_group() -> Group:
    """The one group of grouping ``none``."""
    return Group(KEY_ALL)


def version_group(version_id: int, name: str, on: date | None) -> Group:
    """A version's group, ordered by its date (undated after dated), then name."""
    return Group(f"version:{version_id}", name, (_RANK_NAMED, on or date.max, name.lower(), version_id))


def person_group(login: str, name: str, user_id: int) -> Group:
    """An assignee's group, ordered by name."""
    return Group(f"user:{login}", name, (_RANK_NAMED, name.lower(), user_id))


def issue_group(ref: str, title: str, first_seen: int) -> Group:
    """A parent tree's group (named by the parent), ordered by where its first tree is."""
    return Group(ref, title, (_RANK_NAMED, first_seen))


@dataclass(frozen=True, slots=True)
class Placed[K: Hashable]:
    """A row id with the group it is listed in."""

    id: K
    group: Group


def arrange[K: Hashable](
    ids: Sequence[K],
    parent_of: Callable[[K], K | None],
    group_of: Callable[[K, bool, int], Group],
) -> list[Placed[K]]:
    """*ids* (in date order) as listed: by group, trees whole, parents before children.

    *parent_of* gives a row's parent id (any id; only one among *ids* links
    rows). *group_of(top, has_children, index)* gives the group of a tree from
    its top row, whether that row has child rows, and the tree's index in
    date order.
    """
    present = set(ids)
    children: dict[K, list[K]] = defaultdict(list)
    tops: list[K] = []
    for row in ids:
        parent = parent_of(row)
        if parent is not None and parent in present and parent != row:
            children[parent].append(row)
        else:
            tops.append(row)
    trees: dict[Group, list[K]] = defaultdict(list)
    seen: set[K] = set()
    for index, top in enumerate(tops):
        group = group_of(top, bool(children.get(top)), index)
        trees[group].extend(_walk(top, children, seen))
    # Rows in a parent cycle have no top: list them last, each as its own top.
    for row in ids:
        if row not in seen:
            trees[none_group()].extend(_walk(row, children, seen))
    return [Placed(row, group) for group in sorted(trees, key=lambda g: (g.order, g.key)) for row in trees[group]]


def _walk[K: Hashable](top: K, children: dict[K, list[K]], seen: set[K]) -> list[K]:
    """*top* and its descendants, depth first, each once."""
    out: list[K] = []
    stack = [top]
    while stack:
        row = stack.pop()
        if row in seen:
            continue
        seen.add(row)
        out.append(row)
        stack.extend(reversed(children.get(row, ())))
    return out
