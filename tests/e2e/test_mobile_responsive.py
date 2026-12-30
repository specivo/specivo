"""Playwright E2E tests for responsive design across multiple viewports.

Verifies that key pages render correctly at mobile (375px), tablet (768px),
narrow (960px), and desktop (1280px) without horizontal overflow, clipped
buttons, or broken layouts.

Uses a dedicated seed project (RTEST) from conftest.responsive_project.
"""

import json
import re

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.conftest import RESPONSIVE_PROJECT_KEY, VIEWPORTS

pytestmark = [pytest.mark.e2e]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _no_horizontal_overflow(page: Page) -> bool:
    """Check that the page body doesn't overflow horizontally."""
    return page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth + 2")


def _buttons_within_viewport(page: Page, selector: str, viewport_width: int) -> None:
    """Assert all buttons matching selector are within the viewport."""
    buttons = page.locator(selector)
    for i in range(buttons.count()):
        box = buttons.nth(i).bounding_box()
        if box:
            assert box["x"] >= 0, f"Button {i} is off-screen left"
            assert box["x"] + box["width"] <= viewport_width + 10, (
                f"Button {i} extends beyond viewport ({box['x'] + box['width']} > {viewport_width})"
            )


def _grid_is_single_column(page: Page, selector: str) -> bool:
    """Check if a grid element has collapsed to a single column."""
    el = page.locator(selector)
    if el.count() == 0:
        return True
    cols = el.evaluate("el => window.getComputedStyle(el).gridTemplateColumns")
    return " " not in cols.strip()


# ---------------------------------------------------------------------------
# All-viewport tests (run at each of the 4 viewports)
# ---------------------------------------------------------------------------


class TestResponsiveProjectDetail:
    """Responsive layout for project detail page."""

    def test_no_horizontal_overflow(self, responsive_page: Page, responsive_project: str):
        responsive_page.goto(f"/projects/{responsive_project}/")
        assert _no_horizontal_overflow(responsive_page), "Project detail page has horizontal overflow"

    def test_page_header_visible(self, responsive_page: Page, responsive_project: str):
        responsive_page.goto(f"/projects/{responsive_project}/")
        responsive_page.wait_for_load_state("networkidle")
        header = responsive_page.locator(".page-header")
        expect(header).to_be_visible()

    def test_action_buttons_not_clipped(self, responsive_page: Page, responsive_project: str, viewport_size: dict):
        responsive_page.goto(f"/projects/{responsive_project}/")
        responsive_page.wait_for_load_state("networkidle")
        _buttons_within_viewport(responsive_page, ".page-header-actions .sp-btn", viewport_size["width"])


class TestResponsiveSimilarIssues:
    """The similar-issues list under the new issue form's subject, with long rows."""

    def test_five_rows_fit(self, responsive_page: Page, responsive_project: str, viewport_size: dict):
        long_subject = ("Login page timeout error on a very long subject line " * 6)[:300]
        items = [
            {
                "key": f"{responsive_project}-{n}",
                "subject": long_subject if n == 1 else f"Login page fails with timeout error {n}",
                "status": {"id": 1, "name": "Closed" if n == 5 else "New"},
                "is_closed": n == 5,
                "score": 0.5,
            }
            for n in range(1, 6)
        ]
        responsive_page.route(
            re.compile(r"/issues/similar/"),
            lambda route: route.fulfill(status=200, content_type="application/json", body=json.dumps(items)),
        )
        responsive_page.clock.install()
        responsive_page.goto(f"/projects/{responsive_project}/issues/new/")
        responsive_page.wait_for_function("() => window.Alpine !== undefined")
        responsive_page.clock.pause_at(responsive_page.evaluate("Date.now()") + 10)
        responsive_page.locator("#subject").fill("Login page fails with timeout error")
        responsive_page.clock.run_for(1000)
        responsive_page.wait_for_timeout(150)
        responsive_page.clock.run_for(50)  # x-show applies on the next animation frame

        expect(responsive_page.locator("[data-testid=similar-issue]")).to_have_count(5)
        assert _no_horizontal_overflow(responsive_page), "New issue form has horizontal overflow"
        _buttons_within_viewport(responsive_page, ".sp-similar-issues-mark", viewport_size["width"])


class TestResponsiveIssuesList:
    """Responsive layout for issues list page."""

    def test_no_horizontal_overflow(self, responsive_page: Page, responsive_project: str):
        responsive_page.goto(f"/projects/{responsive_project}/issues/")
        assert _no_horizontal_overflow(responsive_page), "Issues list has horizontal overflow"

    def test_filter_bar_visible(self, responsive_page: Page, responsive_project: str):
        responsive_page.goto(f"/projects/{responsive_project}/issues/")
        responsive_page.wait_for_load_state("networkidle")
        filters = responsive_page.locator(".filter-select")
        if filters.count() > 0:
            expect(filters.first).to_be_visible()

    def test_issue_table_scrollable(self, responsive_page: Page, responsive_project: str):
        responsive_page.goto(f"/projects/{responsive_project}/issues/")
        responsive_page.wait_for_load_state("networkidle")
        card = responsive_page.locator(".card")
        if card.count() > 0:
            overflow = card.first.evaluate("el => window.getComputedStyle(el).overflowX")
            assert overflow in ("auto", "scroll", "visible"), "Issue table card should handle overflow"


class TestResponsiveBoardView:
    """Responsive layout for kanban board view."""

    def test_no_horizontal_overflow(self, responsive_page: Page, responsive_project: str):
        responsive_page.goto(f"/projects/{responsive_project}/issues/?view=board")
        assert _no_horizontal_overflow(responsive_page), "Board view has horizontal overflow"

    def test_board_scrolls_horizontally(self, responsive_page: Page, responsive_project: str):
        responsive_page.goto(f"/projects/{responsive_project}/issues/?view=board")
        board = responsive_page.locator(".kanban-board")
        if board.count() > 0:
            overflow = board.evaluate("el => window.getComputedStyle(el).overflowX")
            assert overflow in ("auto", "scroll"), "Board should scroll horizontally"

    def test_progress_bar_visible(self, responsive_page: Page, responsive_project: str):
        responsive_page.goto(f"/projects/{responsive_project}/issues/?view=board")
        progress = responsive_page.locator(".board-progress")
        if progress.count() > 0:
            expect(progress).to_be_visible()


class TestResponsiveBacklog:
    """Responsive layout for sprint backlog page."""

    def test_no_horizontal_overflow(self, responsive_page: Page, responsive_project: str):
        responsive_page.goto(f"/projects/{responsive_project}/backlog/")
        assert _no_horizontal_overflow(responsive_page), "Backlog page has horizontal overflow"

    def test_content_visible(self, responsive_page: Page, responsive_project: str):
        responsive_page.goto(f"/projects/{responsive_project}/backlog/")
        content = responsive_page.locator(".main-content")
        expect(content).to_be_visible()


class TestResponsiveWiki:
    """Responsive layout for wiki pages."""

    def test_no_horizontal_overflow(self, responsive_page: Page, responsive_project: str):
        responsive_page.goto(f"/projects/{responsive_project}/wiki/home/")
        assert _no_horizontal_overflow(responsive_page), "Wiki page has horizontal overflow"

    def test_wiki_title_visible(self, responsive_page: Page, responsive_project: str):
        responsive_page.goto(f"/projects/{responsive_project}/wiki/home/")
        title = responsive_page.locator(".wiki-page-title")
        if title.count() > 0:
            expect(title).to_be_visible()

    def test_wiki_actions_visible(self, responsive_page: Page, responsive_project: str, viewport_size: dict):
        """Edit and History buttons must be visible at every viewport width."""
        responsive_page.goto(f"/projects/{responsive_project}/wiki/home/")
        responsive_page.wait_for_load_state("networkidle")
        actions = responsive_page.locator(".wiki-page-actions")
        if actions.count() > 0:
            expect(actions).to_be_visible()
            # Each action button must be within the viewport
            _buttons_within_viewport(responsive_page, ".wiki-page-actions .sp-btn", viewport_size["width"])

    def test_wiki_content_fits(self, responsive_page: Page, responsive_project: str, viewport_size: dict):
        responsive_page.goto(f"/projects/{responsive_project}/wiki/home/")
        content = responsive_page.locator(".wiki-content")
        if content.count() > 0:
            box = content.bounding_box()
            if box:
                assert box["width"] <= viewport_size["width"], "Wiki content overflows viewport"


