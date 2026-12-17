"""Metadata ``key=value`` filters of the issue list, answered by the GIN index on ``issue_metadata``.

A pair matches an issue whose metadata value at *key*, read as text
(``issue_metadata ->> key``), equals *value*, or whose list at *key* holds the
string *value*. Written that way the condition reads every issue of the
project: ``->>`` and ``->`` cannot use ``ix_issues_metadata_gin``. Each
alternative is therefore written as a containment (``issue_metadata @> doc``),
which the index answers, with the same matches:

- a string: ``@> {key: value}``;
- a list holding the string: ``@> {key: [value]}``;
- a number, ``true`` or ``false`` whose text is *value*: ``@> {key: <value as
  JSON>}``, rechecked with ``->> key = value``, because containment compares
  numbers by value (``5`` holds ``5.0``) where the text comparison does not.

``->>`` turns a number back into text the way PostgreSQL prints it, digits
with an optional fraction and never an exponent, so only such a *value*
(``-?digits[.digits]``, at most 100 characters) can match a number. ``null`` never matches: ``->>``
of a JSON null is SQL ``NULL``. A *value* that is the JSON text of a list or
an object (``["a", "b"]``) matched a list or object stored under *key* with
that exact text; that alternative keeps the old ``->>`` comparison, so such a
filter is not served by the index (its string alternatives still are, but an
``OR`` with an unindexed arm reads the whole project).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any

from sqlalchemy import and_, cast, literal, or_
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.sql.elements import ColumnElement

from specivo.models.issue import Issue

#: How PostgreSQL prints a JSON number (``numeric_out``): no exponent, no plus sign, no leading zeros.
_NUMBER_TEXT = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?")
_BOOLEAN_TEXT = frozenset({"true", "false"})
#: Longest number text matched as a number: a longer *value* is compared as a string only.
_MAX_NUMBER_TEXT = 100


def _scalar_document(key: str, value: str) -> ColumnElement[Any] | None:
    """``{key: <value as a JSON number or boolean>}`` as jsonb when *value* is how ``->>`` prints one; else None."""
    if value not in _BOOLEAN_TEXT and (len(value) > _MAX_NUMBER_TEXT or not _NUMBER_TEXT.fullmatch(value)):
        return None
    # The value text goes in unchanged (not through a Python float), so the number is exactly the one written.
    return cast(literal("{" + json.dumps(key) + ": " + value + "}"), JSONB)


def _is_container_text(value: str) -> bool:
    """Whether *value* is the JSON text of a list or an object (what ``->>`` prints for one)."""
    if not value.startswith(("[", "{")):
        return False
    try:
        return isinstance(json.loads(value), list | dict)
    except ValueError, RecursionError:  # RecursionError: nesting deeper than the parser goes
        return False


def metadata_match(key: str, value: str) -> ColumnElement[bool]:
    """The condition of one ``key=value`` pair (see the module docstring)."""
    document = Issue.issue_metadata
    arms: list[ColumnElement[bool]] = [document.contains({key: value}), document.contains({key: [value]})]
    scalar = _scalar_document(key, value)
    if scalar is not None:
        arms.append(and_(document.op("@>")(scalar), document[key].astext == value))
    elif _is_container_text(value):
        arms.append(document[key].astext == value)
    return or_(*arms)


def metadata_conditions(pairs: Iterable[tuple[str, Any]] | None) -> list[ColumnElement[bool]]:
    """One condition per metadata ``key=value`` pair (AND-combined by the caller); values are compared as text."""
    return [metadata_match(key, str(value)) for key, value in pairs or ()]
