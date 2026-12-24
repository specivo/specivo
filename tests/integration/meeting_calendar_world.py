"""Meetings and meeting series for the calendar tests: the meetings world plus readers in two time zones.

Not a test module. Built on :mod:`tests.integration.meeting_world`
(:func:`build_world`): ``participant`` (Viewer, ``Asia/Bangkok``) takes part
in the meetings, ``member`` (Viewer, UTC) is a member who does not,
``issues_only`` reads issues but not meetings, and ``neighbour`` is a Viewer
of the other project only. "Now" is fixed at :data:`NOW`
(2026-12-02T18:00Z: already 3 December in Bangkok).

Meetings and series are made over REST as ``manager``, so numbering,
participants and materialising run as in production.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.role import Role
from specivo.models.user import User
from specivo.services import calendar_service
from specivo.services.api_key_service import ApiKeyService
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from tests.factories.user import UserFactory
from tests.integration.meeting_world import VIEWER, World, build_world, call, join

NOW = datetime(2026, 12, 2, 18, 0, tzinfo=UTC)


@pytest.fixture
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> datetime:
    """Make :data:`NOW` the calendar's "now" (feeds and default windows)."""
    monkeypatch.setattr(calendar_service, "utc_now", lambda: NOW)
    return NOW


async def build_calendar_meetings_world(db: AsyncSession, prefix: str) -> World:
    """The meetings world with the readers' zones set and a ``neighbour`` in the other project only."""
    world = await build_world(db, prefix)
    world.user("participant").timezone = "Asia/Bangkok"
    world.user("member").timezone = "UTC"
    world.user("issues_only").timezone = "UTC"
    neighbour = UserFactory.build(
        login=f"{prefix.lower()}_neighbour", display_name=f"{prefix} neighbour", status="active", timezone="UTC"
    )
    db.add(neighbour)
    await db.flush()
    role = Role(name=f"{prefix} Neighbour viewer", permissions=VIEWER, builtin=0, issues_visibility="default")
    db.add(role)
    await db.flush()
    await join(db, neighbour, world.other, role)
    _key, raw = await ApiKeyService().create_key(
        db, neighbour.id, f"{prefix.lower()}-neighbour", check_scope_access=False
    )
    world.keys["neighbour"] = raw
    await db.commit()
    clear_role_cache(db)
    world.users["neighbour"] = neighbour
    return world


async def meeting(client: AsyncClient, world: World, **fields: object) -> dict:
    """A meeting made by the manager: 3 December 10:00-10:45 in Bangkok unless *fields* say otherwise."""
    body = {
        "title": "Weekly sync",
        "starts_at": "2026-12-03T10:00:00",
        "ends_at": "2026-12-03T10:45:00",
        "timezone": "Asia/Bangkok",
        "participants": [{"user_id": world.user("participant").id}],
        **fields,
    }
    resp = await call(client, world, "manager", "POST", world.base, json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def series(client: AsyncClient, world: World, **fields: object) -> dict:
    """A series made by the manager: weekly on Mondays at 10:00 in Bangkok, 45 minutes, unless *fields* say."""
    body = {
        "name": "Monday planning",
        "title": "Monday planning",
        "duration_minutes": 45,
        "location": "Room 4",
        "dtstart": "2026-11-30T10:00:00",
        "timezone": "Asia/Bangkok",
        "recurrence": {"freq": "weekly", "byday": ["MO"]},
        "participants": [{"user_id": world.user("participant").id}],
        **fields,
    }
    url = f"/api/v1/projects/{world.project.key}/meeting-series/"
    resp = await call(client, world, "manager", "POST", url, json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def materialise(client: AsyncClient, world: World, series_id: int, at: str, *, cancel: bool = False) -> dict:
    """The meeting of occurrence *at* (UTC, ``Z``), made or cancelled by the manager."""
    url = f"/api/v1/projects/{world.project.key}/meeting-series/{series_id}/occurrences/"
    resp = await call(client, world, "manager", "POST", url, json={"occurrence_at": at, "cancel": cancel})
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


async def patch_meeting(client: AsyncClient, world: World, made: dict, **fields: object) -> dict:
    """Change meeting *made* as the manager."""
    url = f"{world.base}{made['number']}/"
    current = await call(client, world, "manager", "GET", url)
    assert current.status_code == 200, current.text
    body = {"lock_version": current.json()["lock_version"], **fields}
    resp = await call(client, world, "manager", "PATCH", url, json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def agenda(client: AsyncClient, world: World, who: str, since: str, until: str, scope: str = "me") -> Response:
    """``GET /api/v1/agenda/`` with *who*'s key, meetings only."""
    params = {"since": since, "until": until, "scope": scope, "kinds": "meeting"}
    return await call(client, world, who, "GET", "/api/v1/agenda/", params=params)


async def page(client: AsyncClient, user: User, url: str, headers: dict[str, str] | None = None) -> Response:
    """A web page as *user*, signed in with a session cookie (and *headers*, e.g. the day popover's)."""
    cookies = {"access_token": _make_access_token(user, get_settings())}
    return await client.get(url, cookies=cookies, headers=headers, follow_redirects=False)
