"""JSON loading and field checks shared by the JSON parsers (WhisperX, canonical, Specivo Speech).

``json.loads`` with ``NaN`` and ``Infinity`` refused; nesting too deep for the
decoder and numbers with too many digits are ``invalid_json`` instead of an
exception. Field checks record ``invalid_structure`` with the JSON path and let
the parser go on, so one report lists every broken segment (up to the cap).
"""

from __future__ import annotations

import json
from typing import Any

from specivo.conversations.transcripts.result import IssueCode, Report, fatal
from specivo.conversations.transcripts.timecode import checked_ms


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"{name} is not allowed")


def load_json(text: str) -> Any:
    try:
        return json.loads(text, parse_constant=_refuse_constant)
    except json.JSONDecodeError as exc:
        raise fatal(IssueCode.INVALID_JSON, f"Invalid JSON: {exc.msg} (column {exc.colno}).", line=exc.lineno) from None
    except (RecursionError, ValueError) as exc:
        message = "nested too deeply" if isinstance(exc, RecursionError) else str(exc)[:120]
        raise fatal(IssueCode.INVALID_JSON, f"Invalid JSON: {message}.") from None


def list_field(data: Any, key: str, report: Report) -> list[Any]:
    """``data[key]`` when ``data`` is an object holding a list there, else an error and ``[]``."""
    if not isinstance(data, dict):
        report.error(IssueCode.INVALID_STRUCTURE, None, "Expected a JSON object at the top level.", "$")
        return []
    value = data.get(key)
    if not isinstance(value, list):
        state = "missing" if value is None else "not a list"
        report.error(IssueCode.INVALID_STRUCTURE, None, f'"{key}" is {state}.', f"$.{key}")
        return []
    return value


def is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def optional_text(item: dict[str, Any], key: str, path: str, report: Report) -> str | None:
    """A string or null field; anything else is an error."""
    value = item.get(key)
    if value is None or isinstance(value, str):
        return value
    report.error(IssueCode.INVALID_STRUCTURE, None, f'"{key}" must be a string or null.', f"{path}.{key}")
    return None


def required_text(item: dict[str, Any], key: str, path: str, report: Report) -> str:
    value = item.get(key)
    if isinstance(value, str):
        return value
    state = "missing" if value is None else "not a string"
    report.error(IssueCode.INVALID_STRUCTURE, None, f'"{key}" is {state}.', f"{path}.{key}")
    return ""


def optional_ms(item: dict[str, Any], key: str, path: str, report: Report) -> int | None:
    """An integer millisecond field or null; another type is an error, a value out of range a warning."""
    value = item.get(key)
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        report.error(IssueCode.INVALID_STRUCTURE, None, f'"{key}" must be an integer or null.', f"{path}.{key}")
        return None
    millis = checked_ms(value)
    if millis is None:
        report.warn(
            IssueCode.BAD_TIMESTAMP, None, f'"{key}" is out of range; the passage has no {key}.', f"{path}.{key}"
        )
    return millis
