"""E2E: reviewing a meeting's proposals on the Summary and outcomes tab.

A held meeting with 20 passages five seconds apart and a 90-second silent
recording; passage 12 starts at 0:55. Proposals are sent the way an external
agent sends them: ``POST .../proposals/`` with an API key (one key of the
admin, made once). No AI provider and no embedding model are configured, so
the page offers no model run and the link dialog no "Suggested" list. The
admin reviews in the browser; every outcome is checked through the API too,
not only on the page, and no step reloads the page.
"""

from __future__ import annotations

import re
from typing import Any

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker
from tests.e2e.test_passage_links import _meeting

pytestmark = [pytest.mark.e2e]

_KEYS: dict[str, str] = {}

DECISION = {
    "kind": "decision",
    "payload": {"title": "Ship the export in January", "statement": "The export ships in the January release."},
    "passage_numbers": [12],
    "quote": "Point 12 of the export review.",
}
ACTIONS = [
    {"kind": "action_item", "payload": {"text": "Write the export notes"}, "passage_numbers": [13]},
    {"kind": "action_item", "payload": {"text": "Book the partner demo"}, "passage_numbers": [14]},
]


def _agent_key(api: httpx.Client) -> str:
    """The raw API key the "agent" sends proposals with (the admin's own key, made once per session)."""
    if "raw" not in _KEYS:
        resp = api.post("/api/v1/my/api-keys/", json={"name": "proposal-agent"})
        assert resp.status_code == 201, resp.text
        _KEYS["raw"] = resp.json()["raw_key"]
    return _KEYS["raw"]


def _propose(api: httpx.Client, project: str, number: int, *items: dict[str, Any]) -> list[int]:
    resp = httpx.post(
        f"{api.base_url}/api/v1/projects/{project}/meetings/{number}/proposals/",
        json={"items": list(items)},
        headers={"Authorization": f"Bearer {_agent_key(api)}"},
    )
    assert resp.status_code == 200, resp.text
    ids = [item["id"] for item in resp.json()["items"]]
    assert all(ids), resp.text
    return ids


def _proposal(api: httpx.Client, project: str, number: int, proposal_id: int) -> dict:
    resp = api.get(f"/api/v1/projects/{project}/meetings/{number}/proposals/")
    assert resp.status_code == 200, resp.text
    return next(p for p in resp.json() if p["id"] == proposal_id)


@pytest.fixture
def project(api_client: httpx.Client) -> str:
    return create_project(api_client, "MPE")["key"]


@pytest.fixture
def meeting(api_client: httpx.Client, project: str) -> int:
    return _meeting(api_client, project)


def _open_summary(page: Page, project: str, number: int) -> None:
    page.goto(f"/projects/{project}/meetings/{number}/?tab=summary")
    expect(page.get_by_test_id("summary-panel")).to_be_visible()
    # htmx and the page's modules must be running before a key press, or Enter submits the form natively.
    page.wait_for_load_state("networkidle")
    page.wait_for_function("() => window.htmx !== undefined")
    # A marker that a full page load would wipe: every step below must keep it.
    page.evaluate("() => { window.spNoReload = true; }")


def _no_reload(page: Page) -> None:
    assert page.evaluate("() => window.spNoReload === true"), "the page was reloaded"


def _item(page: Page, proposal_id: int):
    return page.locator(f'[data-testid="proposal"][data-proposal-id="{proposal_id}"]')


def test_a_source_passage_link_jumps_to_the_passage_and_plays_from_it(
    admin_page: Page, api_client: httpx.Client, project: str, meeting: int
) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    (decision_id,) = _propose(api_client, project, meeting, DECISION)
    _open_summary(admin_page, project, meeting)
    item = _item(admin_page, decision_id)
    expect(item.get_by_test_id("proposal-text")).to_have_text("Ship the export in January")
    expect(item.get_by_test_id("proposal-quote")).to_have_text("Point 12 of the export review.")
    expect(item.get_by_test_id("proposal-provenance")).to_contain_text("Proposed by")
    expect(admin_page.get_by_test_id("proposals-tab-count")).to_contain_text("1")
    expect(admin_page.get_by_text("Propose with AI")).to_have_count(0)

    source = item.get_by_test_id("proposal-source")
    expect(source).to_have_accessible_name(re.compile(r"^p12\s*, play from passage 12$"))
    source.click()
    expect(admin_page).to_have_url(re.compile(rf"/meetings/{meeting}/#p12$"))
    expect(admin_page.locator("#p12")).to_have_class(re.compile(r"\bsp-transcript-current\b"))
    admin_page.wait_for_function("() => document.querySelector('[data-sp-transcript-player]').currentTime >= 55")
    time = admin_page.evaluate("() => document.querySelector('[data-sp-transcript-player]').currentTime")
    assert 55 <= time < 62, time
    # Level 0: the link dialog has no "Suggested" list.
    expect(admin_page.get_by_text("Suggested")).to_have_count(0)
    tracker.assert_no_errors()


def test_accept_lists_the_decision_with_who_proposed_and_accepted_it(
    admin_page: Page, api_client: httpx.Client, project: str, meeting: int
) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    decision_id, action_id = _propose(api_client, project, meeting, DECISION, ACTIONS[0])
    _open_summary(admin_page, project, meeting)
    _item(admin_page, decision_id).get_by_test_id("proposal-accept").click()

    message = admin_page.get_by_test_id("proposals-message")
    expect(message).to_have_text("Decision accepted. It is listed under Decisions.")
    expect(message).to_be_focused()
    expect(_item(admin_page, decision_id)).to_have_count(0)
    expect(_item(admin_page, action_id)).to_be_visible()
    decision = admin_page.get_by_test_id("meeting-decision").filter(has_text="Ship the export in January")
    expect(decision).to_be_visible()
    expect(decision.get_by_test_id("outcome-provenance")).to_contain_text("accepted by e2e_admin")
    expect(admin_page.get_by_test_id("proposals-tab-count")).to_contain_text("1")
    _no_reload(admin_page)

    stored = _proposal(api_client, project, meeting, decision_id)
    assert stored["status"] == "accepted" and stored["result"]["decision_id"], stored
    tracker.assert_no_errors()


