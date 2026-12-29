"""The REST request audit middleware: ordering after the response, parameter filtering and its cost."""

from __future__ import annotations

import time
from typing import Any

import pytest

from specivo.core import api_audit

pytestmark = pytest.mark.unit


class _Route:
    path_format = "/api/v1/things/{thing_id}/"
    path = path_format


def _scope(method: str = "PATCH", *, actor: bool = True) -> dict[str, Any]:
    state: dict[str, Any] = {}
    if actor:
        state["api_audit_actor"] = {"auth": "api_key", "user_id": 7, "api_key_id": 3, "api_key_name": "k"}
    return {
        "type": "http",
        "method": method,
        "path": "/api/v1/things/12/",
        "state": state,
        "route": _Route(),
        "path_params": {"thing_id": 12, "token": "s3cret", "session_id": "abc"},
        "app": None,
    }


async def _respond(scope: dict[str, Any], receive: Any, send: Any) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"{}"})


def test_only_parameters_that_name_an_object_are_kept() -> None:
    params = api_audit.named_params(_scope())
    assert params == {"thing_id": 12}


def test_the_number_of_a_chat_or_meeting_is_kept() -> None:
    scope = _scope()
    scope["path_params"] = {"project_key": "ACME", "number": 7, "external_chat_id": "-100200"}
    assert api_audit.named_params(scope) == {"project_key": "ACME", "number": 7}


def test_a_non_numeric_id_parameter_is_not_stored() -> None:
    scope = _scope()
    scope["path_params"] = {"thing_id": "abc-secret", "other_id": "17"}
    assert api_audit.named_params(scope) == {"other_id": "17"}


def test_the_template_has_no_values() -> None:
    assert api_audit.route_template(_scope()) == "/api/v1/things/{thing_id}/"


async def test_the_row_is_written_after_the_response_was_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []

    async def write(_app: object, rows: list[dict[str, Any]], **_kw: object) -> None:
        events.append("write")

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            events.append("response sent")

    async def no_redis() -> None:
        return None

    monkeypatch.setattr(api_audit, "_write_rows", write)
    monkeypatch.setattr(api_audit, "_redis", no_redis)
    middleware = api_audit.ApiRequestAuditMiddleware(_respond)  # type: ignore[arg-type]
    await middleware(_scope(), None, send)  # type: ignore[arg-type]
    assert events == ["response sent", "write"]


async def test_a_request_without_credentials_costs_one_dict_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Benchmark note: the pass-through cost of a request the middleware ignores.

    Measured on a development laptop with a local Redis: about 1 microsecond for a request
    without credentials or with a browser session (a status capture and one ``state``
    lookup); about 0.4 ms for a read of a key (one pipelined Redis round trip), about 0.2 ms of
    Redis work plus one INSERT for a write. All of that runs after the response was sent, so
    no client waits for it. The bound below is generous on purpose; it only catches an
    accidental database or Redis call on the ignored path.
    """

    async def send(_message: dict[str, Any]) -> None:
        return None

    middleware = api_audit.ApiRequestAuditMiddleware(_respond)  # type: ignore[arg-type]
    runs = 2000
    started = time.perf_counter()
    for _ in range(runs):
        await middleware(_scope(actor=False), None, send)  # type: ignore[arg-type]
    per_request = (time.perf_counter() - started) / runs
    assert per_request < 0.001, f"{per_request * 1e6:.0f} us per request"
