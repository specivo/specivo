"""Subtree matching on ``projects.path``, an ltree path stored as text.

A ``LIKE 'prefix.%'`` match is wrong for these paths: labels may hold ``_``,
which ``LIKE`` reads as "any one character", so ``a_b.%`` also matches
``axb.child``. The ltree descendant operator ``<@`` compares labels exactly,
and the cast matches the GiST index on ``CAST(path AS ltree)``. Raw SQL spells
the same test ``CAST(path AS ltree) <@ CAST(:prefix AS ltree)``
(``ProjectService._reparent`` and ``rename``).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import cast, literal
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.types import UserDefinedType


class Ltree(UserDefinedType[str]):
    """The PostgreSQL ``ltree`` type, for casts only."""

    cache_ok = True

    def get_col_spec(self, **_kw: Any) -> str:
        return "ltree"


def in_subtree(column: ColumnElement[str] | InstrumentedAttribute[str], path: str) -> ColumnElement[bool]:
    """*column* (an ltree path as text) is *path* or a descendant of it."""
    return cast(column, Ltree()).op("<@")(cast(literal(path), Ltree()))
