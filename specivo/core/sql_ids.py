"""Id sets bound as one array parameter, however many ids they hold.

``column.in_(ids)`` expands to one bind parameter per id, and asyncpg refuses a
statement with more than 32,767 of them. A set that grows with the data (the
journals of a hub's links, the issues of a big frontier) is bound instead as
a single array: ``column = ANY(:ids)``. The array's element type follows the
column (``integer[]`` for an ``integer`` column, ``bigint[]`` otherwise), so
the comparison is a same-type one and the column's index is used.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy import BigInteger, Integer, all_, any_, bindparam
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.sql.elements import ClauseElement, ColumnElement


def _element_type(column: Any) -> Any:
    """``integer`` for an ``integer`` (or ``smallint``) column, else ``bigint``."""
    column_type = getattr(column, "type", None)
    if isinstance(column_type, Integer) and not isinstance(column_type, BigInteger):
        return Integer()
    return BigInteger()


def _ids_param(column: Any, ids: Iterable[int | None]) -> Any:
    """The distinct ids as one array of *column*'s integer type; a None among them is dropped (it matches nothing)."""
    return bindparam(None, sorted({i for i in ids if i is not None}), type_=ARRAY(_element_type(column)))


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
