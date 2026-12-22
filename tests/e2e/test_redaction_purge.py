"""E2E: purging a redaction's hidden text, and undoing a redaction, from the meeting's History tab.

An administrator signed in opens the History tab of a meeting whose
passage 2 was redacted, opens the danger confirm dialog from the redaction's
row, cancels it with Escape (the focus goes back to the button), opens it
again and confirms. The History tab opens again with a notice, the focus on the row marked "Text purged" and
no purge button; the REST answers no longer hold the words for anyone.
"""

from __future__ import annotations

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker

pytestmark = [pytest.mark.e2e]

SECRET = "Juniper 4481"
VTT = (
    "WEBVTT\n\n"
    "00:00:00.000 --> 00:00:04.000\n<v Alex Kim>Good morning.</v>\n\n"
    f"00:00:04.000 --> 00:00:08.000\n<v Priya Nair>The vault code is {SECRET}. Keep it safe.</v>\n\n"
)


def _browser_headers(page: Page) -> dict[str, str]:
    """The CSRF header a page sends with a write; redaction needs the browser session, not a token."""
    resp = page.request.get("/api/v1/auth/sessions/")  # sets the csrf_token cookie on the session
    assert resp.ok, resp.text()
    csrf = next((c["value"] for c in page.context.cookies() if c["name"] == "csrf_token"), None)
    assert csrf, "the session set no csrf_token cookie"
    return {"x-csrf-token": csrf}


@pytest.fixture
def redacted(api_client: httpx.Client, admin_page: Page) -> tuple[str, int, str]:
    project = create_project(api_client, "RPG")["key"]
    resp = api_client.post(
        f"/api/v1/projects/{project}/meetings/",
        json={"title": "Vault sync", "starts_at": "2026-12-03T10:00:00", "timezone": "Asia/Bangkok", "status": "held"},
    )
    assert resp.status_code == 201, resp.text
    number = int(resp.json()["number"])
    base = f"/api/v1/projects/{project}/meetings/{number}/"
    assert api_client.post(base + "transcript/", json={"content": VTT, "filename": "v.vtt"}).status_code == 201
    two = next(p for p in api_client.get(base + "passages/").json()["items"] if p["number"] == 2)
    start = len("The vault code is ")
    body = {"start": start, "end": start + len(SECRET), "lock_version": two["lock_version"]}
    # Redacting is a person's act at a browser: the page's own session, not the admin's login token.
    resp = admin_page.request.post(base + "passages/2/redact/", data=body, headers=_browser_headers(admin_page))
    assert resp.status == 200, resp.text()
    redaction_id = admin_page.request.get(base + "redactions/").json()["items"][0]["id"]
    return project, number, redaction_id


def test_an_administrator_purges_the_hidden_text_from_the_history(
    admin_page: Page, api_client: httpx.Client, redacted: tuple[str, int, str]
) -> None:
    project, number, redaction_id = redacted
    errors = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/projects/{project}/meetings/{number}/?tab=history")
    button = admin_page.get_by_test_id("history-purge")
    expect(button).to_have_count(1)
    expect(button).to_have_attribute("data-sp-redaction", redaction_id)

    dialog = admin_page.get_by_role("alertdialog", name="Purge the hidden text permanently?")
    button.click()
    expect(dialog).to_be_visible()
    expect(dialog).to_contain_text("This cannot be undone.")
    expect(dialog.get_by_test_id("purge-target")).to_contain_text("Passage 2")
    # Cancel is focused first, so Enter right away does not purge.
    expect(dialog.get_by_role("button", name="Cancel")).to_be_focused()
    admin_page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(button).to_be_focused()

    base = f"/api/v1/projects/{project}/meetings/{number}/"
    assert admin_page.request.get(base + "redactions/").json()["items"][0]["text"] == SECRET

    button.click()
    with admin_page.expect_navigation():
        dialog.get_by_test_id("purge-confirm").click()
    expect(admin_page.get_by_test_id("meeting-purged")).to_be_visible()
    expect(admin_page.locator(f"#history-redaction-{redaction_id}")).to_be_focused()
    expect(admin_page.get_by_test_id("history-purged")).to_have_count(1)
    expect(admin_page.get_by_test_id("history-purge")).to_have_count(0)
    assert SECRET not in admin_page.content()

    listed = admin_page.request.get(base + "redactions/").json()["items"][0]
    assert listed["text"] is None and listed["purged_at"]
    assert SECRET not in api_client.get(base + "revisions/").text
    errors.assert_no_errors()


def test_an_administrator_undoes_a_redaction_from_the_history(
    admin_page: Page, api_client: httpx.Client, redacted: tuple[str, int, str]
) -> None:
    project, number, redaction_id = redacted
    errors = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/projects/{project}/meetings/{number}/?tab=history")
    button = admin_page.get_by_test_id("history-undo")
    expect(button).to_have_count(1)
    expect(button).to_have_attribute("data-sp-redaction", redaction_id)

    dialog = admin_page.get_by_role("alertdialog", name="Undo this redaction?")
    button.click()
    expect(dialog).to_be_visible()
    expect(dialog.get_by_test_id("undo-target")).to_contain_text("Passage 2")
    expect(dialog.get_by_role("button", name="Cancel")).to_be_focused()
    admin_page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(button).to_be_focused()

    button.click()
    with admin_page.expect_navigation():
        dialog.get_by_test_id("undo-confirm").click()
    expect(admin_page.get_by_test_id("meeting-undone")).to_be_visible()
    expect(admin_page.locator(f"#history-redaction-{redaction_id}")).to_be_focused()
    expect(admin_page.get_by_test_id("history-undone")).to_have_count(1)
    expect(admin_page.get_by_test_id("history-undo")).to_have_count(0)
    expect(admin_page.get_by_test_id("history-purge")).to_have_count(0)

    base = f"/api/v1/projects/{project}/meetings/{number}/"
    assert admin_page.request.get(base + "redactions/").json()["items"] == []
    assert SECRET in api_client.get(base + "passages/").text
    errors.assert_no_errors()
