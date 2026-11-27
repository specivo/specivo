"""E2E: long list metadata values wrap, show ten at a time and keep the panel at its width.

Any array field, from any schema, gets the same treatment; the test uses a
``commits`` field with 35 SHAs and a short ``labels`` field that needs no button.
"""

from __future__ import annotations

import hashlib
import os

import httpx
import pytest
from playwright.sync_api import Locator, Page, expect

from specivo.testing.e2e_base import create_issue, create_project, unique_key, wait_for_alpine

pytestmark = [pytest.mark.e2e]

SHOTS_DIR = os.environ.get("METADATA_SHOTS_DIR")

COMMITS = [hashlib.sha1(f"commit-{n}".encode()).hexdigest() for n in range(35)]
LABELS = ["backend", "frontend", "docs", "ci"]


def _issue_with_long_list(api: httpx.Client) -> dict:
    project = create_project(api, prefix="MDL")
    schema = {
        "type": "object",
        "properties": {
            "commits": {"type": "array", "items": {"type": "string"}},
            "labels": {"type": "array", "items": {"type": "string"}},
        },
    }
    resp = api.post(
        f"/api/v1/admin/projects/{project['key']}/metadata-schemas/",
        json={"name": f"Lists {unique_key()}", "schema_definition": schema},
    )
    assert resp.status_code == 201, resp.text
    return create_issue(
        api,
        project["key"],
        f"Many commits {unique_key()}",
        metadata={"commits": COMMITS, "labels": LABELS},
    )


def _assert_no_overflow(page: Page, panel: Locator) -> None:
    """Neither the panel nor the page scrolls sideways, and the panel stays inside the viewport."""
    assert panel.evaluate("el => el.scrollWidth <= el.clientWidth + 1"), "metadata panel overflows"
    assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1"), (
        "page scrolls horizontally"
    )
    box = panel.bounding_box()
    viewport = page.viewport_size
    assert box is not None and viewport is not None
    assert box["x"] >= 0 and box["x"] + box["width"] <= viewport["width"] + 1


def _field(panel: Locator, key: str) -> Locator:
    return panel.locator(".sp-meta-field").filter(has=panel.page.locator(f"#sp-meta-tags-{key}"))


def _open(page: Page, issue_key: str, width: int, height: int) -> Locator:
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"/issue/{issue_key}/")
    page.wait_for_load_state("networkidle")
    wait_for_alpine(page)
    panel = page.locator(".sp-metadata-panel")
    expect(panel).to_be_visible()
    return panel


@pytest.mark.parametrize(("width", "height"), [(1440, 900), (390, 844)], ids=["desktop", "mobile"])
def test_long_list_shows_ten_and_toggles(admin_page: Page, api_client: httpx.Client, width: int, height: int) -> None:
    issue = _issue_with_long_list(api_client)
    page = admin_page
    panel = _open(page, issue["key"], width, height)

    # Collapsed summary: the first three commits and "+32 more", within the panel's width.
    commits_chip = panel.locator(".sp-ms-chip").filter(has_text="Commits:")
    expect(commits_chip.locator(".sp-ms-val")).to_have_count(3)
    more = commits_chip.locator(".sp-ms-more")
    expect(more).to_have_text("+32 more")
    expect(commits_chip.locator(".sp-ms-val").first).to_have_attribute("title", COMMITS[0])
    # Four labels: all of them, as "+1 more" would hide just one.
    labels_chip = panel.locator(".sp-ms-chip").filter(has_text="Labels:")
    expect(labels_chip.locator(".sp-ms-val")).to_have_count(len(LABELS))
    expect(labels_chip.locator(".sp-ms-more")).to_have_count(0)
    _assert_no_overflow(page, panel)
    if SHOTS_DIR:
        panel.screenshot(path=os.path.join(SHOTS_DIR, f"shot-metadata-{width}-summary.png"))

    # Expanded: ten commits and "Show all (35)".
    panel.locator(".sp-metadata-toggle").click()
    commits = _field(panel, "commits")
    tags = commits.locator(".sp-meta-tag")
    expect(tags).to_have_count(10)
    button = commits.locator(".sp-meta-tags-more")
    expect(button).to_have_text("Show all (35)")
    expect(button).to_have_attribute("aria-expanded", "false")
    _assert_no_overflow(page, panel)
    if SHOTS_DIR:
        # Let the expand transition finish before the picture.
        page.wait_for_function("() => document.getAnimations().length === 0")
        panel.screenshot(path=os.path.join(SHOTS_DIR, f"shot-metadata-{width}-expanded.png"))

    expect(button).to_be_visible()
    button.focus()
    page.keyboard.press("Enter")
    expect(tags).to_have_count(35)
    expect(button).to_have_text("Show less")
    expect(button).to_have_attribute("aria-expanded", "true")
    expect(tags.last).to_contain_text(COMMITS[-1])
    _assert_no_overflow(page, panel)

    button.click()
    expect(tags).to_have_count(10)
    expect(button).to_have_text("Show all (35)")

    # A list of ten or fewer values has no button.
    labels = _field(panel, "labels")
    expect(labels.locator(".sp-meta-tag")).to_have_count(len(LABELS))
    expect(labels.locator(".sp-meta-tags-more")).to_have_count(0)


def test_summary_more_opens_the_whole_list(admin_page: Page, api_client: httpx.Client) -> None:
    issue = _issue_with_long_list(api_client)
    panel = _open(admin_page, issue["key"], 1440, 900)

    panel.locator(".sp-ms-chip").filter(has_text="Commits:").locator(".sp-ms-more").click()
    commits = _field(panel, "commits")
    expect(commits.locator(".sp-meta-tag")).to_have_count(35)
    expect(commits.locator(".sp-meta-tags-more")).to_have_text("Show less")


def test_editing_a_long_list_keeps_every_value(admin_page: Page, api_client: httpx.Client) -> None:
    issue = _issue_with_long_list(api_client)
    page = admin_page
    panel = _open(page, issue["key"], 1440, 900)
    panel.locator(".sp-metadata-toggle").click()
    commits = _field(panel, "commits")
    tags = commits.locator(".sp-meta-tag")
    expect(tags).to_have_count(10)

    # Backspace on a cut list shows the whole list instead of removing a hidden value.
    field_input = commits.locator(".sp-meta-tags input")
    field_input.click()
    page.keyboard.press("Backspace")
    expect(tags).to_have_count(35)

    # Remove the first commit, add a new one, save.
    tags.first.locator(".sp-meta-tag-remove").click()
    expect(tags).to_have_count(34)
    new_sha = hashlib.sha1(b"commit-new").hexdigest()
    field_input.fill(new_sha)
    field_input.press("Enter")
    expect(tags).to_have_count(35)
    expect(tags.last).to_contain_text(new_sha)

    with page.expect_response(lambda r: r.request.method == "PATCH" and f"/issues/{issue['key']}/" in r.url) as info:
        panel.locator(".sp-metadata-save .sp-btn-primary").click()
    assert info.value.ok, info.value.text()

    saved = api_client.get(f"/api/v1/issues/{issue['key']}/").json()["metadata"]
    assert saved["commits"] == [*COMMITS[1:], new_sha]
    assert saved["labels"] == LABELS
