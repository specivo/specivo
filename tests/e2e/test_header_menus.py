"""The header's menus open below their toggle, aligned to its end edge, inside the viewport.

Bootstrap's dropdown script takes the placement from ``--bs-position`` on the menu, which the header
stylesheet sets in place of Bootstrap's ``dropdown-menu-end``. Popper would also flip a start-aligned
menu that overflows the right edge, so this checks the outcome, not which of the two produced it.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

pytestmark = [pytest.mark.e2e]


MENUS = {
    "user": (".header-user", ".user-dropdown"),
    "bell": (".sp-notif-bell-btn", "#sp-notif-popup"),
}


@pytest.mark.parametrize("menu_name", list(MENUS))
@pytest.mark.parametrize("width", [1440, 390], ids=["desktop", "phone"])
def test_a_header_menu_opens_from_the_end_edge_of_its_toggle(auth_page: Page, width: int, menu_name: str) -> None:
    page = auth_page
    page.set_viewport_size({"width": width, "height": 844})
    page.goto("/")
    toggle_selector, menu_selector = MENUS[menu_name]
    toggle = page.locator(toggle_selector)
    toggle.click()
    menu = page.locator(menu_selector)
    expect(menu).to_be_visible()

    toggle_box = toggle.bounding_box()
    menu_box = menu.bounding_box()
    assert toggle_box and menu_box
    toggle_end = toggle_box["x"] + toggle_box["width"]
    menu_end = menu_box["x"] + menu_box["width"]
    # On a phone the wide bell popup may be pushed right to stay on screen; it then starts at the edge.
    aligned = abs(menu_end - toggle_end) <= 2
    kept_on_screen = menu_box["x"] <= 16
    assert aligned or kept_on_screen, (menu_box, toggle_box)
    assert menu_box["y"] >= toggle_box["y"] + toggle_box["height"] - 1, (menu_box, toggle_box)
    assert menu_box["x"] >= 0 and menu_end <= width, menu_box
