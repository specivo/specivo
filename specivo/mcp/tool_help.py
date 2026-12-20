"""Short tool descriptions in ``tools/list``, the full help on demand.

A client without a tool search of its own puts every listed tool into the
model's prompt on every turn, so ``tools/list`` advertises a short form:

- **The tool description** is the tool's *summary* (``ToolDoc.summary``,
  given as ``summary=`` on ``@mcp.tool`` next to the tool): what it does,
  what to call first, and its hard constraints. It carries no pointer to the
  full help: the server instructions say once how to get it.
- **Parameter descriptions** are a few words: an explicit override
  (``params=`` on ``@mcp.tool``), else the shared text of a common parameter
  (``COMMON_PARAMS``, so ``project_key`` is described the same short way
  everywhere), else the full text when it is short enough, else its first
  sentence. Fields of nested definitions (``$defs``) get the same rule.
  ``tests/unit/test_mcp_tools_list_budget.py`` fails when a long description
  would need an override.

The full docstring (or ``description=``) and the full ``Field`` descriptions
stay the source of truth. They are what ``full_help`` renders, and agents
reach it three ways: ``specivo_setup_guide(tool=...)``, the MCP resource
``specivo://docs/tools/{name}``, and the error of a call whose arguments fail
validation, which carries the tool's full parameter docs.

``tool_listing_var`` switches the listing back to the full text (the
evaluation harness in ``scripts/mcp_eval`` compares both on the same code).
"""

from __future__ import annotations

import contextvars
import json
import re
import textwrap
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from specivo.mcp.toolsets import toolset_of

ToolListing = Literal["lean", "full"]
#: ``tools/list`` with summaries and short parameter descriptions.
LEAN: ToolListing = "lean"
#: ``tools/list`` with the full descriptions (what was advertised before summaries).
FULL: ToolListing = "full"

#: Which listing this connection gets; the default is ``LEAN``.
tool_listing_var: contextvars.ContextVar[ToolListing] = contextvars.ContextVar("mcp_tool_listing", default=LEAN)

#: Longest advertised tool description (the summary).
TOOL_DESCRIPTION_MAX = 320
#: Longest advertised parameter description.
PARAM_DESCRIPTION_MAX = 90

#: Short descriptions of parameters that mean the same in every tool. An empty
#: string advertises no description (the name and the schema say it all). A tool
#: whose parameter means something else overrides it with ``params=``.
COMMON_PARAMS: dict[str, str] = {
    "project_key": "Project key, e.g. ACME.",
    "issue_ref": "Issue key, e.g. ACME-12 (never a numeric id).",
    "slug": "Wiki page slug or title, e.g. 'Release Process'.",
    "offset": "",
    "limit": "",
    "date_from": "First day, YYYY-MM-DD.",
    "date_to": "Last day, YYYY-MM-DD (included).",
    "user_login": "",
    "input_tokens": "",
    "output_tokens": "",
    "cache_write_tokens": "5-minute cache.",
    "cache_write_1h_tokens": "1-hour cache.",
    "cache_read_tokens": "",
    "reasoning_tokens": "",
    "request_count": "",
    "currency": "ISO code, e.g. USD.",
    "cost_currency": "ISO code of cost_amount, e.g. USD.",
}

#: The one naming scheme for parameters that name an item (``tests/unit/test_mcp_ref_names.py``
#: rejects a ``*_ref``/``*_key`` parameter outside it):
#:
#: - ``ref``: the item the tool acts on when it may be of any kind (an issue ``ACME-12``,
#:   ``wiki:ACME/slug``, ``meeting:ACME/3``, ``decision:ACME/3``); a bare key is an issue.
#: - ``issue_ref``: the item when it must be an issue.
#: - ``other_ref``: the second end of a pairing (a relation, a typed link, a passage or
#:   decision link).
#: - ``parent_ref``: an issue's parent; ``refs``: a list of refs.
#: - ``*_key`` names a project (``project_key``, ``target_project_key``) or is a plain key
#:   that is not an item (metadata ``key``, ``plan_key``, ``idempotency_key``).
#:
#: Numbers shown inside a ref (``p34`` of a meeting, ``decision:ACME/12``) are ``number``;
#: an edge from ``specivo_get_links`` (``link:12``) is ``edge``, as in the REST API.
REF_PARAM_NAMES: frozenset[str] = frozenset({"ref", "issue_ref", "other_ref", "parent_ref", "refs"})
KEY_PARAM_NAMES: frozenset[str] = frozenset({"project_key", "target_project_key", "key", "plan_key", "idempotency_key"})

_SENTENCE_END = re.compile(r"(?<=[.!?])\s")


@dataclass(frozen=True)
class ToolDoc:
    """The advertised short form of a tool: its summary and parameter overrides."""

    summary: str
    params: Mapping[str, str] = field(default_factory=dict)


def short_description(doc: ToolDoc) -> str:
    """The advertised description of a tool: its summary.

    No per-tool pointer to the full help: the server instructions say once that
    ``specivo_setup_guide(tool=...)`` returns it, and a call whose arguments fail
    validation gets the full parameter docs in its error.
    """
    return doc.summary.strip()


def _first_sentence(text: str) -> str:
    return _SENTENCE_END.split(text.strip(), maxsplit=1)[0]


