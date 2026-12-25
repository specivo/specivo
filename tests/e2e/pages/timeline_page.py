"""Page Object Model for the project timeline page (/projects/KEY/timeline/).

The chart is SVG (ECharts' SVG renderer). Each mark's SVG element carries
``ecmeta_sp_mark`` (bar, milestone, open, derived, progress, dep, dep-violated…)
and ``ecmeta_sp_ref`` (the issue key; for a dependency line, the successor's),
so marks are found by kind and key.

Rescheduling: a bar is dragged with the mouse API on its SVG element
(:meth:`TimelinePage.drag`); the keyboard stand-ins of the bars are
``tl-proxy`` buttons, the table's "Edit dates" buttons ``tl-edit-dates``, and
the date form lives in the ``tl-dates-dialog``.
"""

from __future__ import annotations

from playwright.sync_api import Locator, Page, expect

DAY_MS = 86_400_000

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
        self.pan = page.get_by_test_id("tl-pan")
        self.live = page.get_by_test_id("tl-live")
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

    def pan_button(self, label: str) -> Locator:
        """A pan button of the toolbar: Earlier, Today or Later."""
        return self.pan.get_by_role("button", name=label, exact=True)

    def view(self) -> dict[str, float] | None:
        """The chart's visible span, as the controller an extension gets reports it."""
        return self.page.evaluate("() => { const c = window.spTimeline.controllers()[0]; return c ? c.view() : null; }")

    def zoom_window(self) -> list[float]:
        """The dataZoom window [start, end] in milliseconds (what a redraw keeps)."""
        return self.page.evaluate(
            "() => { const z = document.querySelector('[data-sp-timeline]');"
            " const c = window.spTimeline.controllers().find((x) => x.el === z);"
            " if (!c || !c.state.chart) return null;"
            " const d = c.state.chart.getOption().dataZoom[0]; return [d.startValue, d.endValue]; }"
        )

    def wait_panned(self, before: list[float]) -> None:
        """Wait until the dataZoom window is no longer *before* (zoom_window()): a press-and-move panned the chart.

        The positive signal that the chart handled the gesture, before a test asserts that nothing else happened.
        """
        self.page.wait_for_function(
            "([a, b]) => { const z = document.querySelector('[data-sp-timeline]');"
            " const c = window.spTimeline.controllers().find((x) => x.el === z);"
            " if (!c || !c.state.chart) return false;"
            " const d = c.state.chart.getOption().dataZoom[0]; return d.startValue !== a || d.endValue !== b; }",
            arg=before,
        )

    def today_ms(self) -> float:
        """The chart's today (the start of the day, in the reader's time zone, as UTC milliseconds)."""
        return self.page.evaluate("() => window.spTimeline.controllers()[0].state.model.todayMs")

    def tooltip(self) -> Locator:
        return self.page.locator(".sp-tl-tip").last

    # --- rescheduling ------------------------------------------------------

    def show_span(self, first_day: str, last_day: str) -> None:
        """Show the days *first_day* to *last_day* (ISO) on the chart, whatever today is."""
        self.page.evaluate(
            """([a, b]) => { const z = document.querySelector('[data-sp-timeline]');
            window.spTimeline.onTimeline((c) => { if (c.el !== z) return;
              c.state.chart.dispatchAction({type: 'dataZoom', dataZoomIndex: 0,
                startValue: Date.parse(a + 'T00:00:00Z'), endValue: Date.parse(b + 'T00:00:00Z') + 86400000}); }); }""",
            [first_day, last_day],
        )

    def per_day(self) -> float:
        """Pixels per day of the chart's visible span."""
        view = self.view()
        assert view, "no chart"
        return view["width"] * DAY_MS / (view["end"] - view["start"])

    def drag(self, locator: Locator, days: float, at: str = "middle") -> None:
        """Drag the mark *locator* by *days* (pixels of whole days) from its *at* (middle, start or end)."""
        box = self.box(locator)
        x = {"middle": box["x"] + box["width"] / 2, "start": box["x"] + 2, "end": box["x"] + box["width"] - 2}[at]
        y = box["y"] + box["height"] / 2
        self.page.mouse.move(x, y)
        self.page.mouse.down()
        self.page.mouse.move(x + days * self.per_day(), y, steps=12)
        self.page.mouse.up()

    def proxy(self, ref: str) -> Locator:
        return self.page.locator(f'[data-testid="tl-proxy"][data-tl-proxy="{ref}"]')

    def row(self, ref: str) -> Locator:
        return self.table.locator(f'tr[data-ref="{ref}"]')

    def edit_dates(self, ref: str) -> Locator:
        return self.page.locator(f'[data-sp-tl-edit="{ref}"]')
