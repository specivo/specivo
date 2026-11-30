"""The published agent activity ingest contract v1: schemas, examples, levels and the pure record rules.

The examples are also replayed through the endpoint in
``tests/integration/test_agent_activity_ingest.py``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from specivo.core.agent_activity_ingest import (
    CATEGORIES,
    FIELD_LEVELS,
    LEVELS,
    LIMITS,
    SCHEMA_DIR,
    check_level,
    parse_record,
    record_validator,
)
from specivo.core.ingest_contract import Problem, RecordRejectedError, check_schema, strip_unknown

pytestmark = pytest.mark.unit

PUBLISHED = Path(__file__).resolve().parents[2] / "docs" / "contracts" / "agent-activity" / "v1"
EXAMPLES = PUBLISHED / "examples"
NOW = datetime(2026, 11, 6, 12, 0, tzinfo=UTC)
SHA = "32fe3796ff2245cb43d05a41280745a53a12bd54"


def _published() -> dict[str, dict[str, Any]]:
    return {path.name: json.loads(path.read_text()) for path in sorted(PUBLISHED.glob("*.schema.json"))}


def _validator(name: str) -> Draft202012Validator:
    schemas = _published()
    registry: Registry[Any] = Registry().with_resources(
        (schema["$id"], Resource.from_contents(schema)) for schema in schemas.values()
    )
    return Draft202012Validator(schemas[name], registry=registry)


def _record(**kw: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "idempotency_key": "k",
        "usage_key": "u",
        "tool": "claude-code",
        "session_id": "s",
        "usage_date": "2026-11-05",
        "level": "counts",
        "activity_version": 1,
        "categories": {"read": {"count": 1, "seconds": 2}},
    }
    values.update(kw)
    return values


def _check(raw: dict[str, Any]) -> Problem | None:
    """The first problem the server finds, in its order: level, schema, rules."""
    unknown, problem = check_schema(record_validator(), raw)
    problem = check_level(raw) or problem
    if problem is not None:
        return problem
    try:
        parse_record(strip_unknown(raw, unknown), NOW)
    except RecordRejectedError as exc:
        return exc.problem
    return None


# ---------------------------------------------------------------------------
# Published files
# ---------------------------------------------------------------------------


def test_server_copy_matches_the_published_schemas() -> None:
    published = _published()
    served = {path.name: path.read_text() for path in sorted(SCHEMA_DIR.glob("*.schema.json"))}
    assert sorted(served) == ["batch.schema.json", "record.schema.json"]
    for name, text in served.items():
        assert json.loads(text) == published[name], name


@pytest.mark.parametrize("name", ["batch.schema.json", "record.schema.json", "result.schema.json", "info.schema.json"])
def test_schemas_are_valid_2020_12(name: str) -> None:
    schema = _published()[name]
    Draft202012Validator.check_schema(schema)
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["$id"] == f"https://specivo.io/schemas/agent-activity/v1/{name}"


def test_the_schema_and_the_code_agree_on_categories_levels_and_limits() -> None:
    record = _published()["record.schema.json"]
    props = record["properties"]
    assert props["categories"]["propertyNames"]["enum"] == list(CATEGORIES)
    assert record["$defs"]["segment"]["prefixItems"][2]["enum"] == list(CATEGORIES)
    assert props["level"]["enum"] == list(LEVELS)
    for name, limit in LIMITS.items():
        assert props[name]["maxItems"] == limit, name
    for name in FIELD_LEVELS:
        assert name in props, name
    readme = (PUBLISHED / "README.md").read_text()
    for name, level in FIELD_LEVELS.items():
        assert f"| `{name}` | {level} |" in readme or f"`{name}`" in readme, name


def test_one_example_per_level_and_every_example_listed() -> None:
    expected = json.loads((EXAMPLES / "expected.json").read_text())
    assert sorted(expected["valid"]) == sorted(p.name for p in (EXAMPLES / "valid").glob("*.json"))
    assert sorted(expected["invalid"]) == sorted(p.name for p in (EXAMPLES / "invalid").glob("*.json"))
    levels = {
        record["level"]
        for path in (EXAMPLES / "valid").glob("*.json")
        for record in json.loads(path.read_text())["records"]
    }
    assert levels == set(LEVELS)


@pytest.mark.parametrize("path", sorted((EXAMPLES / "valid").glob("*.json")), ids=lambda p: p.name)
def test_valid_examples_validate(path: Path) -> None:
    body = json.loads(path.read_text())
    errors = list(_validator("batch.schema.json").iter_errors(body))
    assert errors == [], [e.message for e in errors]
    for raw in body["records"]:
        assert _check(raw) is None


@pytest.mark.parametrize("path", sorted((EXAMPLES / "invalid").glob("*.json")), ids=lambda p: p.name)
def test_invalid_examples_fail_as_documented(path: Path) -> None:
    body = json.loads(path.read_text())
    outcome = json.loads((EXAMPLES / "expected.json").read_text())["invalid"][path.name]
    assert _validator("batch.schema.json").is_valid(body) is outcome["schema_valid"]
    if "records" not in outcome:
        return
    record = _validator("record.schema.json")
    for raw, want in zip(body["records"], outcome["records"], strict=True):
        assert record.is_valid(raw) is want["schema_valid"], raw["idempotency_key"]
        problem = _check(raw)
        if want.get("needs_usage"):
            # Only the comparison with the stored usage records rejects it (the integration replay checks that).
            assert problem is None, raw["idempotency_key"]
            continue
        assert problem is not None, raw["idempotency_key"]
        assert (problem.code, problem.field) == (want["code"], want["field"]), raw["idempotency_key"]


# ---------------------------------------------------------------------------
# Levels
# ---------------------------------------------------------------------------

_NAMES_VALUES: dict[str, Any] = {
    "mcp_servers": [{"server": "specivo", "count": 1, "seconds": 1}],
    "commands": [{"name": "pytest", "count": 1, "failed": 0}],
    "files": [{"path": "src/a.py", "edits": 1, "added": 1, "removed": 0}],
    "files_outside": 2,
    "agent_type": "reviewer",
}
_COMMITS_VALUES: dict[str, Any] = {"commits": [{"sha": SHA, "subject": "fix: a thing"}]}


@pytest.mark.parametrize("name", sorted(_NAMES_VALUES))
def test_a_names_property_rejects_a_counts_record(name: str) -> None:
    problem = _check(_record(level="counts", **{name: _NAMES_VALUES[name]}))
    assert problem is not None
    assert (problem.code, problem.field) == ("invalid_record", name)


@pytest.mark.parametrize("level", ["counts", "names"])
def test_commits_reject_a_record_below_the_commits_level(level: str) -> None:
    problem = _check(_record(level=level, **_COMMITS_VALUES))
    assert problem is not None
    assert (problem.code, problem.field) == ("invalid_record", "commits")


@pytest.mark.parametrize("name", sorted(FIELD_LEVELS))
def test_presence_counts_even_when_null(name: str) -> None:
    problem = _check(_record(level="counts", **{name: None}))
    assert problem is not None
    assert problem.field == name


def test_the_level_check_comes_before_schema_errors() -> None:
    # The file entry is malformed too, but the level is what the reporter got wrong first.
    problem = _check(_record(level="counts", files=[{"path": "/etc/passwd"}], categories={"x": 1}))
    assert problem is not None
    assert problem.field == "files"


def test_each_level_accepts_its_own_properties_and_the_ones_below() -> None:
    assert _check(_record(level="names", **_NAMES_VALUES)) is None
    assert _check(_record(level="commits", **_NAMES_VALUES, **_COMMITS_VALUES)) is None


def test_the_level_check_leaves_unreadable_records_to_the_schema() -> None:
    assert check_level("not a record") is None
    assert check_level({"level": "everything", "files": []}) is None
    problem = _check(_record(level="everything"))
    assert problem is not None
    assert problem.field == "level"


# ---------------------------------------------------------------------------
# Schema rules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"idempotency_key": "with space"}, "idempotency_key"),
        ({"usage_key": ""}, "usage_key"),
        ({"tool": "Claude Code"}, "tool"),
        ({"session_id": ""}, "session_id"),
        ({"activity_version": 0}, "activity_version"),
        ({"thread": "x" * 65}, "thread"),
        ({"thread": "src/secret_plan.py"}, "thread"),
        ({"thread": ""}, "thread"),
        ({"thread_kind": "child"}, "thread_kind"),
        ({"categories": {"browse": {"count": 1, "seconds": 1}}}, "categories"),
        ({"categories": {"read": {"count": -1, "seconds": 1}}}, "categories.read.count"),
        ({"categories": {"read": {"count": 1}}}, "categories.read"),
        ({"files_changed": 10**9 + 1}, "files_changed"),
        ({"test_runs": {"count": 1}}, "test_runs"),
        ({"timeline": [["2026-11-05T09:00:00", "2026-11-05T09:10:00Z", "read"]]}, "timeline.0.0"),
        ({"timeline": [["2026-11-05T09:00:00Z", "2026-11-05T09:10:00Z", "browse"]]}, "timeline.0.2"),
        ({"timeline": [["2026-11-05T09:00:00Z", "2026-11-05T09:10:00Z"]]}, "timeline.0"),
        ({"timeline": [["2026-11-05T09:00:00Z", "2026-11-05T09:10:00Z", "read", "x"]]}, "timeline.0"),
    ],
)
def test_schema_errors_name_the_field(changes: dict[str, Any], field: str) -> None:
    problem = _check(_record(**changes))
    assert problem is not None
    assert (problem.code, problem.field) == ("invalid_record", field)


@pytest.mark.parametrize(
    "path",
    [
        "/home/someone/app/main.py",
        "\\\\server\\share\\x",
        "~/notes.txt",
        "C:/Users/someone/x.py",
        "c:x.py",
        "..",
        "../outside.py",
        "src/../../outside.py",
        "src/..",
        "src\\main.py",
        "src/ma\u0000in.py",
        "src/main\n.py",
        "src/\x7f.py",
        "src/\x85.py",
        "a/\u202egnp.exe",
        "https://example.com/x?q=1",
        "file:secret",
        "a" * 256,
        "",
    ],
)
def test_unsafe_paths_reject_the_record_without_echoing_them(path: str) -> None:
    problem = _check(_record(level="names", files=[{"path": path, "edits": 1, "added": 0, "removed": 0}]))
    assert problem is not None
    assert (problem.code, problem.field) == ("invalid_record", "files.0.path")
    if path:
        assert path not in problem.message


@pytest.mark.parametrize("path", ["src/a.py", ".env", "./x.py", "..a/b", "a/b..", "docs/My File.md", "dir/sub/"])
def test_relative_paths_are_accepted(path: str) -> None:
    assert _check(_record(level="names", files=[{"path": path, "edits": 1, "added": 0, "removed": 0}])) is None


@pytest.mark.parametrize(
    "name",
    ["pytest -k login", "git commit -m x", "FOO=1 make", "/usr/bin/make", "git Commit", "a" * 33, "make test now", ""],
)
def test_command_names_never_carry_arguments(name: str) -> None:
    problem = _check(_record(level="names", commands=[{"name": name, "count": 1, "failed": 0}]))
    assert problem is not None
    assert problem.field == "commands.0.name"
    if name:
        assert name not in problem.message


@pytest.mark.parametrize("name", ["pytest", "git commit", "make", "go test", "npm", "python3.12", "g++", "uv"])
def test_command_names_are_accepted(name: str) -> None:
    assert _check(_record(level="names", commands=[{"name": name, "count": 2, "failed": 1}])) is None


@pytest.mark.parametrize(
    ("commit", "field"),
    [
        ({"sha": "32fe379"}, "commits.0.sha"),
        ({"sha": "g" * 40}, "commits.0.sha"),
        ({"sha": SHA, "subject": "x" * 201}, "commits.0.subject"),
        ({"sha": SHA, "subject": "line one\nline two"}, "commits.0.subject"),
        ({"sha": SHA, "subject": "evil \u202e txt"}, "commits.0.subject"),
        ({"sha": SHA, "branch": "feat/\x1b[31m"}, "commits.0.branch"),
        ({"sha": SHA, "committed_at": "2026-11-05 10:00"}, "commits.0.committed_at"),
        ({"subject": "no sha"}, "commits.0"),
    ],
)
def test_commit_rules(commit: dict[str, Any], field: str) -> None:
    problem = _check(_record(level="commits", commits=[commit]))
    assert problem is not None
    assert problem.field == field


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"mcp_servers": [{"server": "my server", "count": 1, "seconds": 1}]}, "mcp_servers.0.server"),
        ({"agent_type": "a\nb"}, "agent_type"),
        ({"agent_type": "/home/me/.ssh/id_rsa"}, "agent_type"),
        ({"agent_type": "see https://example.com"}, "agent_type"),
        ({"agent_type": "x" * 101}, "agent_type"),
        ({"files_outside": -1}, "files_outside"),
    ],
)
def test_names_level_rules(changes: dict[str, Any], field: str) -> None:
    problem = _check(_record(level="names", **changes))
    assert problem is not None
    assert problem.field == field


@pytest.mark.parametrize(("name", "limit"), sorted(LIMITS.items()))
def test_array_limits(name: str, limit: int) -> None:
    item: Any = {
        "timeline": ["2026-11-05T09:00:00Z", "2026-11-05T09:00:01Z", "read"],
        "mcp_servers": {"server": "s", "count": 1, "seconds": 1},
        "commands": {"name": "make", "count": 1, "failed": 0},
        "files": {"path": "a", "edits": 1, "added": 0, "removed": 0},
        "commits": {"sha": SHA},
        "models": {"model": "m", "requests": 1, "tokens": {"input": 1}},
    }[name]
    _unknown, problem = check_schema(record_validator(), _record(level="commits", **{name: [item] * (limit + 1)}))
    assert problem is not None
    assert problem.field == name


def test_unknown_properties_are_warned_about_and_stripped() -> None:
    raw = _record(prompt="secret prompt", test_runs={"count": 1, "failed": 0, "names": ["t"]})
    unknown, problem = check_schema(record_validator(), raw)
    assert problem is None
    assert unknown == ["prompt", "test_runs.names"]
    record = parse_record(strip_unknown(raw, unknown), NOW)
    assert "secret prompt" not in json.dumps(record.__dict__, default=str)


# ---------------------------------------------------------------------------
# Rules the schema cannot state
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"usage_date": "2026-02-30"}, "usage_date"),
        ({"usage_date": "2026-11-07"}, "usage_date"),
        ({"usage_date": "2025-10-01"}, "usage_date"),
        ({"session_id": "   "}, "session_id"),
        ({"test_runs": {"count": 1, "failed": 2}}, "test_runs.failed"),
        (
            {"level": "names", "commands": [{"name": "make", "count": 1, "failed": 2}]},
            "commands.0.failed",
        ),
        (
            {"level": "names", "commands": [{"name": "make", "count": 1, "failed": 0}] * 2},
            "commands.1.name",
        ),
        (
            {"level": "names", "mcp_servers": [{"server": "s", "count": 1, "seconds": 1}] * 2},
            "mcp_servers.1.server",
        ),
        ({"level": "commits", "commits": [{"sha": SHA}, {"sha": SHA.upper()}]}, "commits.1.sha"),
        ({"timeline": [["2026-11-05T09:10:00Z", "2026-11-05T09:10:00Z", "read"]]}, "timeline.0"),
        (
            {
                "timeline": [
                    ["2026-11-05T09:00:00Z", "2026-11-05T09:30:00Z", "read"],
                    ["2026-11-05T09:29:59Z", "2026-11-05T09:40:00Z", "edit"],
                ]
            },
            "timeline.1",
        ),
        (
            {
                "timeline": [
                    ["2026-11-05T10:00:00Z", "2026-11-05T10:30:00Z", "read"],
                    ["2026-11-05T09:00:00Z", "2026-11-05T09:10:00Z", "edit"],
                ]
            },
            "timeline.1",
        ),
        ({"timeline": [["2026-11-03T23:59:59Z", "2026-11-04T00:10:00Z", "read"]]}, "timeline.0"),
        ({"timeline": [["2026-11-06T23:50:00Z", "2026-11-07T00:00:01Z", "read"]]}, "timeline.0"),
        ({"timeline": [["2026-11-06T12:00:00Z", "2026-11-06T12:30:00Z", "read"]]}, "timeline.0"),
        ({"timeline": [["2026-02-30T09:00:00Z", "2026-11-05T09:10:00Z", "read"]]}, "timeline.0"),
        (
            {"level": "commits", "commits": [{"sha": SHA, "committed_at": "2026-13-01T00:00:00Z"}]},
            "commits.0.committed_at",
        ),
    ],
)
def test_rules_the_schema_cannot_state(changes: dict[str, Any], field: str) -> None:
    raw = _record(**changes)
    _unknown, problem = check_schema(record_validator(), raw)
    assert problem is None, problem
    with pytest.raises(RecordRejectedError) as caught:
        parse_record(raw, NOW)
    assert (caught.value.problem.code, caught.value.problem.field) == ("invalid_record", field)


def test_touching_segments_and_the_24_hour_margin_are_accepted() -> None:
    record = parse_record(
        _record(
            timeline=[
                ["2026-11-04T00:00:00Z", "2026-11-04T00:10:00Z", "read"],
                ["2026-11-04T07:10:00+07:00", "2026-11-05T09:00:00Z", "edit"],
                ["2026-11-06T11:00:00Z", "2026-11-06T12:05:00Z", "test"],
            ]
        ),
        NOW,
    )
    assert record.timeline == [
        ["2026-11-04T00:00:00Z", "2026-11-04T00:10:00Z", "read"],
        ["2026-11-04T00:10:00Z", "2026-11-05T09:00:00Z", "edit"],
        ["2026-11-06T11:00:00Z", "2026-11-06T12:05:00Z", "test"],
    ]


def test_parse_normalises_for_storage() -> None:
    record = parse_record(
        _record(
            level="commits",
            session_id="  s  ",
            thread="t1",
            thread_kind=None,
            categories={"test": {"count": 2, "seconds": 9}, "read": {"count": 1, "seconds": 2}},
            files_changed=None,
            test_runs={"count": 3, "failed": 1},
            files=[{"path": "src/a.py", "edits": 1, "added": 4, "removed": 2}],
            agent_type="reviewer ",
            commits=[
                {"sha": SHA.upper(), "branch": " main ", "subject": "", "committed_at": "2026-11-05T17:00:00+07:00"}
            ],
            on_behalf_of=" teammate ",
        ),
        NOW,
    )
    assert record.session_id == "s"
    assert record.thread_kind == "main"
    assert list(record.categories) == ["read", "test"]
    assert record.files_changed == 0
    assert (record.test_runs, record.test_runs_failed) == (3, 1)
    assert record.details == {
        "files": [{"path": "src/a.py", "edits": 1, "added": 4, "removed": 2}],
        "agent_type": "reviewer",
        "commits": [{"sha": SHA, "branch": "main", "subject": None, "committed_at": "2026-11-05T10:00:00Z"}],
    }
    assert record.on_behalf_of == "teammate"


def test_a_counts_record_has_no_details() -> None:
    record = parse_record(_record(), NOW)
    assert record.details == {}
    assert record.timeline == []
    assert record.thread is None


def test_parse_record_refuses_a_level_violation_on_its_own() -> None:
    with pytest.raises(RecordRejectedError) as caught:
        parse_record(_record(level="counts", files=[]), NOW)
    assert caught.value.problem.field == "files"


@pytest.mark.parametrize("dotted", ["test_runs.count", "files.0.path", "categories.read", "level"])
def test_unknown_keys_with_dots_never_strip_real_data(dotted: str) -> None:
    raw = _record(
        level="names",
        test_runs={"count": 2, "failed": 1},
        files=[{"path": "src/a.py", "edits": 1, "added": 1, "removed": 0}],
    )
    if dotted == "level":
        raw = {**raw, "level.x": 1}
    else:
        raw[dotted] = 1
    unknown, problem = check_schema(record_validator(), raw)
    assert problem is None
    record = parse_record(strip_unknown(raw, unknown), NOW)
    assert (record.test_runs, record.level) == (2, "names")
    assert record.details["files"][0]["path"] == "src/a.py"
    assert record.categories == {"read": {"count": 1, "seconds": 2}}


def test_the_unknown_fields_warning_cuts_long_names() -> None:
    from specivo.core.ingest_contract import unknown_fields_warning

    raw = _record(**{"k" * 5000: 1}, **{f"x{i}": 1 for i in range(20)})
    unknown, _problem = check_schema(record_validator(), raw)
    warning = unknown_fields_warning(unknown)
    assert len(warning.message) < 1000
    assert warning.field is not None and len(warning.field) <= 64


# ---------------------------------------------------------------------------
# Optional fields: active_seconds, parent_thread, models
# ---------------------------------------------------------------------------

_TOKENS = {"input": 0, "output": 0, "cache_write_5m": 0, "cache_write_1h": 0, "cache_read": 0, "reasoning": 0}


def test_the_optional_fields_are_listed_and_allowed_at_every_level() -> None:
    from specivo.core.agent_activity_ingest import OPTIONAL_FIELDS

    assert OPTIONAL_FIELDS == ("active_seconds", "parent_thread", "models")
    props = _published()["record.schema.json"]["properties"]
    for name in OPTIONAL_FIELDS:
        assert name in props and name not in FIELD_LEVELS, name
    record = _record(thread="t1", thread_kind="subagent", active_seconds=5, parent_thread="t0", models=[])
    for level in LEVELS:
        assert _check({**record, "level": level}) is None, level


def test_parse_keeps_the_optional_fields_and_fills_every_token_class() -> None:
    raw = _record(
        thread="t1",
        thread_kind="subagent",
        active_seconds=540,
        parent_thread="t0",
        models=[
            {"model": "zeta-model", "requests": 1, "tokens": {"output": 4}},
            {"model": "alpha-model", "requests": 2, "tokens": {"input": 3, "reasoning": 1}},
        ],
    )
    record = parse_record(raw, NOW)
    assert record.active_seconds == 540 and record.parent_thread == "t0"
    # Kept in the order sent, so an error names the item as the reporter numbered it.
    assert record.models == [
        {"model": "zeta-model", "requests": 1, "tokens": {**_TOKENS, "output": 4}},
        {"model": "alpha-model", "requests": 2, "tokens": {**_TOKENS, "input": 3, "reasoning": 1}},
    ]


def test_a_record_without_the_optional_fields_has_none() -> None:
    record = parse_record(_record(), NOW)
    assert (record.active_seconds, record.parent_thread, record.models) == (None, None, None)


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"active_seconds": 10_000_001}, "active_seconds"),
        ({"active_seconds": -1}, "active_seconds"),
        ({"active_seconds": 1.5}, "active_seconds"),
        ({"parent_thread": "../main"}, "parent_thread"),
        ({"parent_thread": "x" * 65}, "parent_thread"),
        ({"models": [{"model": "m", "requests": 1}]}, "models.0"),
        ({"models": [{"model": "", "requests": 1, "tokens": {}}]}, "models.0.model"),
        ({"models": [{"model": "m", "requests": 1, "tokens": {"input": -1}}]}, "models.0.tokens.input"),
        ({"models": [{"model": "m", "requests": 1, "tokens": {"input": 10**12 + 1}}]}, "models.0.tokens.input"),
        ({"models": [{"model": "m", "requests": 10**8 + 1, "tokens": {}}]}, "models.0.requests"),
    ],
)
def test_optional_field_schema_errors_name_the_field(changes: dict[str, Any], field: str) -> None:
    problem = _check(_record(thread="t1", thread_kind="subagent", **changes))
    assert problem is not None
    assert (problem.code, problem.field) == ("invalid_record", field)


def test_an_unknown_token_class_is_ignored_like_any_unknown_property() -> None:
    raw = _record(models=[{"model": "m", "requests": 1, "tokens": {"input": 2, "thinking": 1}}])
    unknown, problem = check_schema(record_validator(), raw)
    assert problem is None and unknown
    record = parse_record(strip_unknown(raw, unknown), NOW)
    assert record.models == [{"model": "m", "requests": 1, "tokens": {**_TOKENS, "input": 2}}]


def test_a_parent_thread_naming_itself_is_refused_without_echoing_it() -> None:
    problem = _check(_record(thread="a1b2c3", thread_kind="subagent", parent_thread="a1b2c3"))
    assert problem is not None
    assert (problem.code, problem.field) == ("invalid_record", "parent_thread")
    assert "a1b2c3" not in problem.message


def test_a_model_sent_twice_is_refused_without_echoing_it() -> None:
    item = {"model": "secret-model-name", "requests": 1, "tokens": {"input": 1}}
    problem = _check(_record(models=[item, item]))
    assert problem is not None
    assert (problem.code, problem.field) == ("invalid_record", "models.1.model")
    assert "secret-model-name" not in problem.message
