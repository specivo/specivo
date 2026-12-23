"""The series' speaker memory over REST, the label as first heard, and the hidden standing topics count.

``GET /meeting-series/{id}/speakers/`` answers whoever opens the series (as
the series page does), ``DELETE .../speakers/{memory_id}/`` needs
``manage_meetings`` and is audited as a change of the series; a restricted
series is 404 for a non-participant, the same answer as a missing one.
``hidden_topics`` counts the standing topics the reader may not see, and the
series form says so only when there are some.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.meeting_series import MeetingSeriesSpeaker
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.auth_service import _make_access_token
from specivo.testing.conftest_base import only_own_audit_rows
from tests.integration.meeting_world import World, add_issue, build_world, call

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

WEEKS = ("2026-11-30T03:00:00Z", "2026-12-07T03:00:00Z")
HINT = 'data-testid="series-hidden-topics"'


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MSX")


def _series_url(world: World, series_id: int | str) -> str:
    return f"/api/v1/projects/{world.project.key}/meeting-series/{series_id}/"


async def _series(client: AsyncClient, world: World, who: str = "author", **fields: object) -> int:
    body = {
        "name": "Weekly planning",
        "dtstart": "2026-11-30T10:00:00",
        "timezone": "Asia/Bangkok",
        "recurrence": {"freq": "weekly", "byday": ["MO"]},
        **fields,
    }
    resp = await call(client, world, who, "POST", f"/api/v1/projects/{world.project.key}/meeting-series/", json=body)
    assert resp.status_code == 201, resp.text
    return int(resp.json()["id"])


async def _occurrence(client: AsyncClient, world: World, series_id: int, at: str) -> int:
    resp = await call(client, world, "author", "POST", f"{_series_url(world, series_id)}occurrences/", json={
        "occurrence_at": at
    })  # fmt: skip
    assert resp.status_code == 201, resp.text
    return int(resp.json()["number"])


async def _map_label(client: AsyncClient, world: World, number: int, label: str, **body: object) -> None:
    """Import a one-line transcript spoken by *label* into meeting *number* and map that label by hand."""
    vtt = f"WEBVTT\n\n00:00:01.000 --> 00:00:01.900\n<v {label}>Hello</v>\n\n".encode()
    files = {"file": ("call.vtt", vtt, "text/vtt")}
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/transcript/", files=files)
    assert resp.status_code == 201, resp.text
    listed = (await call(client, world, "author", "GET", f"{world.base}{number}/speakers/")).json()["items"]
    speaker = next(s for s in listed if s["label"] == label)
    resp = await call(client, world, "author", "PATCH", f"{world.base}{number}/speakers/{speaker['id']}/", json=body)
    assert resp.status_code == 200, resp.text


async def _speakers(client: AsyncClient, world: World, who: str, series_id: int | str) -> Response:
    return await call(client, world, who, "GET", f"{_series_url(world, series_id)}speakers/")


async def test_the_label_is_shown_as_first_heard_and_matched_ignoring_case(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    series_id = await _series(client, world)
    first = await _occurrence(client, world, series_id, WEEKS[0])
    await _map_label(client, world, first, "Team Lead", user_id=world.user("participant").id)
    # The same label in another case, mapped to someone else: the person changes, the label stays as first heard.
    second = await _occurrence(client, world, series_id, WEEKS[1])
    await _map_label(client, world, second, "TEAM LEAD", user_id=world.user("manager").id)

    resp = await _speakers(client, world, "member", series_id)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["series_id"] == series_id
    [item] = body["items"]
    assert item["label"] == "Team Lead" and item["guest"] is False
    assert item["user"]["login"] == world.user("manager").login and item["person"] == item["user"]["name"]
    row = await db_session.scalar(select(MeetingSeriesSpeaker).where(MeetingSeriesSpeaker.series_id == series_id))
    assert row is not None and (row.label_normalized, row.display_label) == ("team lead", "Team Lead")


async def test_a_guest_is_named_and_flagged(client: AsyncClient, world: World) -> None:
    series_id = await _series(client, world)
    number = await _occurrence(client, world, series_id, WEEKS[0])
    await _map_label(client, world, number, "Guest speaker", external_name="Somchai Prasert")
    [item] = (await _speakers(client, world, "author", series_id)).json()["items"]
    assert (item["label"], item["person"], item["guest"], item["user"]) == (
        "Guest speaker",
        "Somchai Prasert",
        True,
        None,
    )


async def test_forget_needs_manage_meetings_and_is_audited(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    series_id = await _series(client, world)
    number = await _occurrence(client, world, series_id, WEEKS[0])
    await _map_label(client, world, number, "Team lead", user_id=world.user("participant").id)
    [item] = (await _speakers(client, world, "member", series_id)).json()["items"]
    url = f"{_series_url(world, series_id)}speakers/{item['id']}/"

    # A viewer reads the memory but may not forget.
    denied = await call(client, world, "member", "DELETE", url)
    assert denied.status_code == 403, denied.text
    assert (await call(client, world, "outsider", "DELETE", url)).status_code == 404
    assert (await call(client, world, None, "DELETE", url)).status_code == 401

    done = await call(client, world, "author", "DELETE", url)
    assert done.status_code == 204, done.text
    assert (await _speakers(client, world, "author", series_id)).json()["items"] == []
    rows = (
        await db_session.scalars(
            only_own_audit_rows(
                select(SecurityAuditLog).where(
                    SecurityAuditLog.event_type == "meeting_series_updated",
                    SecurityAuditLog.resource_id == series_id,
                    SecurityAuditLog.user_id == world.user("author").id,
                )
            )
        )
    ).all()
    assert ["speakers"] in [r.details.get("changed") for r in rows]
    # Forgotten: again, and an id of another series, are 404.
    assert (await call(client, world, "author", "DELETE", url)).status_code == 404
    other = await _series(client, world, name="Other series")
    resp = await call(client, world, "author", "DELETE", f"{_series_url(world, other)}speakers/{item['id']}/")
    assert resp.status_code == 404


async def test_a_restricted_series_answers_a_non_participant_like_a_missing_one(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    series_id = await _series(
        client,
        world,
        name="Board sync",
        visibility="participants",
        participants=[{"user_id": world.user("author").id}, {"user_id": world.user("participant").id}],
    )
    db_session.add(
        MeetingSeriesSpeaker(
            series_id=series_id,
            label_normalized="board chair",
            display_label="Board Chair",
            user_id=world.user("participant").id,
        )
    )
    await db_session.commit()
    memory_id = await db_session.scalar(
        select(MeetingSeriesSpeaker.id).where(MeetingSeriesSpeaker.series_id == series_id)
    )
    seen = await _speakers(client, world, "participant", series_id)
    assert seen.status_code == 200 and "Board Chair" in seen.text

    missing = 999_999
    for who in ("member", "manager"):
        hidden = await _speakers(client, world, who, series_id)
        gone = await _speakers(client, world, who, missing)
        assert (hidden.status_code, hidden.text) == (gone.status_code, gone.text) and hidden.status_code == 404
        assert "Board" not in hidden.text
    forget = await call(client, world, "manager", "DELETE", f"{_series_url(world, series_id)}speakers/{memory_id}/")
    forget_missing = await call(client, world, "manager", "DELETE", f"{_series_url(world, missing)}speakers/1/")
    assert (forget.status_code, forget.text) == (forget_missing.status_code, forget_missing.text)
    assert forget.status_code == 404
    assert await db_session.scalar(select(MeetingSeriesSpeaker.id).where(MeetingSeriesSpeaker.id == memory_id))


async def _edit_page(client: AsyncClient, world: World, who: str, series_id: int) -> str:
    cookies = {"access_token": _make_access_token(world.user(who), get_settings())}
    url = f"/projects/{world.project.key}/meeting-series/{series_id}/edit/"
    resp = await client.get(url, cookies=cookies, follow_redirects=False)
    assert resp.status_code == 200, resp.status_code
    return resp.text


async def test_hidden_topics_are_counted_and_hinted_only_when_there_are_some(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await add_issue(db_session, world, "Budget review")
    secret = await add_issue(db_session, world, "Merger notes", private_by="manager")
    open_key = f"{world.project.key}-1"
    secret_key = f"{world.project.key}-{secret.sequence_number}"
    series_id = await _series(client, world, who="manager", topics=[open_key, secret_key])

    as_manager = (await call(client, world, "manager", "GET", _series_url(world, series_id))).json()
    assert as_manager["hidden_topics"] == 0 and len(as_manager["topics"]) == 2
    as_author = (await call(client, world, "author", "GET", _series_url(world, series_id))).json()
    assert as_author["hidden_topics"] == 1
    assert [t["issue_ref"] for t in as_author["topics"]] == [open_key]
    listed = await call(client, world, "author", "GET", f"/api/v1/projects/{world.project.key}/meeting-series/")
    assert [s["hidden_topics"] for s in listed.json()["items"]] == [1]

    html = await _edit_page(client, world, "author", series_id)
    assert HINT in html and "1 topic you cannot see stays on the series." in html
    assert "Merger notes" not in html and secret_key not in html
    assert HINT not in await _edit_page(client, world, "manager", series_id)
    plain = await _series(client, world, name="No secrets", topics=[open_key])
    assert HINT not in await _edit_page(client, world, "author", plain)
