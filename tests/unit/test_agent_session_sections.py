"""The URL state of an agent session page's sections: parsing, query pairs, suggestions and the pushed URL."""

from __future__ import annotations

import pytest
from starlette.requests import Request
from starlette.responses import Response

from specivo.web.pages.agent_activity_view import LIST_STEP, ActivityNav, ActivityState, paged_activity
from specivo.web.pages.agent_session_sections import SectionQuery, SessionIssue, push_url, suggestions

pytestmark = pytest.mark.unit


def test_section_query_reads_its_own_prefix_and_cleans_values() -> None:
    q = SectionQuery.read("issues_", {"issues_page": "3", "issues_per_page": "50", "issues_issue": " acme-12 "})
    assert (q.paging.page, q.paging.per_page, q.issue) == (3, 50, "ACME-12")
    assert q.pairs() == [("issues_issue", "ACME-12"), ("issues_page", "3"), ("issues_per_page", "50")]
    bad = SectionQuery.read("issues_", {"issues_page": "²", "issues_per_page": "7", "page": "4"})
    assert (bad.paging.page, bad.paging.per_page, bad.issue) == (1, 20, "")
    legacy = SectionQuery.read("usage_", {"page": "2"}, legacy=True)
    assert legacy.paging.page == 2


def test_activity_state_rounds_list_counts_and_ignores_junk() -> None:
    state = ActivityState.read({"act_files": "41", "act_spans": "-1", "act_days": "9999999", "act_open": "x"})
    assert state.count("files") == 60 and state.count("spans") == LIST_STEP and state.count("days") == LIST_STEP
    assert state.open is None
    assert ("act_files", "60") in state.pairs()
    assert state.more("commits", thread=3).pairs()[-2:] == [("act_commits", "40"), ("act_open", "3")]


def _view(files: int, threads: int) -> dict:
    totals = {"files": [{"path": f"f{n}"} for n in range(files)], "commands": [], "mcp_servers": [], "commits": []}
    return {
        "totals": totals,
        "threads": [{"totals": totals, "days": []} for _ in range(threads)],
        "segments": [],
        "by_issue": [],
    }


def test_paged_activity_caps_lists_and_pages_threads_but_keeps_totals() -> None:
    view = _view(files=45, threads=23)
    out = paged_activity(view, ActivityState.read({"act_threads_page": "2"}), ActivityNav("/p/", "/p/activity/"))
    assert out is not None
    assert len(out["totals"]["files_list"]["items"]) == LIST_STEP and out["totals"]["files_list"]["total"] == 45
    assert out["totals"]["files_list"]["more"]["hx"] == "/p/activity/?act_threads_page=2&act_files=40"
    assert len(out["totals"]["files"]) == 45  # the totals themselves are untouched
    assert [t["index"] for t in out["threads"]] == [20, 21, 22]
    assert out["threads_pager"]["total"] == 23 and out["several"]


def test_suggestions_match_key_or_subject_and_page() -> None:
    issues = [SessionIssue(n, f"ACME-{n}", f"Count otters {n}") for n in range(1, 30)]
    assert [s["key"] for s in suggestions(issues, "acme-2", 0, 5)] == [
        "ACME-2",
        "ACME-20",
        "ACME-21",
        "ACME-22",
        "ACME-23",
    ]
    assert len(suggestions(issues, "", 25, 20)) == 4
    assert len(suggestions(issues, "", 0, 1000)) == 29  # capped at 50
    assert suggestions(issues, "beaver", 0, 20) == []


def _request(headers: dict[str, str]) -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    return Request({"type": "http", "method": "GET", "path": "/", "headers": raw, "query_string": b""})


def test_push_url_keeps_known_parameters_of_other_sections_only() -> None:
    response = Response()
    request = _request(
        {
            "HX-Request": "true",
            "HX-Current-URL": "http://x/evil/path?act_files=40&issues_page=2&next=//evil&thread=main",
        }
    )
    push_url(request, response, "/projects/P/agent-sessions/1/", "issues_", [("issues_issue", "P-1")])
    assert response.headers["HX-Push-Url"] == "/projects/P/agent-sessions/1/?act_files=40&thread=main&issues_issue=P-1"
    plain = Response()
    push_url(_request({}), plain, "/p/", "issues_", [])
    assert "HX-Push-Url" not in plain.headers
