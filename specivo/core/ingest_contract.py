"""Shared pieces of Specivo's ingest contracts (``specivo.ai-usage.v1``, ``specivo.agent-activity.v1``).

Pure functions, no database:

- :class:`ContractSchemas`: the request schemas of one contract version, loaded
  from the server's copy under ``specivo/data/contracts/<contract>/<version>/``,
  with a ``$ref`` registry and cached validators;
- :class:`Problem` and :class:`RecordRejectedError`: a warning or error about
  one record, as the result bodies carry them;
- :func:`check_schema`: a schema check that collects unknown properties (they
  are ignored with the warning ``unknown_fields``) apart from the first real
  error, whose message never echoes the offending value;
- :func:`strip_unknown`, :func:`unknown_fields_warning`, :func:`too_deep`;
- :func:`parse_instant` and :func:`check_usage_date`: the time rules both
  contracts share.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import cached_property
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError as SchemaError
from referencing import Registry, Resource

#: Where the server's copies of the published contracts live.
CONTRACTS_DIR = Path(__file__).resolve().parent.parent / "data" / "contracts"
#: Oldest ``usage_date`` accepted, in days before today (UTC).
MAX_AGE_DAYS = 400
#: How far ahead of the server's clock an instant or a day may be.
CLOCK_SKEW = timedelta(minutes=10)
#: Deepest nesting of objects and arrays a body may have (a valid one has at most 5).
MAX_JSON_DEPTH = 16


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class ContractSchemas:
    """The request schemas of one contract version (``*.schema.json`` in *directory*)."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    @cached_property
    def by_name(self) -> dict[str, dict[str, Any]]:
        """The schemas by file name."""
        return {path.name: json.loads(path.read_text()) for path in sorted(self.directory.glob("*.schema.json"))}

    @cached_property
    def registry(self) -> Registry[Any]:
        """A registry holding every schema under its ``$id``, for ``$ref`` resolution."""
        resources = [(schema["$id"], Resource.from_contents(schema)) for schema in self.by_name.values()]
        return Registry().with_resources(resources)

    @cached_property
    def record(self) -> Draft202012Validator:
        return Draft202012Validator(self.by_name["record.schema.json"], registry=self.registry)

    @cached_property
    def batch(self) -> Draft202012Validator:
        return Draft202012Validator(self.by_name["batch.schema.json"], registry=self.registry)


@dataclass(frozen=True, slots=True)
class Problem:
    """A warning or an error about one record (or the batch): a code, a message and a field path."""

    code: str
    message: str
    field: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "field": self.field}


class RecordRejectedError(Exception):
    """A record the server refuses; carries the :class:`Problem`."""

    def __init__(self, code: str, message: str, field: str | None = None) -> None:
        super().__init__(message)
        self.problem = Problem(code, message, field)


def _path(parts: Any) -> str | None:
    text = ".".join(str(part) for part in parts)
    return text or None


def _extra_properties(error: SchemaError) -> list[str]:
    instance = error.instance if isinstance(error.instance, Mapping) else {}
    declared = error.schema.get("properties", {}) if isinstance(error.schema, Mapping) else {}
    return sorted(str(name) for name in instance if name not in declared)


def _message(error: SchemaError) -> str:
    """A schema error as a short sentence; the offending value is never echoed for long strings."""
    where = _path(error.absolute_path) or "the record"
    validator = error.validator
    if validator == "required":
        return error.message.replace("is a required property", "is required")
    if validator == "pattern" or validator == "format":
        return f"{where} does not have the expected format"
    if validator in ("maxLength", "minLength"):
        bound = "at most" if validator == "maxLength" else "at least"
        return f"{where} must be {bound} {error.validator_value} characters long"
    if validator in ("minimum", "maximum"):
        return f"{where} must be {'at least' if validator == 'minimum' else 'at most'} {error.validator_value}"
    if validator in ("maxItems", "minItems"):
        return f"{where} must have {'at most' if validator == 'maxItems' else 'at least'} {error.validator_value} items"
    if validator == "type":
        return f"{where} must be of type {error.validator_value}"
    if validator in ("enum", "const"):
        return f"{where} must be one of the values the contract defines"
    return f"{where} is not valid"


def _matching_branch(error: SchemaError) -> list[SchemaError] | None:
    """The errors of the one ``anyOf`` branch whose type the value has (the object, not the null).

    ``None`` when no branch, or more than one, matches the value's type.
    """
    branches: dict[Any, list[SchemaError]] = {}
    for sub in error.context or []:
        branches.setdefault(sub.relative_schema_path[0], []).append(sub)
    typed = [
        errors
        for errors in branches.values()
        if not any(e.validator in ("type", "const", "enum") and not e.relative_path for e in errors)
    ]
    return typed[0] if len(typed) == 1 else None


def _sorted(errors: Any) -> list[SchemaError]:
    return sorted(errors, key=lambda e: [str(p) for p in e.absolute_path])


