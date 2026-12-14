"""Id sets bound as one array parameter, however many ids they hold.

``column.in_(ids)`` expands to one bind parameter per id, and asyncpg refuses a
statement with more than 32,767 of them. A set that grows with the data (the
journals of a hub's links, the issues of a big frontier) is bound instead as
a single ``bigint[]``: ``column = ANY(:ids)``. Postgres compares an ``integer``
column with ``bigint`` elements in the same operator family, so the column's
index is still used.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy import BigInteger, all_, any_, bindparam
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.sql.elements import ColumnElement


def _ids_param(ids: Iterable[int | None]) -> Any:
    """The distinct ids as one ``bigint[]``; a None among them is dropped (it would match nothing anyway)."""
    return bindparam(None, sorted({i for i in ids if i is not None}), type_=ARRAY(BigInteger))


def id_in(column: Any, ids: Iterable[int | None]) -> ColumnElement[bool]:
    """``column = ANY(:ids)``: *column* is one of the integer *ids* (false for none)."""
    clause: ColumnElement[bool] = column == any_(_ids_param(ids))
    return clause


def id_not_in(column: Any, ids: Iterable[int | None]) -> ColumnElement[bool]:
    """``column <> ALL(:ids)``: *column* is none of the integer *ids* (true for none; NULL for a NULL column)."""
    clause: ColumnElement[bool] = column != all_(_ids_param(ids))
    return clause
