"""How the pages word a client request."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from specivo.services.conversation_urls import client_activity_url, request_report_url, requests_url
from specivo.web.conversation_pages_base import ChatRights
from specivo.web.request_view import EXCERPT_CHARS, excerpt, hours_label, request_views, suggested_by

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("hours", "label"),
    [
        (None, ""),
        (0.0, "0 min"),
        (0.004, "0 min"),
        (0.5, "30 min"),
        (0.999, "1 h"),
        (4.0, "4 h"),
        (4.34, "4 h 20 min"),
        (240.0, "240 h"),
    ],
)
def test_the_time_waited(hours: float | None, label: str) -> None:
    assert hours_label(hours) == label


def test_an_excerpt_is_one_line_of_bounded_length() -> None:
    assert excerpt("One\n\n two\t three") == "One two three"
    long = excerpt("word " * 200)
    assert len(long) <= EXCERPT_CHARS and long.endswith("word…")
    assert excerpt("x" * EXCERPT_CHARS) == "x" * EXCERPT_CHARS


def test_the_addresses() -> None:
    assert requests_url("ACME") == "/projects/ACME/conversation-requests/"
    assert requests_url() == "/my/conversation-requests/"
    assert request_report_url("ACME") == "/projects/ACME/reports/conversation-requests/"
    assert client_activity_url("ACME") == "/projects/ACME/reports/client-activity/"


def _rights(*, manage: bool = False, add_issues: bool = False) -> ChatRights:
    return ChatRights(manage=manage, redact=False, hold=False, add_issues=add_issues, reports=True)


@pytest.mark.parametrize(
    ("status", "waited", "reason", "wanted"),
    [
        ("open", 2.0, None, ("issue", "link", "assign", "dismiss")),
        ("answered", 2.0, None, ("issue", "link", "assign", "dismiss", "reopen")),
        ("answered", None, None, ("reopen",)),
        ("dismissed", None, "Only thanks", ("reopen",)),
        ("dismissed", None, "message_removed", ()),
        ("linked", None, None, ()),
    ],
)
def test_the_actions_of_a_state(status: str, waited: float | None, reason: str | None, wanted: tuple[str, ...]) -> None:
    request = SimpleNamespace(
        status=status,
        waited_hours=waited,
        dismiss_reason=reason,
        conversation=SimpleNamespace(project_key="ACME", number=7),
        first_number=3,
        id=5,
    )
    row = cast(Any, SimpleNamespace(request=request, words="Words", from_file=False))
    [view] = request_views([row], {"ACME": _rights(manage=True, add_issues=True)})
    assert view.actions == wanted
    assert view.url == "/projects/ACME/conversations/chat/7/?at=3#p3"
    [reader] = request_views([row], {"ACME": _rights()})
    assert reader.actions == ()
    [issues_only] = request_views([row], {"ACME": _rights(add_issues=True)})
    assert issues_only.actions == (("issue",) if "issue" in wanted else ())


def test_who_suggested_it() -> None:
    person, agent = SimpleNamespace(name="Alex"), SimpleNamespace(name="Reader")

    def label(**fields: Any) -> str:
        values = {"origin": "agent", "proposed_by": agent, "on_behalf_of": None} | fields
        return suggested_by(cast(Any, SimpleNamespace(**values)))

    assert label() == "Suggested by Reader"
    assert label(on_behalf_of=person) == "Suggested by Reader on behalf of Alex"
    assert label(proposed_by=None) == "Suggested by an agent"
    assert label(origin="llm") == "Suggested by the project's AI model"