class FieldPath(str):
    """A property path as a dotted string (for messages) that keeps its parts.

    The parts are what :func:`strip_unknown` walks, so a property name that
    itself contains dots (``{"tokens.input": 1}``) is never read as a path into
    real data.
    """

    parts: tuple[Any, ...]

    def __new__(cls, parts: tuple[Any, ...]) -> FieldPath:
        path = super().__new__(cls, ".".join(str(part) for part in parts))
        path.parts = parts
        return path


def check_schema(
    validator: Draft202012Validator, instance: Any, *, skip: Any = None
) -> tuple[list[str], Problem | None]:
    """Validate *instance*: the unknown properties found (dotted paths, sorted), and the first other error.

    Unknown properties are collected inside nullable objects too (``anyOf``
    with ``null``). *skip* is a predicate over an error's absolute path;
    errors it accepts are ignored (the batch check leaves the records to the
    per-record check).
    """
    unknown: list[FieldPath] = []
    first: SchemaError | None = None
    pending = _sorted(validator.iter_errors(instance))
    while pending:
        error = pending.pop(0)
        if skip is not None and skip(list(error.absolute_path)):
            continue
        if error.validator == "additionalProperties":
            parts = tuple(error.absolute_path)
            unknown.extend(FieldPath((*parts, name)) for name in _extra_properties(error))
            continue
        if error.validator in ("anyOf", "oneOf"):
            branch = _matching_branch(error)
            if branch is not None:
                pending = _sorted([*branch, *pending])
                continue
        if first is None:
            first = error
    problem = None
    if first is not None:
        problem = Problem("invalid_record", _message(first), _path(first.absolute_path))
    return sorted(unknown), problem


def strip_unknown(value: Any, unknown: list[str]) -> Any:
    """A copy of *value* without the properties at the paths *unknown* (from :func:`check_schema`).

    A plain string is split at dots; a :class:`FieldPath` is walked by its parts.
    """
    if not unknown:
        return value
    result = json.loads(json.dumps(value))
    for path in unknown:
        *parents, name = path.parts if isinstance(path, FieldPath) else tuple(path.split("."))
        node: Any = result
        for part in parents:
            if isinstance(node, list) and isinstance(part, int) and 0 <= part < len(node):
                node = node[part]
            elif isinstance(node, list) and isinstance(part, str) and part.isdigit() and int(part) < len(node):
                node = node[int(part)]
            elif isinstance(node, dict):
                node = node.get(part)
            else:
                node = None
            if node is None:
                break
        if isinstance(node, dict):
            node.pop(name, None)
    return result


#: Longest property name, and most names, an ``unknown_fields`` warning repeats back.
_MAX_ECHOED_NAME = 64
_MAX_ECHOED_NAMES = 10


def _short(name: str) -> str:
    return name if len(name) <= _MAX_ECHOED_NAME else name[: _MAX_ECHOED_NAME - 3] + "..."


def unknown_fields_warning(unknown: list[str]) -> Problem:
    shown = [_short(name) for name in unknown[:_MAX_ECHOED_NAMES]]
    names = ", ".join(shown) + (" and more" if len(unknown) > _MAX_ECHOED_NAMES else "")
    return Problem("unknown_fields", f"Ignored properties this server does not know: {names}", shown[0])


def too_deep(value: Any, limit: int = MAX_JSON_DEPTH) -> bool:
    """Whether *value* nests objects and arrays deeper than *limit* (checked without recursion)."""
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, dict):
            children: Any = item.values()
        elif isinstance(item, list):
            children = item
        else:
            continue
        if depth > limit:
            return True
        stack.extend((child, depth + 1) for child in children)
    return False


# ---------------------------------------------------------------------------
# Time
# ---------------------------------------------------------------------------


def parse_instant(value: str | None, name: str) -> datetime | None:
    """An RFC 3339 timestamp (the schema checked its shape) in UTC; ``invalid_record`` on *name* when unreal."""
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise RecordRejectedError("invalid_record", f"{name} is not a valid timestamp", name) from None
    return parsed.astimezone(UTC)


def check_usage_date(value: str, now: datetime) -> date:
    """``usage_date`` as a date: a real day, not in the future (UTC) and at most ``MAX_AGE_DAYS`` old."""
    try:
        usage_date = date.fromisoformat(value)
    except ValueError:
        raise RecordRejectedError("invalid_record", "usage_date is not a valid date", "usage_date") from None
    today = now.astimezone(UTC).date()
    if usage_date > (now + CLOCK_SKEW).astimezone(UTC).date():
        raise RecordRejectedError("invalid_record", "usage_date must not be in the future (UTC)", "usage_date")
    if usage_date < today - timedelta(days=MAX_AGE_DAYS):
        raise RecordRejectedError(
            "invalid_record", f"usage_date must not be more than {MAX_AGE_DAYS} days ago", "usage_date"
        )
    return usage_date
