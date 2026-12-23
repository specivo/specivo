"""The shape of a proposed meeting item, checked like a model's answer: pure functions, no database.

A proposal comes from an agent over MCP or REST, or from the project's own
model, so it is untrusted, exactly as an answer of ``concept_extraction``:

- each item is checked **on its own** against a strict JSON Schema
  (:data:`ITEM_SCHEMA`, and :data:`PAYLOAD_SCHEMAS` for its kind's
  ``payload``): required fields, bounded sizes, no unknown fields. A bad
  item is dropped and reported; the other items of the batch go on;
- every string is **cleaned** (:func:`clean_payload`): control and format
  characters removed (a line break stays in long text, a tab becomes a space), one-line
  fields on single spaces, surrounding space trimmed. Nothing is fetched,
  rendered or executed: the cleaned text is stored and later shown as text;
- an optional ``quote`` must be a **literal excerpt** of the cited passages
  (:func:`quote_in_passages`): the passages in reading order, joined by a
  space, and the quote compared with every run of white space as one space.
  It may span the boundary of two cited passages; words of a passage that
  is not cited never match.

The kinds and their payloads:

========== ==========================================================
summary    ``text``
decision   ``title``, ``statement``, optional ``rationale``
action_item ``text``, optional ``assignee`` (a login), ``due_date``
link       ``target`` (``ACME-12`` or ``wiki:ACME/slug``), ``link_type``
========== ==========================================================
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError as SchemaError

from specivo.models.decision import TITLE_MAX as DECISION_TITLE_MAX
from specivo.models.meeting_action_item import TEXT_MAX as ACTION_TEXT_MAX
from specivo.models.meeting_proposal import (
    KIND_ACTION_ITEM,
    KIND_DECISION,
    KIND_LINK,
    KIND_SUMMARY,
    KINDS,
    QUOTE_MAX,
)

#: How many open proposals one meeting may hold; a batch past it is dropped item by item.
OPEN_PROPOSALS_MAX = 100
#: How many items one batch may hold.
BATCH_MAX = 100
#: How many passages one item may cite (an excerpt holds at most this many parts).
CITED_MAX = 50
SUMMARY_MAX = 20_000
STATEMENT_MAX = 10_000
RATIONALE_MAX = 10_000
TARGET_MAX = 300
LOGIN_MAX = 255
LINK_TYPES: tuple[str, ...] = ("discussed", "action_for")

# Drop reasons (stable codes, shown with a message).
DROP_INVALID = "invalid"
DROP_PASSAGE_NOT_FOUND = "passage_not_found"
#: A cited passage (or one split from or merged with it) is redacted: its words may not travel in a proposal.
DROP_PASSAGE_REDACTED = "passage_redacted"
DROP_QUOTE_NOT_IN_PASSAGES = "quote_not_in_passages"
DROP_TARGET_NOT_FOUND = "target_not_found"
DROP_ASSIGNEE_NOT_FOUND = "assignee_not_found"
DROP_TOO_MANY_OPEN = "too_many_open_proposals"


def _text(limit: int) -> dict[str, Any]:
    return {"type": "string", "minLength": 1, "maxLength": limit}


PAYLOAD_SCHEMAS: dict[str, dict[str, Any]] = {
    KIND_SUMMARY: {
        "type": "object",
        "required": ["text"],
        "additionalProperties": False,
        "properties": {"text": _text(SUMMARY_MAX)},
    },
    KIND_DECISION: {
        "type": "object",
        "required": ["title", "statement"],
        "additionalProperties": False,
        "properties": {
            "title": _text(DECISION_TITLE_MAX),
            "statement": _text(STATEMENT_MAX),
            "rationale": {"type": ["string", "null"], "maxLength": RATIONALE_MAX},
        },
    },
    KIND_ACTION_ITEM: {
        "type": "object",
        "required": ["text"],
        "additionalProperties": False,
        "properties": {
            "text": _text(ACTION_TEXT_MAX),
            "assignee": {"type": ["string", "null"], "maxLength": LOGIN_MAX},
            "due_date": {"type": ["string", "null"], "pattern": r"^\d{4}-\d{2}-\d{2}$"},
        },
    },
    KIND_LINK: {
        "type": "object",
        "required": ["target"],
        "additionalProperties": False,
        "properties": {
            "target": _text(TARGET_MAX),
            "link_type": {"enum": list(LINK_TYPES)},
        },
    },
}

ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["kind", "payload", "passage_numbers"],
    "additionalProperties": False,
    "properties": {
        "kind": {"enum": list(KINDS)},
        "payload": {"type": "object"},
        "passage_numbers": {
            "type": "array",
            "minItems": 1,
            "maxItems": CITED_MAX,
            "items": {"type": "integer", "minimum": 1, "maximum": 2_147_483_647},
        },
        "quote": {"type": ["string", "null"], "maxLength": QUOTE_MAX},
    },
}

_ITEM_VALIDATOR = Draft202012Validator(ITEM_SCHEMA)
_PAYLOAD_VALIDATORS = {kind: Draft202012Validator(schema) for kind, schema in PAYLOAD_SCHEMAS.items()}

#: Payload fields kept on one line (titles, refs, logins); the others are long text and keep their line breaks.
_ONE_LINE_FIELDS = frozenset({"title", "target", "assignee", "due_date", "link_type"})
_SPACE = re.compile(r"\s+")
_LINE_SPACE = re.compile(r"[^\S\n]+")
_BLANK_LINES = re.compile(r"\n{3,}")


class PayloadError(ValueError):
    """An item or payload that breaks its schema, with a short reason naming the field."""


@dataclass(frozen=True, slots=True)
class CleanItem:
    """One proposed item, checked and cleaned (no database checks yet)."""

    kind: str
    payload: dict[str, Any]
    passage_numbers: list[int]
    quote: str | None


def _first_error(validator: Draft202012Validator, value: Any) -> str | None:
    errors = sorted(validator.iter_errors(value), key=lambda e: (len(e.absolute_path), list(e.absolute_path)))
    if not errors:
        return None
    return _describe(errors[0])


def _describe(error: SchemaError) -> str:
    where = ".".join(str(p) for p in error.absolute_path)
    if error.validator == "additionalProperties":
        return f"{where + ': ' if where else ''}unknown field"
    if error.validator == "required":
        missing = str(error.message).split("'")[1] if "'" in str(error.message) else "a field"
        return f"{where + '.' if where else ''}{missing}: required"
    if error.validator in ("maxLength", "maxItems"):
        return f"{where}: too long"
    if error.validator in ("minLength", "minItems"):
        return f"{where}: empty"
    return f"{where or 'item'}: invalid value"


def strip_controls(value: str, *, keep_lines: bool) -> str:
    """*value* without control or format characters; with *keep_lines* a line break stays, a tab becomes a space.

    A zero-width joiner stays (emoji sequences need it); ``\\r\\n`` and ``\\r`` become ``\\n``.
    """
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    kept = []
    for ch in value:
        category = unicodedata.category(ch)
        if ch == "\n" and keep_lines:
            kept.append(ch)
        elif ch == "\t" or category in ("Zl", "Zp") or ch == "\n":
            kept.append(" ")
        elif category == "Cc" or (category == "Cf" and ch != "‍"):
            continue
        else:
            kept.append(ch)
    return "".join(kept)


def clean_text(value: str, *, one_line: bool) -> str:
    """A cleaned string: :func:`strip_controls`, then single spaces (one-line) or trimmed lines (long text)."""
    text = strip_controls(value, keep_lines=not one_line)
    if one_line:
        return _SPACE.sub(" ", text).strip()
    lines = [_LINE_SPACE.sub(" ", line).strip() for line in text.split("\n")]
    return _BLANK_LINES.sub("\n\n", "\n".join(lines)).strip()


def _cleaned_fields(kind: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """*payload*'s strings cleaned; an optional field left empty by cleaning is dropped."""
    cleaned: dict[str, Any] = {}
    required = PAYLOAD_SCHEMAS[kind]["required"]
    for name, value in payload.items():
        if isinstance(value, str):
            value = clean_text(value, one_line=name in _ONE_LINE_FIELDS) or (None if name not in required else "")
        if value is not None:
            cleaned[name] = value
    if kind == KIND_LINK:
        cleaned.setdefault("link_type", "discussed")
    return cleaned


