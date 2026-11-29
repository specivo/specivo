"""The agent work activity ingest contract v1: versions, levels, limits, schema checks and record parsing.

Pure functions, no database. The contract is published in
``docs/contracts/agent-activity/v1/`` (README and JSON Schemas); the request
schemas the server validates against are a copy in
``specivo/data/contracts/agent-activity/v1/``, and a unit test keeps the two
identical. The schema plumbing is shared with the AI usage contract
(:mod:`specivo.core.ingest_contract`).

A record is checked in three passes:

1. its **level** (:func:`check_level`): a property that belongs to a higher
   level than the record declares rejects it, before anything else, so a
   reporter bug can never store more than its configuration allowed;
2. the JSON Schema (``record.schema.json``): unknown properties are ignored
   with the warning ``unknown_fields`` and never stored, every other schema
   error rejects the record. Unknown ``categories`` keys are errors, not
   unknown properties;
3. the rules a schema cannot state (:func:`parse_record`): the time window of
   ``usage_date``, the timeline (ordered, not overlapping, near
   ``usage_date``, not in the future), ``failed <= count``, each name once,
   the path rules once more, ``parent_thread`` other than ``thread`` and
   each model of ``models`` once.

The database checks (the anchor usage entry, the target user, permissions,
and ``models`` within the usage the account reported) are
:class:`specivo.services.agent_activity_ingest_service.AgentActivityIngestService`'s.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from jsonschema import Draft202012Validator

from specivo.core.ai_usage import utc_midnight
from specivo.core.ingest_contract import (
    CLOCK_SKEW,
    CONTRACTS_DIR,
    ContractSchemas,
    Problem,
    RecordRejectedError,
    check_usage_date,
    parse_instant,
)

SCHEMA_V1 = "specivo.agent-activity.v1"
#: Versions accepted in a batch's ``schema``, newest first.
SUPPORTED_SCHEMAS: tuple[str, ...] = (SCHEMA_V1,)

MAX_RECORDS = 500
MAX_BYTES = 1024 * 1024

SCHEMA_DIR = CONTRACTS_DIR / "agent-activity" / "v1"

#: The fixed category list of ``categories`` and ``timeline``.
CATEGORIES: tuple[str, ...] = ("read", "search", "edit", "shell", "test", "git", "web", "subagent", "mcp", "other")
THREAD_KINDS: tuple[str, ...] = ("main", "subagent")

LEVEL_COUNTS = "counts"
LEVEL_NAMES = "names"
LEVEL_COMMITS = "commits"
#: The record levels, least revealing first.
LEVELS: tuple[str, ...] = (LEVEL_COUNTS, LEVEL_NAMES, LEVEL_COMMITS)

#: Properties that need a level above ``counts``, with the lowest level that may carry them.
#: Every other record property is allowed at every level.
FIELD_LEVELS: dict[str, str] = {
    "mcp_servers": LEVEL_NAMES,
    "commands": LEVEL_NAMES,
    "files": LEVEL_NAMES,
    "files_outside": LEVEL_NAMES,
    "agent_type": LEVEL_NAMES,
    "commits": LEVEL_COMMITS,
}

#: Most items per array property, listed in the ``info`` response as ``limits``.
LIMITS: dict[str, int] = {
    "timeline": 300,
    "mcp_servers": 50,
    "commands": 100,
    "files": 200,
    "commits": 100,
    "models": 20,
}

#: Record properties added within v1, listed in the ``info`` response as
#: ``optional_fields``: a client sends one only to a server that lists it.
#: All three are ``counts`` level: a thread's exact active seconds, the thread
#: that started it, and its share of the group's usage by model.
OPTIONAL_FIELDS: tuple[str, ...] = ("active_seconds", "parent_thread", "models")

#: Token classes of a ``models`` item, the usage contract's (``specivo.core.ai_pricing.TOKEN_CLASSES``).
MODEL_TOKEN_CLASSES: tuple[str, ...] = (
    "input",
    "output",
    "cache_write_5m",
    "cache_write_1h",
    "cache_read",
    "reasoning",
)

#: How far before the start and after the end of ``usage_date`` a timeline segment may reach.
TIMELINE_MARGIN = timedelta(hours=24)

_SCHEMAS = ContractSchemas(SCHEMA_DIR)

#: What :func:`_safe_path` refuses, once more after the schema: absolute paths (``/``, ``\\``,
#: ``~``), a ``..`` segment, ``:`` (drive letters, URLs), backslashes, C0 and C1 control
#: characters and bidirectional formatting characters.
_UNSAFE_PATH = re.compile(r"^[/\\~]|(^|/)\.\.(/|$)|[\\:\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def record_validator() -> Draft202012Validator:
    return _SCHEMAS.record


def batch_validator() -> Draft202012Validator:
    return _SCHEMAS.batch


def check_level(raw: Any) -> Problem | None:
    """The rejection of a record holding a property above its ``level``; ``None`` when there is none.

    Presence counts, whatever the value (``null`` included). A record without
    a readable ``level`` is left to the schema check.
    """
    if not isinstance(raw, Mapping):
        return None
    level = raw.get("level")
    if level not in LEVELS:
        return None
    rank = LEVELS.index(level)
    for name, needed in FIELD_LEVELS.items():
        if name in raw and LEVELS.index(needed) > rank:
            return Problem(
                "invalid_record",
                f"{name} needs level {needed} or higher; this record is level {level}",
                name,
            )
    return None


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


@dataclass
class ActivityRecord:
    """One record after all passes, normalised for storage."""

    idempotency_key: str
    usage_key: str
    tool: str
    session_id: str
    usage_date: date
    level: str
    activity_version: int
    categories: dict[str, dict[str, int]]
    thread: str | None = None
    thread_kind: str = "main"
    files_changed: int = 0
    lines_added: int = 0
    lines_removed: int = 0
    subagents_spawned: int = 0
    test_runs: int = 0
    test_runs_failed: int = 0
    #: ``[start, end, category]`` with UTC timestamps (ISO 8601, ``Z``).
    timeline: list[list[str]] = field(default_factory=list)
    #: The ``names`` and ``commits`` properties the record carries (only those present and not null).
    details: dict[str, Any] = field(default_factory=dict)
    on_behalf_of: str | None = None
    #: Optional fields (``OPTIONAL_FIELDS``); ``None`` when the record leaves them out.
    active_seconds: int | None = None
    parent_thread: str | None = None
    #: ``[{"model", "requests", "tokens": {class: count, every class}}]`` in the order sent; ``None`` when left out.
    models: list[dict[str, Any]] | None = None


def _iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _int(value: Any) -> int:
    return int(value) if value is not None else 0


def _clean(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _segment_instant(value: Any, where: str) -> datetime:
    parsed = parse_instant(value, where) if isinstance(value, str) else None
    if parsed is None:
        raise RecordRejectedError("invalid_record", f"{where} must hold timestamps", where)
    return parsed


def _timeline(raw: Sequence[Any], usage_date: date, now: datetime) -> list[list[str]]:
    earliest = utc_midnight(usage_date) - TIMELINE_MARGIN
    latest_end = utc_midnight(usage_date) + timedelta(days=1) + TIMELINE_MARGIN
    latest = now + CLOCK_SKEW
    segments: list[list[str]] = []
    previous_end: datetime | None = None
    for index, item in enumerate(raw):
        where = f"timeline.{index}"
        start, end = _segment_instant(item[0], where), _segment_instant(item[1], where)
        if not start < end:
            raise RecordRejectedError("invalid_record", f"{where} must end after it starts", where)
        if previous_end is not None and start < previous_end:
            raise RecordRejectedError(
                "invalid_record",
                f"{where} must not start before the previous segment ends (segments are sorted, not overlapping)",
                where,
            )
        if start < earliest or end > latest_end:
            raise RecordRejectedError(
                "invalid_record", f"{where} must lie within 24 hours of usage_date (a UTC day)", where
            )
        if end > latest:
            raise RecordRejectedError("invalid_record", f"{where} must not end in the future", where)
        previous_end = end
        segments.append([_iso(start), _iso(end), str(item[2])])
    return segments


def _unique(items: Sequence[Mapping[str, Any]], key: str, prop: str, *, fold: bool = False) -> None:
    seen: set[str] = set()
    for index, item in enumerate(items):
        value = str(item[key])
        value = value.lower() if fold else value
        if value in seen:
            where = f"{prop}.{index}.{key}"
            raise RecordRejectedError("invalid_record", f"{where} repeats an earlier item; send each once", where)
        seen.add(value)


def _not_more_failed(items: Sequence[Mapping[str, Any]], prop: str) -> None:
    for index, item in enumerate(items):
        if _int(item["failed"]) > _int(item["count"]):
            raise RecordRejectedError(
                "invalid_record", f"{prop}.{index}.failed must not exceed its count", f"{prop}.{index}.failed"
            )


def _safe_path(path: str, where: str) -> str:
    """A repository-relative path; never echoes the value when it is refused."""
    if _UNSAFE_PATH.search(path):
        raise RecordRejectedError(
            "invalid_record",
            f"{where} must be a repository-relative path without '..' segments, ':', backslashes or control characters",
            where,
        )
    return path


def _details(raw: Mapping[str, Any]) -> dict[str, Any]:
    """The ``names`` and ``commits`` properties, checked and normalised; only those present and not null."""
    details: dict[str, Any] = {}
    servers = raw.get("mcp_servers")
    if servers is not None:
        _unique(servers, "server", "mcp_servers")
        details["mcp_servers"] = [
            {"server": s["server"], "count": int(s["count"]), "seconds": int(s["seconds"])} for s in servers
        ]
    commands = raw.get("commands")
    if commands is not None:
        _unique(commands, "name", "commands")
        _not_more_failed(commands, "commands")
        details["commands"] = [
            {"name": c["name"], "count": int(c["count"]), "failed": int(c["failed"])} for c in commands
        ]
    files = raw.get("files")
    if files is not None:
        details["files"] = [
            {
                "path": _safe_path(f["path"], f"files.{index}.path"),
                "edits": int(f["edits"]),
                "added": int(f["added"]),
                "removed": int(f["removed"]),
            }
            for index, f in enumerate(files)
        ]
        _unique(files, "path", "files")
    if raw.get("files_outside") is not None:
        details["files_outside"] = int(raw["files_outside"])
    agent_type = _clean(raw.get("agent_type"))
    if agent_type is not None:
        details["agent_type"] = agent_type
    commits = raw.get("commits")
    if commits is not None:
        _unique(commits, "sha", "commits", fold=True)
        normalised: list[dict[str, Any]] = []
        for index, c in enumerate(commits):
            committed = parse_instant(c.get("committed_at"), f"commits.{index}.committed_at")
            normalised.append(
                {
                    "sha": c["sha"].lower(),
                    "branch": _clean(c.get("branch")),
                    "subject": c.get("subject") or None,
                    "committed_at": _iso(committed) if committed is not None else None,
                }
            )
        details["commits"] = normalised
    return details


def _parent_thread(raw: Mapping[str, Any]) -> str | None:
    parent = raw.get("parent_thread")
    if parent is None:
        return None
    if parent == raw.get("thread"):
        raise RecordRejectedError(
            "invalid_record", "parent_thread must name another thread than thread", "parent_thread"
        )
    return str(parent)


def _models(raw: Mapping[str, Any]) -> list[dict[str, Any]] | None:
    """``models`` normalised: every token class present, in the order sent (errors name items by it); each once."""
    items = raw.get("models")
    if items is None:
        return None
    _unique(items, "model", "models")
    return [
        {
            "model": str(item["model"]),
            "requests": int(item["requests"]),
            "tokens": {name: _int(item["tokens"].get(name)) for name in MODEL_TOKEN_CLASSES},
        }
        for item in items
    ]


def parse_record(raw: Mapping[str, Any], now: datetime) -> ActivityRecord:
    """Turn a level- and schema-valid record into an :class:`ActivityRecord`, checking the remaining rules.

    Raises :class:`RecordRejectedError` (``invalid_record``) on the first broken rule.
    """
    level_problem = check_level(raw)
    if level_problem is not None:  # callers check first; kept so this function is safe on its own
        raise RecordRejectedError(level_problem.code, level_problem.message, level_problem.field)
    usage_date = check_usage_date(raw["usage_date"], now)
    session_id = _clean(raw["session_id"])
    if session_id is None:
        raise RecordRejectedError("invalid_record", "session_id must not be blank", "session_id")

    test_runs = raw.get("test_runs") or {"count": 0, "failed": 0}
    if _int(test_runs["failed"]) > _int(test_runs["count"]):
        raise RecordRejectedError(
            "invalid_record", "test_runs.failed must not exceed test_runs.count", "test_runs.failed"
        )

    categories = {
        name: {"count": int(raw["categories"][name]["count"]), "seconds": int(raw["categories"][name]["seconds"])}
        for name in CATEGORIES
        if name in raw["categories"]
    }
    return ActivityRecord(
        idempotency_key=raw["idempotency_key"],
        usage_key=raw["usage_key"],
        tool=raw["tool"],
        session_id=session_id,
        usage_date=usage_date,
        level=raw["level"],
        activity_version=int(raw["activity_version"]),
        categories=categories,
        thread=raw.get("thread"),
        thread_kind=raw.get("thread_kind") or "main",
        files_changed=_int(raw.get("files_changed")),
        lines_added=_int(raw.get("lines_added")),
        lines_removed=_int(raw.get("lines_removed")),
        subagents_spawned=_int(raw.get("subagents_spawned")),
        test_runs=_int(test_runs["count"]),
        test_runs_failed=_int(test_runs["failed"]),
        timeline=_timeline(raw.get("timeline") or [], usage_date, now),
        details=_details(raw),
        on_behalf_of=_clean(raw.get("on_behalf_of")),
        active_seconds=int(raw["active_seconds"]) if raw.get("active_seconds") is not None else None,
        parent_thread=_parent_thread(raw),
        models=_models(raw),
    )
