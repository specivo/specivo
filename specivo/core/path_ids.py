"""An int path id the database column cannot hold answers the 404 of an unknown id, never a 500.

Most ids are ``int4``: a path id such as ``99999999999`` reached asyncpg,
which refused to encode it ("value out of int32 range"), and the request
ended as a 500. Some ids are ``bigint`` (journals, agent sessions, AI usage
entries, commits): for those the same number is just an unknown id, and a
bound of ``int4`` on every route would make real rows unreachable once a
table passes 2**31 - 1.

So the bound is the column's own, applied where the driver refuses:
:func:`path_id_overflow` tells the ``DBAPIError`` handler
(``specivo.core.exceptions.database_error_handler``) that the error is the
driver refusing to encode, for its column, an integer that is one of the
route's ``int`` path parameters beyond ``int4``. The
handler then answers the 404 an unknown id gets, the API's JSON envelope or
the page's error page. Every route is covered, a new one and the plugins'
included, after its authentication and permission checks, like any unknown
id. A route that declares its own bound (``Path(le=...)``) keeps its 422; a
value that is no integer stays FastAPI's 422.
"""

from __future__ import annotations

import re
from typing import Any

from fastapi import Request
from fastapi.dependencies.models import Dependant
from pydantic import TypeAdapter
from pydantic import ValidationError as PydanticValidationError

from specivo.core.constants import MAX_DB_INT

#: The smallest ``int4``.
MIN_DB_INT = -MAX_DB_INT - 1
#: Parses a path value the way FastAPI does for an ``int`` parameter (lax mode: "12.0" is 12).
_INT = TypeAdapter(int)
#: The driver refusing an integer argument its column type cannot hold, with the value it refused (asyncpg:
#: "invalid input for query argument $1: 99999999999 (value out of int32 range)"; an array argument lists several).
_REFUSED = re.compile(r"query argument \$\d+: (.*?) \(value out of int(?:16|32|64) range\)", re.S)


def path_params(dependant: Dependant) -> list[Any]:
    """The path parameters of *dependant* and of its dependencies, each dependency once."""
    found: list[Any] = []
    seen: set[int] = set()
    pending = [dependant]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        found.extend(current.path_params)
        pending.extend(current.dependencies)
    return found


def int_path_params(route: Any) -> tuple[str, ...]:
    """The names of *route*'s ``int`` path parameters, its dependencies' included."""
    dependant = getattr(route, "dependant", None)
    if dependant is None:
        return ()
    return tuple(dict.fromkeys(p.alias for p in path_params(dependant) if p.field_info.annotation is int))


def _beyond_int4(raw: object) -> int | None:
    """*raw* (a path value: text, or an int from an ``{x:int}`` convertor) when it is an integer outside ``int4``."""
    try:
        number = raw if isinstance(raw, int) else _INT.validate_python(raw)
    except PydanticValidationError:
        return None
    return None if MIN_DB_INT <= number <= MAX_DB_INT else number


def overflowing_path_ids(request: Request) -> set[int]:
    """The values of the ``int`` path parameters of *request*'s route that lie outside ``int4``."""
    route = request.scope.get("route")
    if route is None:
        return set()
    params = request.path_params
    found = {_beyond_int4(params[name]) for name in int_path_params(route) if name in params}
    return {number for number in found if number is not None}


def _refused_integers(exc: BaseException) -> set[int]:
    """The integers the driver refused to encode, read from the driver's own error in *exc*'s cause chain.

    Starts below SQLAlchemy's wrapper, whose text also carries the statement and its parameters (user
    text that could look like the driver's words).
    """
    refused: set[int] = set()
    seen: set[int] = set()
    current: BaseException | None = getattr(exc, "orig", None)
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        text = str(current.args[0]) if current.args else ""
        for match in _REFUSED.finditer(text):
            refused.update(int(n) for n in re.findall(r"-?\d+", match.group(1)))
        current = current.__cause__
    return refused


def path_id_overflow(request: Request, exc: BaseException) -> bool:
    """Whether *exc* is the driver refusing an int path id of *request* (answer it as an unknown id).

    The value the driver refused must be one of the request's path ids beyond ``int4``: an overflowing
    body or query value is not answered as an unknown row.
    """
    beyond = overflowing_path_ids(request)
    return bool(beyond) and bool(beyond & _refused_integers(exc))
