"""E2E: images from other sites are blocked by default and load once an administrator allows their site.

The browser's requests to the two image hosts are answered by the test
(``page.route``), so nothing leaves the machine and the test can tell which
host the page made the browser contact. An allowed image that really draws
shows that the CSP header let it through.
"""

from __future__ import annotations

import base64

import httpx
import pytest
from playwright.sync_api import Page, Route, expect

from specivo.testing.e2e_base import create_issue, create_project

pytestmark = [pytest.mark.e2e]

ALLOWED = "https://images.example.com/shots/login.png"
OTHER = "https://other.example.net/pixel.png"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=")
API_URL = "/api/v1/admin/settings/external-images/"


def _answer_image_hosts(page: Page) -> list[str]:
    requested: list[str] = []

    def answer(route: Route) -> None:
        requested.append(route.request.url)
        route.fulfill(status=200, content_type="image/png", body=PNG)

    page.route("https://images.example.com/**", answer)
    page.route("https://other.example.net/**", answer)
    return requested


def test_external_images_are_blocked_until_their_site_is_allowed(admin_page: Page, api_client: httpx.Client) -> None:
    project = create_project(api_client, prefix="EXI")
    issue = create_issue(
        api_client,
        project["key"],
        "Login page screenshot",
        description=f"![Login screen]({ALLOWED})\n\n![Tracking pixel]({OTHER})",
    )
    issue_url = f"/issue/{issue['key']}/"
    requested = _answer_image_hosts(admin_page)
    try:
        admin_page.goto(issue_url)
        blocked = admin_page.get_by_test_id("external-image-blocked")
        expect(blocked).to_have_count(2)
        first = blocked.first
        expect(first).to_contain_text("Login screen")
        expect(first).to_contain_text("External image from images.example.com, blocked by your administrator")
        expect(first).to_have_attribute("href", ALLOWED)
        expect(first).to_have_attribute("target", "_blank")
        expect(admin_page.locator(f'img[src="{ALLOWED}"]')).to_have_count(0)
        assert requested == []

        admin_page.goto("/admin/settings/")
        card = admin_page.get_by_test_id("external-images-card")
        expect(card.get_by_test_id("external-images-state")).to_have_text("Images from other sites are blocked.")
        card.get_by_test_id("external-images-change").click()
        admin_page.get_by_test_id("external-images-mode-allowlist").check()
        admin_page.get_by_test_id("external-images-sites").fill("https://images.example.com")
        admin_page.get_by_test_id("external-images-save").click()
        expect(admin_page.get_by_test_id("external-images-state")).to_contain_text("Images load from 1 site")

        admin_page.goto(issue_url)
        image = admin_page.locator(f'img[src="{ALLOWED}"]')
        expect(image).to_be_visible()
        admin_page.wait_for_function("img => img.complete && img.naturalWidth === 1", arg=image.element_handle())
        expect(admin_page.get_by_test_id("external-image-blocked")).to_have_count(1)
        assert requested and all(url.startswith("https://images.example.com/") for url in requested)
    finally:
        api_client.put(API_URL, json={"mode": "blocked", "sites": []})


def test_refused_sites_are_explained_on_the_form(admin_page: Page, api_client: httpx.Client) -> None:
    try:
        admin_page.goto("/admin/settings/external-images/")
        admin_page.get_by_test_id("external-images-mode-allowlist").check()
        admin_page.get_by_test_id("external-images-sites").fill("*\nhttps://*.com")
        admin_page.get_by_test_id("external-images-save").click()
        errors = admin_page.get_by_test_id("external-images-errors")
        expect(errors.locator("li")).to_have_count(2)
        expect(admin_page.get_by_test_id("external-images-sites")).to_have_attribute("aria-invalid", "true")
        assert api_client.get(API_URL).json() == {"mode": "blocked", "sites": []}
    finally:
        api_client.put(API_URL, json={"mode": "blocked", "sites": []})
