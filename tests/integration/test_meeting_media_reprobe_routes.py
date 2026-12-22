"""The "probe again" entry points: admin REST, the dashboard button and the meeting page's action.

Instance administrators only: a member's key or session gets 403, a form
without its CSRF token is refused, and an unknown meeting is 404 on the API.
The dashboard shows the button with the count only while there are
recordings in the bulk scope; the meeting page shows the metadata state and
the action only to administrators and only in a final failed or unavailable
state.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.meeting import Meeting
from specivo.services import attachment_service, meeting_media_probe
from tests.fixtures import meeting_media as samples
from tests.integration.browser_session import browser_headers
from tests.integration.meeting_world import World, build_world, call, create_meeting

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

CONTENT = samples.mp3(16 * 1024)
API = "/api/v1/admin/meeting-media/"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MRQ")


@pytest.fixture(autouse=True)
def upload_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    target = tmp_path / "attachments"
    monkeypatch.setattr(attachment_service, "_upload_dir", target)
    monkeypatch.setattr(meeting_media_probe, "queue_probes", lambda items: len(items))
    return target


async def _recording(client: AsyncClient, world: World, db: AsyncSession, status: str, error: str | None) -> Meeting:
    number = int((await create_meeting(client, world))["number"])
    files = {"file": ("weekly sync.mp3", CONTENT, "audio/mpeg")}
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/media/", files=files)
    assert resp.status_code == 201, resp.text
    probe = {"error": error, "attempts": 5, "at": utcnow().isoformat()} if error else {"container": "mp3"}
    await db.execute(
        update(Meeting)
        .where(Meeting.project_id == world.project.id, Meeting.number == number)
        .values(media_probe_status=status, media_probe=probe, media_playable="unknown")
    )
    await db.commit()
    return await _row(db, world, number)


async def _row(db: AsyncSession, world: World, number: int) -> Meeting:
    meeting = await db.scalar(
        select(Meeting)
        .where(Meeting.project_id == world.project.id, Meeting.number == number)
        .execution_options(populate_existing=True)
    )
    assert meeting is not None
    return meeting


def _page(world: World, number: int) -> str:
    return f"/projects/{world.project.key}/meetings/{number}/"


# ---------------------------------------------------------------------------
# REST
# ---------------------------------------------------------------------------


async def test_the_api_is_for_administrators_only(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    meeting = await _recording(client, world, db_session, "failed", "gave_up")
    for who in ("member", "manager", "agent"):
        assert (await call(client, world, who, "GET", f"{API}reprobe/")).status_code == 403, who
        assert (await call(client, world, who, "POST", f"{API}reprobe/")).status_code == 403, who
        assert (await call(client, world, who, "POST", f"{API}{meeting.id}/reprobe/")).status_code == 403, who
    assert (await call(client, world, None, "POST", f"{API}reprobe/")).status_code == 401
    assert (await _row(db_session, world, meeting.number)).media_probe_status == "failed"


async def test_the_api_probes_all_again_and_one_meeting(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    gave_up = await _recording(client, world, db_session, "failed", "gave_up")
    unreadable = await _recording(client, world, db_session, "failed", "unreadable")
    got = await call(client, world, "admin", "GET", f"{API}reprobe/")
    assert got.status_code == 200 and got.json() == {"count": 1}

    resp = await call(client, world, "admin", "POST", f"{API}reprobe/")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"scope": "all", "count": 1, "queued": 1}
    assert (await _row(db_session, world, gave_up.number)).media_probe_status == "pending"
    assert (await _row(db_session, world, unreadable.number)).media_probe_status == "failed"

    resp = await call(client, world, "admin", "POST", f"{API}{unreadable.id}/reprobe/")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"scope": "meeting", "count": 1, "queued": 1}
    assert (await _row(db_session, world, unreadable.number)).media_probe_status == "pending"
    again = await call(client, world, "admin", "POST", f"{API}{unreadable.id}/reprobe/")
    assert again.json() == {"scope": "meeting", "count": 0, "queued": 0}


async def test_an_unknown_meeting_is_404(client: AsyncClient, world: World) -> None:
    resp = await call(client, world, "admin", "POST", f"{API}2147483000/reprobe/")
    assert resp.status_code == 404
    assert (await call(client, world, "admin", "POST", f"{API}0/reprobe/")).status_code == 422


# ---------------------------------------------------------------------------
# Admin dashboard
# ---------------------------------------------------------------------------


async def test_the_dashboard_shows_the_button_with_the_count_and_it_queues(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    headers = await browser_headers(client, world.user("admin").login)
    page = (await client.get("/admin/", headers=headers)).text
    assert 'data-testid="admin-media-reprobe"' not in page

    meeting = await _recording(client, world, db_session, "unavailable", "ffprobe_not_found")
    page = (await client.get("/admin/", headers=headers)).text
    assert 'data-testid="admin-media-reprobe"' in page
    assert "1 recording has no metadata" in page

    resp = await client.post("/admin/meeting-media/reprobe/", headers=headers)
    assert resp.status_code == 303, resp.text
    assert resp.headers["location"].endswith("/admin/?reprobed=1&queued=1")
    assert (await _row(db_session, world, meeting.number)).media_probe_status == "pending"
    page = (await client.get("/admin/?reprobed=1&queued=1", headers=headers)).text
    assert 'data-testid="admin-media-reprobed"' in page and "1 recording queued to be probed again." in page
    assert 'data-testid="admin-media-reprobe"' not in page
    page = (await client.get("/admin/?reprobed=250&queued=100", headers=headers)).text
    assert "250 recordings will be probed again: 100 queued now" in page
    for junk in ("abc", "\u00b2", "-1", "9" * 20):
        resp = await client.get("/admin/", params={"reprobed": junk}, headers=headers)
        assert resp.status_code == 200, junk
        assert 'data-testid="admin-media-reprobed"' not in resp.text, junk


async def test_the_dashboard_form_needs_its_csrf_token_and_an_administrator(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    meeting = await _recording(client, world, db_session, "failed", "gave_up")
    admin = await browser_headers(client, world.user("admin").login)
    no_token = {"Cookie": admin["Cookie"]}
    assert (await client.post("/admin/meeting-media/reprobe/", headers=no_token)).status_code == 403
    member = await browser_headers(client, world.user("member").login)
    assert (await client.post("/admin/meeting-media/reprobe/", headers=member)).status_code == 403
    assert (await _row(db_session, world, meeting.number)).media_probe_status == "failed"


# ---------------------------------------------------------------------------
# Meeting page
# ---------------------------------------------------------------------------


async def test_the_meeting_action_is_for_administrators_and_final_states(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    crashed = await _recording(client, world, db_session, "failed", "ffprobe_crashed")
    stored = await _recording(client, world, db_session, "ok", None)
    admin = await browser_headers(client, world.user("admin").login)
    member = await browser_headers(client, world.user("manager").login)

    page = (await client.get(_page(world, crashed.number), headers=admin)).text
    assert 'data-testid="meeting-media-reprobe"' in page and "ffprobe_crashed" in page
    page = (await client.get(_page(world, crashed.number), headers=member)).text
    assert 'data-testid="meeting-media-reprobe"' not in page
    page = (await client.get(_page(world, stored.number), headers=admin)).text
    assert 'data-testid="meeting-media-reprobe"' not in page

    url = _page(world, crashed.number) + "media/reprobe/"
    assert (await client.post(url, headers=member)).status_code == 403
    assert (await client.post(url, headers={"Cookie": admin["Cookie"]})).status_code == 403
    assert (await _row(db_session, world, crashed.number)).media_probe_status == "failed"

    resp = await client.post(url, headers=admin)
    assert resp.status_code == 303, resp.text
    assert resp.headers["location"].endswith(f"{_page(world, crashed.number)}?notice=reprobed")
    row = await _row(db_session, world, crashed.number)
    assert row.media_probe_status == "pending" and row.media_probe["download_only"] is True
    page = (await client.get(_page(world, crashed.number) + "?notice=reprobed", headers=admin)).text
    assert 'data-testid="meeting-reprobed"' in page
    assert 'data-testid="meeting-media-reprobe"' not in page  # pending now

    resp = await client.post(_page(world, stored.number) + "media/reprobe/", headers=admin)
    assert resp.headers["location"].endswith("?notice=reprobe_none")
