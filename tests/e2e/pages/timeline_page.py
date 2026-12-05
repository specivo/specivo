"""Page Object Model for the project timeline page (/projects/KEY/timeline/).

The chart is SVG (ECharts' SVG renderer). Each mark's SVG element carries
``ecmeta_sp_mark`` (bar, milestone, open, derived, progress, dep, dep-violated…)
and ``ecmeta_sp_ref`` (the issue key; for a dependency line, the successor's),
so marks are found by kind and key.
"""

from __future__ import annotations

from playwright.sync_api import Locator, Page, expect

#: The kinds of mark that stand for one row each.
ROW_MARKS = ("bar", "milestone", "open", "derived")


class TimelinePage:
    def __init__(self, page: Page) -> None:
        self.page = page
        self.body = page.get_by_test_id("timeline")
        self.chart = page.get_by_test_id("tl-chart")
        self.status = page.get_by_test_id("tl-status")
        self.table = page.get_by_test_id("tl-table")
        self.groups = page.get_by_test_id("tl-groups")
        self.zooms = page.get_by_test_id("tl-zooms")
        self.canvas = page.locator("[data-tl-canvas]")

    def open(self, key: str, query: str = "") -> None:
        self.page.goto(f"/projects/{key}/timeline/" + query)
        expect(self.body).to_be_visible()

    def wait_drawn(self, after: int = 0) -> int:
        """Wait until the chart has been drawn more than *after* times; the count now."""
        self.page.wait_for_function(
            "n => Number(document.querySelector('[data-sp-timeline]')?.getAttribute('data-tl-drawn') || 0) > n",
            arg=after,
        )
        return int(self.chart.get_attribute("data-tl-drawn") or 0)

    def mark(self, kind: str, ref: str | None = None) -> Locator:
        selector = f'[data-tl-canvas] svg [ecmeta_sp_mark="{kind}"]'
        if ref is not None:
            selector += f'[ecmeta_sp_ref="{ref}"]'
        return self.page.locator(selector)

    def row_marks(self) -> Locator:
        return self.page.locator(", ".join(f'[data-tl-canvas] svg [ecmeta_sp_mark="{kind}"]' for kind in ROW_MARKS))

    def mark_of(self, ref: str) -> Locator:
        """The one mark of row *ref*, whatever its shape."""
        return self.page.locator(
            ", ".join(f'[data-tl-canvas] svg [ecmeta_sp_mark="{kind}"][ecmeta_sp_ref="{ref}"]' for kind in ROW_MARKS)
        )

    def box(self, locator: Locator) -> dict[str, float]:
        box = locator.bounding_box()
        assert box, "mark not rendered"
        return box

    def table_refs(self) -> list[str]:
        return self.table.locator('[data-testid="tl-row"]').evaluate_all("rows => rows.map(r => r.dataset.ref)")

    def group_link(self, label: str) -> Locator:
        return self.groups.get_by_role("link", name=label, exact=True)

    def zoom_link(self, label: str) -> Locator:
        return self.zooms.get_by_role("link", name=label, exact=True)

    def view(self) -> dict[str, float] | None:
        """The chart's visible span, as the controller an extension gets reports it."""
        return self.page.evaluate(
            "() => { let v = null; window.spTimeline.onTimeline((c) => { v = c.view(); }); return v; }"
        )

    def zoom_window(self) -> list[float]:
        """The dataZoom window [start, end] in milliseconds (what a redraw keeps)."""
        return self.page.evaluate(
            "() => { const z = document.querySelector('[data-sp-timeline]');"
            " let w = null; window.spTimeline.onTimeline((c) => {"
            " if (c.el === z) { const d = c.state.chart.getOption().dataZoom[0]; w = [d.startValue, d.endValue]; } });"
            " return w; }"
        )

    def tooltip(self) -> Locator:
        return self.page.locator(".sp-tl-tip").last
