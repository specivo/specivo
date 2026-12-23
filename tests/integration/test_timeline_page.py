"""The project timeline page (``/projects/KEY/timeline/``): access, the table, the chart element, states.

The world is :mod:`tests.integration.timeline_world`, "now" fixed at
2026-12-02T18:00Z (3 December in Bangkok). Alex is a member who edits,
Priya a viewer, Omar a member of the hidden project only. The issues mix the
shapes on purpose: both dates, a due date only, a start date only, a parent
whose dates come from its children, and one without dates. Hidden things are
checked to be absent from the whole HTML.
"""

from __future__ import annotations

import re
from html import unescape

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.time_window import TimeWindow
from specivo.models.issue import Issue
from specivo.models.project import EnabledModule
from specivo.models.user import User
from specivo.models.version import Version
from specivo.services import calendar_service
from specivo.services.auth_service import _make_access_token
from tests.integration.calendar_world import member
from tests.integration.timeline_world import NOW, TimelineWorld, build_timeline_world, dated, dec, precedes

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

HX = {"HX-Request": "true", "HX-Target": "sp-timeline"}
DECEMBER = "since=2026-12-01&until=2026-12-31"


@pytest.fixture
async def tw(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> TimelineWorld:
    monkeypatch.setattr(calendar_service, "utc_now", lambda: NOW)
    monkeypatch.setattr("specivo.services.timeline_service.utc_now", lambda: NOW)
    return await build_timeline_world(db_session, "TLP")


@pytest.fixture
async def issues(db_session: AsyncSession, tw: TimelineWorld) -> dict[str, Issue]:
    """Every shape: both dates, due only, start only, a parent with a child, a violated link, no dates."""
    made = {
        "found": await dated(db_session, tw, "Lay the foundation", dec(1), dec(6), fixed_version_id=tw.v19.id),
        "walls": await dated(
            db_session, tw, "Raise the walls", dec(5), dec(9), fixed_version_id=tw.v19.id, assignee=tw.alex
        ),
        "launch": await dated(db_session, tw, "Launch day", None, dec(20), fixed_version_id=tw.v20.id),
        "survey": await dated(db_session, tw, "Survey the site", dec(2), None),
        "loose": await dated(db_session, tw, "Write the FAQ", None, None),
    }
    made["roof"] = await dated(db_session, tw, "Roof", None, None)
    made["tiles"] = await dated(db_session, tw, "Order the tiles", dec(10), dec(12), parent=made["roof"])
    await precedes(db_session, made["found"], made["walls"], 0)
    return made


async def get(client: AsyncClient, user: User | None, url: str, headers: dict[str, str] | None = None) -> Response:
    cookies = {"access_token": _make_access_token(user, get_settings())} if user is not None else {}
    return await client.get(url, cookies=cookies, headers=headers or {}, follow_redirects=False)


def page_url(tw: TimelineWorld, query: str = "") -> str:
    return f"/projects/{tw.home.key}/timeline/" + (f"?{query}" if query else "")


def table_refs(html: str) -> list[str]:
    return re.findall(r'data-testid="tl-row" data-ref="([A-Z0-9-]+)"', html)


def row_html(html: str, ref: str) -> str:
    match = re.search(rf'<tr [^>]*data-ref="{ref}".*?</tr>', html, re.S)
    assert match, ref
    return match.group(0)


def endpoint(html: str) -> str:
    match = re.search(r'data-endpoint="([^"]+)"', html)
    assert match
    return unescape(match.group(1))


# ---------------------------------------------------------------------------
# Access
# ---------------------------------------------------------------------------


async def test_member_and_viewer_open_the_page(client: AsyncClient, tw: TimelineWorld, issues) -> None:
    for user in (tw.alex, tw.priya):
        resp = await get(client, user, page_url(tw, DECEMBER))
        assert resp.status_code == 200, resp.text
        html = resp.text
        assert "<h1>Timeline</h1>" in html
        assert resp.headers["cache-control"] == "private, no-store"
        # The sidebar entry, marked as the current page, next to the project calendar.
        assert re.search(
            r'class="sidebar-item active" aria-current="page" href="/projects/TLP\w*/timeline/" '
            r'data-testid="sidebar-project-timeline"',
            html,
        )
        assert html.index('data-testid="sidebar-project-calendar"') < html.index(
            'data-testid="sidebar-project-timeline"'
        )


async def test_signed_out_visitors_go_to_login(client: AsyncClient, tw: TimelineWorld) -> None:
    resp = await get(client, None, page_url(tw))
    assert resp.status_code == 302
    assert "/login" in resp.headers["location"]


async def test_non_member_and_unknown_project_get_the_same_404(client: AsyncClient, tw: TimelineWorld, issues) -> None:
    hidden = await get(client, tw.omar, page_url(tw))
    unknown = await get(client, tw.omar, "/projects/NOSUCHKEY/timeline/")
    assert hidden.status_code == unknown.status_code == 404
    assert tw.home.name not in hidden.text and "Lay the foundation" not in hidden.text
    assert hidden.text.replace(tw.home.key, "K") == unknown.text.replace("NOSUCHKEY", "K")


async def test_a_member_without_view_issues_gets_404(
    client: AsyncClient, db_session: AsyncSession, tw: TimelineWorld, issues
) -> None:
    await member(db_session, tw.omar, tw.home, ["view_wiki"])
    resp = await get(client, tw.omar, page_url(tw))
    assert resp.status_code == 404
    assert "Lay the foundation" not in resp.text


# ---------------------------------------------------------------------------
# The table and the chart element
# ---------------------------------------------------------------------------


async def test_the_table_lists_the_endpoints_rows_in_its_order(
    client: AsyncClient, tw: TimelineWorld, issues: dict[str, Issue]
) -> None:
    html = (await get(client, tw.alex, page_url(tw, DECEMBER))).text
    api = (
        await client.get(
            f"/api/v1/projects/{tw.home.key}/timeline/?{DECEMBER}",
            headers={"Authorization": f"Bearer {_make_access_token(tw.alex, get_settings())}"},
        )
    ).json()

    assert table_refs(html) == [row["ref"] for row in api["rows"]]
    # Every shape is there, and the parent comes before its child.
    shapes = dict(re.findall(r'data-ref="([A-Z0-9-]+)" data-shape="(\w+)"', html))
    assert shapes[issues["found"].display_key] == "bar"
    assert shapes[issues["launch"].display_key] == "milestone"
    assert shapes[issues["survey"].display_key] == "open"
    refs = table_refs(html)
    assert refs.index(issues["roof"].display_key) < refs.index(issues["tiles"].display_key)
    assert "sp-tl-row-child" in row_html(html, issues["tiles"].display_key)
    assert ">Parent</span>" in row_html(html, issues["roof"].display_key)
    # The dates, and "None" for the missing one.
    launch = row_html(html, issues["launch"].display_key)
    assert '<time datetime="2026-12-20">' in launch and "None" in launch
    # Group headings: versions by date, then the rows without one.
    headings = re.findall(r'<th scope="rowgroup" role="rowheader" colspan="\d+">([^<]+)</th>', html)
    assert headings == ["1.9", "2.0", "No version"]
    # The issue without dates is unscheduled, never a row.
    assert issues["loose"].display_key not in refs
    assert re.search(rf'id="sp-tl-unscheduled".*{issues["loose"].display_key}', html, re.S)
    assert '<th scope="col" role="columnheader">Key</th>' in html
    assert '<th scope="col" role="columnheader">Markers</th>' in html


async def test_the_chart_element_carries_the_endpoint_with_the_same_filters(
    client: AsyncClient, tw: TimelineWorld, issues
) -> None:
    html = (await get(client, tw.alex, page_url(tw, f"group=assignee&zoom=month&status=open&{DECEMBER}"))).text

    assert endpoint(html) == (
        f"/api/v1/projects/{tw.home.key}/timeline/?group=assignee&status=open&since=2026-12-01&until=2026-12-31"
    )
    assert 'data-zoom="month"' in html and 'data-grouping="assignee"' in html
    assert re.search(
        r'data-tl-canvas role="img" '
        r'aria-label="Timeline chart of the issues listed in the table “Issues on the timeline”"',
        html,
    )
    assert re.search(r'<script src="/static/dist/js/timeline\.min[.\w]*\.js" defer></script>', html)
    # The zoom link of the current preset is marked, the others keep the filters.
    assert re.search(r'aria-current="true" data-tl-zoom="month"', html)


async def test_a_violated_dependency_is_said_in_words(
    client: AsyncClient, tw: TimelineWorld, issues: dict[str, Issue]
) -> None:
    html = (await get(client, tw.alex, page_url(tw, DECEMBER))).text

    walls = row_html(html, issues["walls"].display_key)
    assert f"Starts before {issues['found'].display_key} ends" in walls
    # In place of the calendar's marker for the same predecessor, not beside it.
    assert "is due (" not in walls
    assert "Starts before" not in row_html(html, issues["found"].display_key)


async def test_the_table_says_what_the_chart_draws(
    client: AsyncClient, db_session: AsyncSession, tw: TimelineWorld, issues: dict[str, Issue]
) -> None:
    """Status, progress, kept links, versions and sprints: the table is the chart's text equivalent."""
    await precedes(db_session, issues["found"], issues["tiles"], 2)

    html = (await get(client, tw.alex, page_url(tw, DECEMBER))).text

    tiles = row_html(html, issues["tiles"].display_key)
    assert f"Follows {issues['found'].display_key}, delay: 2 days" in tiles
    assert re.search(r'<td [^>]*data-label="Status">\w[^<]*</td>\s*<td [^>]*data-label="Done">0%</td>', tiles)
    assert f"Sub-issue of {issues['roof'].display_key}:" in tiles
    # The broken link is said once, as broken, not as a kept one too.
    assert "Follows" not in row_html(html, issues["walls"].display_key)
    marks = re.search(r'data-testid="tl-marks">(.*?)</ul>', html, re.S)
    assert marks
    assert "1.9 (version)" in marks.group(1) and "Sprint 7 (sprint)" in marks.group(1)
    # The table can be scrolled with the keyboard and is named by its heading.
    assert 'class="sp-tl-table-wrap" tabindex="0" role="region" aria-labelledby="sp-tl-table-h"' in html
    # No htmx history snapshot of the titles in localStorage.
    assert 'hx-history="false"' in html


async def test_a_private_issue_of_another_is_absent_from_the_html(
    client: AsyncClient, db_session: AsyncSession, tw: TimelineWorld, issues: dict[str, Issue]
) -> None:
    secret = await dated(db_session, tw, "Quiet harbour plan", dec(3), dec(8), assignee=tw.alex, private=True)
    await precedes(db_session, issues["found"], secret)

    viewer = (await get(client, tw.priya, page_url(tw, DECEMBER))).text
    owner = (await get(client, tw.alex, page_url(tw, DECEMBER))).text

    assert secret.display_key not in viewer and secret.subject not in viewer
    assert secret.display_key in table_refs(owner)


async def test_titles_with_markup_are_escaped(client: AsyncClient, db_session: AsyncSession, tw: TimelineWorld) -> None:
    title = '<img src=x onerror="alert(1)"> & <b>bold</b>'
    await dated(db_session, tw, title, dec(4), dec(7))
    await dated(db_session, tw, "<script>alert(2)</script>", None, None)

    html = (await get(client, tw.alex, page_url(tw, DECEMBER))).text

    assert "<img src=x" not in html and "<b>bold</b>" not in html and "<script>alert(2)" not in html
    assert "&lt;img src=x onerror=&#34;alert(1)&#34;&gt; &amp; &lt;b&gt;bold&lt;/b&gt;" in html


# ---------------------------------------------------------------------------
# Grouping and filters, with and without htmx
# ---------------------------------------------------------------------------


async def test_grouping_by_assignee_reorders_and_htmx_gets_the_body(
    client: AsyncClient, tw: TimelineWorld, issues: dict[str, Issue]
) -> None:
    by_version = table_refs((await get(client, tw.alex, page_url(tw, DECEMBER))).text)
    resp = await get(client, tw.alex, page_url(tw, f"group=assignee&{DECEMBER}"), HX)

    assert resp.status_code == 200
    html = resp.text
    assert html.lstrip().startswith('<div id="sp-timeline"') and "<h1>" not in html
    assert resp.headers["HX-Push-Url"] == page_url(tw, f"group=assignee&{DECEMBER}")
    by_assignee = table_refs(html)
    assert sorted(by_assignee) == sorted(by_version) and by_assignee != by_version
    # Alex's group comes first, the unassigned rows last.
    assert by_assignee[0] == issues["walls"].display_key
    assert re.findall(r'<th scope="rowgroup" role="rowheader" colspan="\d+">([^<]+)</th>', html) == [
        "Alex Tan",
        "Unassigned",
    ]


async def test_grouping_none_has_no_headings(client: AsyncClient, tw: TimelineWorld, issues) -> None:
    html = (await get(client, tw.alex, page_url(tw, f"group=none&{DECEMBER}"))).text
    assert 'scope="rowgroup"' not in html
    assert len(table_refs(html)) == 6


async def test_filters_narrow_the_rows_and_show_chips(
    client: AsyncClient, tw: TimelineWorld, issues: dict[str, Issue]
) -> None:
    html = (await get(client, tw.alex, page_url(tw, f"version={tw.v19.id}&assignee=me&{DECEMBER}"))).text

    assert table_refs(html) == [issues["walls"].display_key]
    assert re.search(r'data-filter-chip="version".*?1\.9', html, re.S)
    assert re.search(r'data-filter-chip="assignee".*?Me', html, re.S)
    assert 'data-testid="tl-clear"' in html

    unassigned = (await get(client, tw.alex, page_url(tw, f"assignee=none&status=open&{DECEMBER}"))).text
    assert issues["walls"].display_key not in table_refs(unassigned)
    assert issues["found"].display_key in table_refs(unassigned)


async def test_toolbar_groups_the_zoom_and_offers_the_pan_buttons(
    client: AsyncClient, tw: TimelineWorld, issues: dict[str, Issue]
) -> None:
    html = (await get(client, tw.alex, page_url(tw, DECEMBER))).text

    # The zoom presets change the view, not the page: a labelled group, not a navigation landmark.
    zooms = re.search(
        r'<div class="sp-tl-switch" role="group" aria-label="Zoom" data-testid="tl-zooms">(.*?)</div>', html, re.S
    )
    assert zooms, "the zoom presets are a role=group"
    assert '<nav class="sp-tl-switch" aria-label="Zoom"' not in html
    assert re.search(r'<a [^>]*aria-current="true" data-tl-zoom="week">Weeks</a>', zooms.group(1))
    # The pan buttons: real buttons, hidden until the chart is drawn (they need it), with the words for
    # the live region on the chart element.
    pan = re.search(
        r'<div class="sp-tl-switch sp-tl-pan" role="group" aria-label="([^"]+)" data-tl-pan data-testid="tl-pan" '
        r"hidden>(.*?)</div>",
        html,
        re.S,
    )
    assert pan and pan.group(1) == "Move along the time axis"
    buttons = re.findall(
        r'<button type="button" class="sp-tl-seg" data-tl-pan-to="(\w+)"[^>]*>(.*?)</button>', pan.group(2), re.S
    )
    assert [(move, re.sub(r"<[^>]+>", "", label)) for move, label in buttons] == [
        ("earlier", "Earlier"),
        ("today", "Today"),
        ("later", "Later"),
    ]
    assert 'data-msg-window="Shown: %(start)s to %(end)s"' in html
    assert 'data-msg-pan-start="Already at the start of the timeline."' in html
    assert 'data-msg-pan-end="Already at the end of the timeline."' in html


async def test_no_pan_buttons_without_a_chart(client: AsyncClient, db_session: AsyncSession, tw: TimelineWorld) -> None:
    await dated(db_session, tw, "Write the FAQ", None, None)

    html = (await get(client, tw.alex, page_url(tw))).text

    assert 'data-testid="tl-empty"' in html and "data-tl-pan" not in html
    assert 'data-testid="tl-zooms"' in html


async def test_filter_fields_have_visible_labels_until_a_chip_is_shown(
    client: AsyncClient, tw: TimelineWorld, issues: dict[str, Issue]
) -> None:
    html = (await get(client, tw.alex, page_url(tw, DECEMBER))).text
    for name, label in (("version", "Version"), ("sprint", "Sprint"), ("assignee", "Assignee")):
        ident = f"sp-tl-{name}-filter"
        # A click on the label focuses the text field of the combobox.
        assert f'<label class="filter-label" for="{ident}">{label}</label>' in html, name
        assert re.search(
            rf'<div class="sp-filter-combo"\s+data-filter-combo="{name}".*?<input type="text"\s+id="{ident}" ',
            html,
            re.S,
        ), name

    chosen = (await get(client, tw.alex, page_url(tw, f"version={tw.v19.id}&assignee=me&{DECEMBER}"))).text
    # A chosen value is a chip with no text field: its name stays a plain span, and no label points nowhere.
    for name, label in (("version", "Version"), ("assignee", "Assignee")):
        assert f'for="sp-tl-{name}-filter"' not in chosen, name
        assert f'id="sp-tl-{name}-filter"' not in chosen, name
        assert f'<span class="filter-label" aria-hidden="true">{label}</span>' in chosen, name
    assert '<label class="filter-label" for="sp-tl-sprint-filter">Sprint</label>' in chosen


async def test_table_cells_carry_their_column_names_for_the_stacked_layout(
    client: AsyncClient, tw: TimelineWorld, issues: dict[str, Issue]
) -> None:
    row = row_html((await get(client, tw.alex, page_url(tw, DECEMBER))).text, issues["found"].display_key)

    assert re.findall(r'<td class="sp-tl-cell" role="cell" data-label="(\w+)">', row) == [
        "Start",
        "Due",
        "Status",
        "Done",
    ]
    # Explicit roles: the stacked layout changes the display of the table's parts, and some browsers then
    # drop its semantics; the roles keep every cell under its column header.
    html = (await get(client, tw.alex, page_url(tw, DECEMBER))).text
    assert '<table class="sp-table sp-tl-table" role="table"' in html
    assert re.search(r'<thead role="rowgroup">\s*<tr role="row">\s*<th scope="col" role="columnheader">Key</th>', html)
    assert '<th scope="row" role="rowheader">' in row and row.count('role="cell"') == 7
    assert 'role="rowheader" colspan=' in html  # the group headings


async def test_unusable_filters_are_dropped_with_a_notice(client: AsyncClient, tw: TimelineWorld, issues) -> None:
    hidden = await get(client, tw.priya, page_url(tw, f"assignee={tw.omar.login}&{DECEMBER}"))
    assert hidden.status_code == 200
    assert 'data-testid="tl-dropped-assignee"' in hidden.text
    assert "assignee=" not in endpoint(hidden.text)
    assert len(table_refs(hidden.text)) == 6

    reversed_window = await get(client, tw.alex, page_url(tw, "since=2026-12-31&until=2026-12-01"))
    assert reversed_window.status_code == 200
    assert 'data-testid="tl-dropped-filters"' in reversed_window.text
    assert "since=" not in endpoint(reversed_window.text)

    # A window outside the years the endpoint takes drops every filter, the assignee with the others.
    both = await get(client, tw.alex, page_url(tw, "assignee=me&since=1850-01-01&until=1850-12-31"))
    assert both.status_code == 200
    assert 'data-testid="tl-dropped-filters"' in both.text
    assert 'data-filter-chip="assignee"' not in both.text


async def test_an_id_beyond_int4_is_no_id(client: AsyncClient, tw: TimelineWorld, issues) -> None:
    # Like any value that is no id, it is no filter: the address is sent to the state that applies.
    beyond = await get(client, tw.alex, page_url(tw, "version=99999999999&assignee=me"))
    assert beyond.status_code == 303
    assert beyond.headers["location"] == page_url(tw, "assignee=me")

    body = await get(client, tw.alex, page_url(tw, "version=99999999999&assignee=me"), HX)
    assert body.status_code == 200
    assert body.headers["HX-Push-Url"] == page_url(tw, "assignee=me")
    assert 'data-filter-chip="assignee"' in body.text and 'data-filter-chip="version"' not in body.text


async def test_an_unreadable_version_is_dropped_like_an_unknown_one(
    client: AsyncClient, db_session: AsyncSession, tw: TimelineWorld, issues
) -> None:
    elsewhere = Version(project_id=tw.world.hidden.id, name="Hidden 3.1", status="open", sharing="system")
    db_session.add(elsewhere)
    await db_session.commit()

    for version_id in (elsewhere.id, 2_147_483_000):
        resp = await get(client, tw.alex, page_url(tw, f"version={version_id}&assignee=me&{DECEMBER}"))
        assert resp.status_code == 200
        html = resp.text
        assert 'data-testid="tl-dropped-filters"' in html
        assert 'data-filter-chip="version"' not in html and "version=" not in endpoint(html)
        assert "Hidden 3.1" not in html
        # Only the version is dropped: the assignee filter stays.
        assert 'data-filter-chip="assignee"' in html
        assert table_refs(html) == [issues["walls"].display_key]


async def test_a_non_ascii_digit_id_is_no_id(client: AsyncClient, tw: TimelineWorld, issues) -> None:
    for query in ("version=\u00b2", "sprint=\u00b2", "version=\u0663"):
        resp = await get(client, tw.alex, page_url(tw, query))
        assert resp.status_code == 303, query
        assert resp.headers["location"] == page_url(tw), query
        body = await get(client, tw.alex, page_url(tw, query), HX)
        assert body.status_code == 200, query
        assert "version=" not in endpoint(body.text) and "sprint=" not in endpoint(body.text), query


async def test_markup_in_the_assignee_is_not_repeated(client: AsyncClient, tw: TimelineWorld, issues) -> None:
    resp = await get(client, tw.alex, page_url(tw, "assignee=%3Cb%3Ex%3C%2Fb%3E"))

    assert resp.status_code == 200
    html = resp.text
    notice = html.split('data-testid="tl-dropped-assignee"')[1].split("</p>")[0]
    # Not login-like: the notice names no one rather than repeating it.
    assert "That person is not among the people you can see." in notice and "No one called" not in notice
    # Not rendered at all, neither as markup nor escaped.
    assert "<b>x</b>" not in html and "&lt;b&gt;x" not in html


async def test_the_unknown_assignee_notice_repeats_only_a_login(client: AsyncClient, tw: TimelineWorld, issues) -> None:
    named = (await get(client, tw.alex, page_url(tw, "assignee=nobody.here"))).text
    assert "No one called “nobody.here”" in named

    crafted = (await get(client, tw.alex, page_url(tw, "assignee=Your+session+expired,+sign+in+at+example.net"))).text
    assert 'data-testid="tl-dropped-assignee"' in crafted
    assert "example.net" not in crafted.split('data-testid="tl-dropped-assignee"')[1].split("</p>")[0]
    assert "That person is not among the people you can see." in crafted


# ---------------------------------------------------------------------------
# The canonical address and the pushed URL
# ---------------------------------------------------------------------------


async def test_a_plain_form_submit_is_sent_to_the_canonical_address(
    client: AsyncClient, tw: TimelineWorld, issues
) -> None:
    empty = await get(client, tw.alex, page_url(tw, "zoom=week&version=&sprint=&assignee=&status="))
    assert empty.status_code == 303
    assert empty.headers["location"] == page_url(tw)

    assert empty.headers["cache-control"] == "private, no-store"
    assert "HX-Request" in empty.headers["vary"]

    filled = await get(client, tw.alex, page_url(tw, f"group=Assignee&zoom=week&version=&assignee=ME&{DECEMBER}"))
    assert filled.status_code == 303
    assert filled.headers["location"] == page_url(tw, f"group=assignee&assignee=me&{DECEMBER}")

    canonical = await get(client, tw.alex, filled.headers["location"])
    assert canonical.status_code == 200
    assert canonical.headers["cache-control"] == "private, no-store"


async def test_no_redirect_under_htmx_or_when_the_page_says_what_it_dropped(
    client: AsyncClient, tw: TimelineWorld, issues
) -> None:
    body = await get(client, tw.alex, page_url(tw, "zoom=week&version=&sprint=&assignee=&status="), HX)
    assert body.status_code == 200
    assert body.headers["HX-Push-Url"] == page_url(tw)

    for query, notice in (
        ("zoom=week&assignee=nobody.here", "tl-dropped-assignee"),
        ("zoom=week&since=2026-12-31&until=2026-12-01", "tl-dropped-filters"),
    ):
        resp = await get(client, tw.alex, page_url(tw, query))
        assert resp.status_code == 200, query
        assert f'data-testid="{notice}"' in resp.text, query


async def test_crlf_in_the_window_never_reaches_a_header(client: AsyncClient, tw: TimelineWorld, issues) -> None:
    for query in (
        "since=2026-12-01%0d%0aSet-Cookie:%20x=1&until=2026-12-31",
        "since=%0d%0a2026-12-01&until=2026-12-31%0d%0a",
        "group=none&until=2026-12-31%0D%0ALocation:%20https://example.net/",
    ):
        body = await get(client, tw.alex, page_url(tw, query), HX)
        assert body.status_code == 200, query
        plain = await get(client, tw.alex, page_url(tw, query))
        for value in (body.headers["HX-Push-Url"], plain.headers.get("location", "")):
            assert "\r" not in value and "\n" not in value, (query, value)
            assert "Set-Cookie" not in value and "example.net" not in value, (query, value)
        for resp in (body, plain):
            assert all("x=1" not in cookie for cookie in resp.headers.get_list("set-cookie")), query


async def test_crlf_kept_in_a_bound_is_percent_encoded_in_the_pushed_url(
    client: AsyncClient, tw: TimelineWorld, issues, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The window parser refuses such a bound today; the URL state alone must still encode whatever it holds.
    monkeypatch.setattr("specivo.web.pages.timeline.parse_window", lambda *_args, **_kwargs: TimeWindow())
    resp = await get(client, tw.alex, page_url(tw, "since=2026-12-01%0d%0aX:%20y"), HX)

    assert resp.status_code == 200
    assert resp.headers["HX-Push-Url"] == page_url(tw, "since=2026-12-01%0D%0AX%3A+y")
    # The same for the canonical redirect of a plain submit (zoom=week is the default, so not canonical).
    plain = await get(client, tw.alex, page_url(tw, "zoom=week&since=2026-12-01%0d%0aX:%20y"))
    assert plain.status_code == 303
    assert plain.headers["location"] == page_url(tw, "since=2026-12-01%0D%0AX%3A+y")


# ---------------------------------------------------------------------------
# States and the bundle
# ---------------------------------------------------------------------------


async def test_no_dated_issues_explains_and_links_the_unscheduled(
    client: AsyncClient, db_session: AsyncSession, tw: TimelineWorld
) -> None:
    await dated(db_session, tw, "Write the FAQ", None, None)

    html = (await get(client, tw.alex, page_url(tw))).text

    assert 'data-testid="tl-empty"' in html and "once it has a due date" in html
    assert '<a href="#sp-tl-unscheduled">See the 1 unscheduled issue.</a>' in html
    assert "data-sp-timeline " not in html and 'data-testid="tl-table"' not in html


async def test_issue_tracking_off_shows_the_empty_state(
    client: AsyncClient, db_session: AsyncSession, tw: TimelineWorld
) -> None:
    await db_session.execute(
        delete(EnabledModule).where(EnabledModule.project_id == tw.home.id, EnabledModule.name == "issue_tracking")
    )
    await db_session.commit()

    resp = await get(client, tw.alex, page_url(tw))

    assert resp.status_code == 200
    assert "Issue tracking is turned off in this project" in resp.text
    assert "timeline.min" not in resp.text


async def test_issue_tracking_off_and_no_view_issues_is_the_unknown_key_404(
    client: AsyncClient, db_session: AsyncSession, tw: TimelineWorld
) -> None:
    await db_session.execute(
        delete(EnabledModule).where(EnabledModule.project_id == tw.home.id, EnabledModule.name == "issue_tracking")
    )
    await db_session.commit()
    await member(db_session, tw.omar, tw.home, ["view_wiki"])

    # A non-canonical query too: the 404 comes before any redirect.
    for query in ("", "?zoom=week&version="):
        hidden = await get(client, tw.omar, page_url(tw) + query)
        unknown = await get(client, tw.omar, "/projects/NOSUCHKEY/timeline/" + query)
        stranger = await get(client, tw.priya, f"/projects/{tw.world.hidden.key}/timeline/" + query)

        assert hidden.status_code == unknown.status_code == stranger.status_code == 404, query
        assert tw.home.name not in hidden.text and "Issue tracking is turned off" not in hidden.text
        assert hidden.text.replace(tw.home.key, "K") == unknown.text.replace("NOSUCHKEY", "K"), query
        assert stranger.text.replace(tw.world.hidden.key, "K") == unknown.text.replace("NOSUCHKEY", "K"), query


async def test_truncated_timeline_shows_a_banner(
    client: AsyncClient, tw: TimelineWorld, issues, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("specivo.services.timeline_service.MAX_ROWS", 2)

    html = (await get(client, tw.alex, page_url(tw, DECEMBER))).text

    assert 'data-testid="tl-truncated"' in html
    assert len(table_refs(html)) == 2


async def test_other_pages_do_not_load_the_timeline_bundle(client: AsyncClient, tw: TimelineWorld, issues) -> None:
    for url in (
        f"/projects/{tw.home.key}/",
        f"/projects/{tw.home.key}/calendar/",
        f"/projects/{tw.home.key}/issues/",
        f"/projects/{tw.home.key}/roadmap/",
        "/calendar/",
        "/",
    ):
        resp = await get(client, tw.alex, url)
        assert resp.status_code == 200, url
        assert "timeline.min" not in resp.text, url
