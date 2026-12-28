"""``/api/v1/calendar-feeds/``: the URL shown once, session-only creation and rotation, the 20-feed limit,
other people's feeds as 404, the instance switch, and the audit rows.

Alex and Priya are non-admin members of the world in
:mod:`tests.integration.calendar_world`.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.calendar_feed import CalendarFeed
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.api_key_service import ApiKeyService
from specivo.services.auth_service import _make_access_token
from specivo.services.calendar_feed_service import ENABLED_SETTING_KEY, MAX_ACTIVE_FEEDS, hash_token
from specivo.services.security_audit_service import AuditEvent
from specivo.services.settings_service import SettingsService
from specivo.testing.browser_client import cookie_headers, open_browser_session, replayed_token_headers
from specivo.testing.conftest_base import only_own_audit_rows
from tests.integration.calendar_world import CalendarWorld, build_calendar_world, frozen_now  # noqa: F401
from tests.integration.feed_helpers import make_feed

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

URL = "/api/v1/calendar-feeds/"


@pytest.fixture
async def cw(db_session: AsyncSession, frozen_now) -> CalendarWorld:  # noqa: F811
    return await build_calendar_world(db_session, "ICA")


#: A live browser session of each person of the world, by user id (filled per test).
_SESSIONS: dict[int, dict[str, str]] = {}


@pytest.fixture(autouse=True)
async def _browser_sessions(db_session: AsyncSession, cw: CalendarWorld) -> None:
    _SESSIONS.clear()
    for user in (cw.alex, cw.priya, cw.omar):
        _SESSIONS[user.id] = await open_browser_session(db_session, user)


def auth(user: User) -> dict[str, str]:
    """*user* in a live browser session: creating and rotating a feed needs one."""
    return cookie_headers(_SESSIONS[user.id])


def token_auth(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_access_token(user, get_settings())}"}


def error(resp) -> dict:
    (err,) = resp.json()["errors"]
    return err


def token_of(url: str) -> str:
    return url.rsplit("/", 1)[1].removesuffix(".ics")


async def test_the_url_is_shown_once_and_the_list_has_only_the_prefix(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    resp = await client.post(URL, json={"name": "My items"}, headers=auth(cw.alex))
    assert resp.status_code == 201, resp.text
    created = resp.json()
    token = token_of(created["url"])
    assert created["url"].endswith(f"/calendar/feeds/{token}.ics")
    assert created["token_prefix"] == token[:8]
    assert created["scope"] == "me" and created["project"] is None
    assert created["kinds"] == ["issues", "meetings", "recurring", "requests", "sprints", "versions"]
    assert created["issue_span"] == "due"
    listed = await client.get(URL, headers=auth(cw.alex))
    assert listed.status_code == 200
    assert token not in listed.text
    (row,) = listed.json()
    assert row == {key: value for key, value in created.items() if key != "url"}
    # Only the hash is stored: the raw token is in no column of the row.
    feed = await db_session.get(CalendarFeed, created["id"])
    assert feed is not None and feed.token_hash == hash_token(token)
    assert token not in repr({column.key: getattr(feed, column.key) for column in CalendarFeed.__table__.columns})
    fetched = await client.get(f"/calendar/feeds/{token}.ics")
    assert fetched.status_code == 200


async def test_a_project_feed_names_its_project(client: AsyncClient, cw: CalendarWorld) -> None:
    defaulted = await client.post(
        URL, json={"name": "Team", "scope": "project", "project": cw.home.key}, headers=auth(cw.alex)
    )
    assert defaulted.status_code == 201, defaulted.text
    assert defaulted.json()["kinds"] == ["issues", "meetings", "recurring", "sprints", "versions"]
    body = {"name": "Home", "scope": "project", "project": cw.home.key, "kinds": ["issues"], "issue_span": "span"}
    resp = await client.post(URL, json=body, headers=auth(cw.priya))
    assert resp.status_code == 201, resp.text
    created = resp.json()
    assert (created["project"], created["kinds"], created["issue_span"]) == (cw.home.key, ["issues"], "span")


async def test_a_project_the_owner_may_not_read_is_404(client: AsyncClient, cw: CalendarWorld) -> None:
    resp = await client.post(
        URL, json={"name": "Hidden", "scope": "project", "project": cw.world.hidden.key}, headers=auth(cw.priya)
    )
    assert resp.status_code == 404


@pytest.mark.parametrize(
    "body",
    [
        {"name": "x", "scope": "project"},
        {"name": "x", "scope": "me", "project": "ACME"},
        {"name": "x", "kinds": ["unrecognised"]},
        {"name": ""},
        {"name": "x", "token": "chosen"},
    ],
)
async def test_invalid_bodies_are_422(client: AsyncClient, cw: CalendarWorld, body: dict) -> None:
    resp = await client.post(URL, json=body, headers=auth(cw.alex))
    assert resp.status_code == 422, resp.text


async def test_an_api_key_cannot_create_or_rotate(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    feed, _token = await make_feed(db_session, cw.alex)
    _key, raw = await ApiKeyService().create_key(db_session, cw.alex.id, "ica-key")
    await db_session.commit()
    headers = {"Authorization": f"Bearer {raw}"}
    created = await client.post(URL, json={"name": "By key"}, headers=headers)
    assert created.status_code == 403
    assert error(created)["code"] == "api_key_not_allowed"
    rotated = await client.post(f"{URL}{feed.id}/rotate/", headers=headers)
    assert rotated.status_code == 403
    assert error(rotated)["code"] == "api_key_not_allowed"
    # Listing, renaming and revoking stay open to the owner's key (no token is handed out).
    listed = await client.get(URL, headers=headers)
    assert listed.status_code == 200 and [row["id"] for row in listed.json()] == [feed.id]


async def test_a_project_limited_key_cannot_use_the_routes(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    _key, raw = await ApiKeyService().create_key(
        db_session, cw.alex.id, "ica-limited", scopes={"projects": [cw.home.id]}, check_scope_access=False
    )
    await db_session.commit()
    resp = await client.get(URL, headers={"Authorization": f"Bearer {raw}"})
    assert resp.status_code == 403


async def test_at_most_twenty_active_feeds(client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld) -> None:
    for number in range(MAX_ACTIVE_FEEDS):
        await make_feed(db_session, cw.alex, name=f"Feed {number}")
    refused = await client.post(URL, json={"name": "One more"}, headers=auth(cw.alex))
    assert refused.status_code == 422
    assert error(refused)["code"] == "calendar_feed_limit"
    first = (await client.get(URL, headers=auth(cw.alex))).json()[-1]
    assert (await client.delete(f"{URL}{first['id']}/", headers=auth(cw.alex))).status_code == 204
    assert (await client.post(URL, json={"name": "One more"}, headers=auth(cw.alex))).status_code == 201


async def test_another_persons_feed_is_404(client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld) -> None:
    feed, token = await make_feed(db_session, cw.alex)
    priya = auth(cw.priya)
    assert (await client.get(URL, headers=priya)).json() == []
    assert (await client.patch(f"{URL}{feed.id}/", json={"name": "Mine"}, headers=priya)).status_code == 404
    assert (await client.delete(f"{URL}{feed.id}/", headers=priya)).status_code == 404
    assert (await client.post(f"{URL}{feed.id}/rotate/", headers=priya)).status_code == 404
    assert (await client.get(f"/calendar/feeds/{token}.ics")).status_code == 200


async def test_rename_and_change_what_is_included(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    feed, _token = await make_feed(db_session, cw.alex)
    resp = await client.patch(
        f"{URL}{feed.id}/", json={"name": "Due dates", "kinds": ["issues"], "issue_span": "span"}, headers=auth(cw.alex)
    )
    assert resp.status_code == 200, resp.text
    assert (resp.json()["name"], resp.json()["kinds"], resp.json()["issue_span"]) == ("Due dates", ["issues"], "span")
    bad = await client.patch(f"{URL}{feed.id}/", json={"scope": "project"}, headers=auth(cw.alex))
    assert bad.status_code == 422


async def test_an_empty_list_gives_a_project_feed_its_defaults_without_requests(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    body = {"name": "Team", "scope": "project", "project": cw.home.key, "kinds": ["issues"]}
    created = await client.post(URL, json=body, headers=auth(cw.alex))
    assert created.status_code == 201, created.text
    resp = await client.patch(f"{URL}{created.json()['id']}/", json={"kinds": []}, headers=auth(cw.alex))
    assert resp.status_code == 200, resp.text
    assert resp.json()["kinds"] == ["issues", "meetings", "recurring", "sprints", "versions"]


async def test_revoke_and_rotate_kill_the_old_url(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    revoked, revoked_token = await make_feed(db_session, cw.alex, name="Revoke me")
    rotated, old_token = await make_feed(db_session, cw.alex, name="Rotate me")
    headers = auth(cw.alex)
    assert (await client.delete(f"{URL}{revoked.id}/", headers=headers)).status_code == 204
    assert (await client.get(f"/calendar/feeds/{revoked_token}.ics")).status_code == 404
    assert (await client.delete(f"{URL}{revoked.id}/", headers=headers)).status_code == 404
    resp = await client.post(f"{URL}{rotated.id}/rotate/", headers=headers)
    assert resp.status_code == 200, resp.text
    new_token = token_of(resp.json()["url"])
    assert new_token != old_token and resp.json()["token_prefix"] == new_token[:8]
    assert (await client.get(f"/calendar/feeds/{old_token}.ics")).status_code == 404
    assert (await client.get(f"/calendar/feeds/{new_token}.ics")).status_code == 200
    assert [row["id"] for row in (await client.get(URL, headers=headers)).json()] == [rotated.id]


async def test_switched_off_creation_is_403(client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld) -> None:
    feed, _token = await make_feed(db_session, cw.alex)
    await SettingsService().set_many(db_session, {ENABLED_SETTING_KEY: "false"})
    await db_session.commit()
    created = await client.post(URL, json={"name": "Off"}, headers=auth(cw.alex))
    assert created.status_code == 403 and error(created)["code"] == "calendar_feeds_disabled"
    rotated = await client.post(f"{URL}{feed.id}/rotate/", headers=auth(cw.alex))
    assert rotated.status_code == 403
    assert (await client.delete(f"{URL}{feed.id}/", headers=auth(cw.alex))).status_code == 204


async def test_create_rotate_and_revoke_are_audited(client: AsyncClient, cw: CalendarWorld, db_session) -> None:
    headers = auth(cw.alex)
    created = (await client.post(URL, json={"name": "Audited"}, headers=headers)).json()
    rotated = (await client.post(f"{URL}{created['id']}/rotate/", headers=headers)).json()
    await client.delete(f"{URL}{created['id']}/", headers=headers)
    rows = (
        (
            await db_session.execute(
                only_own_audit_rows(
                    select(SecurityAuditLog)
                    .where(SecurityAuditLog.resource_type == "calendar_feed")
                    .order_by(SecurityAuditLog.id)
                )
            )
        )
        .scalars()
        .all()
    )
    assert [row.event_type for row in rows] == [
        AuditEvent.CALENDAR_FEED_CREATED,
        AuditEvent.CALENDAR_FEED_ROTATED,
        AuditEvent.CALENDAR_FEED_REVOKED,
    ]
    assert {row.user_id for row in rows} == {cw.alex.id}
    assert rows[0].details == {"scope": "me", "token_prefix": created["token_prefix"]}
    assert rows[1].details["token_prefix"] == rotated["token_prefix"]
    for url in (created["url"], rotated["url"]):
        assert all(token_of(url) not in repr(row.details) for row in rows)


async def test_a_login_token_cannot_create_or_rotate_a_feed(client: AsyncClient, cw: CalendarWorld) -> None:
    """A feed URL outlives the token: a Bearer token, or one replayed as the cookie, is refused."""
    made = await client.post(URL, json={"name": "Mine"}, headers=auth(cw.alex))
    assert made.status_code == 201, made.text
    rotate = f"{URL}{made.json()['id']}/rotate/"
    token = _make_access_token(cw.alex, get_settings())
    for headers in (token_auth(cw.alex), await replayed_token_headers(client, token)):
        for resp in (
            await client.post(URL, json={"name": "Scripted"}, headers=headers),
            await client.post(rotate, headers=headers),
        ):
            assert resp.status_code == 403, resp.text
            assert error(resp)["code"] == "api_key_not_allowed"