def test_edit_and_accept_stores_the_edited_text_by_keyboard(
    admin_page: Page, api_client: httpx.Client, project: str, meeting: int
) -> None:
    (decision_id,) = _propose(api_client, project, meeting, DECISION)
    _open_summary(admin_page, project, meeting)
    edit = _item(admin_page, decision_id).get_by_test_id("proposal-edit")
    edit.focus()
    admin_page.keyboard.press("Enter")
    form = admin_page.get_by_test_id("proposal-edit-form")
    expect(form).to_be_visible()
    title = form.get_by_test_id("proposal-field-title")
    expect(title).to_be_focused()
    title.fill("Ship the export in February")
    # Cancel gives focus back to the proposal's button and keeps it open.
    form.get_by_test_id("proposal-edit-cancel").focus()
    admin_page.keyboard.press("Enter")
    expect(form).to_have_count(0)
    expect(_item(admin_page, decision_id).get_by_test_id("proposal-edit")).to_be_focused()
    admin_page.keyboard.press("Enter")
    title = admin_page.get_by_test_id("proposal-field-title")
    expect(title).to_be_focused()
    title.fill("Ship the export in February")
    admin_page.get_by_test_id("proposal-edit-submit").focus()
    admin_page.keyboard.press("Enter")

    expect(admin_page.get_by_test_id("proposals-message")).to_have_text(
        "Decision accepted. It is listed under Decisions."
    )
    expect(admin_page.get_by_test_id("meeting-decision").filter(has_text="Ship the export in February")).to_be_visible()
    _no_reload(admin_page)
    stored = _proposal(api_client, project, meeting, decision_id)
    assert stored["status"] == "accepted"
    assert stored["decided_payload"]["title"] == "Ship the export in February", stored


def test_reject_moves_it_under_rejected(admin_page: Page, api_client: httpx.Client, project: str, meeting: int) -> None:
    (decision_id,) = _propose(api_client, project, meeting, DECISION)
    _open_summary(admin_page, project, meeting)
    _item(admin_page, decision_id).get_by_test_id("proposal-reject").click()
    expect(admin_page.get_by_test_id("proposals-message")).to_have_text(
        "Proposal rejected. It is listed under Rejected."
    )
    expect(_item(admin_page, decision_id)).to_have_count(0)
    expect(admin_page.get_by_test_id("proposals-tab-count")).to_be_hidden()
    rejected = admin_page.get_by_test_id("proposal-rejected")
    expect(rejected).to_be_hidden()
    admin_page.get_by_test_id("proposals-rejected-toggle").click()
    expect(rejected).to_contain_text("Ship the export in January")
    expect(rejected.get_by_test_id("proposal-provenance")).to_contain_text("rejected by e2e_admin")
    _no_reload(admin_page)
    assert _proposal(api_client, project, meeting, decision_id)["status"] == "rejected"


def test_accept_all_action_items_after_the_confirm(
    admin_page: Page, api_client: httpx.Client, project: str, meeting: int
) -> None:
    first, second = _propose(api_client, project, meeting, *ACTIONS)
    _open_summary(admin_page, project, meeting)
    asked: list[str] = []

    def confirm(dialog) -> None:
        asked.append(dialog.message)
        dialog.accept()

    admin_page.once("dialog", confirm)
    admin_page.get_by_test_id("proposals-accept-all-action_item").click()
    expect(admin_page.get_by_test_id("proposals-message")).to_have_text("2 proposals accepted.")
    assert asked and "Accept all 2 proposed action items?" in asked[0], asked
    items = admin_page.get_by_test_id("meeting-action-item")
    expect(items.filter(has_text="Write the export notes")).to_be_visible()
    expect(items.filter(has_text="Book the partner demo")).to_be_visible()
    expect(admin_page.get_by_test_id("proposals-empty")).to_be_visible()
    _no_reload(admin_page)
    for proposal_id in (first, second):
        assert _proposal(api_client, project, meeting, proposal_id)["status"] == "accepted"


def test_an_action_item_accepted_with_create_issue_links_to_its_issue(
    admin_page: Page, api_client: httpx.Client, project: str, meeting: int
) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    (action_id,) = _propose(api_client, project, meeting, ACTIONS[0])
    _open_summary(admin_page, project, meeting)
    _item(admin_page, action_id).get_by_test_id("proposal-edit").click()
    form = admin_page.get_by_test_id("proposal-edit-form")
    form.get_by_test_id("proposal-create-issue").check()
    form.get_by_test_id("proposal-edit-submit").click()
    expect(admin_page.get_by_test_id("proposals-message")).to_contain_text("and issue")

    stored = _proposal(api_client, project, meeting, action_id)
    assert stored["status"] == "accepted" and stored["result"]["issue_id"], stored
    item = admin_page.get_by_test_id("meeting-action-item").filter(has_text="Write the export notes")
    issue_link = item.get_by_test_id("action-item-issue")
    expect(issue_link).to_be_visible()
    ref = issue_link.inner_text().strip()
    issue_link.click()
    expect(admin_page).to_have_url(re.compile(rf"/issue/{re.escape(ref)}/$"))
    expect(admin_page.get_by_text("Write the export notes").first).to_be_visible()
    tracker.assert_no_errors()
