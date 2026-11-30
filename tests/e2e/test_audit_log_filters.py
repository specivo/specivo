"""E2E: the admin audit log filter bar.

Pick a user and a project through the searchable fields, narrow From to a time
with seconds, and see only the matching rows. The bar is measured at desktop and
phone width: one control height per row, buttons level with the inputs, chips as
tall as the inputs, and nothing wider than the screen. (ADR 0005 dropped pixel
baselines; these structural checks stand in for a screenshot comparison.)

The audit rows inserted here stay in the database like other E2E leftovers:
reset the test database (``make test-db-reset``) before integration runs.
"""

from __future__ import annotations

import asyncio
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import asyncpg
import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_project, unique_key
from tests.e2e.e2e_helpers import ConsoleErrorTracker

pytestmark = [pytest.mark.e2e]


def _db(sql: str, *args: object) -> object:
    url = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")

    async def _run() -> object:
        conn = await asyncpg.connect(url)
        try:
            return await conn.fetchval(sql, *args)
        finally:
            await conn.close()

    # pytest-playwright runs an event loop of its own; use a fresh one elsewhere.
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, _run()).result()


def _audit_row(event_type: str, at: datetime, user_id: int | None, project_id: int | None, mark: str) -> None:
    _db(
        "INSERT INTO security_audit_logs (event_type, user_id, project_id, details, created_at) "
        "VALUES ($1, $2, $3, $4::jsonb, $5) RETURNING id",
        event_type,
        user_id,
        project_id,
        json.dumps({"mark": mark}),
        at,
    )


# Every visible control and button of the filter form with its box; rows are
# grouped by the bottom edge (the bar aligns fields to the end).
_MEASURE = r"""
() => {
  const form = document.querySelector('[data-testid="audit-filters"]');
  const pick = 'input:not([type=hidden]), select, .sp-btn, .sp-filter-chip';
  const boxes = [];
  for (const el of form.querySelectorAll(pick)) {
    if (el.closest('.sp-ac-menu') || el.closest('.sp-filter-chip') && !el.matches('.sp-filter-chip')) continue;
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height) continue;
    boxes.push({ name: el.name || el.getAttribute('data-filter-chip') || el.innerText.trim(), top: r.top,
                 bottom: r.bottom, left: r.left, right: r.right, h: r.height });
  }
  const rows = [];
  for (const b of boxes) {
    let row = rows.find(x => Math.abs(x.bottom - b.bottom) < 2);
    if (!row) { row = { bottom: b.bottom, items: [] }; rows.push(row); }
    row.items.push(b);
  }
  const labels = [...form.querySelectorAll('.filter-label')].map(l => {
    const r = l.getBoundingClientRect();
    return { text: l.innerText.trim(), top: r.top };
  });
  const formBox = form.getBoundingClientRect();
  return { boxes, rows, labels, formRight: formBox.right, viewport: document.documentElement.clientWidth,
           scrollWidth: document.documentElement.scrollWidth };
}
"""


def _assert_aligned(page: Page) -> dict:
    result = page.evaluate(_MEASURE)
    heights = {round(b["h"]) for b in result["boxes"]}
    assert max(heights) - min(heights) <= 1, f"controls differ in height: {result['boxes']}"
    for row in result["rows"]:
        tops = [b["top"] for b in row["items"]]
        assert max(tops) - min(tops) <= 1, f"a row's controls do not line up: {row['items']}"
    # Labels of one row of fields sit at one height: label tops cluster tightly or are a row apart.
    tops = sorted(label["top"] for label in result["labels"])
    for a, b in zip(tops, tops[1:], strict=False):
        assert b - a <= 1 or b - a >= 30, f"labels do not line up: {result['labels']}"
    assert result["scrollWidth"] <= result["viewport"], "the page scrolls sideways"
    assert result["formRight"] <= result["viewport"], "the filter bar is wider than the screen"
    # The Filter button never sits in a row of its own.
    buttons = next(r for r in result["rows"] if any(b["name"] == "Filter" for b in r["items"]))
    assert any(b["name"] not in ("Filter", "Reset") for b in buttons["items"]), "orphaned button row"
    return result


