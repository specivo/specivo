"""E2E: My account, Calendar feeds (/my/calendar-feeds/).

The signed-in regular user creates a feed in the browser, copies its address
with the Copy button (clipboard permission granted), and the copied address
is fetched with an HTTP client and parsed with the ``icalendar`` parser. A
reload shows only the prefix. Revoke asks for confirmation and the address
then answers 404; Rotate shows a new address and the old one answers 404.
"""

from __future__ import annotations

import re
from collections.abc import Generator

import httpx
import pytest
from icalendar import Calendar
from playwright.sync_api import BrowserContext, Page, expect

from tests.e2e.e2e_helpers import ConsoleErrorTracker

pytestmark = [pytest.mark.e2e]

PAGE = "/my/calendar-feeds/"
TOKEN_RE = re.compile(r"/calendar/feeds/([A-Za-z0-9_-]{43})\.ics$")


@pytest.fixture
def user_api(e2e_server, _user_auth) -> Generator[httpx.Client]:
    """The regular user's REST client; revokes the user's feeds first, so the 20-feed limit never bites."""
    token, _ = _user_auth
    client = httpx.Client(base_url=e2e_server, timeout=10, headers={"Authorization": f"Bearer {token}"})
    for feed in client.get("/api/v1/calendar-feeds/").json():
        client.delete(f"/api/v1/calendar-feeds/{feed['id']}/")
    yield client
    client.close()


def _create(page: Page, name: str) -> str:
    """Create a "My items" feed through the form; the address shown once."""
    page.goto(PAGE)
    page.get_by_label("Name", exact=True).fill(name)
    page.get_by_test_id("calfeed-create").click()
    reveal = page.get_by_test_id("calfeed-reveal")
    expect(reveal).to_be_visible()
    expect(page.locator("#calfeed-reveal-title")).to_be_focused()
    return page.get_by_test_id("calfeed-url").input_value()


def _row(page: Page, name: str):
    return page.get_by_test_id("calfeed-row").filter(has=page.get_by_role("heading", name=name, exact=True))


def test_create_copy_fetch_and_reload(auth_context: BrowserContext, user_api: httpx.Client) -> None:
    auth_context.grant_permissions(["clipboard-read", "clipboard-write"])
    page = auth_context.new_page()
    tracker = ConsoleErrorTracker().attach(page)
    url = _create(page, "Work phone")
    token = TOKEN_RE.search(url).group(1)  # type: ignore[union-attr]
    # The POST's history entry was replaced: the address bar shows the plain page.
    assert page.url.endswith(PAGE)

    page.get_by_test_id("calfeed-copy").click()
    expect(page.locator("[data-sp-calfeed-copy-status]")).to_have_text("Address copied.")
    copied = page.evaluate("navigator.clipboard.readText()")
    assert copied == url

    fetched = httpx.get(copied, timeout=10)
    assert fetched.status_code == 200
    assert fetched.headers["content-type"].startswith("text/calendar")
    calendar = Calendar.from_ical(fetched.content)
    assert calendar.name == "VCALENDAR"
    assert str(calendar.get("prodid")).startswith("-//Specivo//")

    # Leaving and coming back never shows the address again (back/forward cache included).
    page.goto("/my/profile/")
    page.go_back()
    expect(page.get_by_test_id("calfeed-row").first).to_be_visible()
    expect(page.get_by_test_id("calfeed-url")).to_have_count(0)

    page.reload()
    expect(page.get_by_test_id("calfeed-reveal")).to_have_count(0)
    expect(_row(page, "Work phone").get_by_test_id("calfeed-prefix")).to_contain_text(token[:8])
    assert token not in page.content()
    tracker.assert_no_errors()
    page.close()


def test_revoke_asks_first_then_the_address_answers_404(auth_page: Page, user_api: httpx.Client) -> None:
    url = _create(auth_page, "Revoke me")
    auth_page.goto(PAGE)
    row = _row(auth_page, "Revoke me")

    auth_page.once("dialog", lambda dialog: dialog.dismiss())
    row.get_by_test_id("calfeed-revoke").click()
    expect(row).to_have_count(1)
    assert httpx.get(url, timeout=10).status_code == 200

    messages: list[str] = []

    def accept(dialog) -> None:
        messages.append(dialog.message)
        dialog.accept()

    auth_page.once("dialog", accept)
    row.get_by_test_id("calfeed-revoke").click()
    expect(auth_page.get_by_test_id("calfeed-notice")).to_contain_text("Feed revoked.")
    expect(_row(auth_page, "Revoke me")).to_have_count(0)
    assert messages and "Revoke me" in messages[0]
    assert httpx.get(url, timeout=10).status_code == 404


def test_rotate_shows_a_new_address_and_the_old_one_answers_404(auth_page: Page, user_api: httpx.Client) -> None:
    old = _create(auth_page, "Rotate me")
    auth_page.goto(PAGE)
    auth_page.once("dialog", lambda dialog: dialog.accept())
    _row(auth_page, "Rotate me").get_by_test_id("calfeed-rotate").click()
    expect(auth_page.get_by_test_id("calfeed-reveal")).to_contain_text("New address for “Rotate me”")
    new = auth_page.get_by_test_id("calfeed-url").input_value()
    assert new != old
    assert auth_page.url.endswith(PAGE)
    assert httpx.get(old, timeout=10).status_code == 404
    fetched = httpx.get(new, timeout=10)
    assert fetched.status_code == 200
    Calendar.from_ical(fetched.content)


def test_project_field_shows_only_for_a_project_feed(auth_page: Page, user_api: httpx.Client) -> None:
    auth_page.goto(PAGE)
    project = auth_page.get_by_test_id("calfeed-project")
    requests = auth_page.get_by_role("checkbox", name="Requests", exact=True)
    expect(project).to_be_hidden()
    expect(requests).to_be_checked()
    auth_page.get_by_test_id("calfeed-scope-project").check()
    expect(project).to_be_visible()
    expect(requests).not_to_be_checked()
    requests.check()
    expect(requests).to_be_checked()


def test_a_form_error_moves_focus_to_the_field(auth_page: Page, user_api: httpx.Client) -> None:
    auth_page.goto(PAGE)
    auth_page.get_by_test_id("calfeed-create").click()
    name = auth_page.get_by_label("Name", exact=True)
    expect(name).to_have_attribute("aria-invalid", "true")
    expect(name).to_be_focused()
    assert auth_page.url.endswith(PAGE)
    assert auth_page.title().startswith("Error: ")
