"""Id and value sets bound as one array parameter, however many they hold.

``column.in_(ids)`` expands to one bind parameter per id, and asyncpg refuses a
statement with more than 32,767 of them. A set that grows with the data (the
journals of a hub's links, the issues of a big frontier) is bound instead as
a single array: ``column = ANY(:ids)``. The array's element type follows the
column (``integer[]`` for an ``integer`` column, ``bigint[]`` otherwise), so
the comparison is a same-type one and the column's index is used. An id that
does not fit the column's type is dropped, like None: it matches no row, so
an id taken from a request never makes the statement fail.

:func:`values_in` does the same for a column of any other type (``text``,
``varchar``, ``uuid``): the array is of the column's own type. :func:`id_rows`
turns an id set into rows (``unnest``), for a read capped per id.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy import BigInteger, Integer, String, all_, any_, bindparam, func
from sqlalchemy import column as sql_column
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.sql.elements import ClauseElement, ColumnElement
from sqlalchemy.sql.selectable import TableValuedAlias

_INT32 = (-(2**31), 2**31 - 1)
_INT64 = (-(2**63), 2**63 - 1)


def _element_type(column: Any) -> tuple[Any, tuple[int, int]]:
    """``integer`` for an ``integer`` (or ``smallint``) column, else ``bigint``, with the range of values it holds."""
    column_type = getattr(column, "type", None)
    if isinstance(column_type, Integer) and not isinstance(column_type, BigInteger):
        return Integer(), _INT32
    return BigInteger(), _INT64


def _ids_param(column: Any, ids: Iterable[int | None]) -> Any:
    """The distinct ids as one array of *column*'s integer type; None and ids outside that type are dropped."""
    element, (low, high) = _element_type(column)
    wanted = sorted({i for i in ids if i is not None and low <= i <= high})
    return bindparam(None, wanted, type_=ARRAY(element))


def id_in(column: Any, ids: Iterable[int | None] | ClauseElement) -> ColumnElement[bool]:
    """``column = ANY(:ids)``: *column* is one of the integer *ids* (false for none).

    A SQL selectable (a subquery of ids) is passed through as ``column IN (subquery)``.
    """
    if isinstance(ids, ClauseElement):
        return column.in_(ids)  # type: ignore[no-any-return]
    clause: ColumnElement[bool] = column == any_(_ids_param(column, ids))
    return clause


def id_not_in(column: Any, ids: Iterable[int | None] | ClauseElement) -> ColumnElement[bool]:
    """``column <> ALL(:ids)``: *column* is none of the integer *ids* (true for none; NULL for a NULL column).

    A SQL selectable is passed through as ``column NOT IN (subquery)``.
    """
    if isinstance(ids, ClauseElement):
        return column.not_in(ids)  # type: ignore[no-any-return]
    clause: ColumnElement[bool] = column != all_(_ids_param(column, ids))
    return clause


def values_in(column: Any, values: Iterable[Any]) -> ColumnElement[bool]:
    """``column = ANY(:values)`` for a non-integer column (strings, UUIDs); None is dropped (false for none).

    The array is of the column's type (``varchar(n)`` columns bind as ``varchar[]``, so values longer than the
    column cannot fail the cast).
    """
    column_type = column.type
    element: Any = String() if isinstance(column_type, String) else column_type
    wanted = list(dict.fromkeys(v for v in values if v is not None))
    clause: ColumnElement[bool] = column == any_(bindparam(None, wanted, type_=ARRAY(element)))
    return clause


def id_rows(column: Any, ids: Iterable[int | None], name: str = "ids") -> TableValuedAlias:
    """``unnest(:ids) AS name(node)``: the distinct integer *ids* as rows of one column ``node``.

    The array is typed like *column* (see :func:`id_in`). A ``LATERAL`` subquery
    that refers to ``node`` then runs once per id, so a read capped per item
    (its first rows by id) reads many items in one statement.
    """
    element, _bounds = _element_type(column)
    rows: TableValuedAlias = (
        func.unnest(_ids_param(column, ids)).table_valued(sql_column("node", element)).render_derived(name=name)
    )
    return rows