class TestResponsiveSprintsList:
    """Responsive layout for sprints list page."""

    def test_no_horizontal_overflow(self, responsive_page: Page, responsive_project: str):
        responsive_page.goto(f"/projects/{responsive_project}/sprints/")
        assert _no_horizontal_overflow(responsive_page), "Sprints list has horizontal overflow"

    def test_sprint_grid_layout(self, responsive_page: Page, responsive_project: str, viewport_name: str):
        responsive_page.goto(f"/projects/{responsive_project}/sprints/")
        grid = responsive_page.locator(".sprint-list-grid")
        if grid.count() > 0 and viewport_name == "mobile":
            assert _grid_is_single_column(responsive_page, ".sprint-list-grid"), (
                "Sprint grid should be single column on mobile"
            )


class TestResponsiveSettings:
    """Responsive layout for project settings page."""

    def test_no_horizontal_overflow(self, responsive_page: Page, responsive_project: str):
        responsive_page.goto(f"/projects/{responsive_project}/settings/")
        assert _no_horizontal_overflow(responsive_page), "Settings page has horizontal overflow"

    def test_tabs_visible(self, responsive_page: Page, responsive_project: str):
        responsive_page.goto(f"/projects/{responsive_project}/settings/")
        tabs = responsive_page.locator("[role=tablist], .settings-tabs, .project-tabs")
        if tabs.count() > 0:
            expect(tabs.first).to_be_visible()


# ---------------------------------------------------------------------------
# Viewport-specific structural tests
# ---------------------------------------------------------------------------


class TestMobileSpecificLayout:
    """Tests that only apply at mobile viewport (375px)."""

    @pytest.fixture(autouse=True)
    def _setup(self, browser, e2e_server, _admin_auth, responsive_project):
        _, cookies = _admin_auth
        self._project = responsive_project
        context = browser.new_context(
            base_url=e2e_server,
            viewport=VIEWPORTS["mobile"],
        )
        context.add_cookies(cookies)
        self._page = context.new_page()
        yield
        self._page.close()
        context.close()

    @pytest.fixture
    def page(self):
        return self._page

    def test_sidebar_hidden(self, page: Page):
        page.goto("/")
        sidebar = page.locator("nav.sidebar")
        expect(sidebar).not_to_be_in_viewport()

    def test_hamburger_visible(self, page: Page):
        page.goto("/")
        hamburger = page.locator(".hamburger")
        expect(hamburger).to_be_visible()


class TestDesktopSpecificLayout:
    """Tests that only apply at desktop viewport (1280px)."""

    @pytest.fixture(autouse=True)
    def _setup(self, browser, e2e_server, _admin_auth, responsive_project):
        _, cookies = _admin_auth
        self._project = responsive_project
        context = browser.new_context(
            base_url=e2e_server,
            viewport=VIEWPORTS["desktop"],
        )
        context.add_cookies(cookies)
        self._page = context.new_page()
        yield
        self._page.close()
        context.close()

    @pytest.fixture
    def page(self):
        return self._page

    def test_sidebar_visible(self, page: Page):
        page.goto("/")
        sidebar = page.locator("nav.sidebar")
        expect(sidebar).to_be_visible()

    def test_hamburger_hidden(self, page: Page):
        page.goto("/")
        hamburger = page.locator(".hamburger")
        expect(hamburger).not_to_be_visible()

    def test_issue_detail_two_columns(self, page: Page):
        page.goto(f"/projects/{self._project}/issues/")
        page.wait_for_load_state("networkidle")
        first_link = page.locator("table a[href*='/issues/']").first
        if first_link.count() > 0:
            first_link.click()
            page.wait_for_load_state("networkidle")
            layout = page.locator(".issue-detail-layout")
            if layout.count() > 0:
                cols = layout.evaluate("el => window.getComputedStyle(el).gridTemplateColumns")
                assert " " in cols, f"Issue detail should be two-column on desktop, got: {cols}"


class TestResponsiveAiUsage:
    """The AI usage pages: the project tab, My AI usage and the entry form, with a long model name."""

    @pytest.fixture(autouse=True)
    def _entry(self, api_client, responsive_project: str) -> None:
        resp = api_client.get(f"/api/v1/projects/{responsive_project}/ai-usage/")
        if resp.status_code == 200 and resp.json()["total_count"]:
            return
        resp = api_client.post(
            f"/api/v1/projects/{responsive_project}/ai-usage/",
            json={
                "tool": "claude-code",
                "model": "a-rather-long-model-name-from-a-local-runtime-2026-03-10-instruct-q4",
                "usage_date": "2026-03-10",
                "tokens": {"input": 1_234_567, "output": 89_012, "cache_read": 4_500_000},
                "cost_type": "api",
                "cost": {"amount": "12.50", "currency": "EUR"},
                "comments": "Responsive check: a long comment that wraps inside its cell, not widening the page",
            },
        )
        assert resp.status_code == 201, resp.text

    @pytest.mark.parametrize("path", ["/projects/{key}/ai-usage/", "/my/ai-usage/", "/projects/{key}/ai-usage/new/"])
    def test_no_horizontal_overflow(self, responsive_page: Page, responsive_project: str, path: str):
        responsive_page.goto(path.format(key=responsive_project))
        responsive_page.wait_for_load_state("networkidle")
        assert _no_horizontal_overflow(responsive_page), f"{path} has horizontal overflow"

    @pytest.mark.parametrize("path", ["/projects/{key}/ai-usage/", "/my/ai-usage/"])
    def test_header_actions_not_clipped(
        self, responsive_page: Page, responsive_project: str, viewport_size: dict, path: str
    ):
        responsive_page.goto(path.format(key=responsive_project))
        responsive_page.wait_for_load_state("networkidle")
        expect(responsive_page.get_by_test_id("aiu-totals")).to_be_visible()
        _buttons_within_viewport(responsive_page, ".page-header-actions .sp-btn", viewport_size["width"])

    def test_form_fields_fit(self, responsive_page: Page, responsive_project: str, viewport_size: dict):
        responsive_page.goto(f"/projects/{responsive_project}/ai-usage/new/")
        responsive_page.wait_for_load_state("networkidle")
        _buttons_within_viewport(responsive_page, ".sp-aiu-form .form-input", viewport_size["width"])
        _buttons_within_viewport(responsive_page, ".sp-aiu-form-actions .sp-btn", viewport_size["width"])