def short_param_description(name: str, full: str | None, overrides: Mapping[str, str]) -> str | None:
    """The advertised description of parameter *name*, or ``None`` for none.

    An override wins, then ``COMMON_PARAMS``, then the full text when it fits
    ``PARAM_DESCRIPTION_MAX``, then its first sentence. A text that still does
    not fit is cut at a word (``needs_override`` reports it).
    """
    if name in overrides:
        return overrides[name] or None
    if name in COMMON_PARAMS:
        return COMMON_PARAMS[name] or None
    if not full:
        return None
    full = " ".join(full.split())
    if len(full) <= PARAM_DESCRIPTION_MAX:
        return full
    first = _first_sentence(full)
    if len(first) <= PARAM_DESCRIPTION_MAX:
        return first
    return textwrap.shorten(full, PARAM_DESCRIPTION_MAX, placeholder="...")


def needs_override(name: str, full: str | None, overrides: Mapping[str, str]) -> bool:
    """Whether the short description of *name* had to be cut (an override is missing)."""
    if name in overrides or name in COMMON_PARAMS or not full:
        return False
    full = " ".join(full.split())
    return len(full) > PARAM_DESCRIPTION_MAX and len(_first_sentence(full)) > PARAM_DESCRIPTION_MAX


def _lean_properties(properties: dict[str, Any], overrides: Mapping[str, str]) -> dict[str, Any]:
    lean: dict[str, Any] = {}
    for name, prop in properties.items():
        if not isinstance(prop, dict):
            lean[name] = prop
            continue
        short = short_param_description(name, prop.get("description"), overrides)
        rest = {key: value for key, value in prop.items() if key != "description"}
        lean[name] = {**rest, "description": short} if short else rest
    return lean


def nested_overrides(definition: str, overrides: Mapping[str, str]) -> dict[str, str]:
    """The overrides of the fields of nested definition *definition*: ``params`` keys ``Definition.field``."""
    prefix = f"{definition}."
    return {key.removeprefix(prefix): text for key, text in overrides.items() if key.startswith(prefix)}


def lean_input_schema(schema: dict[str, Any], doc: ToolDoc) -> dict[str, Any]:
    """A copy of a (compacted) input schema with short parameter descriptions.

    The top-level properties and the fields of nested definitions (``$defs``)
    get the same short rule; a nested field's override is keyed
    ``Definition.field`` in ``params``, so a top-level parameter of the same
    name keeps its own text.
    """
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return schema
    lean = {**schema, "properties": _lean_properties(properties, doc.params)}
    definitions = schema.get("$defs")
    if isinstance(definitions, dict):
        lean["$defs"] = {
            name: {**sub, "properties": _lean_properties(sub["properties"], nested_overrides(name, doc.params))}
            if isinstance(sub, dict) and isinstance(sub.get("properties"), dict)
            else sub
            for name, sub in definitions.items()
        }
    return lean


# ---------------------------------------------------------------------------
# Full help
# ---------------------------------------------------------------------------


def _type_of(prop: dict[str, Any]) -> str:
    """A short human type for a JSON schema property."""
    if "enum" in prop:
        return "one of " + ", ".join(json.dumps(value) for value in prop["enum"])
    if "$ref" in prop:
        return str(prop["$ref"]).rsplit("/", 1)[-1]
    for union in ("anyOf", "oneOf"):
        if isinstance(prop.get(union), list):
            return " | ".join(_type_of(branch) for branch in prop[union] if isinstance(branch, dict))
    kind = prop.get("type")
    if kind == "array" and isinstance(prop.get("items"), dict):
        return f"array of {_type_of(prop['items'])}"
    if isinstance(kind, list):
        return " | ".join(str(part) for part in kind)
    return str(kind) if kind else "any"


def _bounds(prop: dict[str, Any]) -> list[str]:
    notes = []
    if "minimum" in prop:
        notes.append(f">= {prop['minimum']}")
    if "maximum" in prop:
        notes.append(f"<= {prop['maximum']}")
    if "default" in prop:
        notes.append(f"default {json.dumps(prop['default'])}")
    return notes


def _parameter_lines(schema: dict[str, Any]) -> list[str]:
    required = set(schema.get("required", []))
    lines = []
    for name, prop in (schema.get("properties") or {}).items():
        if not isinstance(prop, dict):
            continue
        notes = [_type_of(prop), "required" if name in required else "optional", *_bounds(prop)]
        description = " ".join(str(prop.get("description", "")).split())
        lines.append(f"- `{name}` ({'; '.join(notes)})" + (f": {description}" if description else ""))
    return lines


def parameter_help(name: str, schema: dict[str, Any]) -> str:
    """The full parameter docs of tool *name* from its (compacted) input schema."""
    lines = _parameter_lines(schema)
    if not lines:
        return f"{name} takes no arguments."
    sections = [f"Parameters of {name}:", *lines]
    for definition, sub in (schema.get("$defs") or {}).items():
        if isinstance(sub, dict):
            sections += ["", f"{definition} fields:", *_parameter_lines(sub)]
    return "\n".join(sections)


def full_help(name: str, description: str, schema: dict[str, Any]) -> str:
    """The full help of tool *name*: its toolset, full description and full parameter docs."""
    toolset = toolset_of(name)
    header = f"# {name}" + (f" (toolset: {toolset})" if toolset else "")
    body = _dedent_after_first_line(description).strip()
    return f"{header}\n\n{body}\n\n{parameter_help(name, schema)}\n"


def _dedent_after_first_line(text: str) -> str:
    """Docstrings indent every line but the first; dedent them as one block."""
    first, _, rest = text.partition("\n")
    return first.strip() + "\n" + textwrap.dedent(rest) if rest else first
