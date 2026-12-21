"""How an audit row of an agent session reads in an evidence trail: its kind, action and target."""

from __future__ import annotations

import pytest

from specivo.services import evidence_trail_kinds as kinds

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("event_type", "details", "expected"),
    [
        ("search_query", {"query": "database", "mode": "keyword"}, kinds.SEARCH),
        ("issue_read", {"tool": "show_issue", "issue_ref": "ACME-1"}, kinds.READ),
        ("wiki_read", {"tool": "context_pack", "ref": "wiki:ACME/notes"}, kinds.READ),
        ("issue_listed", {"tool": "list_issues", "project_key": "ACME"}, kinds.READ),
        ("api_key_used", {"reads": 3, "routes": {}}, kinds.READ),
        ("resource_access", {"tool": "show_meeting", "op": "show"}, kinds.READ),
        ("resource_access", {"tool": "specivo_decisions", "op": "create"}, kinds.WRITE),
        ("resource_access", {"tool": "agenda"}, kinds.READ),
        # Looking up a trail, reading a transcript or a report changes nothing.
        ("resource_access", {"tool": "agent_session", "op": "trail", "ref": "ACME-1#3"}, kinds.READ),
        ("resource_access", {"tool": "read_transcript", "op": "read", "ref": "meeting:ACME/4"}, kinds.READ),
        ("resource_access", {"tool": "ai_usage_report", "op": "report"}, kinds.READ),
        ("resource_access", {"tool": "ai_subscriptions", "op": "presets"}, kinds.READ),
        # Marking notifications read is its own event: a write.
        ("notifications_updated", {"tool": "notifications", "op": "read", "issue_ref": "ACME-1"}, kinds.WRITE),
        ("resource_access", {"tool": "start_sprint"}, kinds.WRITE),
        ("comment_added", {"tool": "add_comment", "issue_ref": "ACME-1"}, kinds.WRITE),
        ("wiki_updated", {"tool": "edit_wiki", "project_key": "ACME", "slug": "notes"}, kinds.WRITE),
        ("api_request", {"method": "POST", "route": "/api/v1/issues/"}, kinds.WRITE),
        ("on_behalf_of_refused", {"permission": "add_issues"}, None),
        ("agent_session_linked", {}, None),
    ],
)
def test_kind_of(event_type: str, details: dict, expected: str | None) -> None:
    assert kinds.kind_of(event_type, details) == expected


def test_target_prefers_refs_and_builds_a_wiki_ref() -> None:
    assert kinds.target_of({"issue_ref": "ACME-1", "project_key": "ACME"}) == "ACME-1"
    assert kinds.target_of({"project_key": "ACME", "slug": "notes", "title": "Not shown"}) == "wiki:ACME/notes"
    assert kinds.target_of({"method": "POST", "route": "/api/v1/issues/"}) == "POST /api/v1/issues/"
    assert kinds.target_of({"title": "Free text is never a target"}) is None
    assert len(kinds.target_of({"ref": "x" * 500}) or "") == kinds.TARGET_MAX


def test_action_names_the_tool_and_its_op() -> None:
    assert kinds.action_of("resource_access", {"tool": "specivo_decisions", "op": "get"}) == "specivo_decisions get"
    assert kinds.action_of("api_request", {"route": "/api/v1/issues/"}) == "api_request"


@pytest.mark.parametrize(
    ("details", "expected"),
    [
        ({"tool": "read_transcript"}, True),
        ({"tool": "edit_passage"}, True),
        ({"tool": "specivo_link", "ref": "meeting:ACME/3"}, True),
        ({"tool": "show_issue", "issue_ref": "ACME-1"}, False),
    ],
)
def test_meeting_rows(details: dict, expected: bool) -> None:
    assert kinds.is_meeting_row(details) is expected
