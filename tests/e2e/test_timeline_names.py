"""E2E: names on the timeline chart are text, never markup or ECharts rich-text styles.

A version, a sprint, an assignee's display name and a parent issue's title
each hold HTML markup and ECharts rich-text syntax (``{primary|…}``). The chart
draws them in the version line's and the sprint band's labels and their
tooltips, and in the group headings when grouping by assignee or by parent.
Every one must show literally: the braces kept (ECharts would drop them and
style the text if the label had ``rich`` styles), no element made of the
markup, in the SVG or in the DOM tooltip.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from playwright.sync_api import Locator, Page, expect

from specivo.testing.e2e_base import E2E_PASSWORD, create_issue, create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker
from tests.e2e.pages.calendar_page import join_as_developer
from tests.e2e.pages.timeline_page import TimelinePage

pytestmark = [pytest.mark.e2e]

# Short, so the labels (truncated at 120-260 px) keep the whole rich-text token and the markup's start.
VERSION = "{primary|v}<b>V1</b>"
SPRINT = "{primary|s}<i>S1</i>"
PERSON = "{primary|p}<b>Kai</b>"
PARENT = "{primary|r}<b>Roof</b>"
#: The markup elements the names would make if they were parsed.
MADE = "b, i, img, script"


def _day(offset: int) -> str:
    return (datetime.now(UTC).date() + timedelta(days=offset)).isoformat()


@pytest.fixture
def world(api_client: httpx.Client) -> dict:
    key = create_project(api_client, "TLM")["key"]
    login = f"kai_{uuid4().hex[:6]}"
    person = api_client.post(
        "/api/v1/admin/users/",
        json={
            "login": login,
            "email": f"{login}@example.com",
            "password": E2E_PASSWORD,
            "display_name": PERSON,
            "must_change_password": False,
        },
    )
    assert person.status_code == 201, person.text
    join_as_developer(api_client, key, person.json()["id"])
    version = api_client.post(f"/api/v1/projects/{key}/versions/", json={"name": VERSION, "effective_date": _day(6)})
    assert version.status_code == 201, version.text
    sprint = api_client.post(
        f"/api/v1/projects/{key}/sprints/", json={"name": SPRINT, "start_date": _day(-2), "end_date": _day(4)}
    )
    assert sprint.status_code in (200, 201), sprint.text
    parent = create_issue(api_client, key, PARENT)
    create_issue(
        api_client,
        key,
        "Order the tiles",
        start_date=_day(0),
        due_date=_day(3),
        parent_id=parent["id"],
        fixed_version_id=version.json()["id"],
    )
    # A root issue of its own: grouped by assignee, a sub-issue stays with its parent's lane.
    create_issue(
        api_client, key, "Sweep the yard", start_date=_day(1), due_date=_day(5), assigned_to_id=person.json()["id"]
    )
    data = api_client.get(f"/api/v1/projects/{key}/timeline/").json()
    names = {marker["name"] for marker in data["markers"]}
    assert {VERSION, SPRINT} <= names, data["markers"]
    return {"key": key}


def _token(name: str) -> str:
    """The rich-text token *name* starts with (``{primary|v}``)."""
    return name.split("}", 1)[0] + "}"


def _label(tl: TimelinePage, name: str) -> Locator:
    """The chart's SVG texts that hold *name*'s rich-text token literally."""
    return tl.canvas.locator("svg text", has_text=_token(name))


def _assert_literal(tl: TimelinePage, name: str) -> None:
    label = _label(tl, name)
    expect(label.first).to_be_visible()
    for text in label.all_text_contents():
        # The token and the markup's start are text (a label may be truncated after them; a row's label
        # puts its key first).
        assert _token(name) + "<" in text, text


def _on_the_plot(label: Locator) -> Locator:
    """Of the SVG texts *label*, the one furthest right: the plot's own label, not a group heading on the left."""
    boxes = [(box["x"], index) for index in range(label.count()) if (box := label.nth(index).bounding_box())]
    assert boxes, "no label drawn"
    return label.nth(max(boxes)[1])


def _hover_tip(page: Page, label: Locator, name: str) -> None:
    _on_the_plot(label).hover()
    tip = page.locator(".sp-tl-tip-meta", has_text=name)
    expect(tip).to_be_visible()
    expect(tip).to_have_text(name)
    expect(tip.locator(MADE)).to_have_count(0)


def test_version_and_sprint_names_are_text_in_labels_and_tooltips(admin_page: Page, world: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    tl = TimelinePage(admin_page)
    tl.open(world["key"])
    tl.wait_drawn()

    for name in (VERSION, SPRINT):
        _assert_literal(tl, name)
    _hover_tip(admin_page, _label(tl, VERSION), VERSION)
    admin_page.mouse.move(0, 0)
    _hover_tip(admin_page, _label(tl, SPRINT), SPRINT)
    assert tl.canvas.locator(f"svg :is({MADE})").count() == 0
    tracker.assert_no_errors()


@pytest.mark.parametrize(("group", "name"), [("assignee", PERSON), ("parent", PARENT)])
def test_group_headings_are_text(admin_page: Page, world: dict, group: str, name: str) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    tl = TimelinePage(admin_page)
    tl.open(world["key"], f"?group={group}")
    tl.wait_drawn()

    _assert_literal(tl, name)
    assert tl.canvas.locator(f"svg :is({MADE})").count() == 0
    # The table's group heading holds it as text as well.
    heading = tl.table.locator('th[scope="rowgroup"]', has_text=name)
    expect(heading).to_have_count(1)
    expect(heading.locator(MADE)).to_have_count(0)
    tracker.assert_no_errors()
