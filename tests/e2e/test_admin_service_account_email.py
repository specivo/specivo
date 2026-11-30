"""E2E: an administrator changes a service account's email from its admin page.

The form sits on the account page of an agent as it does for a person, fits a
phone screen (390 px) without horizontal scrolling, and after submitting the
page shows the new address and the success message.
"""

from __future__ import annotations

import re

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import unique_key
from tests.e2e.e2e_helpers import ConsoleErrorTracker

pytestmark = [pytest.mark.e2e]


@pytest.fixture
def agent(api_client: httpx.Client) -> dict:
    login = f"emsa-e2e-{unique_key().lower()}"
    resp = api_client.post(
        "/api/v1/admin/users/",
        json={"login": login, "email": f"{login}@example.com", "display_name": "Heron bot", "is_service_account": True},
    )
    assert resp.status_code == 201, resp.text
    return {"id": resp.json()["id"], "login": login}


def _no_horizontal_overflow(page: Page) -> bool:
    return bool(page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth + 2"))


@pytest.mark.parametrize("width", [1440, 390])
def test_change_a_service_account_email(admin_page: Page, agent: dict, width: int) -> None:
    page = admin_page
    page.set_viewport_size({"width": width, "height": 900})
    console = ConsoleErrorTracker().attach(page)
    page.goto(f"/admin/users/{agent['id']}/")

    form = page.locator("form.sp-admin-email-form")
    field = form.get_by_label("Change email address")
    button = form.get_by_role("button", name="Change email")
    expect(field).to_be_visible()
    expect(button).to_be_visible()
    expect(page.get_by_text("A service account has no inbox to confirm from")).to_be_visible()
    assert _no_horizontal_overflow(page)
    # The field and its button stay inside the viewport, also when they wrap at phone width.
    for box in (field.bounding_box(), button.bounding_box()):
        assert box is not None
        assert box["x"] >= 0
        assert box["x"] + box["width"] <= width + 1

    new_email = f"{agent['login']}-{width}@example.com"
    field.fill(new_email)
    with page.expect_navigation():
        button.click()

    expect(page).to_have_url(re.compile(rf"/admin/users/{agent['id']}/\?account=email_changed$"))
    expect(page.locator(".flash-success")).to_contain_text("Email address changed.")
    expect(page.get_by_text(new_email, exact=True)).to_be_visible()
    assert _no_horizontal_overflow(page)
    console.assert_no_errors()
