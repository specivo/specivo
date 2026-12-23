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
driver refusing an integer out of its column's range while the route's
``int`` path parameters hold a value no ``int4`` column can hold. The
handler then answers the 404 an unknown id gets, the API's JSON envelope or
the page's error page. Every route is covered, a new one and the plugins'
included, after its authentication and permission checks, like any unknown
id. A route that declares its own bound (``Path(le=...)``) keeps its 422; a
value that is no integer stays FastAPI's 422.
"""

from __future__ import annotations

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
#: The driver's words for an integer its column type cannot hold (asyncpg: "value out of int32 range").
_OUT_OF_RANGE = ("out of int16 range", "out of int32 range", "out of int64 range")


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


def _beyond_int4(raw: object) -> bool:
    """Whether *raw* (a path value: text, or an int from an ``{x:int}`` convertor) is an integer outside ``int4``."""
    try:
        number = raw if isinstance(raw, int) else _INT.validate_python(raw)
    except PydanticValidationError:
        return False
    return not MIN_DB_INT <= number <= MAX_DB_INT


def _driver_refused_an_integer(exc: BaseException) -> bool:
    """Whether *exc* (a SQLAlchemy ``DBAPIError``, its cause chain followed) is the driver refusing an integer."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if any(words in str(current) for words in _OUT_OF_RANGE):
            return True
        current = getattr(current, "orig", None) or getattr(current, "__cause__", None)
    return False


def overflowing_path_id(request: Request) -> bool:
    """Whether one of the ``int`` path parameters of *request*'s route holds a value outside ``int4``."""
    route = request.scope.get("route")
    if route is None:
        return False
    params = request.path_params
    return any(name in params and _beyond_int4(params[name]) for name in int_path_params(route))


def path_id_overflow(request: Request, exc: BaseException) -> bool:
    """Whether *exc* is the driver refusing an int path id of *request* (answer it as an unknown id)."""
    return overflowing_path_id(request) and _driver_refused_an_integer(exc)
