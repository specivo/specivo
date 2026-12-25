"""The project dialogs used from the keyboard alone: open, Tab cycle, Escape, focus return, colour."""

from __future__ import annotations

import httpx
import pytest
from playwright.sync_api import Locator, Page, expect

from specivo.core.constants import DEFAULT_PROJECT_COLORS
from specivo.testing.e2e_base import create_project, unique_key, wait_for_alpine

pytestmark = [pytest.mark.e2e]


def _open_with_keyboard(page: Page, opener: Locator, dialog_name: str, first_field: str) -> Locator:
    """Open the dialog with Enter on its opener; it is open once its first field has the focus."""
    opener.focus()
    page.keyboard.press("Enter")
    dialog = page.get_by_role("dialog", name=dialog_name)
    expect(dialog).to_be_visible()
    expect(dialog).to_have_attribute("aria-modal", "true")
    expect(dialog.get_by_label(first_field, exact=True)).to_be_focused()
    return dialog


def _assert_tab_stays_inside(page: Page, dialog: Locator, last_stop: Locator) -> None:
    """Tab from the last control goes to the close button, Shift+Tab goes back."""
    close = dialog.get_by_role("button", name="Close")
    last_stop.focus()
    page.keyboard.press("Tab")
    expect(close).to_be_focused()
    page.keyboard.press("Shift+Tab")
    expect(last_stop).to_be_focused()


def _assert_escape_returns_focus(page: Page, dialog: Locator, opener: Locator) -> None:
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(opener).to_be_focused()


def test_new_project_dialog_works_from_the_keyboard(admin_page: Page) -> None:
    admin_page.goto("/projects/")
    wait_for_alpine(admin_page)
    opener = admin_page.locator(".page-header-actions").get_by_role("button", name="New Project")
    dialog = _open_with_keyboard(admin_page, opener, "New Project", "Project name")

    expect(dialog.get_by_label("Project key")).to_have_accessible_description("2-128 uppercase letters/digits")
    expect(dialog.get_by_role("group", name="Modules")).to_have_accessible_description(
        "You can change this later in project settings."
    )
    expect(dialog.get_by_role("group", name="Color").get_by_role("radio", name="Gold")).to_be_checked()
    close = dialog.get_by_role("button", name="Close")
    expect(close).to_have_attribute("type", "button")
    box = close.bounding_box()
    assert box is not None and box["width"] >= 24 and box["height"] >= 24

    _assert_tab_stays_inside(admin_page, dialog, dialog.get_by_role("button", name="Create Project"))
    _assert_escape_returns_focus(admin_page, dialog, opener)


def test_new_project_colour_is_chosen_with_the_arrow_keys(admin_page: Page, api_client: httpx.Client) -> None:
    key = unique_key("PDK")
    admin_page.goto("/projects/")
    wait_for_alpine(admin_page)
    opener = admin_page.locator(".page-header-actions").get_by_role("button", name="New Project")
    dialog = _open_with_keyboard(admin_page, opener, "New Project", "Project name")
    admin_page.keyboard.type(f"Keyboard {key}")
    dialog.get_by_label("Identifier").fill(key.lower())
    dialog.get_by_label("Project key").fill(key)

    colours = dialog.get_by_role("group", name="Color").get_by_role("radio")
    expect(colours).to_have_count(len(DEFAULT_PROJECT_COLORS))
    first = colours.nth(0)
    expect(first).to_be_checked()
    first.focus()
    admin_page.keyboard.press("ArrowRight")
    violet = dialog.get_by_role("radio", name="Violet")
    expect(violet).to_be_checked()
    expect(violet).to_be_focused()

    dialog.get_by_role("button", name="Create Project").click()
    admin_page.wait_for_url(f"**/projects/{key}/")
    project = api_client.get(f"/api/v1/projects/{key}/").json()
    assert project["color"].lower() == DEFAULT_PROJECT_COLORS[1].lower()


def test_new_subproject_dialog_works_from_the_keyboard(admin_page: Page, api_client: httpx.Client) -> None:
    parent = create_project(api_client, prefix="PDS")
    admin_page.goto(f"/projects/{parent['key']}/")
    wait_for_alpine(admin_page)
    opener = admin_page.get_by_role("button", name="New Subproject")
    dialog = _open_with_keyboard(admin_page, opener, "New Subproject", "Name")

    expect(dialog.get_by_label("Key", exact=True)).to_be_visible()
    _assert_tab_stays_inside(admin_page, dialog, dialog.get_by_role("button", name="Create Subproject"))
    _assert_escape_returns_focus(admin_page, dialog, opener)


def test_admin_project_dialog_returns_focus_to_its_edit_button(admin_page: Page, api_client: httpx.Client) -> None:
    project = create_project(api_client, prefix="PDA")
    admin_page.goto("/admin/projects/")
    wait_for_alpine(admin_page)
    opener = admin_page.locator("tr", has_text=project["key"]).get_by_role("button", name="Edit")
    dialog = _open_with_keyboard(admin_page, opener, "Edit Project", "Project name")

    expect(dialog.get_by_label("Project key")).to_be_disabled()
    colours = dialog.get_by_role("group", name="Color").get_by_role("radio")
    expect(colours.first).to_be_visible()
    _assert_tab_stays_inside(admin_page, dialog, dialog.get_by_role("button", name="Save"))
    _assert_escape_returns_focus(admin_page, dialog, opener)


def test_admin_create_dialog_names_its_modules_and_keeps_escape_after_a_click(admin_page: Page) -> None:
    admin_page.goto("/admin/projects/")
    wait_for_alpine(admin_page)
    opener = admin_page.locator(".page-header").get_by_role("button", name="New Project")
    dialog = _open_with_keyboard(admin_page, opener, "New Project", "Project name")

    expect(dialog.get_by_role("group", name="Modules")).to_have_accessible_description(
        "You can change this later in project settings."
    )
    expect(dialog.get_by_label("Project key")).to_have_accessible_description("2-128 uppercase letters/digits")
    # A click on the heading drops the focus to the page; Escape still closes the dialog.
    dialog.get_by_role("heading", name="New Project").click()
    _assert_escape_returns_focus(admin_page, dialog, opener)


def test_focus_outside_the_open_dialog_is_brought_back(admin_page: Page) -> None:
    admin_page.goto("/projects/")
    wait_for_alpine(admin_page)
    opener = admin_page.locator(".page-header-actions").get_by_role("button", name="New Project")
    dialog = _open_with_keyboard(admin_page, opener, "New Project", "Project name")

    opener.focus()
    expect(dialog.get_by_label("Project name")).to_be_focused()
