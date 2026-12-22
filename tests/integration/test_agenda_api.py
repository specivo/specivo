"""``GET /api/v1/agenda/``: shape, defaults in the caller's zone, validation codes, 404s and visibility.

Non-admin members only (Alex in Bangkok, Priya in UTC); hidden things are
checked to be absent from the whole response body, by key and by title.
"""

from __future__ import annotations

from datetime import date

import pytest
from httpx import AsyncClient
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.issue import Issue
from specivo.models.user import User
from specivo.services.api_key_service import ApiKeyService
from specivo.services.auth_service import _make_access_token
from specivo.services.calendar_model import MAX_ITEMS, MAX_OVERDUE
from tests.integration.calendar_world import SECRET, CalendarWorld, build_calendar_world, frozen_now  # noqa: F401

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

URL = "/api/v1/agenda/"
MONTH = {"since": "2026-12-01", "until": "2026-12-31"}


@pytest.fixture
async def cw(db_session: AsyncSession, frozen_now) -> CalendarWorld:  # noqa: F811
    return await build_calendar_world(db_session, "CLA")


def auth(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_access_token(user, get_settings())}"}


def error(resp) -> dict:
    (err,) = resp.json()["errors"]
    return err


async def test_shape_of_an_item(client: AsyncClient, cw: CalendarWorld) -> None:
    resp = await client.get(URL, params=MONTH, headers=auth(cw.alex))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["scope"] == "me"
    assert body["window"]["timezone"] == "Asia/Bangkok"
    assert body["window"]["today"] == "2026-12-03"
    assert body["truncated"] is False
    (late,) = [i for i in body["items"] if i["ref"] == cw.key("late_for_version") and i["kind"] == "issue_due"]
    assert late == {
        "kind": "issue_due",
        "ref": cw.key("late_for_version"),
        "url": f"/issue/{cw.key('late_for_version')}/",
        "title": "Export invoices as CSV",
        "project": cw.home.key,
        "date": "2026-12-05",
        "start": "2026-12-05",
        "end": None,
        "all_day": True,
        "start_date": "2026-12-05",
        "end_date": None,
        "start_at": None,
        "end_at": None,
        "timezone": None,
        "series_id": None,
        "status": late["status"],
        "closed": False,
        "at_risk": True,
        "markers": [{"code": "due_after_version", "at_risk": True, "ref": None, "name": "1.4.0", "date": "2026-12-01"}],
    }
    (recur, *_rest) = [i for i in body["items"] if i["kind"] == "recurring"]
    assert recur["ref"] == f"pattern:{cw.home.key}/{cw.pattern.id}"
    assert recur["url"] == f"/projects/{cw.home.key}/recurring-patterns/{cw.pattern.id}/"
    assert recur["timezone"] == "Asia/Bangkok"
    assert [i["ref"] for i in body["overdue"]] == [cw.key("long_overdue")]


async def test_defaults_are_the_callers_today_and_seven_days(client: AsyncClient, cw: CalendarWorld) -> None:
    bangkok = (await client.get(URL, headers=auth(cw.alex))).json()["window"]
    utc = (await client.get(URL, headers=auth(cw.priya))).json()["window"]
    assert (bangkok["first_day"], bangkok["last_day"]) == ("2026-12-03", "2026-12-10")
    assert (utc["first_day"], utc["last_day"]) == ("2026-12-02", "2026-12-09")


async def test_kinds_repeated_or_comma_separated(client: AsyncClient, cw: CalendarWorld) -> None:
    for params in ({**MONTH, "kinds": "version,sprint"}, [*MONTH.items(), ("kinds", "version"), ("kinds", "sprint")]):
        resp = await client.get(URL, params=params, headers=auth(cw.alex))
        assert resp.status_code == 200, resp.text
        assert {i["kind"] for i in resp.json()["items"]} == {"version", "sprint"}


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"since": "2026-01-01", "until": "2027-01-02"}, "until"),
        ({"since": "2026-12-10", "until": "2026-12-01"}, "until"),
        ({"since": "next week"}, "since"),
        ({"kinds": "meetings"}, "kinds"),
        ({"kinds": ",".join(["version"] * 21)}, "kinds"),
        ({"kinds": ["version"] * 21}, "kinds"),
        ({"scope": "team:core"}, "scope"),
    ],
)
async def test_validation(client: AsyncClient, cw: CalendarWorld, params: dict, field: str) -> None:
    resp = await client.get(URL, params=params, headers=auth(cw.alex))
    assert resp.status_code == 422, resp.text
    assert error(resp)["field"] == field


async def test_hidden_and_unknown_project_answer_the_same_404(client: AsyncClient, cw: CalendarWorld) -> None:
    hidden = await client.get(URL, params={"scope": f"project:{cw.world.hidden.key}"}, headers=auth(cw.priya))
    unknown = await client.get(URL, params={"scope": "project:CLAQQ"}, headers=auth(cw.priya))
    assert hidden.status_code == unknown.status_code == 404
    assert hidden.text.replace(cw.world.hidden.key, "?") == unknown.text.replace("CLAQQ", "?")