class TestResponsiveAiSpendReport:
    """The AI spend reports (project and admin): the ECharts chart fits every viewport, light and dark."""

    MARCH = "from_date=2026-03-01&to_date=2026-03-31"
    LONG_MODEL = "a-rather-long-model-name-from-a-local-runtime-2026-03-10-instruct-q4"

    @pytest.fixture(autouse=True)
    def _entries(self, api_client, responsive_project: str) -> None:
        resp = api_client.get(f"/api/v1/projects/{responsive_project}/ai-usage/", params={"model": "claude-haiku-4-5"})
        if resp.status_code == 200 and resp.json()["total_count"]:
            return
        for model, day, amount in (
            (self.LONG_MODEL, "2026-03-03", "4.20"),
            ("claude-haiku-4-5", "2026-03-12", "1.10"),
            ("claude-haiku-4-5", "2026-03-24", "0.75"),
        ):
            resp = api_client.post(
                f"/api/v1/projects/{responsive_project}/ai-usage/",
                json={
                    "tool": "claude-code",
                    "model": model,
                    "usage_date": day,
                    "tokens": {"input": 200_000, "output": 9_000},
                    "cost_type": "api",
                    "cost": {"amount": amount, "currency": "USD"},
                },
            )
            assert resp.status_code == 201, resp.text

    @pytest.mark.parametrize("scheme", ["light", "dark"])
    @pytest.mark.parametrize(
        "path",
        [
            "/projects/{key}/ai-usage/report/?{march}&group=model&period=week",
            "/projects/{key}/ai-usage/report/?{march}&group=model",
            "/admin/ai-spend/?{march}&group=project&period=day",
            "/projects/{key}/ai-usage/report/?{march}&group=sessions",
        ],
        ids=["project-per-week", "project-by-model", "admin-per-day", "project-sessions"],
    )
    def test_chart_fits(
        self, responsive_page: Page, responsive_project: str, viewport_size: dict, path: str, scheme: str
    ):
        page = responsive_page
        page.emulate_media(color_scheme=scheme)
        page.goto(path.format(key=responsive_project, march=self.MARCH))
        chart = page.get_by_test_id("aiu-chart-time")
        expect(chart).to_have_attribute("data-sp-drawn", "")
        expect(chart.locator("svg").first).to_be_visible()
        page.wait_for_load_state("networkidle")
        assert _no_horizontal_overflow(page), f"{path} has horizontal overflow"
        svg = chart.locator("svg").first.bounding_box()
        card = page.locator(".sp-aiu-chart-card").first.bounding_box()
        assert svg and card
        assert svg["x"] >= card["x"] - 1 and svg["x"] + svg["width"] <= card["x"] + card["width"] + 1
        assert svg["x"] + svg["width"] <= viewport_size["width"]
        # No axis or legend text sticks out of the drawing.
        outside = chart.evaluate(
            """(el) => {
                const box = el.querySelector('svg').getBoundingClientRect();
                return Array.from(el.querySelectorAll('svg text')).filter((t) => {
                    if (t.closest('[clip-path]')) return false;  // legend items scrolled out of view
                    const r = t.getBoundingClientRect();
                    return r.width && (r.left < box.left - 1 || r.right > box.right + 1);
                }).map((t) => t.textContent);
            }"""
        )
        assert outside == [], f"chart text clipped at {viewport_size['width']}px: {outside}"


