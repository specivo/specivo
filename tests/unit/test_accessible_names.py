"""Controls in the shared chrome and on the issue page carry an accessible name and state.

Static checks on the templates (WCAG 1.3.1, 4.1.2): the header's icons are hidden from
assistive technology (their buttons are named), the header search field is named, the
font-size buttons are told apart by name and expose which one is pressed, the issue
sidebar's labels point at their controls, and filter tabs used as toggles say which is on.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

THEME = Path(__file__).resolve().parents[2] / "specivo" / "templates" / "themes" / "default"
HEADER = THEME / "components" / "header.html"
SIDEBAR = THEME / "pages" / "issues" / "_sidebar.html"
_TAG = r"<{name}\b[^>]*>"


def _tags(html: str, name: str) -> list[str]:
    return re.findall(_TAG.format(name=name), html, flags=re.S)


def test_header_icons_are_hidden_from_assistive_technology() -> None:
    svgs = _tags(HEADER.read_text(encoding="utf-8"), "svg")
    assert svgs
    bad = [svg[:80] for svg in svgs if 'aria-hidden="true"' not in svg or 'focusable="false"' not in svg]
    assert not bad, 'header SVGs need aria-hidden="true" focusable="false":\n' + "\n".join(bad)


def test_header_search_field_has_a_name() -> None:
    field = next(t for t in _tags(HEADER.read_text(encoding="utf-8"), "input") if 'id="global-search"' in t)
    assert "aria-label=" in field


def test_font_size_buttons_have_distinct_names_and_pressed_state() -> None:
    html = HEADER.read_text(encoding="utf-8")
    group = re.search(r'<div class="font-toggle"[^>]*>(.*?)</div>', html, flags=re.S)
    assert group and 'role="group"' in group.group(0) and "aria-label=" in group.group(0)
    buttons = _tags(group.group(1), "button")
    assert len(buttons) == 3
    names = [re.search(r'aria-label="([^"]+)"', b) for b in buttons]
    assert all(names) and len({n.group(1) for n in names if n}) == 3
    assert [re.search(r'aria-pressed="(\w+)"', b).group(1) for b in buttons] == ["true", "false", "false"]  # type: ignore[union-attr]


def test_issue_sidebar_labels_point_at_their_controls() -> None:
    html = SIDEBAR.read_text(encoding="utf-8")
    ids = set(re.findall(r'\bid="(issue-sidebar-[\w-]+)"', html)) | set(
        re.findall(r"input_id='(issue-sidebar-[\w-]+)'", html)
    )
    targets = set(re.findall(r'for="(issue-sidebar-[\w-]+)"', html))
    assert {"status", "assignee", "priority", "version", "sprint", "progress", "tags"} <= {
        t.removeprefix("issue-sidebar-") for t in targets
    }
    assert targets <= ids, f"labels without a control: {sorted(targets - ids)}"
    unnamed = [s[:80] for s in _tags(html, "select") if "id=" not in s and "aria-label" not in s]
    assert not unnamed, "sidebar selects without a label:\n" + "\n".join(unnamed)


@pytest.mark.parametrize("page", ["pages/projects/version_detail.html", "pages/projects/settings.html"])
def test_toggle_filter_tabs_expose_pressed_state(page: str) -> None:
    html = (THEME / page).read_text(encoding="utf-8")
    tabs = [t for t in _tags(html, "button") if 'class="filter-tab"' in t]
    assert tabs
    assert all(":aria-pressed=" in t and 'type="button"' in t for t in tabs)
    assert not re.search(r'<a\b[^>]*class="filter-tab"[^>]*href="#"', html), "a section switch is a button, not a link"