def _check_date(cleaned: Mapping[str, Any]) -> None:
    if "due_date" not in cleaned:
        return
    try:
        date.fromisoformat(cleaned["due_date"])
    except ValueError:
        raise PayloadError("payload.due_date: not a date") from None


def _in_payload(reason: str) -> str:
    """*reason* of the payload's validator, named under ``payload`` (``payload.text: empty``)."""
    return f"payload.{reason}" if ": " in reason else f"payload: {reason}"


def clean_payload(kind: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """*payload* of *kind* checked against its schema and cleaned; :class:`PayloadError` when it does not hold.

    Checked again after cleaning: a field that held only control characters is empty then.
    """
    validator = _PAYLOAD_VALIDATORS.get(kind)
    if validator is None:
        raise PayloadError("kind: invalid value")
    reason = _first_error(validator, payload)
    if reason is not None:
        raise PayloadError(_in_payload(reason))
    cleaned = _cleaned_fields(kind, payload)
    reason = _first_error(validator, cleaned)
    if reason is not None:
        raise PayloadError(_in_payload(reason))
    if kind == KIND_ACTION_ITEM:
        _check_date(cleaned)
    return cleaned


def _bound_numbers(item: Any) -> None:
    """Refuse an over-long ``passage_numbers`` before the schema walks it (its checks may cost more per entry)."""
    numbers = item.get("passage_numbers") if isinstance(item, dict) else None
    if isinstance(numbers, list) and len(numbers) > CITED_MAX:
        raise PayloadError("passage_numbers: too long")


def clean_item(item: Any) -> CleanItem:
    """One item of a batch, checked against :data:`ITEM_SCHEMA` and its kind's payload schema, cleaned."""
    _bound_numbers(item)
    reason = _first_error(_ITEM_VALIDATOR, item)
    if reason is not None:
        raise PayloadError(reason)
    numbers = item["passage_numbers"]
    if any(isinstance(n, bool) for n in numbers) or len(set(numbers)) != len(numbers):
        raise PayloadError("passage_numbers: invalid value")
    kind = item["kind"]
    payload = clean_payload(kind, item["payload"])
    raw_quote = item.get("quote")
    quote = clean_text(raw_quote, one_line=True) if isinstance(raw_quote, str) else None
    return CleanItem(kind, payload, [int(n) for n in item["passage_numbers"]], quote or None)


def merged_payload(kind: str, payload: Mapping[str, Any], edits: Mapping[str, Any] | None) -> dict[str, Any]:
    """The payload an accept stores: *payload* with *edits* laid over it (``null`` clears an optional field)."""
    merged = dict(payload)
    for name, value in (edits or {}).items():
        if value is None:
            merged.pop(name, None)
        else:
            merged[name] = value
    return clean_payload(kind, merged)


def normalise_space(text: str) -> str:
    """*text* with every run of white space as one space, trimmed: the form excerpts are compared in."""
    return _SPACE.sub(" ", text).strip()


def quote_in_passages(quote: str, texts: Iterable[str]) -> bool:
    """Whether *quote* is a literal excerpt of *texts* (the cited passages, in reading order).

    Literal: the same characters, case included, with white space compared as
    single spaces. The passages are joined by one space, so a quote may run
    from the end of one cited passage into the next one cited.
    """
    wanted = normalise_space(quote)
    if not wanted:
        return False
    return wanted in normalise_space(" ".join(texts))


def item_schemas_text() -> str:
    """The shapes of an item, in one line per kind, for the help of the tool and the API."""
    return (
        "summary {text}; decision {title, statement, rationale?}; "
        "action_item {text, assignee? (login), due_date? (YYYY-MM-DD)}; "
        "link {target (ACME-12 or wiki:ACME/slug), link_type? discussed|action_for}"
    )
