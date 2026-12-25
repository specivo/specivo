"""Dialogs stay usable on a short laptop screen: the body scrolls, the footer stays in view.

A 13" laptop leaves about 640 CSS px of height. The project dialogs wrap their body and footer
in a ``<form>``; the dialog must still give the scrolling to the body so the submit button is
on screen and can be clicked with the mouse, not only reached with Tab.

The click goes to the button's on-screen coordinates (``page.mouse``), so Playwright cannot
scroll a clipped container into view behind the test's back.
"""

from __future__ import annotations

from collections.abc import Generator

import httpx
import pytest
from playwright.sync_api import Browser, Locator, Page, expect

from specivo.testing.e2e_base import create_project, unique_key, wait_for_alpine

pytestmark = [pytest.mark.e2e]

SHORT_VIEWPORT = {"width": 1280, "height": 640}


@pytest.fixture
def short_page(browser: Browser, e2e_server: str, _admin_auth) -> Generator[Page]:
    """Admin page on a short laptop viewport."""
    _, cookies = _admin_auth
    context = browser.new_context(base_url=e2e_server, viewport=SHORT_VIEWPORT)
    context.add_cookies(cookies)
    page = context.new_page()
    yield page
    page.close()
    context.close()


def _visible_modal(page: Page) -> Locator:
    modal = page.locator(".sp-modal:visible", has=page.locator("form"))
    expect(modal).to_have_count(1)
    # The dialog moves the focus to its first field once it is laid out, which scrolls that field
    # into view; wait for it so a scroll the test makes afterwards stays put.
    expect(modal.locator(":focus")).to_have_count(1)
    return modal


def _assert_on_screen_and_click(page: Page, modal: Locator, button: Locator) -> None:
    """The button sits inside the dialog and the viewport, is not covered, and takes a mouse click."""
    expect(button).to_be_visible()
    box = button.bounding_box()
    modal_box = modal.bounding_box()
    assert box is not None and modal_box is not None
    height = SHORT_VIEWPORT["height"]
    assert modal_box["y"] >= 0 and modal_box["y"] + modal_box["height"] <= height, modal_box
    assert box["y"] >= modal_box["y"], (box, modal_box)
    assert box["y"] + box["height"] <= modal_box["y"] + modal_box["height"], (box, modal_box)

    x = box["x"] + box["width"] / 2
    y = box["y"] + box["height"] / 2
    hit = page.evaluate(
        "([x, y, el]) => { const top = document.elementFromPoint(x, y); return !!top && el.contains(top); }",
        [x, y, button.element_handle()],
    )
    assert hit, "another element covers the submit button"
    page.mouse.click(x, y)


def _assert_body_scrolls(modal: Locator) -> None:
    """The body is the scroll container and holds more than fits: scrolling it reaches the end."""
    body = modal.locator(".sp-modal-body")
    overflow = body.evaluate("el => getComputedStyle(el).overflowY")
    assert overflow in ("auto", "scroll"), overflow
    reached_end = body.evaluate(
        "el => { el.scrollTop = el.scrollHeight; return el.scrollTop + el.clientHeight >= el.scrollHeight - 1; }"
    )
    assert reached_end


def test_new_project_dialog_scrolls_and_saves_on_a_short_screen(short_page: Page, api_client: httpx.Client) -> None:
    key = unique_key("SVP")
    short_page.goto("/projects/")
    wait_for_alpine(short_page)
    short_page.get_by_role("button", name="New Project").click()
    modal = _visible_modal(short_page)
    body = modal.locator(".sp-modal-body")
    # The form is taller than the screen: the body must scroll, not the page clip it.
    assert body.evaluate("el => el.scrollHeight > el.clientHeight")
    _assert_body_scrolls(modal)

    modal.locator("input[x-model=name]").fill(f"Short {key}")
    modal.locator("input[x-model=identifier]").fill(key.lower())
    modal.locator("input[x-model=key]").fill(key)
    _assert_on_screen_and_click(short_page, modal, modal.get_by_role("button", name="Create Project"))

    short_page.wait_for_url(f"**/projects/{key}/")
    assert api_client.get(f"/api/v1/projects/{key}/").status_code == 200


