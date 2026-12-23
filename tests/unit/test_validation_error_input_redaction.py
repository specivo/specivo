"""Validation errors show the offending input back, but never a secret, a whole object or a missing field's body."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.exceptions import RequestValidationError

from specivo.core.exceptions import request_validation_error_handler

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _details(error: dict[str, Any]) -> dict[str, Any]:
    response = await request_validation_error_handler(None, RequestValidationError([error]))  # type: ignore[arg-type]
    [shown] = json.loads(response.body)["errors"]
    return shown["details"]


async def test_a_plain_value_is_shown_back() -> None:
    details = await _details({"type": "int_parsing", "loc": ("body", "estimated_hours"), "msg": "x", "input": "abc"})
    assert details == {"type": "int_parsing", "input": "abc"}


@pytest.mark.parametrize(
    "loc",
    [
        ("body", "api_key"),
        ("body", "provider", "client_secret"),
        ("body", "password"),
        ("body", "api_key", 0),  # an item inside a secret field
        ("body", "tokens", "refresh_token", "value"),
    ],
)
async def test_input_under_a_secret_field_is_never_shown(loc: tuple[Any, ...]) -> None:
    details = await _details({"type": "string_too_long", "loc": loc, "msg": "x", "input": "ssk_" + "k" * 40})
    assert details["input"] is None


@pytest.mark.parametrize(
    "error",
    [
        {"type": "extra_forbidden", "loc": ("body", "settings"), "msg": "x", "input": {"api_key": "ssk_kkkk"}},
        {"type": "list_type", "loc": ("body", "items"), "msg": "x", "input": ["ssk_kkkk"]},
        {"type": "missing", "loc": ("body", "name"), "msg": "x", "input": {"api_key": "ssk_kkkk"}},
        {"type": "model_attributes_type", "loc": ("body",), "msg": "x", "input": "ssk_kkkk"},
    ],
)
async def test_objects_lists_missing_fields_and_body_errors_show_no_input(error: dict[str, Any]) -> None:
    details = await _details(error)
    assert details["input"] is None
    assert "ssk_kkkk" not in json.dumps(details)
