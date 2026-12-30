"""The calendar pages: My calendar (``/calendar/``) and a project's calendar (``/projects/KEY/calendar/``).

The world is :mod:`tests.integration.calendar_world`, "now" fixed at
2026-12-02T18:00Z: 3 December for Alex (Bangkok), 2 December for Priya (UTC).
Alex is a member who edits, Priya a viewer, Omar a member of the hidden
project only. Hidden things are checked to be absent from the whole HTML.
"""

from __future__ import annotations

import re

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.project import EnabledModule
from specivo.models.user import User
from specivo.models.version import Version
from specivo.services import calendar_service
from specivo.services.auth_service import _make_access_token
from tests.integration.calendar_world import (  # noqa: F401
    HIDDEN_PRED,
    SECRET,
    SECRET_PATTERN,
    CalendarWorld,
    build_calendar_world,
    dated,
    dec,
    frozen_now,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

MY = "/calendar/"
HX = {"HX-Request": "true", "HX-Target": "sp-calendar"}


@pytest.fixture
async def cw(db_session: AsyncSession, frozen_now) -> CalendarWorld:  # noqa: F811
    return await build_calendar_world(db_session, "CPG")


def project_url(cw: CalendarWorld) -> str:
    return f"/projects/{cw.home.key}/calendar/"


async def get(client: AsyncClient, user: User | None, url: str, headers: dict[str, str] | None = None) -> Response:
    cookies = {"access_token": _make_access_token(user, get_settings())} if user is not None else {}
    return await client.get(url, cookies=cookies, headers=headers or {}, follow_redirects=False)


def day_section(html: str, day: str) -> str:
    """The HTML of the day section *day* (ISO), or "" when the page has no such day."""
    match = re.search(rf'<section class="sp-cal-day[^"]*"[^>]*data-day="{day}">(.*?)</section>', html, re.S)
    return match.group(1) if match else ""


def overdue_section(html: str) -> str:
    match = re.search(r'<section class="sp-cal-overdue".*?</section>', html, re.S)
    return match.group(0) if match else ""


def item_refs(html: str) -> list[str]:
    return re.findall(r'data-testid="cal-item" data-kind="[a-z_]+" data-ref="([A-Z0-9-]+)"', html)


def hrefs(html: str, testid: str) -> str:
    match = re.search(rf'<a [^>]*href="([^"]+)"[^>]*data-testid="{testid}"', html)
    assert match, testid
    return match.group(1).replace("&amp;", "&")


# ---------------------------------------------------------------------------
# Access
# ---------------------------------------------------------------------------


async def test_signed_out_visitors_go_to_login(client: AsyncClient, cw: CalendarWorld) -> None:
    for url in (MY, project_url(cw)):
        resp = await get(client, None, url)
        assert resp.status_code == 302
        assert "/login" in resp.headers["location"]


async def test_member_and_viewer_open_the_project_calendar(client: AsyncClient, cw: CalendarWorld) -> None:
    for user in (cw.alex, cw.priya):
        resp = await get(client, user, project_url(cw))
        assert resp.status_code == 200, resp.text
        assert "<h1>Calendar</h1>" in resp.text
        assert 'data-testid="sidebar-project-calendar"' in resp.text


async def test_non_member_and_unknown_project_get_the_same_404(client: AsyncClient, cw: CalendarWorld) -> None:
    hidden = await get(client, cw.omar, project_url(cw))
    unknown = await get(client, cw.omar, "/projects/NOSUCHKEY/calendar/")
    assert hidden.status_code == unknown.status_code == 404
    assert cw.home.name not in hidden.text
    assert hidden.text.replace(cw.home.key, "K") == unknown.text.replace("NOSUCHKEY", "K")


async def test_a_member_without_view_issues_gets_404(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    from tests.integration.calendar_world import member

    await member(db_session, cw.omar, cw.home, ["view_wiki"])
    resp = await get(client, cw.omar, project_url(cw))
    assert resp.status_code == 404
    assert "Payment retries" not in resp.text


# ---------------------------------------------------------------------------
# My calendar: two weeks by day, overdue first, the reader's time zone
# ---------------------------------------------------------------------------


async def test_my_calendar_lists_two_weeks_by_day_with_overdue_first(client: AsyncClient, cw: CalendarWorld) -> None:
    html = (await get(client, cw.alex, MY)).text

    assert 'data-testid="sidebar-calendar"' in html and "sidebar-item active" in html
    assert re.search(r'<time datetime="2026-12-03">.*?<time datetime="2026-12-16">', html, re.S)
    days = re.findall(r'data-testid="cal-day" data-day="([0-9-]+)"', html)
    assert days == sorted(days) and days[0] >= "2026-12-03" and days[-1] <= "2026-12-16"
    assert html.index('data-testid="cal-overdue"') < html.index('data-testid="cal-day"')
    # Open issues due before today, oldest first (1 Dec is already past in Bangkok).
    assert item_refs(overdue_section(html)) == [cw.key("long_overdue"), cw.key("on_version_date")]
    assert "Due Nov 28, 2026" in overdue_section(html)
    assert cw.key("late_for_version") in item_refs(day_section(html, "2026-12-05"))
    # Priya's issues are not on Alex's calendar; the generated 21 Dec issue is past the two weeks.
    assert cw.key("due_dec_2") not in html
    assert cw.key("generated") not in html
    # Items of several projects: each names its project.
    assert '<span class="sp-cal-project">' in html


async def test_today_and_overdue_follow_the_readers_time_zone(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    # 2026-12-02T18:00Z is 3 Dec in Bangkok: an issue due 2 Dec is already overdue for Alex.
    await dated(db_session, cw, "Send the quarterly summary", None, dec(2), assignee=cw.alex)
    alex = (await get(client, cw.alex, MY)).text
    today = day_section(alex, "2026-12-03")
    assert 'class="sp-cal-rel">Today<' in today
    assert "Send the quarterly summary" in overdue_section(alex)
    assert not day_section(alex, "2026-12-02")

    # For Priya in UTC it is still 2 Dec: her issue due 2 Dec is today's, not overdue.
    priya = (await get(client, cw.priya, project_url(cw))).text
    assert 'class="sp-cal-rel">Today<' in day_section(priya, "2026-12-02")
    assert cw.key("due_dec_2") in item_refs(day_section(priya, "2026-12-02"))
    assert cw.key("due_dec_2") not in item_refs(overdue_section(priya))


async def test_day_headings_follow_the_readers_locale(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    english = day_section((await get(client, cw.alex, MY)).text, "2026-12-05")
    assert "Sat, December 5" in english
    await db_session.execute(update(User).where(User.id == cw.alex.id).values(language="th"))
    await db_session.commit()
    thai = day_section((await get(client, cw.alex, MY)).text, "2026-12-05")
    assert "ธันวาคม" in thai
    assert "December" not in thai


# ---------------------------------------------------------------------------
# Markers, semantics, escaping
# ---------------------------------------------------------------------------


async def test_markers_say_their_reason_with_a_text_alternative(client: AsyncClient, cw: CalendarWorld) -> None:
    html = (await get(client, cw.alex, MY)).text
    late = day_section(html, "2026-12-05")
    assert '<span class="sp-cal-marker sp-cal-marker-risk" data-marker="due_after_version">' in late
    assert re.search(r'<span class="sp-visually-hidden">At risk: </span>Due after version 1\.4\.0 \(Dec 1\)', late)
    sprint = day_section(html, "2026-12-06")
    assert "Due after Sprint 12 ends (Dec 4)" in sprint
    # The overdue group says the due date instead of repeating "Overdue" on each row.
    assert "sp-cal-marker-overdue" not in overdue_section(html)


async def test_headings_per_day_and_list_semantics(client: AsyncClient, cw: CalendarWorld) -> None:
    html = (await get(client, cw.alex, MY)).text
    assert html.count("<h1>") == 1
    assert re.search(r'<h2 class="sp-cal-range" id="sp-cal-range" tabindex="-1"', html)
    assert '<h3 class="sp-cal-overdue-h" id="sp-cal-overdue-h">Overdue' in html
    for day in re.findall(r'data-testid="cal-day" data-day="([0-9-]+)"', html):
        section = day_section(html, day)
        assert f'<h3 class="sp-cal-day-h" id="sp-cal-day-{day}" tabindex="-1">' in section
        assert '<ul class="sp-cal-list">' in section and '<li class="sp-cal-item' in section
    # Kind icons are decorative; the kind is said in text.
    assert '<span class="sp-cal-kind-text">Due</span>' in html
    assert re.search(r'<svg class="sp-cal-kind-icon"[^>]*aria-hidden="true"', html)


async def test_names_are_escaped(client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld) -> None:
    await db_session.execute(update(Version).where(Version.id == cw.version.id).values(name="<b>1.4.0</b>"))
    await db_session.commit()
    await dated(db_session, cw, '<img src=x onerror="alert(1)">', None, dec(7), assignee=cw.alex)
    html = (await get(client, cw.alex, MY)).text
    assert "<b>1.4.0</b>" not in html and "&lt;b&gt;1.4.0&lt;/b&gt;" in html
    assert "<img src=x" not in html and "&lt;img src=x" in html


# ---------------------------------------------------------------------------
# Visibility
# ---------------------------------------------------------------------------


async def test_private_issues_of_others_are_absent_from_the_html(client: AsyncClient, cw: CalendarWorld) -> None:
    for url in (project_url(cw), project_url(cw) + "?days=84", project_url(cw) + "?kinds=issue_due&kinds=recurring"):
        html = (await get(client, cw.priya, url)).text
        assert SECRET not in html
        assert cw.key("private") not in html
        assert HIDDEN_PRED not in html
        assert SECRET_PATTERN not in html
    # Alex sees his own private issue.
    assert SECRET in (await get(client, cw.alex, project_url(cw))).text


# ---------------------------------------------------------------------------
# URL state, filters, htmx
# ---------------------------------------------------------------------------


async def test_kinds_filter_changes_the_list_and_stays_in_the_links(client: AsyncClient, cw: CalendarWorld) -> None:
    html = (await get(client, cw.priya, project_url(cw) + "?kinds=version&kinds=sprint")).text
    kinds = set(re.findall(r'data-testid="cal-item" data-kind="([a-z_]+)"', html))
    assert kinds == {"sprint"}  # 1.4.0 (1 Dec) is before Priya's two weeks; Sprint 12 runs into them
    assert 'name="kinds" value="version" checked' in html
    assert 'name="kinds" value="issue_due">' in html
    assert "kinds=version&kinds=sprint" in hrefs(html, "cal-next")
    assert 'data-testid="cal-overdue"' not in html
    # Comma-separated works too; unknown kinds are dropped.
    again = await get(client, cw.priya, project_url(cw) + "?kinds=version,sprint,bogus")
    assert again.status_code == 303
    assert again.headers["location"] == project_url(cw) + "?kinds=version&kinds=sprint"


async def test_ticking_every_kind_is_no_filter(client: AsyncClient, cw: CalendarWorld) -> None:
    every = "&".join(
        f"kinds={k}" for k in ("meeting", "request", "issue_due", "issue_start", "version", "sprint", "recurring")
    )
    resp = await get(client, cw.alex, f"{MY}?{every}", HX)
    assert resp.headers["HX-Push-Url"] == MY
    assert 'data-testid="cal-clear"' not in resp.text


async def test_assignee_filter_narrows_and_reloads_the_same(client: AsyncClient, cw: CalendarWorld) -> None:
    url = project_url(cw) + f"?assignee={cw.alex.login}"
    html = (await get(client, cw.priya, url)).text
    refs = set(item_refs(html))
    assert cw.key("late_for_version") in refs
    assert not refs & {cw.key("due_dec_2"), cw.key("predecessor")}
    assert 'data-filter-chip="assignee"' in html
    assert f'name="assignee" value="{cw.alex.login}"' in html
    assert f"assignee={cw.alex.login}" in hrefs(html, "cal-next")
    # The same URL again gives the same list; "me" and the typed text field work too.
    assert item_refs((await get(client, cw.priya, url)).text) == item_refs(html)
    typed = await get(client, cw.priya, project_url(cw) + "?assignee_text=me")
    assert typed.headers["location"] == project_url(cw) + "?assignee=me"
    mine = (await get(client, cw.priya, typed.headers["location"])).text
    assert cw.key("due_dec_2") in item_refs(mine) and cw.key("late_for_version") not in item_refs(mine)
    # My calendar takes no assignee.
    assert (await get(client, cw.alex, MY + "?assignee=x")).headers["location"] == MY


async def test_hidden_and_unknown_assignees_read_the_same(client: AsyncClient, cw: CalendarWorld) -> None:
    hidden = (await get(client, cw.priya, project_url(cw) + f"?assignee={cw.omar.login}")).text
    unknown = (await get(client, cw.priya, project_url(cw) + "?assignee=zz_nobody")).text
    assert 'data-testid="cal-assignee-unknown"' in hidden

    def same(html: str, login: str) -> str:
        # The CSRF token differs per answer.
        return re.sub(r"[0-9a-f]{32}\.[0-9a-f]{32}", "", html.replace(login, "X"))

    assert same(hidden, cw.omar.login) == same(unknown, "zz_nobody")
    # The filter is dropped: everyone's items are listed.
    assert cw.key("due_dec_2") in item_refs(hidden) and cw.key("late_for_version") in item_refs(hidden)


async def test_htmx_body_and_full_page_list_the_same_items(client: AsyncClient, cw: CalendarWorld) -> None:
    url = project_url(cw) + "?date=2026-12-01&kinds=issue_due"
    full = await get(client, cw.alex, url)
    body = await get(client, cw.alex, url, HX)
    assert full.status_code == body.status_code == 200
    assert "<html" in full.text and "<html" not in body.text
    assert body.text.lstrip().startswith('<div id="sp-calendar"')
    assert item_refs(body.text) == item_refs(full.text) and item_refs(full.text)
    assert body.headers["HX-Push-Url"] == url
    assert "HX-Push-Url" not in full.headers
    for resp in (full, body):
        assert "HX-Request" in resp.headers["Vary"] and "HX-Target" in resp.headers["Vary"]
        assert resp.headers["Cache-Control"] == "private, no-store"
    # An htmx request aimed elsewhere (a boosted link from another page) gets the whole page.
    elsewhere = await get(client, cw.alex, url, {"HX-Request": "true", "HX-Target": "main"})
    assert "<html" in elsewhere.text and "HX-Push-Url" not in elsewhere.headers
    # A history restore gets the whole page.
    restore = await get(client, cw.alex, url, {**HX, "HX-History-Restore-Request": "true"})
    assert "<html" in restore.text


async def test_pager_links_work_without_javascript(client: AsyncClient, cw: CalendarWorld) -> None:
    html = (await get(client, cw.alex, MY)).text
    assert hrefs(html, "cal-next") == "/calendar/?date=2026-12-17"
    assert hrefs(html, "cal-prev") == "/calendar/?date=2026-11-19"
    assert hrefs(html, "cal-today") == "/calendar/"
    assert hrefs(html, "cal-more") == "/calendar/?days=28"
    nxt = (await get(client, cw.alex, hrefs(html, "cal-next"))).text
    assert re.search(r'<time datetime="2026-12-17">.*?<time datetime="2026-12-30">', nxt, re.S)
    assert cw.key("generated") in item_refs(day_section(nxt, "2026-12-21"))
    assert hrefs(nxt, "cal-today") == "/calendar/"
    more = (await get(client, cw.alex, hrefs(html, "cal-more"))).text
    assert cw.key("generated") in item_refs(more)
    assert hrefs(more, "cal-more") == "/calendar/?days=42"
    # The filter form is a plain GET form carrying the period.
    nxt_form = re.search(r'<form class="sp-form-row sp-cal-filters" method="get" action="/calendar/"', nxt)
    assert nxt_form and '<input type="hidden" name="date" value="2026-12-17">' in nxt


async def test_bad_parameters_fall_back_to_the_defaults(client: AsyncClient, cw: CalendarWorld) -> None:
    resp = await get(client, cw.alex, MY + "?date=not-a-date&days=999&kinds=bogus&view=year", HX)
    assert resp.status_code == 200
    assert resp.headers["HX-Push-Url"] == MY
    assert '<a class="sp-cal-view" href="/calendar/?view=month" data-view="month">Month</a>' in resp.text
    assert 'aria-current="page" data-view="agenda"' in resp.text
    plain = await get(client, cw.alex, MY + "?date=0001-01-01&days=0")
    assert plain.status_code == 303 and plain.headers["location"] == MY


# ---------------------------------------------------------------------------
# States
# ---------------------------------------------------------------------------


async def test_empty_period(client: AsyncClient, cw: CalendarWorld) -> None:
    # Due dates only: Alex's weekly recurring task would fill any period.
    html = (await get(client, cw.alex, MY + "?date=2027-06-01&kinds=issue_due")).text
    assert 'data-testid="cal-empty"' in html
    assert "Nothing else scheduled in this period" in html
    # Overdue issues are due before today, whatever period is shown.
    assert cw.key("long_overdue") in item_refs(overdue_section(html))


async def test_empty_period_without_overdue(client: AsyncClient, cw: CalendarWorld) -> None:
    html = (await get(client, cw.priya, MY + "?date=2027-06-01")).text
    assert 'data-testid="cal-empty"' in html and 'data-testid="cal-overdue"' not in html
    assert "Nothing scheduled<" in html


async def test_project_with_issue_tracking_off_shows_the_empty_state(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    await db_session.execute(
        delete(EnabledModule).where(EnabledModule.project_id == cw.home.id, EnabledModule.name == "issue_tracking")
    )
    await db_session.commit()
    resp = await get(client, cw.alex, project_url(cw))
    assert resp.status_code == 200
    assert "Issue tracking is turned off in this project" in resp.text
    assert not item_refs(resp.text)


async def test_truncated_banner(client: AsyncClient, cw: CalendarWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(calendar_service, "MAX_ITEMS", 2)
    html = (await get(client, cw.alex, MY)).text
    assert 'data-testid="cal-truncated"' in html
    assert len(re.findall(r'data-testid="cal-item"', html)) == 2 + 2  # two items plus the two overdue ones


async def test_subscribe_links_to_the_feeds_form(client: AsyncClient, cw: CalendarWorld) -> None:
    mine = (await get(client, cw.alex, MY)).text
    assert 'href="/my/calendar-feeds/?scope=me#new-feed"' in mine
    project = (await get(client, cw.alex, project_url(cw))).text
    assert f'href="/my/calendar-feeds/?scope=project&amp;project={cw.home.key}#new-feed"' in project


async def test_a_plain_form_submit_lands_on_the_canonical_url(client: AsyncClient, cw: CalendarWorld) -> None:
    every = "&".join(
        f"kinds={k}" for k in ("meeting", "request", "issue_due", "issue_start", "version", "sprint", "recurring")
    )
    resp = await get(client, cw.alex, f"{MY}?date=2026-12-17&{every}&assignee_text=")
    assert resp.status_code == 303
    assert resp.headers["location"] == MY + "?date=2026-12-17"
    # The canonical URL itself is answered, not redirected again.
    assert (await get(client, cw.alex, resp.headers["location"])).status_code == 200


async def test_the_body_carries_a_summary_for_screen_readers(client: AsyncClient, cw: CalendarWorld) -> None:
    html = (await get(client, cw.alex, MY, HX)).text
    summary = re.search(r"<p class=\"sp-visually-hidden\" data-sp-cal-summary>(.*?)</p>", html, re.S)
    assert summary and re.search(r"\d+ days with items, 2 overdue issues\.", summary.group(1))
    page = (await get(client, cw.alex, MY)).text
    assert '<div id="sp-cal-status" class="sp-visually-hidden" role="status" aria-atomic="true"' in page
