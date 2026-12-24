"""``specivo.core.path_ids``: only the driver refusing one of the request's path ids beyond int4 counts.

- The refused value is read from the driver's own error, below SQLAlchemy's
  wrapper (whose text carries the statement and its parameters).
- A refused value that is not a path id (an overflowing body or query value)
  is not answered as an unknown row, even when a path id is beyond int4 too.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import APIRouter
from sqlalchemy.exc import DBAPIError
from starlette.requests import Request

from specivo.core.path_ids import _refused_integers, overflowing_path_ids, path_id_overflow

pytestmark = pytest.mark.unit

_router = APIRouter()


@_router.get("/journals/{journal_id}/rows/{number}/")
async def _endpoint(journal_id: int, number: int, name: str = "") -> None:  # pragma: no cover - never called
    return None


_ROUTE = _router.routes[0]


def _request(**path_params: Any) -> Request:
    return Request(
        {"type": "http", "method": "GET", "path": "/", "headers": [], "route": _ROUTE, "path_params": path_params}
    )


def _refusal(value: str, sql_text: str = "SELECT 1") -> DBAPIError:
    """A refusal shaped like SQLAlchemy's asyncpg dialect: wrapper -> InterfaceError(text) -> driver error."""
    text = f"invalid input for query argument $1: {value} (value out of int32 range)"
    driver = ValueError(text)
    adapted = RuntimeError(text)
    adapted.__cause__ = driver
    return DBAPIError(sql_text, {"q": "x"}, adapted)


def test_the_path_ids_beyond_int4_are_read_as_fastapi_reads_them() -> None:
    request = _request(journal_id="99999999999.0", number="7")
    assert overflowing_path_ids(request) == {99999999999}
    assert overflowing_path_ids(_request(journal_id="12", number="-3000000000")) == {-3000000000}
    assert overflowing_path_ids(_request(journal_id="abc", number="1")) == set()


def test_the_refused_value_comes_from_the_driver_error_only() -> None:
    assert _refused_integers(_refusal("99999999999")) == {99999999999}
    assert _refused_integers(_refusal("[1, 99999999999]")) == {1, 99999999999}
    # Text in the statement or its parameters that looks like the driver's words counts for nothing.
    spoof = DBAPIError("argument $1: 99999999999 (value out of int32 range)", {}, RuntimeError("duplicate key value"))
    assert _refused_integers(spoof) == set()


def test_only_a_refused_path_id_is_an_unknown_id() -> None:
    request = _request(journal_id="99999999999", number="1")
    assert path_id_overflow(request, _refusal("99999999999"))
    # A path id beyond int4 on a bigint column, and an overflowing value from elsewhere: still the error.
    assert not path_id_overflow(request, _refusal("5000000000"))
    assert not path_id_overflow(_request(journal_id="12", number="1"), _refusal("99999999999"))
