"""What one audit row of an agent session is in an evidence trail: a search, a read or a write.

Pure functions over the row's ``event_type`` and ``details``, so the trail, its
REST and MCP forms and the tests classify a row the same way. A row that is no
tool call (a refusal, a session link, a sign-in) is ``None``: not part of a trail.

- *search*: ``search_query``.
- *read*: the read events (an issue or a wiki page read, a list, the lookups,
  a context pack, which is audited as the read of its subject), a
  ``resource_access`` row of a read (its ``op`` is a read op, or a read tool
  with no op), and a REST key's read summary (``api_key_used``).
- *write*: any other tool call, and a REST write (``api_request``).

The target of an entry is taken from a few known ``details`` keys (refs and
keys, never free text such as titles); the reader's visibility of the row is
decided in SQL before a target is ever shown (``evidence_trail``).
"""

from __future__ import annotations

from typing import Any, Literal

from specivo.services.security_audit_service import AuditEvent

Kind = Literal["search", "read", "write"]
SEARCH: Kind = "search"
READ: Kind = "read"
WRITE: Kind = "write"

#: Events that are reads whatever the tool.
READ_EVENTS: frozenset[str] = frozenset(
    str(e)
    for e in (
        AuditEvent.ISSUE_READ,
        AuditEvent.ISSUE_LISTED,
        AuditEvent.WIKI_READ,
        AuditEvent.WIKI_LISTED,
        AuditEvent.RELATION_LISTED,
        AuditEvent.TAGS_LISTED,
        AuditEvent.VERSIONS_LISTED,
        AuditEvent.LOOKUPS_READ,
        AuditEvent.MEMBERS_LISTED,
        AuditEvent.PROJECTS_LISTED,
        AuditEvent.REFS_RESOLVED,
        AuditEvent.RECURRING_PATTERNS_LISTED,
        AuditEvent.RECURRENCE_OCCURRENCES_LISTED,
        AuditEvent.API_KEY_USED,
    )
)
#: The ``op`` values of ``resource_access`` rows that read.
READ_OPS: frozenset[str] = frozenset(
    {"list", "get", "show", "count", "status", "read", "trail", "report", "presets", "members"}
)
#: Tools audited as ``resource_access`` with no ``op`` that write.
WRITE_TOOLS: frozenset[str] = frozenset(
    {"create_meeting", "update_meeting", "import_transcript", "start_sprint", "complete_sprint"}
)
#: Parts of a tool name, or the scheme of a ref, that make a row one about a meeting or its transcript.
MEETING_MARKS: tuple[str, ...] = ("meeting", "transcript", "passage", "agenda")

#: ``details`` keys naming the target of a row, in the order they are tried; each holds a ref or a key.
_TARGET_KEYS: tuple[str, ...] = ("issue_ref", "ref", "target_ref", "resource_key", "issue_to_key")
#: The longest target shown.
TARGET_MAX = 120


def _text(details: dict[str, Any], key: str) -> str | None:
    value = details.get(key)
    return value.strip() if isinstance(value, str) and value.strip() else None


def tool_of(details: dict[str, Any]) -> str | None:
    """The MCP tool of a row (``details.tool``), else None."""
    return _text(details, "tool")


def kind_of(event_type: str, details: dict[str, Any]) -> Kind | None:
    """The trail kind of an audit row, or None when it is not a step of the agent's work."""
    if event_type == AuditEvent.SEARCH_QUERY:
        return SEARCH
    if event_type in READ_EVENTS:
        return READ
    if event_type == AuditEvent.API_REQUEST:
        return WRITE
    tool = tool_of(details)
    if tool is None:
        return None
    if event_type != AuditEvent.RESOURCE_ACCESS:
        return WRITE
    op = _text(details, "op")
    if op is not None:
        return READ if op in READ_OPS else WRITE
    return WRITE if tool in WRITE_TOOLS else READ


def is_meeting_row(details: dict[str, Any]) -> bool:
    """Whether a row is about a meeting or its transcript (its tool, or a ``meeting:`` ref in any target key)."""
    tool = (tool_of(details) or "").lower()
    if any(mark in tool for mark in MEETING_MARKS):
        return True
    return any((_text(details, key) or "").lower().startswith("meeting:") for key in _TARGET_KEYS)


def target_of(details: dict[str, Any]) -> str | None:
    """The item a row names, as a ref or key (``ACME-12``, ``wiki:ACME/slug``, a REST route), or None."""
    for key in _TARGET_KEYS:
        value = _text(details, key)
        if value is not None:
            return value[:TARGET_MAX]
    project_key, slug = _text(details, "project_key"), _text(details, "slug")
    if project_key and slug:
        return f"wiki:{project_key}/{slug}"[:TARGET_MAX]
    route = _text(details, "route")
    if route is not None:
        method = _text(details, "method")
        return f"{method} {route}"[:TARGET_MAX] if method else route[:TARGET_MAX]
    return project_key


def action_of(event_type: str, details: dict[str, Any]) -> str:
    """What the row did, for a reader: the tool (with its op), else the event type."""
    tool = tool_of(details)
    if tool is None:
        return event_type
    op = _text(details, "op")
    return f"{tool} {op}" if op else tool


__all__ = [
    "READ",
    "SEARCH",
    "WRITE",
    "Kind",
    "action_of",
    "is_meeting_row",
    "kind_of",
    "target_of",
    "tool_of",
]