class TestResponsiveContextPanel:
    """The issue page with the Context tab open, and the wiki page with the Context block open."""

    @pytest.fixture
    def linked_page(self, api_client, responsive_project: str) -> str:
        """A page that links an issue of the responsive project, with a long title; links rebuilt."""
        import os
        import subprocess

        resp = api_client.post(
            f"/api/v1/projects/{responsive_project}/wiki/",
            json={
                "title": "Context panel check",
                "text": f"Covers {responsive_project}-1 and {responsive_project}-2, a long line that has to wrap. " * 6,
            },
        )
        assert resp.status_code in (201, 409, 422), resp.text  # the page stays for the session's later viewports
        result = subprocess.run(
            ["uv", "run", "python", "-m", "specivo.cli.rebuild_links", "--project", responsive_project],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return "context-panel-check"

    def test_issue_tab_fits(self, responsive_page: Page, responsive_project: str, linked_page: str, viewport_size):
        responsive_page.goto(f"/issue/{responsive_project}-1/#context")
        panel = responsive_page.get_by_test_id("context-tab-panel")
        expect(panel.get_by_test_id("context-row").first).to_be_visible()
        assert _no_horizontal_overflow(responsive_page), "Issue page with the Context tab has horizontal overflow"
        _buttons_within_viewport(responsive_page, ".sp-context-panel .sp-btn", viewport_size["width"])
        box = panel.get_by_test_id("context-panel").bounding_box()
        assert box and box["x"] + box["width"] <= viewport_size["width"] + 2

    def test_wiki_block_fits(self, responsive_page: Page, responsive_project: str, linked_page: str, viewport_size):
        responsive_page.goto(f"/projects/{responsive_project}/wiki/{linked_page}/")
        block = responsive_page.get_by_test_id("wiki-context-block")
        block.locator("summary").click()
        expect(block.get_by_test_id("context-row").first).to_be_visible()
        assert _no_horizontal_overflow(responsive_page), "Wiki page with the Context block has horizontal overflow"
        _buttons_within_viewport(responsive_page, ".sp-context-panel .sp-btn", viewport_size["width"])


class TestResponsiveCalendarFeeds:
    """My account, Calendar feeds: the list, the form and the one-time address fit every viewport."""

    LONG_NAME = "A rather long feed name for the shared team calendar on the office wall display"

    @pytest.fixture(autouse=True)
    def _feeds(self, api_client, responsive_project: str) -> None:
        for feed in api_client.get("/api/v1/calendar-feeds/").json():
            api_client.delete(f"/api/v1/calendar-feeds/{feed['id']}/")
        resp = api_client.post(
            "/api/v1/calendar-feeds/",
            json={"name": self.LONG_NAME, "scope": "project", "project": responsive_project, "issue_span": "span"},
        )
        assert resp.status_code == 201, resp.text

    def test_list_and_form_fit(self, responsive_page: Page, viewport_size: dict):
        responsive_page.goto("/my/calendar-feeds/")
        expect(responsive_page.get_by_test_id("calfeed-row").first).to_be_visible()
        assert _no_horizontal_overflow(responsive_page), "Calendar feeds page has horizontal overflow"
        _buttons_within_viewport(responsive_page, ".sp-calfeed-actions .sp-btn-sm", viewport_size["width"])
        _buttons_within_viewport(responsive_page, ".sp-calfeed-form .form-input", viewport_size["width"])
        _buttons_within_viewport(responsive_page, ".sp-calfeed-form .sp-btn", viewport_size["width"])

    def test_the_address_fits_and_is_selectable(self, responsive_page: Page, viewport_size: dict):
        responsive_page.goto("/my/calendar-feeds/")
        responsive_page.get_by_label("Name", exact=True).fill("Phone")
        responsive_page.get_by_test_id("calfeed-create").click()
        field = responsive_page.get_by_test_id("calfeed-url")
        expect(field).to_be_visible()
        assert _no_horizontal_overflow(responsive_page), "The one-time address panel has horizontal overflow"
        _buttons_within_viewport(
            responsive_page, ".sp-calfeed-url-row .sp-btn, .sp-calfeed-url", viewport_size["width"]
        )
        field.click()
        selected = field.evaluate("el => el.value.substring(el.selectionStart, el.selectionEnd)")
        assert selected == field.input_value()
        assert selected.endswith(".ics")


class TestResponsiveCalendar:
    """The calendar pages (agenda): toolbar, filters and items fit every viewport, nothing scrolls sideways."""

    LONG_TITLE = "Prepare the quarterly infrastructure capacity review with the hosting provider and finance"
    #: Days from today the issue is due. The admin's "My calendar" also holds the issues other E2E tests leave
    #: behind (the calendar tests pile them up on days 1, 2, 3, 6, 9, 10 and 14 to 16), and the week grid shows
    #: twelve items a day before "+N more", so this day is one no other test uses.
    DUE_IN_DAYS = 5

    @pytest.fixture(autouse=True)
    def _dated(self, api_client, responsive_project: str) -> None:
        from datetime import UTC, datetime, timedelta

        from specivo.testing.e2e_base import create_issue

        today = datetime.now(UTC).date()
        listed = api_client.get(
            f"/api/v1/agenda/?scope=project:{responsive_project}&since={today}&until={today + timedelta(days=13)}"
        ).json()
        if any(item["title"] == self.LONG_TITLE for item in listed["items"]):
            return
        from tests.e2e.pages.calendar_page import join_as_developer

        admin = api_client.get("/api/v1/users/autocomplete/", params={"q": "e2e_admin"}).json()[0]
        join_as_developer(api_client, responsive_project, admin["id"])
        version = api_client.post(
            f"/api/v1/projects/{responsive_project}/versions/",
            json={"name": f"Spring release {today}", "effective_date": (today + timedelta(days=1)).isoformat()},
        )
        assert version.status_code == 201, version.text
        create_issue(
            api_client,
            responsive_project,
            self.LONG_TITLE,
            due_date=(today + timedelta(days=self.DUE_IN_DAYS)).isoformat(),
            assigned_to_id=admin["id"],
            fixed_version_id=version.json()["id"],
        )

    @pytest.mark.parametrize("path", ["/calendar/", f"/projects/{RESPONSIVE_PROJECT_KEY}/calendar/"])
    def test_agenda_fits(self, responsive_page: Page, viewport_size: dict, path: str):
        responsive_page.goto(path)
        item = responsive_page.get_by_test_id("cal-item").filter(has_text=self.LONG_TITLE).first
        expect(item).to_be_visible()
        assert _no_horizontal_overflow(responsive_page), f"{path} has horizontal overflow"
        width = viewport_size["width"]
        _buttons_within_viewport(responsive_page, ".sp-cal-pager .sp-btn, .sp-cal-view", width)
        _buttons_within_viewport(responsive_page, ".sp-cal-filters .sp-btn, .sp-cal-kind-check", width)
        _buttons_within_viewport(responsive_page, ".sp-cal-marker, .sp-cal-item-link", width)
        # Items stay readable: the title gets most of the row, never a sliver.
        link = item.locator(".sp-cal-item-link").bounding_box()
        assert link and link["width"] >= min(220, width * 0.6), f"item title squeezed to {link}"
        # The toolbar wraps on phones: the pager goes under the period heading.
        heading = responsive_page.get_by_test_id("cal-range").bounding_box()
        pager = responsive_page.locator(".sp-cal-pager").bounding_box()
        assert heading and pager
        if width <= 768:
            assert pager["y"] >= heading["y"] + heading["height"] - 1, "pager should wrap below the heading"

    @staticmethod
    def _due_day() -> str:
        from datetime import UTC, datetime, timedelta

        return (datetime.now(UTC).date() + timedelta(days=TestResponsiveCalendar.DUE_IN_DAYS)).isoformat()

    @pytest.mark.parametrize("path", ["/calendar/", f"/projects/{RESPONSIVE_PROJECT_KEY}/calendar/"])
    def test_month_fits(self, responsive_page: Page, viewport_size: dict, path: str):
        day = self._due_day()
        responsive_page.goto(f"{path}?view=month&date={day}")
        grid = responsive_page.get_by_test_id("cal-grid")
        expect(grid).to_be_visible()
        assert _no_horizontal_overflow(responsive_page), f"{path} month has horizontal overflow"
        # The grid is as wide as the calendar body: it never scrolls sideways.
        body = responsive_page.get_by_test_id("calendar").bounding_box()
        box = grid.bounding_box()
        assert body and box and abs(box["width"] - body["width"]) <= 1, (box, body)
        assert grid.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        width = viewport_size["width"]
        _buttons_within_viewport(responsive_page, ".sp-cal-pager .sp-btn, .sp-cal-view, .sp-cal-cell", width)
        cell = responsive_page.locator(f'[data-testid="cal-cell"][data-date="{day}"]')
        if width <= 768:
            # Dots instead of bars; a tap lists the day under the grid.
            expect(cell.get_by_test_id("cal-dot")).to_be_visible()
            expect(cell.get_by_test_id("cal-bar").first).to_be_hidden()
            # Another day of the same month (a dimmed day would open its own month).
            other = responsive_page.locator(
                f'[data-testid="cal-cell"]:not(.sp-cal-cell-out):not([data-date="{day}"])'
            ).first
            other.click()
            daylist = responsive_page.get_by_test_id("cal-daylist")
            expect(daylist).to_have_attribute("data-date", other.get_attribute("data-date") or "")
            cell.click()
            expect(daylist).to_have_attribute("data-date", day)
            expect(daylist.get_by_test_id("cal-item").filter(has_text=self.LONG_TITLE)).to_be_visible()
            assert _no_horizontal_overflow(responsive_page), f"{path} day list has horizontal overflow"
            box = cell.bounding_box()
            assert box and box["height"] >= 44, f"day cell too small to tap: {box}"
        else:
            # My calendar may hold other tests' items that day: the title can be behind "+N more" there.
            bars = cell.get_by_test_id("cal-bar")
            expect(bars.first).to_be_visible()
            if path != "/calendar/":
                expect(bars.filter(has_text=self.LONG_TITLE)).to_be_visible()
            expect(cell.get_by_test_id("cal-dot")).to_be_hidden()

    @pytest.mark.parametrize("path", ["/calendar/", f"/projects/{RESPONSIVE_PROJECT_KEY}/calendar/"])
    def test_week_fits(self, responsive_page: Page, viewport_size: dict, path: str):
        day = self._due_day()
        responsive_page.goto(f"{path}?view=week&date={day}")
        expect(responsive_page.get_by_test_id("cal-week")).to_be_attached()
        assert _no_horizontal_overflow(responsive_page), f"{path} week has horizontal overflow"
        width = viewport_size["width"]
        daylist = responsive_page.get_by_test_id("cal-daylist")
        columns = responsive_page.locator('[data-testid="cal-cell"]')
        if width <= 768:
            # A one-day pager: the day's list with Previous day and Next day, no seven columns.
            expect(columns.first).to_be_hidden()
            expect(daylist).to_be_visible()
            expect(daylist.get_by_test_id("cal-item").filter(has_text=self.LONG_TITLE)).to_be_visible()
            _buttons_within_viewport(responsive_page, ".sp-cal-daypager .sp-btn", width)
            responsive_page.get_by_test_id("cal-next-day").click()
            expect(responsive_page.get_by_test_id("cal-daylist")).not_to_have_attribute("data-date", day)
            expect(responsive_page.locator("#sp-cal-dayl-h")).to_be_focused()
            assert _no_horizontal_overflow(responsive_page), f"{path} next day has horizontal overflow"
        else:
            expect(columns).to_have_count(7)
            expect(columns.first).to_be_visible()
            expect(daylist).to_be_hidden()
            cell = responsive_page.locator(f'[data-testid="cal-cell"][data-date="{day}"]')
            expect(cell.get_by_test_id("cal-bar").filter(has_text=self.LONG_TITLE)).to_be_visible()


class TestResponsiveCalendarMeetings:
    """The week with two overlapping meetings: side by side in the hour grid on wide screens, both in the day's
    list on phones and tablets; nothing scrolls sideways."""

    FIRST = "Supplier onboarding call with the regional logistics partners"
    SECOND = "Design review of the warehouse dashboard"

    @staticmethod
    def _day() -> str:
        from datetime import UTC, datetime, timedelta

        return (datetime.now(UTC).date() + timedelta(days=3)).isoformat()

    @pytest.fixture(autouse=True)
    def _meetings(self, api_client, responsive_project: str) -> None:
        day = self._day()
        base = f"/api/v1/projects/{responsive_project}/meetings/"
        listed = api_client.get(base, params={"limit": 100}).json()
        have = {(m["title"], m["starts_at"][:10]) for m in listed["items"]}
        for title, start, end in ((self.FIRST, "10:00", "11:00"), (self.SECOND, "10:30", "11:30")):
            if (title, day) in have:
                continue
            resp = api_client.post(
                base,
                json={
                    "title": title,
                    "starts_at": f"{day}T{start}:00",
                    "ends_at": f"{day}T{end}:00",
                    "timezone": "UTC",
                },
            )
            assert resp.status_code == 201, resp.text

    def test_week_with_overlapping_meetings_fits(self, responsive_page: Page, viewport_size: dict):
        day = self._day()
        responsive_page.goto(f"/projects/{RESPONSIVE_PROJECT_KEY}/calendar/?view=week&date={day}")
        expect(responsive_page.get_by_test_id("cal-week")).to_be_attached()
        assert _no_horizontal_overflow(responsive_page), "week with meetings has horizontal overflow"
        width = viewport_size["width"]
        if width <= 768:
            daylist = responsive_page.get_by_test_id("cal-daylist")
            expect(daylist).to_be_visible()
            for title in (self.FIRST, self.SECOND):
                expect(daylist.get_by_test_id("cal-item").filter(has_text=title)).to_be_visible()
            expect(responsive_page.get_by_test_id("cal-hours")).to_be_hidden()
            return
        column = responsive_page.locator(f'.sp-cal-hours-day[data-date="{day}"]')
        first = column.get_by_test_id("cal-block").filter(has_text=self.FIRST)
        second = column.get_by_test_id("cal-block").filter(has_text=self.SECOND)
        expect(first).to_be_visible()
        expect(second).to_be_visible()
        a, b, col = first.bounding_box(), second.bounding_box(), column.bounding_box()
        assert a and b and col
        # Side by side inside the day's column, never on top of each other.
        assert a["x"] + a["width"] <= b["x"] + 1 or b["x"] + b["width"] <= a["x"] + 1, (a, b)
        for box in (a, b):
            assert col["x"] - 1 <= box["x"] and box["x"] + box["width"] <= col["x"] + col["width"] + 1, (box, col)
        # The later meeting starts lower: half an hour below the first.
        assert b["y"] > a["y"]


class TestResponsiveTimeline:
    """The project timeline: nothing scrolls the page sideways; below 768px the table comes first and the
    chart scrolls inside its own box."""

    LONG_TITLE = "Migrate the reporting warehouse to the new storage cluster and verify every nightly export job"

    @pytest.fixture(autouse=True)
    def _dated(self, api_client, responsive_project: str) -> None:
        from datetime import UTC, datetime, timedelta

        from specivo.testing.e2e_base import create_issue

        listed = api_client.get(f"/api/v1/projects/{responsive_project}/timeline/").json()
        if any(row["title"] == self.LONG_TITLE for row in listed["rows"]):
            return
        today = datetime.now(UTC).date()
        create_issue(
            api_client,
            responsive_project,
            self.LONG_TITLE,
            start_date=(today - timedelta(days=2)).isoformat(),
            due_date=(today + timedelta(days=9)).isoformat(),
        )
        due = (today + timedelta(days=4)).isoformat()
        create_issue(api_client, responsive_project, "Timeline milestone", due_date=due)

    def test_timeline_fits(self, responsive_page: Page, viewport_size: dict):
        responsive_page.goto(f"/projects/{RESPONSIVE_PROJECT_KEY}/timeline/")
        table = responsive_page.get_by_test_id("tl-table")
        row = table.locator('[data-testid="tl-row"]').filter(has_text=self.LONG_TITLE)
        expect(row).to_be_visible()
        chart = responsive_page.get_by_test_id("tl-chart")
        responsive_page.wait_for_function(
            "() => Number(document.querySelector('[data-sp-timeline]')?.getAttribute('data-tl-drawn') || 0) > 0"
        )
        assert _no_horizontal_overflow(responsive_page), "Timeline page has horizontal overflow"
        width = viewport_size["width"]
        _buttons_within_viewport(responsive_page, ".sp-tl-seg, .sp-tl-filters .sp-btn", width)
        # The chart never makes the page wider: its box is inside the viewport, whatever it holds.
        box = chart.bounding_box()
        assert box and box["x"] >= 0 and box["x"] + box["width"] <= width + 1, box
        table_box = table.bounding_box()
        assert table_box
        if width <= 768:
            # The table is the main view: it comes first, and the chart scrolls inside its own box.
            assert table_box["y"] < box["y"], "the table should come before the chart"
            scroll = responsive_page.locator("[data-tl-scroll]")
            assert scroll.evaluate("el => getComputedStyle(el).overflowX") == "auto"
            if width <= 480:
                assert scroll.evaluate("el => el.scrollWidth > el.clientWidth"), "the chart should scroll in its box"
                # The rows stack, so the table itself never needs sideways scrolling.
                wrap = responsive_page.locator(".sp-tl-table-wrap")
                assert wrap.evaluate("el => el.scrollWidth <= el.clientWidth + 1"), "the table scrolls sideways"
                status = row.locator('td[data-label="Status"]').bounding_box()
                assert status and status["x"] >= 0 and status["x"] + status["width"] <= width + 1, status
        else:
            assert box["y"] < table_box["y"], "the chart should come before the table"


class TestResponsiveMeetings:
    """The meeting list, the form and the meeting page fit every viewport; the player stays on screen while the
    transcript scrolls."""

    LONG_TITLE = "Quarterly planning with the regional distribution partners and the warehouse operations team"
    LONG_SPEAKER = "Dr. Wanida Chaiyaporn-Srisawat (Operations)"

    @pytest.fixture(autouse=True)
    def _meeting(self, api_client, responsive_project: str) -> None:
        import io
        import wave

        base = f"/api/v1/projects/{responsive_project}/meetings/"
        listed = api_client.get(base, params={"limit": 100}).json()
        if any(m["title"] == self.LONG_TITLE for m in listed["items"]):
            self.number = next(m["number"] for m in listed["items"] if m["title"] == self.LONG_TITLE)
            return
        resp = api_client.post(
            base,
            json={
                "title": self.LONG_TITLE,
                "starts_at": "2026-11-20T10:00:00",
                "timezone": "Asia/Bangkok",
                "location": "Building C, meeting room on the fourth floor next to the logistics office",
                "status": "held",
                "participants": [{"external_name": self.LONG_SPEAKER}],
            },
        )
        assert resp.status_code == 201, resp.text
        self.number = resp.json()["number"]
        lines = [
            f"[00:{n // 12:02d}:{n % 12 * 5:02d}] {self.LONG_SPEAKER if n % 4 < 2 else 'Alex Kim'}: "
            f"Point {n + 1}: https://example.com/a/very/long/address/without/any/spaces/{'x' * 80}"
            for n in range(120)
        ]
        imported = api_client.post(f"{base}{self.number}/transcript/", json={"content": "\n".join(lines)})
        assert imported.status_code == 201, imported.text
        out = io.BytesIO()
        with wave.open(out, "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(1)
            handle.setframerate(8000)
            handle.writeframes(b"\x80" * 8000 * 20)
        media = api_client.post(
            f"{base}{self.number}/media/", files={"file": ("plan.wav", out.getvalue(), "audio/wav")}
        )
        assert media.status_code == 201, media.text

    def test_list_fits(self, responsive_page: Page, viewport_size: dict):
        responsive_page.goto(f"/projects/{RESPONSIVE_PROJECT_KEY}/meetings/")
        expect(responsive_page.get_by_test_id("meeting-row").filter(has_text=self.LONG_TITLE)).to_be_visible()
        assert _no_horizontal_overflow(responsive_page), "Meeting list has horizontal overflow"
        _buttons_within_viewport(
            responsive_page, ".page-header-actions .sp-btn, .sp-meeting-row", viewport_size["width"]
        )

    def test_form_fits(self, responsive_page: Page, viewport_size: dict):
        responsive_page.goto(f"/projects/{RESPONSIVE_PROJECT_KEY}/meetings/{self.number}/edit/")
        expect(responsive_page.get_by_test_id("meeting-form")).to_be_visible()
        responsive_page.wait_for_load_state("networkidle")
        assert _no_horizontal_overflow(responsive_page), "Meeting form has horizontal overflow"
        _buttons_within_viewport(
            responsive_page,
            ".sp-meeting-form .form-input, .sp-meeting-form .sp-btn, .sp-meeting-person",
            viewport_size["width"],
        )

    def test_meeting_page_fits_and_keeps_the_player(self, responsive_page: Page, viewport_size: dict):
        responsive_page.goto(f"/projects/{RESPONSIVE_PROJECT_KEY}/meetings/{self.number}/")
        passages = responsive_page.get_by_test_id("transcript-passage")
        expect(passages.first).to_be_visible()
        assert _no_horizontal_overflow(responsive_page), "Meeting page has horizontal overflow"
        _buttons_within_viewport(
            responsive_page, ".sp-meeting-tab, .sp-transcript-text, .sp-meeting-aside", viewport_size["width"]
        )
        player = responsive_page.locator("[data-sp-transcript-player]")
        passages.nth(100).scroll_into_view_if_needed()
        expect(player).to_be_in_viewport()
        # The transcript is a list a screen reader announces with each passage's speaker and time.
        assert responsive_page.locator("ol#sp-transcript-list[aria-label] > li").count() >= 100
        second = passages.nth(1)
        expect(second.get_by_test_id("transcript-speaker")).to_have_text(self.LONG_SPEAKER)
        expect(second.get_by_test_id("transcript-time")).to_have_attribute("aria-label", re.compile(r"0:05"))

    def test_review_mode_fits_with_a_menu_per_passage(self, responsive_page: Page, viewport_size: dict):
        responsive_page.goto(f"/projects/{RESPONSIVE_PROJECT_KEY}/meetings/{self.number}/")
        passages = responsive_page.get_by_test_id("transcript-passage")
        expect(passages.first).to_be_visible()
        responsive_page.get_by_test_id("review-toggle").click()
        second = passages.nth(1)
        menu = second.get_by_test_id("review-menu")
        edit = second.get_by_test_id("review-edit")
        if viewport_size["width"] <= 1100:
            # Tablet and mobile: the tools sit behind the passage's menu button.
            expect(menu).to_be_visible()
            expect(edit).to_be_hidden()
            menu.click()
            expect(menu).to_have_attribute("aria-expanded", "true")
            assert _no_horizontal_overflow(responsive_page), "An open passage menu overflows"
        else:
            expect(menu).to_be_hidden()
        expect(edit).to_be_visible()
        _buttons_within_viewport(responsive_page, ".sp-review-tools .sp-btn:visible", viewport_size["width"])
        edit.click()
        editor = second.get_by_test_id("review-editor")
        expect(editor).to_be_visible()
        assert _no_horizontal_overflow(responsive_page), "Review mode has horizontal overflow"
        _buttons_within_viewport(
            responsive_page,
            ".sp-review-editor .sp-btn, .sp-review-editor textarea, .sp-player-bar .sp-btn",
            viewport_size["width"],
        )
        # The player stays on screen while the transcript scrolls in review mode.
        passages.nth(100).scroll_into_view_if_needed()
        expect(responsive_page.locator("[data-sp-transcript-player]")).to_be_in_viewport()
        expect(responsive_page.get_by_test_id("player-bar")).to_be_in_viewport()

    def test_import_dialog_fits(self, responsive_page: Page, viewport_size: dict):
        responsive_page.goto(f"/projects/{RESPONSIVE_PROJECT_KEY}/meetings/{self.number}/")
        responsive_page.get_by_test_id("transcript-import-open").click()
        dialog = responsive_page.get_by_test_id("import-dialog")
        expect(dialog).to_be_visible()
        responsive_page.get_by_test_id("import-source-paste").check()
        responsive_page.get_by_test_id("import-content").fill(
            f"{self.LONG_SPEAKER}: https://example.com/a/very/long/address/{'y' * 120}\nAlex Kim: Agreed."
        )
        responsive_page.get_by_test_id("import-preview").click()
        expect(responsive_page.get_by_test_id("import-report")).to_be_visible()
        assert _no_horizontal_overflow(responsive_page), "Import dialog has horizontal overflow"
        box = dialog.bounding_box()
        assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= viewport_size["width"]
        assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth + 2"), "Import dialog scrolls sideways"
        _buttons_within_viewport(responsive_page, ".sp-import-dialog .sp-btn", viewport_size["width"])

    def test_summary_tab_with_proposals_and_the_edit_form_fits(
        self, responsive_page: Page, api_client, responsive_project: str, viewport_size: dict
    ):
        from tests.e2e.test_meeting_proposals import _propose

        width = viewport_size["width"]
        long_title = f"{self.LONG_TITLE}: ship https://example.com/a/very/long/address/{'z' * 60}"
        decision_id, _first, _second = _propose(
            api_client,
            responsive_project,
            self.number,
            {
                "kind": "decision",
                "payload": {"title": long_title[:200], "statement": long_title},
                "passage_numbers": [2, 3, 4, 5, 6, 7],
            },
            {"kind": "action_item", "payload": {"text": f"Follow up with {self.LONG_SPEAKER}"}, "passage_numbers": [8]},
            {"kind": "action_item", "payload": {"text": "Book the warehouse walkthrough"}, "passage_numbers": [9]},
        )
        responsive_page.goto(f"/projects/{RESPONSIVE_PROJECT_KEY}/meetings/{self.number}/?tab=summary")
        item = responsive_page.locator(f'[data-testid="proposal"][data-proposal-id="{decision_id}"]')
        expect(item).to_be_visible()
        assert _no_horizontal_overflow(responsive_page), "The Summary tab with proposals overflows"
        _buttons_within_viewport(
            responsive_page, ".sp-proposal-actions .sp-btn, .sp-proposal-source, .sp-proposal-group-head .sp-btn", width
        )
        item.get_by_test_id("proposal-edit").click()
        form = responsive_page.get_by_test_id("proposal-edit-form")
        expect(form).to_be_visible()
        assert _no_horizontal_overflow(responsive_page), "The open edit form overflows"
        _buttons_within_viewport(responsive_page, ".sp-proposal-form .sp-btn, .sp-proposal-form .form-input", width)

    def test_selection_toolbar_dialog_and_markers_fit(
        self, responsive_page: Page, api_client, responsive_project: str, viewport_size: dict
    ):
        from specivo.testing.e2e_base import create_issue

        base = f"/api/v1/projects/{responsive_project}/meetings/{self.number}/"
        issue = create_issue(api_client, responsive_project, f"{self.LONG_TITLE} follow-up")
        linked = api_client.post(base + "passage-links/", json={"target": issue["key"], "parts": [{"from": 2}]})
        assert linked.status_code in (201, 409), linked.text
        width = viewport_size["width"]
        responsive_page.goto(f"/projects/{RESPONSIVE_PROJECT_KEY}/meetings/{self.number}/")
        second = responsive_page.locator("#p2")
        expect(second).to_be_visible()
        # The marker's panel stays inside the window.
        second.get_by_test_id("passage-marker").click()
        expect(second.get_by_test_id("passage-citations")).to_be_visible()
        assert _no_horizontal_overflow(responsive_page), "An open marker panel overflows"
        _buttons_within_viewport(responsive_page, ".sp-cite-panel:visible, .sp-cite-panel .sp-btn:visible", width)
        responsive_page.keyboard.press("Escape")
        # The passage menu, then the toolbar with a selection of two ranges.
        second.get_by_test_id("passage-menu").click()
        expect(responsive_page.get_by_test_id("passage-menu-items")).to_be_visible()
        assert _no_horizontal_overflow(responsive_page), "An open passage menu overflows"
        _buttons_within_viewport(responsive_page, ".sp-passage-menu .sp-btn", width)
        responsive_page.get_by_test_id("passage-menu-select").click()
        responsive_page.locator("#p4").get_by_test_id("transcript-text").click(modifiers=["ControlOrMeta"])
        bar = responsive_page.get_by_test_id("selection-toolbar")
        expect(bar).to_be_visible()
        assert _no_horizontal_overflow(responsive_page), "The selection toolbar overflows"
        _buttons_within_viewport(responsive_page, ".sp-select-bar, .sp-select-bar .sp-btn", width)
        responsive_page.get_by_test_id("selection-issue").click()
        dialog = responsive_page.get_by_test_id("issue-dialog")
        expect(dialog).to_be_visible()
        box = dialog.bounding_box()
        assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= width
        assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth + 2"), "The issue dialog scrolls sideways"
        _buttons_within_viewport(responsive_page, ".sp-select-dialog[open] .sp-btn", width)

    @pytest.mark.parametrize("font", ["", "font-lg"], ids=["default-font", "large-font"])
    def test_open_panels_never_cover_the_next_passage(
        self, responsive_page: Page, api_client, responsive_project: str, viewport_size: dict, font: str
    ):
        """What a marker, a passage menu or a review menu opens sits in the flow under the passage."""
        from specivo.testing.e2e_base import create_issue

        base = f"/api/v1/projects/{responsive_project}/meetings/{self.number}/"
        issue = create_issue(api_client, responsive_project, f"{self.LONG_TITLE} follow-up")
        linked = api_client.post(base + "passage-links/", json={"target": issue["key"], "parts": [{"from": 2}]})
        assert linked.status_code in (201, 409), linked.text
        page = responsive_page
        page.goto(f"/projects/{RESPONSIVE_PROJECT_KEY}/meetings/{self.number}/")
        if font:
            page.evaluate("cls => document.documentElement.classList.add(cls)", font)
        first, second, third = page.locator("#p1"), page.locator("#p2"), page.locator("#p3")
        expect(second).to_be_visible()

        def clear_of_the_next(opened) -> None:
            expect(opened).to_be_visible()
            box, own, nxt = opened.bounding_box(), second.bounding_box(), third.bounding_box()
            assert box and own and nxt
            assert own["y"] - 1 <= box["y"] and box["y"] + box["height"] <= own["y"] + own["height"] + 1, (
                "The open panel leaves its passage"
            )
            assert box["y"] + box["height"] <= nxt["y"] + 1, "The open panel covers the next passage"
            text = third.get_by_test_id("transcript-text").bounding_box()
            assert text and box["y"] + box["height"] <= text["y"], "The open panel covers the next passage's text"
            assert _no_horizontal_overflow(page), "An open panel overflows"

        marker = second.get_by_test_id("passage-marker")
        marker.click()
        expect(marker).to_have_attribute("aria-expanded", "true")
        clear_of_the_next(second.get_by_test_id("passage-citations"))
        # A disclosure: the same marker collapses it.
        marker.click()
        expect(marker).to_have_attribute("aria-expanded", "false")
        expect(second.get_by_test_id("passage-citations")).to_be_hidden()

        second.get_by_test_id("passage-menu").click()
        clear_of_the_next(page.get_by_test_id("passage-menu-items"))
        page.keyboard.press("Escape")
        expect(page.get_by_test_id("passage-menu-items")).to_be_hidden()

        # The shortcut list opens above the transcript and pushes it down.
        page.get_by_test_id("review-keys-toggle").click()
        keys = page.get_by_test_id("review-keys")
        expect(keys).to_be_visible()
        keys_box, first_box = keys.bounding_box(), first.bounding_box()
        assert keys_box and first_box and keys_box["y"] + keys_box["height"] <= first_box["y"], (
            "The shortcut list covers the transcript"
        )
        # With the list open, Esc on an open marker collapses its panel and leaves the list alone.
        marker.click()
        expect(second.get_by_test_id("passage-citations")).to_be_visible()
        page.keyboard.press("Escape")
        expect(second.get_by_test_id("passage-citations")).to_be_hidden()
        expect(marker).to_be_focused()
        expect(keys).to_be_visible()
        # Esc from the list's own button closes it.
        page.get_by_test_id("review-keys-toggle").focus()
        page.keyboard.press("Escape")
        expect(keys).to_be_hidden()

        page.get_by_test_id("review-toggle").click()
        if viewport_size["width"] <= 1100:
            second.get_by_test_id("review-menu").click()
        clear_of_the_next(second.locator(".sp-review-actions"))

    def test_meetings_block_on_the_issue_fits(
        self, responsive_page: Page, api_client, responsive_project: str, viewport_size: dict
    ):
        from specivo.testing.e2e_base import create_issue

        base = f"/api/v1/projects/{responsive_project}/meetings/{self.number}/"
        issue = create_issue(api_client, responsive_project, "Quoted from the planning meeting")
        linked = api_client.post(
            base + "passage-links/", json={"target": issue["key"], "parts": [{"from": 1, "to": 3}, {"from": 9}]}
        )
        assert linked.status_code == 201, linked.text
        responsive_page.goto(f"/issue/{issue['key']}/")
        block = responsive_page.get_by_test_id("conversation-quotes-block")
        expect(block).to_be_visible()
        expect(block.get_by_test_id("quote-gap")).to_have_count(1)
        assert _no_horizontal_overflow(responsive_page), "The Conversations block overflows"
        box = block.bounding_box()
        assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= viewport_size["width"] + 1

    def test_speaker_screen_fits(self, responsive_page: Page, viewport_size: dict):
        responsive_page.goto(f"/projects/{RESPONSIVE_PROJECT_KEY}/meetings/{self.number}/speakers/")
        rows = responsive_page.get_by_test_id("speaker-row")
        expect(rows.first).to_be_visible()
        assert _no_horizontal_overflow(responsive_page), "Speaker screen has horizontal overflow"
        _buttons_within_viewport(
            responsive_page, ".sp-speaker-row, .sp-speaker-row .sp-btn, .sp-speaker-row input", viewport_size["width"]
        )
        if viewport_size["width"] <= 640:
            # A card per label: the table header is gone and each row is a block.
            expect(responsive_page.locator(".sp-speakers thead")).to_be_hidden()
            assert rows.first.evaluate("el => getComputedStyle(el).display") == "block"


class TestResponsiveMeetingSeries:
    """The series page and the series form fit every viewport."""

    LONG_NAME = "Fortnightly coordination with the regional distribution partners and warehouse operations"

    @pytest.fixture(autouse=True)
    def _series(self, api_client, responsive_project: str) -> None:
        base = f"/api/v1/projects/{responsive_project}/meeting-series/"
        listed = api_client.get(base, params={"q": "Fortnightly"}).json()
        if listed["items"]:
            self.series_id = listed["items"][0]["id"]
            return
        resp = api_client.post(
            base,
            json={
                "name": self.LONG_NAME,
                "dtstart": "2027-01-04T10:00:00",
                "timezone": "Asia/Bangkok",
                "location": "Building C, meeting room on the fourth floor next to the logistics office",
                "recurrence": {"freq": "weekly", "interval": 2, "byday": ["MO", "TH"]},
            },
        )
        assert resp.status_code == 201, resp.text
        self.series_id = resp.json()["id"]

    def test_series_page_fits(self, responsive_page: Page, viewport_size: dict):
        responsive_page.goto(f"/projects/{RESPONSIVE_PROJECT_KEY}/meeting-series/{self.series_id}/")
        expect(responsive_page.get_by_test_id("series-occurrence").first).to_be_visible()
        assert _no_horizontal_overflow(responsive_page), "Series page has horizontal overflow"
        _buttons_within_viewport(
            responsive_page,
            ".page-header-actions .sp-btn, .sp-occurrence-actions .sp-btn, .sp-meeting-aside",
            viewport_size["width"],
        )

    def test_series_list_and_form_fit(self, responsive_page: Page, viewport_size: dict):
        responsive_page.goto(f"/projects/{RESPONSIVE_PROJECT_KEY}/meeting-series/")
        expect(responsive_page.get_by_test_id("series-row").first).to_be_visible()
        assert _no_horizontal_overflow(responsive_page), "Series list has horizontal overflow"
        responsive_page.goto(f"/projects/{RESPONSIVE_PROJECT_KEY}/meeting-series/{self.series_id}/edit/")
        expect(responsive_page.get_by_test_id("series-form")).to_be_visible()
        responsive_page.wait_for_load_state("networkidle")
        expect(responsive_page.get_by_test_id("recurrence-weekdays")).to_be_visible()
        assert _no_horizontal_overflow(responsive_page), "Series form has horizontal overflow"
        _buttons_within_viewport(
            responsive_page,
            ".sp-meeting-form .form-input:visible, .sp-meeting-form .sp-btn, .sp-weekday-btn",
            viewport_size["width"],
        )


class TestResponsiveGlossary:
    """The glossary list and a concept's page (long names, many aliases, a long excerpt) fit every viewport."""

    LONG_NAME = "Single sign-on through the regional identity provider for every partner portal"
    ALIASES = ["SSO", "single sign-on", "OIDC login", "federated login through the partner identity gateway"]
    PASSAGE = "…" + "the partner portal asks for the identity provider again after every redirect " * 2 + "…"

    @pytest.fixture(autouse=True)
    def _concept(self, api_client, responsive_project: str) -> None:
        import asyncio
        import os
        from concurrent.futures import ThreadPoolExecutor

        import asyncpg

        base = f"/api/v1/projects/{responsive_project}/glossary/"
        listed = api_client.get(base, params={"q": "regional identity"}).json()
        if listed["items"]:
            self.concept_id = listed["items"][0]["id"]
            return
        resp = api_client.post(base, json={"name": self.LONG_NAME, "kind": "feature", "aliases": self.ALIASES})
        assert resp.status_code == 201, resp.text
        self.concept_id = resp.json()["id"]
        issue_id = api_client.get(f"/api/v1/projects/{responsive_project}/issues/").json()["items"][0]["id"]
        url = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")

        async def _mention() -> None:
            conn = await asyncpg.connect(url)
            try:
                await conn.execute(
                    "INSERT INTO concept_mentions (concept_id, source_issue_id, passage, span_start, span_end,"
                    " confidence, origin) VALUES ($1, $2, $3, 0, 3, 1.0, 'rule')",
                    self.concept_id,
                    issue_id,
                    self.PASSAGE,
                )
            finally:
                await conn.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(asyncio.run, _mention()).result()

    def test_list_fits(self, responsive_page: Page, viewport_size: dict):
        responsive_page.goto(f"/projects/{RESPONSIVE_PROJECT_KEY}/glossary/")
        expect(responsive_page.get_by_test_id("glossary-row").first).to_be_visible()
        assert _no_horizontal_overflow(responsive_page), "Glossary list has horizontal overflow"
        _buttons_within_viewport(
            responsive_page,
            ".page-header-actions .sp-btn, .sp-glossary-filters .filter-input, .sp-glossary-filters .filter-select,"
            " .sp-glossary-filters .sp-btn, .sp-glossary-entry",
            viewport_size["width"],
        )

    def test_concept_page_fits(self, responsive_page: Page, viewport_size: dict):
        responsive_page.goto(f"/projects/{RESPONSIVE_PROJECT_KEY}/glossary/{self.concept_id}/")
        expect(responsive_page.get_by_test_id("glossary-mention").first).to_be_visible()
        responsive_page.get_by_test_id("glossary-edit-toggle").click()
        expect(responsive_page.get_by_test_id("glossary-edit-form")).to_be_visible()
        assert _no_horizontal_overflow(responsive_page), "Glossary concept page has horizontal overflow"
        _buttons_within_viewport(
            responsive_page,
            ".sp-glossary-head-actions .sp-btn, .sp-glossary-chip, .sp-glossary-alias-add .sp-btn,"
            " .sp-glossary-alias-add .filter-input, .sp-glossary-edit .form-input, .sp-glossary-mention .sp-btn",
            viewport_size["width"],
        )


class TestResponsiveDecisions:
    """The decision list, a decision's page (long title, a link, a supersede) and the form fit every viewport."""

    LONG_TITLE = "Keep one shared PostgreSQL server for reporting and every partner portal's nightly exports"
    STATEMENT = "Reports read from one server. " + "The nightly exports of the partner portals move there too. " * 3

    @pytest.fixture(autouse=True)
    def _decisions(self, api_client, responsive_project: str) -> None:
        base = f"/api/v1/projects/{responsive_project}/decisions/"
        listed = api_client.get(base, params={"q": "partner portal's nightly", "status": "current"}).json()
        if listed["items"]:
            self.number = listed["items"][0]["number"]
            return
        issue = api_client.get(f"/api/v1/projects/{responsive_project}/issues/").json()["items"][0]
        old = api_client.post(base, json={"title": "Use MySQL for reporting", "statement": "One MySQL server."})
        assert old.status_code == 201, old.text
        body = {"title": self.LONG_TITLE, "statement": self.STATEMENT, "rationale": "Fewer servers to run."}
        resp = api_client.post(base, json={**body, "source": issue["key"], "deciders": [{"name": "Board of advisers"}]})
        assert resp.status_code == 201, resp.text
        self.number = resp.json()["number"]
        linked = api_client.post(
            f"{base}{self.number}/links/", json={"link_type": "implemented_by", "target": issue["key"]}
        )
        assert linked.status_code == 201, linked.text
        sup = api_client.post(f"{base}{old.json()['number']}/supersede/", json={"by": self.number})
        assert sup.status_code == 200, sup.text

    def test_list_fits(self, responsive_page: Page, viewport_size: dict):
        responsive_page.goto(f"/projects/{RESPONSIVE_PROJECT_KEY}/decisions/?status=all")
        expect(responsive_page.get_by_test_id("decision-row").first).to_be_visible()
        assert _no_horizontal_overflow(responsive_page), "Decision list has horizontal overflow"
        _buttons_within_viewport(
            responsive_page,
            ".page-header-actions .sp-btn, .sp-decision-filters .filter-input, .sp-decision-filters .filter-select,"
            " .sp-decision-filters .sp-btn, .sp-decision-entry",
            viewport_size["width"],
        )

    def test_decision_page_fits(self, responsive_page: Page, viewport_size: dict):
        responsive_page.goto(f"/projects/{RESPONSIVE_PROJECT_KEY}/decisions/{self.number}/")
        expect(responsive_page.get_by_test_id("decision-link").first).to_be_visible()
        responsive_page.get_by_test_id("decision-supersede-toggle").click()
        expect(responsive_page.get_by_test_id("decision-supersede-form")).to_be_visible()
        assert _no_horizontal_overflow(responsive_page), "Decision page has horizontal overflow"
        _buttons_within_viewport(
            responsive_page,
            ".sp-decision-head-actions .sp-btn, .sp-decision-link .sp-btn, .sp-decision-link-form .sp-btn,"
            " .sp-decision-link-form .filter-input, .sp-decision-supersede-body .sp-btn, .sp-decision-facts",
            viewport_size["width"],
        )

    def test_form_fits(self, responsive_page: Page, viewport_size: dict):
        responsive_page.goto(f"/projects/{RESPONSIVE_PROJECT_KEY}/decisions/{self.number}/edit/")
        expect(responsive_page.get_by_test_id("decision-form")).to_be_visible()
        assert _no_horizontal_overflow(responsive_page), "Decision form has horizontal overflow"
        _buttons_within_viewport(
            responsive_page, ".sp-decision-form .form-input, .sp-decision-form .sp-btn", viewport_size["width"]
        )


def test_knowledge_health_fits_viewport(responsive_page: Page, responsive_project: str, viewport_size: dict) -> None:
    responsive_page.goto(f"/projects/{responsive_project}/knowledge-health/")
    assert _no_horizontal_overflow(responsive_page)
    _buttons_within_viewport(responsive_page, "#sp-knowledge-health-results .sp-btn", viewport_size["width"])
