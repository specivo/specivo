"""E2E: in copy mode an image from another site loads from Specivo, and shows a link until the copy exists.

No worker runs here, so the copy never arrives: the page must swap the image
for the "not copied" link, and the browser must never contact the other
site (``page.route`` would see it).
"""

from __future__ import annotations

import httpx
import pytest
from playwright.sync_api import Page, Route, expect

from specivo.testing.e2e_base import create_issue, create_project

pytestmark = [pytest.mark.e2e]

OTHER = "https://other.example.net/charts/q3.png"
API_URL = "/api/v1/admin/settings/external-images/"


def test_an_image_not_copied_yet_shows_a_link_and_never_contacts_the_site(
    admin_page: Page, api_client: httpx.Client
) -> None:
    project = create_project(api_client, prefix="EXC")
    issue = create_issue(api_client, project["key"], "Quarterly chart", description=f"![Q3 chart]({OTHER})")
    contacted: list[str] = []

    def record(route: Route) -> None:
        contacted.append(route.request.url)
        route.abort()

    admin_page.route("https://other.example.net/**", record)
    before = api_client.get(API_URL).json()
    try:
        admin_page.goto("/admin/settings/external-images/")
        admin_page.get_by_test_id("external-images-mode-copy").check()
        admin_page.get_by_test_id("external-images-save").click()
        expect(admin_page.get_by_test_id("external-images-state")).to_have_text(
            "Images from other sites are copied into Specivo."
        )

        admin_page.goto(f"/issue/{issue['key']}/")
        pending = admin_page.get_by_test_id("external-image-pending")
        expect(pending).to_have_count(1)
        expect(pending).to_contain_text("Q3 chart")
        expect(pending).to_contain_text("External image from other.example.net, not copied")
        expect(pending).to_have_attribute("href", OTHER)
        expect(pending).to_have_attribute("rel", "noopener noreferrer nofollow")
        expect(admin_page.locator("img[data-external-copy]")).to_have_count(0)
        assert contacted == []
    finally:
        api_client.put(API_URL, json=before)
