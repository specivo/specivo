"""Int path ids that no row can have answer 404 before a handler reads them.

Ids in the database are ``int4``: a path id such as ``99999999999`` would
reach asyncpg, overflow and end as a 500. :func:`bounded_path_ids` is one
dependency on the API and web routers (``specivo.main``): every ``int`` path
parameter of the route (its dependencies' included) outside ``1`` ..
:data:`~specivo.core.constants.MAX_DB_INT` is refused with the 404 an unknown
id gets, so a route needs no bound of its own and a new route is covered
without thinking of it.

A parameter that declares its own upper bound (``Path(le=...)``) keeps its
own answer (a 422) and is not checked here; one that is not an integer at
all is left to FastAPI's validation (a 422). The check runs before the
route's other dependencies (authentication included), like a path convertor
that does not match: an id that cannot exist is no route.
"""

from __future__ import annotations

from contextlib import suppress
from typing import Any

from fastapi import Request
from fastapi.dependencies.models import Dependant

from specivo.core.constants import MAX_DB_INT
from specivo.core.exceptions import NotFoundError

#: Where a route keeps the names of its unbounded ``int`` path parameters (computed once per route).
_CACHE_ATTR = "_specivo_unbounded_int_path_params"


def _bounded(metadata: list[Any]) -> bool:
    """Whether the parameter declares an upper bound of its own (``le`` / ``lt``)."""
    return any(getattr(m, "le", None) is not None or getattr(m, "lt", None) is not None for m in metadata)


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


def unbounded_int_path_params(route: Any) -> tuple[str, ...]:
    """The names of *route*'s ``int`` path parameters without an upper bound of their own (cached on the route)."""
    cached: tuple[str, ...] | None = getattr(route, _CACHE_ATTR, None)
    if cached is not None:
        return cached
    dependant = getattr(route, "dependant", None)
    names: tuple[str, ...] = ()
    if dependant is not None:
        params = path_params(dependant)
        names = tuple(
            dict.fromkeys(
                p.alias for p in params if p.field_info.annotation is int and not _bounded(p.field_info.metadata)
            )
        )
    with suppress(AttributeError, TypeError):  # a frozen route object: computed again next time
        setattr(route, _CACHE_ATTR, names)
    return names


def _out_of_range(raw: object) -> bool:
    """Whether *raw* (a path value: text, or an int from an ``{x:int}`` convertor) is an integer no id can be."""
    if isinstance(raw, int):
        number = raw
    else:
        try:
            number = int(str(raw))
        except ValueError:
            return False  # not an integer: FastAPI's validation answers it
    return not 1 <= number <= MAX_DB_INT


async def bounded_path_ids(request: Request) -> None:
    """Refuse (404) an ``int`` path id outside ``1`` .. ``MAX_DB_INT``; see the module docstring."""
    route = request.scope.get("route")
    if route is None:
        return
    params = request.path_params
    for name in unbounded_int_path_params(route):
        if name in params and _out_of_range(params[name]):
            raise NotFoundError()
