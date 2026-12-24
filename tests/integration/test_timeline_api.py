"""``GET /api/v1/projects/{key}/timeline/``: shape, defaults, validation codes, 404s and visibility.

Non-admin members only (Alex in Bangkok edits, Priya in UTC views); hidden
issues are checked to be absent from the whole response body, by key and title.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.user import User
from specivo.models.version import Version
from specivo.services import calendar_service
from specivo.services.auth_service import _make_access_token
from tests.integration.timeline_world import NOW, TimelineWorld, build_timeline_world, dated, dec, precedes

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

DECEMBER = {"since": "2026-12-01", "until": "2026-12-31"}


@pytest.fixture
async def tw(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> TimelineWorld:
    monkeypatch.setattr(calendar_service, "utc_now", lambda: NOW)
    monkeypatch.setattr("specivo.services.timeline_service.utc_now", lambda: NOW)
    return await build_timeline_world(db_session, "TLA")


def url(tw: TimelineWorld, key: str | None = None) -> str:
    return f"/api/v1/projects/{key or tw.home.key}/timeline/"


def auth(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_access_token(user, get_settings())}"}


def error(resp) -> dict:
    (err,) = resp.json()["errors"]
    return err


async def test_shape_of_the_answer(client: AsyncClient, db_session: AsyncSession, tw: TimelineWorld) -> None:
    pred = await dated(db_session, tw, "Lay the foundation", dec(1), dec(6), fixed_version_id=tw.v19.id)
    succ = await dated(db_session, tw, "Raise the walls", dec(5), dec(9), fixed_version_id=tw.v19.id, done_ratio=20)
    loose = await dated(db_session, tw, "Write the FAQ", None, None)
    await precedes(db_session, pred, succ, 2)

    resp = await client.get(url(tw), params=DECEMBER, headers=auth(tw.alex))

    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "private, no-store"
    body = resp.json()
    assert body["project"] == tw.home.key
    assert body["group"] == "version"
    assert body["window"] == {
        "first_day": "2026-12-01",
        "last_day": "2026-12-31",
        "today": "2026-12-03",
        "timezone": "Asia/Bangkok",
        "default": False,
    }
    assert body["groups"] == [{"key": f"version:{tw.v19.id}", "label": "1.9"}]
    assert [r["ref"] for r in body["rows"]] == [pred.display_key, succ.display_key]
    assert body["rows"][1] == {
        "ref": succ.display_key,
        "url": f"/issue/{succ.display_key}/",
        "title": "Raise the walls",
        "start": "2026-12-05",
        "due": "2026-12-09",
        "shape": "bar",
        "group": f"version:{tw.v19.id}",
        "parent": None,
        "status": body["rows"][1]["status"],
        "closed": False,
        "done_ratio": 20,
        "markers": [
            {"code": "due_after_version", "at_risk": True, "ref": None, "name": "1.9", "date": "2026-12-08"},
            {
                "code": "starts_before_predecessor_ends",
                "at_risk": True,
                "ref": pred.display_key,
                "name": None,
                "date": "2026-12-06",
            },
        ],
        "editable": True,
        "derived": False,
        "lock_version": succ.lock_version,
        "assignee": None,
        "version": {"id": tw.v19.id, "name": "1.9"},
    }
    assert body["dependencies"] == [{"from": pred.display_key, "to": succ.display_key, "delay": 2, "violated": True}]
    assert body["markers"] == [
        {
            "kind": "sprint",
            "name": "Sprint 7",
            "url": f"/projects/{tw.home.key}/sprints/{tw.sprint.id}/",
            "closed": False,
            "date": None,
            "start": "2026-12-01",
            "end": "2026-12-14",
            "markers": [],
        },
        {
            "kind": "version",
            "name": "1.9",
            "url": f"/projects/{tw.home.key}/versions/{tw.v19.id}/",
            "closed": False,
            "date": "2026-12-08",
            "start": None,
            "end": None,
            "markers": [],
        },
        {
            "kind": "version",
            "name": "2.0",
            "url": f"/projects/{tw.home.key}/versions/{tw.v20.id}/",
            "closed": False,
            "date": "2026-12-20",
            "start": None,
            "end": None,
            "markers": [],
        },
    ]
    (unscheduled,) = body["unscheduled"]
    assert (unscheduled["ref"], unscheduled["shape"], unscheduled["group"]) == (loose.display_key, None, None)
    assert body["truncated"] is False and body["unscheduled_truncated"] is False


async def test_default_window_in_the_callers_zone(
    client: AsyncClient, db_session: AsyncSession, tw: TimelineWorld
) -> None:
    await dated(db_session, tw, "Starts early", dec(3), dec(5))
    await dated(db_session, tw, "Due late", None, dec(28))

    resp = await client.get(url(tw), headers=auth(tw.priya))

    assert resp.status_code == 200, resp.text
    window = resp.json()["window"]
    assert (window["first_day"], window["last_day"]) == ("2026-11-26", "2027-01-04")
    assert (window["today"], window["timezone"]) == ("2026-12-02", "UTC")


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"since": "2026-12-10", "until": "2026-12-01"}, "until"),
        ({"since": "tomorrow"}, "since"),
        ({"since": "1800-01-01"}, "since"),
        ({"group": "tracker"}, "group"),
        ({"version": "abc"}, "version"),
        ({"sprint": "1.5"}, "sprint"),
        ({"status": "no such status"}, "status"),
        ({"version": "9999999999"}, "version"),
        ({"sprint": "\u00b2"}, "sprint"),
        ({"status": "99999999999"}, "status"),
        ({"as_of": "2026-12-01"}, None),
    ],
)
async def test_bad_parameters_are_422(client: AsyncClient, tw: TimelineWorld, params: dict, field: str | None) -> None:
    resp = await client.get(url(tw), params=params, headers=auth(tw.alex))
    if field is None:
        # as_of is not a parameter of this read: it is ignored.
        assert resp.status_code == 200, resp.text
        return
    assert resp.status_code == 422, resp.text
    assert error(resp)["field"] == field


async def test_a_non_member_gets_the_same_404_as_a_missing_project(client: AsyncClient, tw: TimelineWorld) -> None:
    hidden = await client.get(url(tw), headers=auth(tw.omar))
    missing = await client.get(url(tw, "NOPE"), headers=auth(tw.omar))
    assert hidden.status_code == missing.status_code == 404
    assert error(hidden)["code"] == error(missing)["code"] == "not_found"
    assert error(hidden)["message"].replace(tw.home.key, "X") == error(missing)["message"].replace("NOPE", "X")


async def test_unauthenticated_is_401(client: AsyncClient, tw: TimelineWorld) -> None:
    assert (await client.get(url(tw))).status_code == 401


async def test_a_viewer_gets_rows_that_are_not_editable(
    client: AsyncClient, db_session: AsyncSession, tw: TimelineWorld
) -> None:
    await dated(db_session, tw, "Current work", dec(4), dec(6))
    resp = await client.get(url(tw), params=DECEMBER, headers=auth(tw.priya))
    assert resp.status_code == 200, resp.text
    rows = resp.json()["rows"]
    assert rows and not any(row["editable"] for row in rows)


async def test_a_hidden_successor_is_absent_from_the_body(
    client: AsyncClient, db_session: AsyncSession, tw: TimelineWorld
) -> None:
    pred = await dated(db_session, tw, "Lay the foundation", dec(1), dec(6))
    secret = await dated(db_session, tw, "Quiet harbour plan", dec(3), dec(8), assignee=tw.alex, private=True)
    await precedes(db_session, pred, secret)

    resp = await client.get(url(tw), params=DECEMBER, headers=auth(tw.priya))

    assert resp.status_code == 200, resp.text
    assert secret.display_key not in resp.text and secret.subject not in resp.text
    assert resp.json()["dependencies"] == []
    alex = await client.get(url(tw), params=DECEMBER, headers=auth(tw.alex))
    assert [d["to"] for d in alex.json()["dependencies"]] == [secret.display_key]


async def test_a_hidden_assignee_filter_answers_like_an_unknown_one(client: AsyncClient, tw: TimelineWorld) -> None:
    hidden = await client.get(url(tw), params={"assignee": tw.omar.login}, headers=auth(tw.priya))
    unknown = await client.get(url(tw), params={"assignee": "nobody_here"}, headers=auth(tw.priya))
    assert hidden.status_code == unknown.status_code == 404
    assert error(hidden)["code"] == error(unknown)["code"]
    assert error(hidden)["message"].replace(tw.omar.login, "X") == error(unknown)["message"].replace("nobody_here", "X")


async def test_an_unreadable_version_filter_answers_like_an_unknown_one(
    client: AsyncClient, db_session: AsyncSession, tw: TimelineWorld
) -> None:
    elsewhere = Version(project_id=tw.world.hidden.id, name="Hidden 3.1", status="open", sharing="system")
    db_session.add(elsewhere)
    await db_session.commit()
    missing = 2_147_483_000

    hidden = await client.get(url(tw), params={"version": elsewhere.id}, headers=auth(tw.priya))
    unknown = await client.get(url(tw), params={"version": missing}, headers=auth(tw.priya))

    assert hidden.status_code == unknown.status_code == 404
    assert error(hidden)["code"] == error(unknown)["code"] == "not_found"
    assert error(hidden)["field"] == error(unknown)["field"] == "version"
    assert error(hidden)["message"].replace(str(elsewhere.id), "N") == error(unknown)["message"].replace(
        str(missing), "N"
    )
    assert "Hidden 3.1" not in hidden.text
    # An administrator may read the other project: the filter applies.
    admin = await client.get(url(tw), params={"version": elsewhere.id}, headers=auth(tw.admin))
    assert admin.status_code == 200, admin.text


async def test_grouping_by_assignee_over_rest(client: AsyncClient, db_session: AsyncSession, tw: TimelineWorld) -> None:
    unassigned = await dated(db_session, tw, "Nobody yet", dec(1), dec(2))
    mine = await dated(db_session, tw, "Alex's task", dec(3), dec(4), assignee=tw.alex)

    resp = await client.get(url(tw), params={**DECEMBER, "group": "assignee"}, headers=auth(tw.alex))

    body = resp.json()
    assert [g["key"] for g in body["groups"]] == [f"user:{tw.alex.login}", "none"]
    assert [r["ref"] for r in body["rows"]] == [mine.display_key, unassigned.display_key]