@pytest.fixture
def audit_world(api_client: httpx.Client) -> dict:
    """A person, a project and four audit rows a few seconds apart, today in the admin's timezone."""
    project = create_project(api_client, prefix="AUF")
    suffix = unique_key().lower()
    login = f"auf-{suffix}"
    name = f"Heron Auditor {suffix}"
    resp = api_client.post(
        "/api/v1/admin/users/",
        json={"login": login, "email": f"{login}@example.com", "display_name": name, "password": "x" * 16},
    )
    assert resp.status_code == 201, resp.text
    user_id = resp.json()["id"]
    project_id = _db("SELECT id FROM projects WHERE key = $1", project["key"])
    zone = ZoneInfo(str(_db("SELECT coalesce(nullif(timezone, ''), 'UTC') FROM users WHERE login = 'e2e_admin'")))
    base = datetime.now(zone).replace(microsecond=0) - timedelta(minutes=10)
    _audit_row("attachment_uploaded", base, user_id, project_id, "m-first")
    _audit_row("attachment_uploaded", base + timedelta(seconds=2), user_id, project_id, "m-second")
    _audit_row("attachment_uploaded", base + timedelta(seconds=3), user_id, None, "m-no-project")
    _audit_row("attachment_uploaded", base + timedelta(seconds=4), None, project_id, "m-no-user")
    return {"project": project, "login": login, "name": name, "base": base}


def _pick(page: Page, field_id: str, text: str, option_text: str) -> None:
    field = page.locator(f"#{field_id}")
    field.click()
    field.press_sequentially(text, delay=30)
    option = page.locator(f"#{field.get_attribute('aria-controls')} [role='option']").filter(has_text=option_text)
    expect(option.first).to_be_visible()
    with page.expect_navigation():
        option.first.click()


def test_pick_user_and_project_and_a_from_time(admin_page: Page, audit_world: dict) -> None:
    page = admin_page
    page.set_viewport_size({"width": 1440, "height": 900})
    console = ConsoleErrorTracker().attach(page)
    base: datetime = audit_world["base"]
    key = audit_world["project"]["key"]

    page.goto(f"/admin/audit-log/?date_from={base.date().isoformat()}")
    _assert_aligned(page)

    _pick(page, "sp-audit-user", audit_world["login"], audit_world["name"])
    expect(page.locator('[data-filter-chip="login"]')).to_contain_text(audit_world["name"])
    assert f"login={audit_world['login']}" in page.url

    _pick(page, "sp-audit-project", key, key)
    expect(page.locator('[data-filter-chip="project"]')).to_contain_text(key)
    assert f"project={key}" in page.url
    table = page.locator(".sp-audit-table")
    expect(table).to_contain_text("m-first")
    expect(table).to_contain_text("m-second")
    expect(table).not_to_contain_text("m-no-project")
    expect(table).not_to_contain_text("m-no-user")
    # Chips are as tall as the inputs: the row does not jump.
    _assert_aligned(page)

    # From with seconds: one second after the first row.
    start = base + timedelta(seconds=1)
    page.get_by_test_id("audit-date-from").fill(start.date().isoformat())
    page.get_by_test_id("audit-time-from").fill(start.strftime("%H:%M:%S"))
    with page.expect_navigation():
        page.get_by_role("button", name="Filter").click()
    expect(table).to_contain_text("m-second")
    expect(table).not_to_contain_text("m-first")
    # Times carry seconds.
    expect(table.locator("time").first).to_have_text((base + timedelta(seconds=2)).strftime("%Y-%m-%d %H:%M:%S"))

    # Clearing the user chip keeps the project and the From bound.
    with page.expect_navigation():
        page.locator('[data-filter-chip="login"] .sp-filter-chip-clear').click()
    expect(page.locator('[data-filter-chip="project"]')).to_be_visible()
    expect(table).to_contain_text("m-no-user")
    expect(table).not_to_contain_text("m-first")
    console.assert_no_errors()


def test_event_type_suggestions_follow_the_category(admin_page: Page) -> None:
    page = admin_page
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto("/admin/audit-log/")
    page.locator("#sp-audit-category").select_option("sso")
    field = page.locator("#sp-audit-event")
    field.click()
    field.press_sequentially("login_fail", delay=30)
    options = page.locator("#sp-filter-event_type-list [role='option']")
    expect(options).to_have_count(1)
    expect(options.first).to_contain_text("sso_login_failure")
    with page.expect_navigation():
        field.press("Enter")
    assert "event_type=sso_login_failure" in page.url and "category=sso" in page.url
    expect(page.locator('[data-filter-chip="event_type"]')).to_contain_text("sso_login_failure")


def test_filter_bar_lines_up_at_phone_width(admin_page: Page, audit_world: dict) -> None:
    page = admin_page
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"/admin/audit-log/?project={audit_world['project']['key']}&login={audit_world['login']}")
    result = _assert_aligned(page)
    # Two columns: no field is squeezed narrower than a chip can show.
    widths = [b["right"] - b["left"] for b in result["boxes"] if b["name"] in ("login", "project")]
    assert len(widths) == 2 and min(widths) > 120, widths
    shot = os.environ.get("AUDIT_BAR_SHOT")
    if shot:  # for a look by eye; nothing is compared
        page.locator('[data-testid="audit-filters"]').screenshot(path=shot)
