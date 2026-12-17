"""Order, keyset cursors and the capped count of the issue list.

The list is ordered by the ``field:direction`` pairs a caller asks for
(``created_at:desc`` by default), always ending with the issue id, so every
issue has one place in it.

**Cursors.** The REST API and MCP page with an opaque cursor instead of an
``OFFSET``: the next page starts after the last issue of this one, compared on
the sort's columns (``WHERE (created_at, id) "after" (:created_at, :id)``), so
reading page 1,000 costs what page 1 costs. A cursor holds that issue's sort
values and the sort it was made for; with another sort it is refused (422).
Every issue that exists for the whole paging, and whose sort values do not
change meanwhile, is returned exactly once, whatever is inserted or deleted
in between. An issue whose sort value changes while a client pages (sorted
by ``updated_at`` and edited) can be skipped or returned twice, like any
keyset paging.

NULLs sort as PostgreSQL sorts them by default: last when ascending, first
when descending; the conditions below follow that.

**Count.** The count stops one row past ``max(ISSUE_LIST_COUNT_CAP, offset +
limit)`` (the pattern of keyword search and the audit log): past that the
total is a lower bound (``total_is_lower_bound``), shown ``1000+``.
"""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import Date, DateTime, Integer, String, and_, false, or_
from sqlalchemy.sql.elements import ColumnElement

from specivo.core import constants
from specivo.core.exceptions import ValidationError
from specivo.models.issue import Issue

# Allowed sort columns — prevents SQL injection via user-supplied sort params
ALLOWED_SORT_FIELDS = frozenset(
    {
        "id",
        "subject",
        "status_id",
        "priority_id",
        "tracker_id",
        "assigned_to_id",
        "created_at",
        "updated_at",
        "due_date",
        "done_ratio",
    }
)
DEFAULT_SORT = "created_at:desc"
_INT4 = (-(2**31), 2**31 - 1)


@dataclass(frozen=True, slots=True)
class SortKey:
    """One column of the list's order."""

    name: str
    descending: bool

    @property
    def column(self) -> ColumnElement[Any]:
        """The ``issues`` column (the table's, so comparisons type as SQL expressions)."""
        return Issue.__table__.c[self.name]

    @property
    def nullable(self) -> bool:
        return bool(Issue.__mapper__.columns[self.name].nullable)

    def order(self) -> ColumnElement[Any]:
        return self.column.desc() if self.descending else self.column.asc()

    def text(self) -> str:
        return f"{self.name}:{'desc' if self.descending else 'asc'}"


def sort_keys(sort: str | None) -> list[SortKey]:
    """The order of ``field:direction`` pairs (``created_at:desc`` by default), unknown and repeated fields skipped.

    A unique last key (the id, ascending, unless the sort names it): issues
    equal on the chosen sort (same priority, same status) keep one order, so
    pages neither skip nor repeat them.
    """
    keys: list[SortKey] = []
    for raw in (sort or DEFAULT_SORT).split(","):
        part = raw.strip()
        name, direction = part.rsplit(":", 1) if ":" in part else (part, "asc")
        name = name.strip().lower()
        if name in ALLOWED_SORT_FIELDS and name not in {k.name for k in keys}:
            keys.append(SortKey(name, direction.strip().lower() == "desc"))
    if not keys:
        keys = [SortKey("created_at", True)]
    if "id" not in {k.name for k in keys}:
        keys.append(SortKey("id", False))
    return keys


def order_by(sort: str | None) -> list[ColumnElement[Any]]:
    """The ORDER BY of *sort* (see :func:`sort_keys`)."""
    return [key.order() for key in sort_keys(sort)]


def _signature(keys: list[SortKey]) -> str:
    return ",".join(key.text() for key in keys)


# ---------------------------------------------------------------------------
# Cursor values
# ---------------------------------------------------------------------------


def _dump_value(value: Any) -> Any:
    if isinstance(value, datetime | date):
        return value.isoformat()
    return value


def _load_datetime(raw: Any) -> datetime:
    moment = datetime.fromisoformat(raw)
    if moment.tzinfo is None:
        raise ValueError("no time zone")
    # In UTC, as stored; a moment next to datetime.min or max overflows here (OverflowError) rather than in the query.
    return moment.astimezone(UTC)


def _load_int(raw: Any) -> int:
    if type(raw) is not int or not _INT4[0] <= raw <= _INT4[1]:
        raise ValueError("not an integer column value")
    return raw


def _load_str(raw: Any) -> str:
    if not isinstance(raw, str) or "\x00" in raw:
        raise ValueError("not a string PostgreSQL can hold")
    raw.encode()  # a lone surrogate (from a \ud800 escape) fails here, not in the driver
    return raw


#: Column type -> how a cursor value of it is read back (the first match in this order).
_LOADERS: tuple[tuple[type, Any], ...] = (
    (DateTime, _load_datetime),
    (Date, date.fromisoformat),
    (Integer, _load_int),
    (String, _load_str),
)


def _load_value(key: SortKey, raw: Any) -> Any:
    """*raw* as a value of *key*'s column; ``ValueError`` when it cannot be one."""
    if raw is None:
        if not key.nullable:
            raise ValueError(key.name)
        return None
    column_type = key.column.type
    loader = next(load for kind, load in _LOADERS if isinstance(column_type, kind))
    return loader(raw)