def test_admin_project_dialog_saves_on_a_short_screen(short_page: Page, api_client: httpx.Client) -> None:
    key = unique_key("SVA")
    short_page.goto("/admin/projects/")
    wait_for_alpine(short_page)
    short_page.get_by_role("button", name="New Project").click()
    modal = _visible_modal(short_page)
    _assert_body_scrolls(modal)

    modal.locator("input[x-model='form.name']").fill(f"Short admin {key}")
    modal.locator("input[x-model='form.identifier']").fill(key.lower())
    modal.locator("input[x-model='form.key']").fill(key)
    _assert_on_screen_and_click(short_page, modal, modal.locator("button[type=submit]"))

    expect(short_page.locator("tr", has_text=f"Short admin {key}")).to_be_visible()
    assert api_client.get(f"/api/v1/projects/{key}/").status_code == 200


def test_new_subproject_dialog_saves_on_a_short_screen(short_page: Page, api_client: httpx.Client) -> None:
    parent = create_project(api_client, prefix="SVS")
    key = unique_key("SVC")
    short_page.goto(f"/projects/{parent['key']}/")
    wait_for_alpine(short_page)
    short_page.get_by_role("button", name="New Subproject").click()
    modal = _visible_modal(short_page)
    _assert_body_scrolls(modal)

    modal.locator("input[x-model=name]").fill(f"Short sub {key}")
    modal.locator("input[x-model=identifier]").fill(key.lower())
    modal.locator("input[x-model=key]").fill(key)
    _assert_on_screen_and_click(short_page, modal, modal.get_by_role("button", name="Create Subproject"))

    short_page.wait_for_url(f"**/projects/{key}/")
    assert api_client.get(f"/api/v1/projects/{key}/").status_code == 200


def test_new_project_error_shows_at_the_top_of_the_scrolled_body(short_page: Page, api_client: httpx.Client) -> None:
    taken = create_project(api_client, prefix="SVE")
    short_page.goto("/projects/")
    wait_for_alpine(short_page)
    short_page.get_by_role("button", name="New Project").click()
    modal = _visible_modal(short_page)
    modal.locator("input[x-model=name]").fill("Duplicate key")
    modal.locator("input[x-model=identifier]").fill(unique_key("SVE").lower())
    modal.locator("input[x-model=key]").fill(taken["key"])
    _assert_body_scrolls(modal)  # leaves the body scrolled to the end
    _assert_on_screen_and_click(short_page, modal, modal.get_by_role("button", name="Create Project"))

    error = modal.get_by_role("alert")
    expect(error).to_be_visible()
    expect(error).not_to_have_text("")
    body_box = modal.locator(".sp-modal-body").bounding_box()
    error_box = error.bounding_box()
    assert body_box is not None and error_box is not None
    assert body_box["y"] <= error_box["y"] < body_box["y"] + body_box["height"], (error_box, body_box)


def test_very_short_screen_scrolls_the_whole_dialog(browser: Browser, e2e_server: str, _admin_auth) -> None:
    """Below 480px nothing is pinned: the dialog scrolls as one and Save comes into view."""
    _, cookies = _admin_auth
    context = browser.new_context(base_url=e2e_server, viewport={"width": 1280, "height": 420})
    context.add_cookies(cookies)
    page = context.new_page()
    try:
        page.goto("/projects/")
        wait_for_alpine(page)
        page.get_by_role("button", name="New Project").click()
        modal = _visible_modal(page)
        assert modal.evaluate("el => el.scrollHeight > el.clientHeight")
        modal.evaluate("el => { el.scrollTop = el.scrollHeight; }")
        button = modal.get_by_role("button", name="Create Project")
        box = button.bounding_box()
        assert box is not None and box["y"] + box["height"] <= 420, box
        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        assert page.evaluate(
            "([x, y, el]) => el.contains(document.elementFromPoint(x, y))", [x, y, button.element_handle()]
        )
    finally:
        page.close()
        context.close()
