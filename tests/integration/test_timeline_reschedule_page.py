"""Rescheduling on the timeline page: what an editor and a viewer get, and the date form partial.

The world is :mod:`tests.integration.timeline_world` ("now" 2026-12-02T18:00Z):
Alex edits the home project, Priya only views it, Omar sees only the hidden
project. The issues mix the shapes: both dates, a due date only, a start date
only, a parent (its dates follow its child), a closed issue. Every date change
itself goes through the scheduling preview and apply (tested in
``test_scheduling_api.py``); the page only offers the ways to ask for one.
"""

from __future__ import annotations

import re
from html import unescape

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.issue import Issue
from specivo.models.user import User
from specivo.schemas.issue import IssueCreate
from specivo.services import calendar_service
from specivo.services.auth_service import _make_access_token
from specivo.services.issue_service import IssueService
from tests.integration.timeline_world import NOW, TimelineWorld, build_timeline_world, close, dated, dec

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

DECEMBER = "since=2026-12-01&until=2026-12-31"


@pytest.fixture
async def tw(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> TimelineWorld:
    monkeypatch.setattr(calendar_service, "utc_now", lambda: NOW)
    monkeypatch.setattr("specivo.services.timeline_service.utc_now", lambda: NOW)
    return await build_timeline_world(db_session, "TLR")


@pytest.fixture
async def issues(db_session: AsyncSession, tw: TimelineWorld) -> dict[str, Issue]:
    made = {
        "found": await dated(db_session, tw, "Lay the foundation", dec(1), dec(6)),
        "launch": await dated(db_session, tw, "Launch day", None, dec(20)),
        "survey": await dated(db_session, tw, "Survey the site", dec(2), None),
        "done": await dated(db_session, tw, "Pour the footings", dec(1), dec(3)),
        "roof": await dated(db_session, tw, "Roof", None, None),
    }
    made["tiles"] = await dated(db_session, tw, "Order the tiles", dec(10), dec(12), parent=made["roof"])
    await close(db_session, tw, made["done"])
    return made


async def get(client: AsyncClient, user: User | None, url: str) -> Response:
    cookies = {"access_token": _make_access_token(user, get_settings())} if user is not None else {}
    return await client.get(url, cookies=cookies, follow_redirects=False)


def page_url(tw: TimelineWorld) -> str:
    return f"/projects/{tw.home.key}/timeline/?{DECEMBER}"


def form_url(tw: TimelineWorld, ref: str, project: str | None = None) -> str:
    return f"/projects/{project or tw.home.key}/timeline/dates/{ref}/"


def edit_buttons(html: str) -> list[str]:
    return re.findall(r'data-sp-tl-edit="([A-Z0-9-]+)"', html)


def row_html(html: str, ref: str) -> str:
    match = re.search(rf'<tr [^>]*data-ref="{ref}".*?</tr>', html, re.S)
    assert match, ref
    return match.group(0)


def attr(html: str, name: str) -> str:
    match = re.search(rf'{name}="([^"]*)"', html)
    assert match, f"{name} missing"
    return unescape(match.group(1))


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------


async def test_an_editor_gets_edit_dates_on_each_row_that_may_move(
    client: AsyncClient, tw: TimelineWorld, issues
) -> None:
    html = (await get(client, tw.alex, page_url(tw))).text
    refs = {name: issue.display_key for name, issue in issues.items()}
    # Open, no parent: every shape may move. Closed and parent rows may not.
    assert sorted(edit_buttons(html)) == sorted([refs["found"], refs["launch"], refs["survey"], refs["tiles"]])
    for name in ("found", "launch", "survey", "tiles"):
        assert f'aria-label="Edit dates: {refs[name]}"' in row_html(html, refs[name])
        assert "data-editable" in row_html(html, refs[name])
    for name in ("done", "roof"):
        assert "data-editable" not in row_html(html, refs[name])
    # Every row of the table is reachable from the keyboard (a roving tabindex).
    assert html.count('data-testid="tl-row"') == len(re.findall(r'data-testid="tl-row"[^>]*tabindex="-1"', html))
    # The chart offers rescheduling, and the two dialogs are on the page, outside the swapped body.
    assert "data-reschedule" in html and "data-tl-overlay" in html
    body_end = html.index('id="sp-timeline"')
    assert html.index('data-testid="tl-dates-dialog"') > body_end
    assert html.count('data-testid="reschedule-dialog"') == 1
    dialog = re.search(r'<dialog [^>]*data-testid="tl-dates-dialog"[^>]*>', html, re.S).group(0)
    assert attr(dialog, "data-endpoint").endswith(f"/projects/{tw.home.key}/timeline/dates/")
    # The group headings span the extra actions column.
    assert re.findall(r'<th scope="rowgroup" role="rowheader" colspan="(\d+)">', html) == ["8"] * html.count(
        'scope="rowgroup"'
    )


async def test_a_viewer_gets_no_way_to_reschedule(client: AsyncClient, tw: TimelineWorld, issues) -> None:
    html = (await get(client, tw.priya, page_url(tw))).text
    assert issues["found"].display_key in html
    assert edit_buttons(html) == []
    for marker in ("data-reschedule", "data-tl-overlay", "tl-dates-dialog", "reschedule-dialog", "data-editable"):
        assert marker not in html, marker
    assert 'colspan="8"' not in html
    assert 'tabindex="-1"' not in re.search(r'<table class="sp-table sp-tl-table".*?</table>', html, re.S).group(0)


async def test_the_htmx_body_keeps_the_edit_buttons(client: AsyncClient, tw: TimelineWorld, issues) -> None:
    cookies = {"access_token": _make_access_token(tw.alex, get_settings())}
    resp = await client.get(
        page_url(tw) + "&group=none", cookies=cookies, headers={"HX-Request": "true", "HX-Target": "sp-timeline"}
    )
    assert resp.status_code == 200
    assert "<h1>" not in resp.text  # the body alone
    assert issues["found"].display_key in edit_buttons(resp.text)
    assert "tl-dates-dialog" not in resp.text  # the dialogs stay from the page itself


async def test_a_request_for_the_table_gets_the_table_section_alone(
    client: AsyncClient, tw: TimelineWorld, issues
) -> None:
    """What the refresh after a reschedule asks for: the table, without the toolbar or the chart."""
    cookies = {"access_token": _make_access_token(tw.alex, get_settings())}
    resp = await client.get(
        page_url(tw), cookies=cookies, headers={"HX-Request": "true", "HX-Target": "sp-tl-table-section"}
    )
    assert resp.status_code == 200
    html = resp.text
    assert html.lstrip().startswith('<section class="sp-tl-table-section" id="sp-tl-table-section"')
    for absent in ("<h1>", 'id="sp-timeline"', "data-sp-timeline", 'data-testid="tl-groups"', "tl-dates-dialog"):
        assert absent not in html, absent
    refs = {name: issue.display_key for name, issue in issues.items()}
    assert sorted(edit_buttons(html)) == sorted([refs["found"], refs["launch"], refs["survey"], refs["tiles"]])
    assert "HX-Push-Url" not in resp.headers  # the address does not change
    assert resp.headers["Cache-Control"] == "private, no-store"
    assert "HX-Target" in resp.headers["Vary"]


async def test_the_table_answer_follows_the_filters_and_may_be_empty(
    client: AsyncClient, tw: TimelineWorld, issues
) -> None:
    cookies = {"access_token": _make_access_token(tw.alex, get_settings())}
    headers = {"HX-Request": "true", "HX-Target": "sp-tl-table-section"}
    narrowed = await client.get(page_url(tw) + "&status=closed", cookies=cookies, headers=headers)
    assert narrowed.status_code == 200
    assert issues["found"].display_key not in narrowed.text
    # No dated issue left: no section, so the page keeps the table it has.
    empty = await client.get(
        f"/projects/{tw.home.key}/timeline/?since=2030-01-01&until=2030-01-31", cookies=cookies, headers=headers
    )
    assert empty.status_code == 200
    assert "sp-tl-table-section" not in empty.text
    # Another reader gets only the rows they may see, and a viewer no Edit dates.
    viewer = await client.get(
        page_url(tw),
        cookies={"access_token": _make_access_token(tw.priya, get_settings())},
        headers=headers,
    )
    assert issues["found"].display_key in viewer.text and edit_buttons(viewer.text) == []


# ---------------------------------------------------------------------------
# The date form
# ---------------------------------------------------------------------------


async def test_the_date_form_holds_the_current_dates_and_lock_version(
    client: AsyncClient, tw: TimelineWorld, issues
) -> None:
    found = issues["found"]
    resp = await get(client, tw.alex, form_url(tw, found.display_key))
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "private, no-store"
    html = resp.text
    assert attr(html, "data-ref") == found.display_key
    assert (attr(html, "data-start"), attr(html, "data-due")) == ("2026-12-01", "2026-12-06")
    assert attr(html, "data-lock") == str(found.lock_version)
    assert re.search(r'name="start_date" value="2026-12-01"', html)
    assert re.search(r'name="due_date" value="2026-12-06"', html)
    assert f"Change the dates of {found.display_key}" in html
    # It only asks: no form action, nothing posts from here.
    assert "action=" not in html and "method=" not in html


async def test_a_due_only_issue_has_an_empty_optional_start(client: AsyncClient, tw: TimelineWorld, issues) -> None:
    html = (await get(client, tw.alex, form_url(tw, issues["launch"].display_key))).text
    start = re.search(r"<input[^>]*name=\"start_date\"[^>]*>", html, re.S).group(0)
    due = re.search(r"<input[^>]*name=\"due_date\"[^>]*>", html, re.S).group(0)
    assert 'value=""' in start and "required" not in start
    assert 'value="2026-12-20"' in due and "required" in due


@pytest.mark.parametrize(
    ("who", "name", "reason"),
    [
        ("priya", "found", "You may not change the dates of this issue."),
        ("alex", "done", "closed issues are not rescheduled"),
        ("alex", "roof", "its dates follow its sub-issues"),
    ],
)
async def test_a_row_that_may_not_move_gets_403_with_the_reason(
    client: AsyncClient, tw: TimelineWorld, issues, who: str, name: str, reason: str
) -> None:
    resp = await get(client, getattr(tw, who), form_url(tw, issues[name].display_key))
    assert resp.status_code == 403
    assert reason in resp.text
    assert "data-sp-tl-dates-form" not in resp.text and "data-lock" not in resp.text


async def test_the_form_of_another_project_s_issue_is_404_even_for_an_admin(
    client: AsyncClient, db_session: AsyncSession, tw: TimelineWorld, issues
) -> None:
    other = await IssueService().create(
        db_session,
        tw.world.hidden,
        IssueCreate(
            project_key=tw.world.hidden.key,
            tracker_id=tw.world.tracker_id,
            subject="Quiet harbour plan",
            start_date=dec(1),
            due_date=dec(2),
        ),
        tw.admin,
    )
    await db_session.commit()
    # Under this project's address, another project's issue is no row of it, whoever asks.
    for user in (tw.admin, tw.alex):
        resp = await get(client, user, form_url(tw, other.display_key))
        assert resp.status_code == 404, user.login
        assert "Quiet harbour plan" not in resp.text
    # Omar may not read the home project at all: its issues are 404 there, as an unknown key.
    hidden = await get(client, tw.omar, form_url(tw, issues["found"].display_key))
    unknown = await get(client, tw.omar, form_url(tw, issues["found"].display_key, project="NOSUCHKEY"))
    assert hidden.status_code == unknown.status_code == 404
    assert "Lay the foundation" not in hidden.text


async def test_a_private_issue_the_reader_may_not_see_is_404_like_an_unknown_one(
    client: AsyncClient, db_session: AsyncSession, tw: TimelineWorld, issues
) -> None:
    secret = await dated(db_session, tw, "Quiet harbour plan", dec(3), dec(8), assignee=tw.alex, private=True)
    # Alex is assigned and sees it; Priya does not, and gets what an unknown key gets (not a 403 with its title).
    assert (await get(client, tw.alex, form_url(tw, secret.display_key))).status_code == 200
    hidden = await get(client, tw.priya, form_url(tw, secret.display_key))
    unknown = await get(client, tw.priya, form_url(tw, f"{tw.home.key}-99999"))
    assert hidden.status_code == unknown.status_code == 404
    assert "Quiet harbour plan" not in hidden.text


@pytest.mark.parametrize("ref", ["NOPE", "TLRH-0", "TLRH-99999", "TLRH-abc", "-1", "TLRH-1-2"])
async def test_a_ref_that_names_no_issue_is_404(client: AsyncClient, tw: TimelineWorld, issues, ref: str) -> None:
    resp = await get(client, tw.alex, form_url(tw, ref))
    assert resp.status_code == 404


async def test_a_signed_out_visitor_goes_to_login(client: AsyncClient, tw: TimelineWorld, issues) -> None:
    resp = await get(client, None, form_url(tw, issues["found"].display_key))
    assert resp.status_code == 302
    assert "/login" in resp.headers["location"]


async def test_a_title_with_markup_is_escaped_in_the_form(
    client: AsyncClient, db_session: AsyncSession, tw: TimelineWorld
) -> None:
    issue = await dated(db_session, tw, '<img src=x onerror="alert(1)"> Gate', dec(4), dec(5))
    html = (await get(client, tw.alex, form_url(tw, issue.display_key))).text
    assert "<img" not in html
    assert "&lt;img src=x onerror=&#34;alert(1)&#34;&gt; Gate" in html