def encode_cursor(sort: str | None, issue: Issue) -> str:
    """The cursor of the page that follows *issue* in the order of *sort*."""
    keys = sort_keys(sort)
    payload = {"s": _signature(keys), "v": [_dump_value(getattr(issue, key.name)) for key in keys]}
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(sort: str | None, cursor: str) -> list[Any]:
    """The sort values *cursor* holds, typed like their columns; a 422 for a cursor not made for *sort*."""
    keys = sort_keys(sort)
    try:
        if len(cursor) > constants.ISSUE_LIST_CURSOR_MAX_LENGTH:
            raise ValueError("too long")
        payload = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if not isinstance(payload, dict) or payload.get("s") != _signature(keys):
            raise ValueError("sort")
        raw_values = payload.get("v")
        if not isinstance(raw_values, list) or len(raw_values) != len(keys):
            raise ValueError("values")
        return [_load_value(key, raw) for key, raw in zip(keys, raw_values, strict=True)]
    except ValueError, TypeError, OverflowError, binascii.Error, UnicodeError:
        raise ValidationError(
            "Invalid cursor: pass next_cursor from the previous page unchanged, with the same sort.", field="cursor"
        ) from None


# ---------------------------------------------------------------------------
# Keyset condition
# ---------------------------------------------------------------------------


def _after(key: SortKey, value: Any) -> ColumnElement[bool] | None:
    """Rows strictly after *value* on *key* alone (None: no row is)."""
    column = key.column
    if value is None:
        # NULLs are first when descending (every value follows them) and last when ascending (nothing does).
        return column.is_not(None) if key.descending else None
    if key.descending:
        smaller: ColumnElement[bool] = column < value
        return smaller
    larger: ColumnElement[bool] = column > value
    return or_(larger, column.is_(None)) if key.nullable else larger


def _equal(key: SortKey, value: Any) -> ColumnElement[bool]:
    return key.column.is_(None) if value is None else key.column == value


def _at_or_after_first(key: SortKey, value: Any) -> ColumnElement[bool] | None:
    """A bound on the first sort column alone that every following row meets, for the index range."""
    if value is None:
        # NULLs and what follows them: every row when descending, the NULLs when ascending.
        return None if key.descending else key.column.is_(None)
    if key.descending:
        at_most: ColumnElement[bool] = key.column <= value
        return at_most
    at_least: ColumnElement[bool] = key.column >= value
    return None if key.nullable else at_least


def after_cursor(sort: str | None, values: list[Any]) -> ColumnElement[bool]:
    """The rows that follow the row with sort *values* in the order of *sort*.

    ``(a, b, id) after (x, y, z)`` is ``a after x OR (a = x AND (b after y OR
    (b = y AND id > z)))``, written out so mixed directions and NULLs work,
    with the first column's bound (``a <= x`` for a descending ``a``) also on
    its own, so an index on it reads from the cursor on.
    """
    keys = sort_keys(sort)
    branches: list[ColumnElement[bool]] = []
    equal_before: list[ColumnElement[bool]] = []
    for key, value in zip(keys, values, strict=True):
        after = _after(key, value)
        if after is not None:
            branches.append(and_(*equal_before, after))
        equal_before.append(_equal(key, value))
    if not branches:
        return false()
    condition = or_(*branches)
    bound = _at_or_after_first(keys[0], values[0])
    return condition if bound is None else and_(bound, condition)


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------


def check_paging(offset: int, cursor: str | None) -> None:
    """Refuse (422) an offset past ``ISSUE_LIST_MAX_OFFSET`` and an offset given with a cursor."""
    if cursor and offset:
        raise ValidationError("Pass either cursor or offset, not both.", field="offset")
    if offset > constants.ISSUE_LIST_MAX_OFFSET:
        raise ValidationError(
            f"offset is limited to {constants.ISSUE_LIST_MAX_OFFSET}: page further with cursor, set to the "
            "previous page's next cursor (next_cursor in the API, the 'Next page: cursor=...' line in MCP).",
            field="offset",
        )


def count_limit(offset: int, limit: int) -> int:
    """How many rows the count of a page at *offset* reads at most (it reads one more to tell "N+")."""
    return max(constants.ISSUE_LIST_COUNT_CAP, offset + limit)


@dataclass(slots=True)
class IssuePage:
    """One page of the issue list.

    ``total`` stops one row past the count limit: then ``total_is_lower_bound``
    is true (shown ``1000+``) and a reader paging ``while offset < total``
    still reaches the next page. ``next_cursor`` is None on the last page.
    """

    items: list[Issue]
    total: int
    total_is_lower_bound: bool = False
    next_cursor: str | None = None

    @property
    def lower_bound_label(self) -> str | None:
        """``1000+`` when the total is a lower bound, else None (the exact total is shown as it is)."""
        return self.total_label if self.total_is_lower_bound else None

    @property
    def total_label(self) -> str:
        """``1000+`` past the count limit, else the exact total."""
        return f"{self.total - 1}+" if self.total_is_lower_bound else str(self.total)
