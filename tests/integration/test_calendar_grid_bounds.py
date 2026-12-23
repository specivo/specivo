"""The month and week pages stay small however many items overlap.

A provider answers 2,001 spans that cover the whole grid (more than the service's own cap), as a
member could make with that many issues spanning the month. The grids read at most
``GRID_MAX_ITEMS`` of them, draw each item once (capped lanes, the rest counted in "+N more", no
per-day copies for the popover), and say the period was cut.
"""

from __future__ import annotations

from datetime import date
from typing import ClassVar

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.services import calendar_service
from specivo.services.calendar_model import MAX_ITEMS, CalendarItem, CalendarQuery
from specivo.web.calendar_grid import MONTH_LANES, WEEK_LANES
from specivo.web.calendar_view import GRID_MAX_ITEMS
from tests.integration.calendar_html import POPOVER_HEADERS, bars, cells, grid_templates, item_refs, parse
from tests.integration.calendar_world import CalendarWorld, build_calendar_world, frozen_now  # noqa: F401
from tests.integration.test_calendar_grids import get, project_url

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: The kind of the stand-in items (not a real one, so the real providers stay as they are).
LOAD = "load_span"
#: A page this size or larger means items are drawn again per day (before the fix: tens of MB).
MAX_BYTES = 1_500_000


class _Spans:
    """2,001 all-day spans over 29 Nov 2026 to 9 Jan 2027, in the home project."""

    kinds: ClassVar[frozenset[str]] = frozenset({LOAD})

    def __init__(self, key: str) -> None:
        self.key = key

    async def items(self, query: CalendarQuery) -> list[CalendarItem]:
        return [
            CalendarItem(
                kind=LOAD,
                title=f"Overlapping span {n}",
                url=f"/projects/{self.key}/issues/",
                project_key=self.key,
                start=date(2026, 11, 29),
                end=date(2027, 1, 9),
                ref=f"{self.key}-{90000 + n}",
                source_id=90000 + n,
            )
            for n in range(MAX_ITEMS + 1)
        ]


@pytest.fixture
async def cw(db_session: AsyncSession, frozen_now, monkeypatch: pytest.MonkeyPatch) -> CalendarWorld:  # noqa: F811
    world = await build_calendar_world(db_session, "CGB")
    monkeypatch.setattr(calendar_service, "_PROVIDERS", [*calendar_service._PROVIDERS, _Spans(world.home.key)])
    return world


@pytest.mark.parametrize(("view", "lanes"), [("month", MONTH_LANES), ("week", WEEK_LANES)])
async def test_a_grid_of_overlapping_spans_stays_small(
    client: AsyncClient, cw: CalendarWorld, view: str, lanes: int
) -> None:
    query = f"view={view}&date=2026-12-16&kinds={LOAD}"
    resp = await get(client, cw.alex, project_url(cw, query))
    assert resp.status_code == 200
    html = resp.text
    assert len(html.encode()) < MAX_BYTES, len(html)
    grid = cells(html)
    assert len(grid) == (35 if view == "month" else 7)
    for day, cell in grid.items():
        # Every cell holds the items the grid kept, draws its capped lanes and counts the rest.
        assert cell.attrs["data-count"] == str(GRID_MAX_ITEMS), day
        assert len(bars(cell)) == lanes, day
        (more,) = cell.find_all(data_testid="cal-more-link")
        assert more.all_text().startswith(f"+{GRID_MAX_ITEMS - lanes} more"), day
    tree = parse(html)
    # Each kept item is listed once, in the selected day's list; the cut is said.
    assert len(tree.find_all(data_testid="cal-item")) == GRID_MAX_ITEMS
    assert tree.find_all(data_testid="cal-truncated")
    assert not grid_templates(html)

    popover = await get(client, cw.alex, project_url(cw, f"view={view}&date=2026-12-20&kinds={LOAD}"), POPOVER_HEADERS)
    assert popover.status_code == 200 and len(popover.content) < MAX_BYTES
    assert len(item_refs(parse(popover.text))) == GRID_MAX_ITEMS
    # The popover's answer has no banner of its own around it: it says the cut itself.
    assert parse(popover.text).find_all(data_testid="cal-daylist-truncated")


async def test_the_agenda_keeps_the_services_cap(client: AsyncClient, cw: CalendarWorld) -> None:
    resp = await get(client, cw.alex, project_url(cw, f"date=2026-12-16&days=7&kinds={LOAD}"))
    assert resp.status_code == 200
    assert len(parse(resp.text).find_all(data_testid="cal-item", data_kind=LOAD)) == MAX_ITEMS
