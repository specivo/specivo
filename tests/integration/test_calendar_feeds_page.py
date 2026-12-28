"""``/my/calendar-feeds/``: the page that creates, rotates and revokes a person's calendar feeds.

The feed URL is shown once, in the answer to the POST that created or rotated
the feed; a reload shows only its prefix. Every answer is ``no-store`` and
``no-referrer``. Another person's feed is never listed and answers 404.

Alex and Priya are non-admin members of the world in
:mod:`tests.integration.calendar_world`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

import pytest
from httpx import AsyncClient, Response
from jinja2 import Environment
from markupsafe import escape
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.calendar_feed import CalendarFeed
from specivo.models.user import User
from specivo.services.calendar_feed_service import ENABLED_SETTING_KEY, MAX_ACTIVE_FEEDS
from specivo.services.settings_service import SettingsService
from specivo.testing.browser_client import open_browser_session
from specivo.web.deps import get_templates
from tests.integration.calendar_world import CalendarWorld, build_calendar_world, frozen_now  # noqa: F401
from tests.integration.feed_helpers import make_feed

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

PAGE = "/my/calendar-feeds/"
FEED_URL_RE = re.compile(r"/calendar/feeds/([A-Za-z0-9_-]{43})\.ics")


@pytest.fixture
async def cw(db_session: AsyncSession, frozen_now) -> CalendarWorld:  # noqa: F811
    return await build_calendar_world(db_session, "ICP")


#: A live browser session of each person of the world, by user id (filled per test).
_SESSIONS: dict[int, dict[str, str]] = {}


@pytest.fixture(autouse=True)
async def _browser_sessions(db_session: AsyncSession, cw: CalendarWorld) -> None:
    _SESSIONS.clear()
    for user in (cw.alex, cw.priya, cw.omar):
        _SESSIONS[user.id] = await open_browser_session(db_session, user)


def cookies(user: User, csrf: str = "") -> dict[str, str]:
    jar = dict(_SESSIONS[user.id])  # creating and rotating a feed needs a live browser session
    if csrf:
        jar["csrf_token"] = csrf
    return jar


async def page(client: AsyncClient, user: User, query: str = "") -> Response:
    return await client.get(PAGE + query, cookies=cookies(user), follow_redirects=False)


async def csrf_for(client: AsyncClient, user: User) -> str:
    resp = await page(client, user)
    for key, value in resp.headers.multi_items():
        if key.lower() == "set-cookie" and value.startswith("csrf_token="):
            return value.split("=", 1)[1].split(";")[0].strip()
    raise AssertionError("no csrf_token cookie on the page")


async def post(client: AsyncClient, user: User, path: str, data: Mapping[str, object] | None = None) -> Response:
    csrf = await csrf_for(client, user)
    return await client.post(
        path,
        data={**(data or {}), "csrf_token": csrf},
        cookies=cookies(user, csrf),
        follow_redirects=False,
    )


async def create(client: AsyncClient, user: User, **fields: object) -> Response:
    data: dict[str, object] = {"name": "Work phone", "scope": "me", "kinds": ["issues", "versions"]}
    data.update(fields)
    return await post(client, user, PAGE + "new/", data)


def shown_tokens(body: str) -> list[str]:
    return FEED_URL_RE.findall(body)


async def active_feeds(db: AsyncSession, user: User) -> int:
    count = await db.scalar(
        select(func.count())
        .select_from(CalendarFeed)
        .where(CalendarFeed.user_id == user.id, CalendarFeed.revoked_at.is_(None))
    )
    return int(count or 0)


def assert_private_headers(resp: Response) -> None:
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["referrer-policy"] == "no-referrer"


async def test_anonymous_visitor_is_sent_to_sign_in(client: AsyncClient) -> None:
    resp = await client.get(PAGE, follow_redirects=False)
    assert resp.status_code == 302
    assert "/login/" in resp.headers["location"]


async def test_empty_page_explains_feeds_and_links_from_the_account_menu(
    client: AsyncClient, cw: CalendarWorld
) -> None:
    resp = await page(client, cw.alex)
    assert resp.status_code == 200
    assert_private_headers(resp)
    assert 'data-testid="calfeed-empty"' in resp.text
    assert 'data-testid="calfeed-form"' in resp.text
    assert 'href="/my/calendar-feeds/" data-testid="user-menu-calendar-feeds"' in resp.text


async def test_create_shows_the_url_once_and_a_reload_only_the_prefix(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    resp = await create(client, cw.alex)
    assert resp.status_code == 200, resp.text
    assert_private_headers(resp)
    (token,) = shown_tokens(resp.text)
    assert resp.text.count(token) == 1  # in the read-only field, nowhere else (no prefix row leaks it either)
    assert f'value="{get_settings().app_url.rstrip("/")}/calendar/feeds/{token}.ics"' in resp.text
    assert not [value for _key, value in resp.headers.multi_items() if token in value]
    # The URL answers with a calendar.
    fetched = await client.get(f"/calendar/feeds/{token}.ics")
    assert fetched.status_code == 200
    assert fetched.headers["content-type"].startswith("text/calendar")
    assert "BEGIN:VCALENDAR" in fetched.text
    # A reload (a fresh GET) lists the feed with the prefix only.
    again = await page(client, cw.alex)
    assert_private_headers(again)
    assert token not in again.text
    assert shown_tokens(again.text) == []
    assert f'data-testid="calfeed-prefix"><span aria-hidden="true">…/</span>{token[:8]}<span' in again.text
    assert 'data-testid="calfeed-reveal"' not in again.text
    row = (await db_session.execute(select(CalendarFeed).where(CalendarFeed.user_id == cw.alex.id))).scalar_one()
    assert row.options["kinds"] == ["issues", "versions"]


async def test_a_project_feed_and_a_project_the_owner_may_not_read(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    hidden = await create(client, cw.priya, name="Hidden", scope="project", project=cw.world.hidden.key)
    assert hidden.status_code == 422
    assert "No project with this key that you can read" in hidden.text
    assert shown_tokens(hidden.text) == []
    assert await active_feeds(db_session, cw.priya) == 0
    made = await create(client, cw.priya, name="Home", scope="project", project=cw.home.key, issue_span="span")
    assert made.status_code == 200, made.text
    listed = await page(client, cw.priya)
    assert f'href="/projects/{cw.home.key}/">{cw.home.key}</a>' in listed.text
    assert "start to due date" in listed.text


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"name": "  "}, "Give the feed a name"),
        ({"name": "x" * 101}, "Use at most 100 characters."),
        ({"scope": "project", "project": ""}, "Choose the project whose dates the feed shows."),
        ({"kinds": []}, "Tick at least one kind of item."),
        ({"kinds": ["issues", "unrecognised"]}, "Tick only the kinds of items listed here."),
    ],
)
async def test_form_errors_keep_what_was_typed_and_create_nothing(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld, fields: dict, message: str
) -> None:
    resp = await create(client, cw.alex, **fields)
    assert resp.status_code == 422
    assert message in resp.text
    assert 'aria-invalid="true"' in resp.text
    assert "<title>Error: Calendar feeds" in resp.text
    assert await active_feeds(db_session, cw.alex) == 0


async def test_another_persons_feed_is_never_listed_and_answers_404(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    feed, token = await make_feed(db_session, cw.alex, name="Alex only")
    priya_page = await page(client, cw.priya)
    assert "Alex only" not in priya_page.text
    assert token[:8] not in priya_page.text
    assert (await post(client, cw.priya, f"{PAGE}{feed.id}/rotate/")).status_code == 404
    assert (await post(client, cw.priya, f"{PAGE}{feed.id}/revoke/")).status_code == 404
    assert (await client.get(f"/calendar/feeds/{token}.ics")).status_code == 200


async def test_rotate_shows_a_new_url_once_and_kills_the_old_one(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    feed, old = await make_feed(db_session, cw.alex, name="Rotate me")
    resp = await post(client, cw.alex, f"{PAGE}{feed.id}/rotate/")
    assert resp.status_code == 200, resp.text
    assert_private_headers(resp)
    (new,) = shown_tokens(resp.text)
    assert new != old
    assert "The old address has stopped working" in resp.text
    assert (await client.get(f"/calendar/feeds/{old}.ics")).status_code == 404
    assert (await client.get(f"/calendar/feeds/{new}.ics")).status_code == 200
    assert new not in (await page(client, cw.alex)).text


async def test_revoke_redirects_with_a_notice_and_kills_the_url(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    feed, token = await make_feed(db_session, cw.alex, name="Revoke me")
    resp = await post(client, cw.alex, f"{PAGE}{feed.id}/revoke/")
    assert resp.status_code == 303
    assert resp.headers["location"] == PAGE + "?notice=revoked"
    assert_private_headers(resp)
    assert (await client.get(f"/calendar/feeds/{token}.ics")).status_code == 404
    after = await page(client, cw.alex, "?notice=revoked")
    assert "Feed revoked." in after.text
    assert "Revoke me" not in after.text
    assert (await post(client, cw.alex, f"{PAGE}{feed.id}/revoke/")).status_code == 404


async def test_switched_off_page_explains_and_hides_the_form(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    feed, _token = await make_feed(db_session, cw.alex, name="Still listed")
    await SettingsService().set_many(db_session, {ENABLED_SETTING_KEY: "false"})
    await db_session.commit()
    resp = await page(client, cw.alex)
    assert 'data-testid="calfeed-disabled"' in resp.text
    assert 'data-testid="calfeed-form"' not in resp.text
    assert 'data-testid="calfeed-rotate"' not in resp.text
    assert 'data-testid="calfeed-revoke"' in resp.text
    assert "Still listed" in resp.text
    refused = await create(client, cw.alex)
    assert refused.status_code == 403
    assert shown_tokens(refused.text) == []
    rotated = await post(client, cw.alex, f"{PAGE}{feed.id}/rotate/")
    assert rotated.status_code == 403
    assert shown_tokens(rotated.text) == []


async def test_limit_reached_replaces_the_form(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    for number in range(MAX_ACTIVE_FEEDS):
        await make_feed(db_session, cw.alex, name=f"Feed {number}")
    resp = await page(client, cw.alex)
    assert 'data-testid="calfeed-limit"' in resp.text
    assert 'data-testid="calfeed-form"' not in resp.text
    assert f"{MAX_ACTIVE_FEEDS} of {MAX_ACTIVE_FEEDS}" in resp.text
    refused = await create(client, cw.alex)
    assert refused.status_code == 422
    assert "the most allowed" in refused.text


async def test_feed_names_are_escaped(client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld) -> None:
    name = '<img src=x onerror=alert(1)>" data-x="'
    await make_feed(db_session, cw.alex, name=name)
    resp = await page(client, cw.alex)
    assert name not in resp.text
    assert str(escape(name)) in resp.text
    assert "<img src=x" not in resp.text


async def test_posts_without_the_csrf_token_are_refused(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    feed, token = await make_feed(db_session, cw.alex)
    for path, data in (
        (PAGE + "new/", {"name": "Forged"}),
        (f"{PAGE}{feed.id}/rotate/", {}),
        (f"{PAGE}{feed.id}/revoke/", {}),
    ):
        resp = await client.post(path, data=data, cookies=cookies(cw.alex), follow_redirects=False)
        assert resp.status_code == 403, path
    assert await active_feeds(db_session, cw.alex) == 1
    assert (await client.get(f"/calendar/feeds/{token}.ics")).status_code == 200


async def test_query_fills_in_the_form_for_a_project(client: AsyncClient, cw: CalendarWorld) -> None:
    resp = await page(client, cw.alex, f"?scope=project&project={cw.home.key}")
    assert re.search(r'value="project"[^>]*checked', resp.text)
    assert f'value="{cw.home.key}"' in resp.text
    assert not re.search(r'value="requests"[^>]*checked', resp.text)
    personal = await page(client, cw.alex)
    assert re.search(r'value="requests"[^>]*checked', personal.text)
    assert "anyone with the feed address can see the client names" in resp.text


async def test_subscribe_macro_links_to_the_filled_in_form() -> None:
    env: Environment = get_templates().env
    source = (
        '{% from "components/calendar_feeds.html" import calendar_feeds_link %}'
        "{{ calendar_feeds_link('ACME') }}|{{ calendar_feeds_link() }}"
    )
    project_link, own_link = env.from_string(source).render().split("|")
    assert 'href="/my/calendar-feeds/?scope=project&amp;project=ACME#new-feed"' in project_link
    assert 'href="/my/calendar-feeds/?scope=me#new-feed"' in own_link
    assert "Subscribe" in project_link