async def test_hidden_and_unknown_user_answer_the_same_404(client: AsyncClient, cw: CalendarWorld) -> None:
    hidden = await client.get(URL, params={"scope": f"user:{cw.omar.login}"}, headers=auth(cw.priya))
    unknown = await client.get(URL, params={"scope": "user:cla_nobody"}, headers=auth(cw.priya))
    assert hidden.status_code == unknown.status_code == 404
    assert hidden.text.replace(cw.omar.login, "?") == unknown.text.replace("cla_nobody", "?")


async def test_private_issue_is_absent_for_another_member(client: AsyncClient, cw: CalendarWorld) -> None:
    for scope in (f"project:{cw.home.key}", f"user:{cw.alex.login}"):
        resp = await client.get(URL, params={**MONTH, "scope": scope}, headers=auth(cw.priya))
        assert resp.status_code == 200, resp.text
        assert cw.key("private") not in resp.text
        assert SECRET not in resp.text
    mine = await client.get(URL, params=MONTH, headers=auth(cw.alex))
    assert cw.key("private") in mine.text


async def test_project_limited_key(client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld) -> None:
    _key, raw = await ApiKeyService().create_key(
        db_session, cw.alex.id, "cla-limited", scopes={"projects": [cw.world.hidden.id]}, check_scope_access=False
    )
    await db_session.commit()
    headers = {"Authorization": f"Bearer {raw}"}
    mine = await client.get(URL, params=MONTH, headers=headers)
    assert mine.status_code == 200, mine.text
    assert mine.json()["items"] == [] and mine.json()["overdue"] == []
    project = await client.get(URL, params={"scope": f"project:{cw.home.key}"}, headers=headers)
    assert project.status_code == 404


async def test_anonymous_is_refused(client: AsyncClient, cw: CalendarWorld) -> None:
    resp = await client.get(URL)
    assert resp.status_code == 401


async def test_plans_carry_refs_the_ref_check_takes(client: AsyncClient, cw: CalendarWorld) -> None:
    resp = await client.get(URL, params={**MONTH, "kinds": "version,sprint,recurring"}, headers=auth(cw.alex))
    assert resp.status_code == 200, resp.text
    refs = sorted({i["ref"] for i in resp.json()["items"]})
    key = cw.home.key
    assert refs == sorted([f"version:{key}/1.4.0", f"sprint:{key}/Sprint 12", f"pattern:{key}/{cw.pattern.id}"])
    checked = await client.post("/api/v1/refs/resolve/", json={"refs": refs}, headers=auth(cw.alex))
    assert checked.status_code == 200, checked.text
    assert all(item["visible"] for item in checked.json()["items"])


async def test_twenty_kinds_are_allowed(client: AsyncClient, cw: CalendarWorld) -> None:
    resp = await client.get(URL, params={**MONTH, "kinds": ",".join(["version"] * 20)}, headers=auth(cw.alex))
    assert resp.status_code == 200, resp.text


async def test_openapi_types_the_bounds(client: AsyncClient, cw: CalendarWorld) -> None:
    resp = await client.get("/api/v1/openapi.json", headers=auth(cw.world.admin))
    assert resp.status_code == 200, resp.text
    schema = resp.json()
    props = schema["components"]["schemas"]["CalendarItemOut"]["properties"]

    def formats(name: str) -> set[str | None]:
        return {
            option.get("format")
            for option in props[name].get("anyOf", [props[name]])
            if option.get("type") not in (None, "null")
        }

    assert formats("start_date") == formats("end_date") == {"date"}
    assert formats("start_at") == formats("end_at") == {"date-time"}
    assert props["start"]["type"] == "string"


async def test_truncation_flags_are_in_the_body(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    status_id, priority_id = cw.issues["span"].status_id, cw.issues["span"].priority_id

    def row(n: int, due: date) -> dict:
        return {
            "project_id": cw.home.id,
            "project_key": cw.home.key,
            "sequence_number": 1000 + n,
            "tracker_id": cw.world.tracker_id,
            "status_id": status_id,
            "priority_id": priority_id,
            "author_id": cw.world.admin.id,
            "subject": f"Bulk {n}",
            "due_date": due,
        }

    december = [row(n, date(2026, 12, 1 + n % 31)) for n in range(MAX_ITEMS + 1)]
    november = [row(MAX_ITEMS + 1 + n, date(2026, 11, 1 + n % 28)) for n in range(MAX_OVERDUE + 1)]
    await db_session.execute(insert(Issue), december + november)
    await db_session.commit()
    params = {**MONTH, "scope": f"project:{cw.home.key}", "kinds": "issue_due"}
    resp = await client.get(URL, params=params, headers=auth(cw.priya))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["truncated"] is True and len(body["items"]) == MAX_ITEMS
    assert body["overdue_truncated"] is True and len(body["overdue"]) == MAX_OVERDUE
    narrow = await client.get(URL, params={**params, "until": "2026-12-01"}, headers=auth(cw.priya))
    assert narrow.json()["truncated"] is False
