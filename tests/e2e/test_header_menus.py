"""The header's menus open below their toggle, aligned to its end edge, inside the viewport.

Bootstrap's dropdown script takes the placement from ``--bs-position`` on the menu. The header
stylesheet sets it, so the menus need no Bootstrap placement class.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

pytestmark = [pytest.mark.e2e]


@pytest.mark.parametrize("width", [1440, 390], ids=["desktop", "phone"])
def test_the_user_menu_opens_from_the_end_edge_of_its_toggle(auth_page: Page, width: int) -> None:
    page = auth_page
    page.set_viewport_size({"width": width, "height": 844})
    page.goto("/")
    toggle = page.locator(".header-user")
    toggle.click()
    menu = page.locator(".user-dropdown")
    expect(menu).to_be_visible()

    toggle_box = toggle.bounding_box()
    menu_box = menu.bounding_box()
    assert toggle_box and menu_box
    toggle_end = toggle_box["x"] + toggle_box["width"]
    menu_end = menu_box["x"] + menu_box["width"]
    assert abs(menu_end - toggle_end) <= 2, (menu_box, toggle_box)
    assert menu_box["y"] >= toggle_box["y"] + toggle_box["height"] - 1, (menu_box, toggle_box)
    assert menu_box["x"] >= 0 and menu_end <= width, menu_box
