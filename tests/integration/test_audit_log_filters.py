"""The admin audit log viewer's filters: times with seconds, From/To with an optional time,
the event type search, and filters by a login or project key nobody has any more.

The suggestion endpoints behind the user and project fields are the admin user list and
the project list; both are checked here for what a non-admin gets from them.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.member import Member, MemberRole
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.permission_service import clear_role_cache
from specivo.services.security_audit_service import AuditEvent
from tests.factories.project import ProjectFactory
from tests.factories.user import TEST_PASSWORD, AdminUserFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

BANGKOK = ZoneInfo("Asia/Bangkok")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _user(db: AsyncSession, factory: Any = UserFactory, **fields: Any) -> User:
    fields.setdefault("email", f"{fields['login']}@example.com")
    user = factory.build(status="active", **fields)
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def _signed_in(client: AsyncClient, login: str) -> AsyncClient:
    resp = await client.post("/api/v1/auth/login/", json={"login": login, "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    token = resp.json()["access_token"]
    client.cookies.clear()
    client.cookies.set("access_token", token)
    return client


async def _bangkok_admin(client: AsyncClient, db: AsyncSession, login: str) -> AsyncClient:
    await _user(db, AdminUserFactory, login=login, timezone="Asia/Bangkok")
    return await _signed_in(client, login)


def _row(event: AuditEvent, *, at: datetime, **fields: Any) -> SecurityAuditLog:
    fields.setdefault("details", {})
    row = SecurityAuditLog(event_type=event.value, **fields)
    row.created_at = at
    return row


async def _page(client: AsyncClient, **params: str) -> str:
    resp = await client.get("/admin/audit-log/", params=params)
    assert resp.status_code == 200, resp.text
    return resp.text


# ---------------------------------------------------------------------------
# Times with seconds
# ---------------------------------------------------------------------------


async def test_times_show_seconds_in_the_viewer_timezone_and_utc_on_hover(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    viewer = await _bangkok_admin(client, db_session, "aflt_bkk_admin")
    at = datetime(2026, 11, 20, 3, 4, 5, 250000, tzinfo=UTC)
    db_session.add(_row(AuditEvent.SSO_LOGOUT, at=at, details={"m": "m-seconds"}))
    await db_session.commit()

    html = await _page(viewer, event_type="sso_logout", date_from="2026-11-19", date_to="2026-11-20")
    assert "m-seconds" in html
    # 03:04:05 UTC is 10:04:05 in Bangkok (UTC+7).
    assert ">2026-11-20 10:04:05</time>" in html
    assert 'title="2026-11-20 03:04:05 UTC"' in html


# ---------------------------------------------------------------------------
# From and To with an optional time
# ---------------------------------------------------------------------------


async def test_date_only_and_date_with_time_bounds_in_the_viewer_timezone(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    viewer = await _bangkok_admin(client, db_session, "aflt_bounds_admin")

    def bkk(hour: int, minute: int, second: int, micro: int = 0) -> datetime:
        return datetime(2026, 11, 27, hour, minute, second, micro, tzinfo=BANGKOK)

    db_session.add_all(
        [
            _row(
                AuditEvent.SCIM_USER_UPDATED,
                at=datetime(2026, 11, 26, 23, 59, 59, tzinfo=BANGKOK),
                details={"m": "m-eve"},
            ),
            _row(AuditEvent.SCIM_USER_UPDATED, at=bkk(0, 0, 0), details={"m": "m-midnight"}),
            _row(AuditEvent.SCIM_USER_UPDATED, at=bkk(14, 5, 8, 999000), details={"m": "m-before"}),
            _row(AuditEvent.SCIM_USER_UPDATED, at=bkk(14, 5, 9), details={"m": "m-exact"}),
            _row(AuditEvent.SCIM_USER_UPDATED, at=bkk(14, 5, 9, 900000), details={"m": "m-same-second"}),
            _row(AuditEvent.SCIM_USER_UPDATED, at=bkk(14, 5, 10), details={"m": "m-next-second"}),
            _row(AuditEvent.SCIM_USER_UPDATED, at=bkk(23, 59, 59, 500000), details={"m": "m-late"}),
            _row(
                AuditEvent.SCIM_USER_UPDATED,
                at=datetime(2026, 11, 28, 0, 0, 0, tzinfo=BANGKOK),
                details={"m": "m-next-day"},
            ),
        ]
    )
    await db_session.commit()

    def marks(html: str) -> set[str]:
        names = ("eve", "midnight", "before", "exact", "same-second", "next-second", "late", "next-day")
        return {n for n in names if f"m-{n}" in html}

    # A day alone: From starts at 00:00:00, To runs to the end of the day (viewer timezone).
    day_only = await _page(viewer, category="provisioning", date_from="2026-11-27", date_to="2026-11-27")
    assert marks(day_only) == {"midnight", "before", "exact", "same-second", "next-second", "late"}

    # A time is exact; To includes its whole second.
    exact = await _page(
        viewer,
        category="provisioning",
        date_from="2026-11-27",
        time_from="14:05:09",
        date_to="2026-11-27",
        time_to="14:05:09",
    )
    assert marks(exact) == {"exact", "same-second"}

    # The same bounds as one parameter each, as a shared link may hold them.
    joined = await _page(
        viewer, category="provisioning", date_from="2026-11-27T14:05:09", date_to="2026-11-27T14:05:09"
    )
    assert marks(joined) == {"exact", "same-second"}
    # The form shows the split values back.
    assert 'name="time_from" value="14:05:09"' in joined
    assert 'name="date_from" value="2026-11-27"' in joined

    # Without seconds a To time includes its whole minute.
    to_minute = await _page(
        viewer, category="provisioning", date_from="2026-11-27", date_to="2026-11-27", time_to="14:05"
    )
    assert marks(to_minute) == {"midnight", "before", "exact", "same-second", "next-second"}

    # Without seconds a From time means the start of that minute.
    from_minute = await _page(
        viewer, category="provisioning", date_from="2026-11-27", time_from="14:05", date_to="2026-11-27"
    )
    assert marks(from_minute) == {"before", "exact", "same-second", "next-second", "late"}

    # An empty From is no lower bound at all.
    unbounded = await _page(viewer, category="provisioning", date_from="", date_to="2026-11-27", time_to="00:00:00")
    assert marks(unbounded) == {"eve", "midnight"}


async def test_bad_bounds_are_reported(admin_client: AsyncClient) -> None:
    no_date = await _page(admin_client, date_from="", time_from="10:00:00")
    assert "Enter a from date for the from time." in no_date
    bad_time = await _page(admin_client, date_from="2026-11-27", time_from="25:61")
    assert "The from time is not a valid time." in bad_time
    assert "The from date is not a valid date." not in bad_time
    with_zone = await _page(admin_client, date_to="2026-11-27T10:00:00+07:00")
    assert "The to time is not a valid time." in with_zone
    bad_day = await _page(admin_client, date_from="2026-13-01")
    assert "The from date is not a valid date." in bad_day
    # A From time never applies silently to the default 30-day start.
    time_only = await _page(admin_client, time_from="10:00:00")
    assert "Enter a from date for the from time." in time_only
    no_to_date = await _page(admin_client, time_to="10:00")
    assert "Enter a to date for the to time." in no_to_date


# ---------------------------------------------------------------------------
# Event type search
# ---------------------------------------------------------------------------


async def test_event_type_search_matches_text_and_follows_the_category(admin_client: AsyncClient) -> None:
    resp = await admin_client.get("/admin/audit-log/event-types/", params={"q": "LOGIN_FAIL"})
    assert resp.status_code == 200
    values = [item["value"] for item in resp.json()]
    assert "login_failure" in values and "sso_login_failure" in values
    assert values == sorted(values)
    assert all("login_fail" in v for v in values)
    assert all(item["category"] for item in resp.json())

    spaced = await admin_client.get("/admin/audit-log/event-types/", params={"q": "login fail"})
    assert "login_failure" in [item["value"] for item in spaced.json()]

    sso_only = await admin_client.get("/admin/audit-log/event-types/", params={"q": "login_fail", "category": "sso"})
    assert [item["value"] for item in sso_only.json()] == ["sso_login_failure"]

    paged = await admin_client.get("/admin/audit-log/event-types/", params={"limit": 5, "offset": 5})
    everything = await admin_client.get("/admin/audit-log/event-types/", params={"limit": 100})
    assert [i["value"] for i in paged.json()] == [i["value"] for i in everything.json()][5:10]


async def test_suggestion_endpoints_are_for_admins_only(client: AsyncClient, db_session: AsyncSession) -> None:
    await _user(db_session, login="aflt_plain")
    plain = await _signed_in(client, "aflt_plain")
    assert (await plain.get("/admin/audit-log/event-types/")).status_code == 403
    # The user field searches the admin user list, which a non-admin cannot read.
    assert (await plain.get("/api/v1/admin/users/", params={"q": "aflt"})).status_code == 403
    plain.cookies.clear()
    anonymous = await client.get("/admin/audit-log/event-types/", follow_redirects=False)
    assert anonymous.status_code in (303, 307)


async def test_user_search_lists_every_account_with_its_login(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    await _user(db_session, login="aflt_locked_one", display_name="Locked Person")
    locked = await _user(db_session, login="aflt_locked_two")
    locked.status = "locked"
    await db_session.commit()

    resp = await admin_client.get("/api/v1/admin/users/", params={"q": "aflt_locked", "limit": 20})
    assert resp.status_code == 200
    rows = {u["login"]: u for u in resp.json()}
    # Locked accounts are found too: their past events are still in the log.
    assert set(rows) == {"aflt_locked_one", "aflt_locked_two"}
    assert rows["aflt_locked_one"]["display_name"] == "Locked Person"


# ---------------------------------------------------------------------------
# Project search: paged, every project for an admin, only reachable ones otherwise
# ---------------------------------------------------------------------------


async def test_project_search_returns_a_page_and_includes_archived_projects(
    admin_client: AsyncClient, client: AsyncClient, db_session: AsyncSession
) -> None:
    projects = [
        ProjectFactory.build(key=f"AFLQ{i:02d}", name=f"Flt search {i}", identifier=f"aflq-{i}", is_public=False)
        for i in range(25)
    ]
    projects[3].status = 9  # archived (Project.status: 1 active, 5 closed, 9 archived)
    db_session.add_all(projects)
    await db_session.commit()

    page = await admin_client.get("/api/v1/projects/", params={"q": "AFLQ", "limit": 20})
    assert page.status_code == 200
    body = page.json()
    assert len(body["items"]) == 20
    assert body["total_count"] == 25
    everything = await admin_client.get("/api/v1/projects/", params={"q": "AFLQ", "limit": 50})
    assert "AFLQ03" in {p["key"] for p in everything.json()["items"]}

    # A non-admin finds only the projects they can reach.
    member = await _user(db_session, login="aflt_member")
    role = Role(name="Role-AFLQ00", permissions=["view_issues"], builtin=0, issues_visibility="default")
    db_session.add(role)
    await db_session.flush()
    membership = Member(user_id=member.id, project_id=projects[0].id)
    db_session.add(membership)
    await db_session.flush()
    db_session.add(MemberRole(member_id=membership.id, role_id=role.id))
    await db_session.commit()
    clear_role_cache(db_session)
    signed_in = await _signed_in(client, "aflt_member")
    mine = await signed_in.get("/api/v1/projects/", params={"q": "AFLQ", "limit": 20})
    assert [p["key"] for p in mine.json()["items"]] == ["AFLQ00"]
    clear_role_cache(db_session)


# ---------------------------------------------------------------------------
# Filters by readable values, including ones nobody has any more
# ---------------------------------------------------------------------------


async def test_filters_render_chips_that_clear_one_value(admin_client: AsyncClient, db_session: AsyncSession) -> None:
    person = await _user(db_session, login="aflt_chip_user", display_name="Chip Person")
    project = ProjectFactory.build(key="AFLCHIP", name="Chip project", identifier="aflchip")
    db_session.add(project)
    await db_session.commit()
    now = datetime.now(UTC)
    db_session.add_all(
        [
            _row(
                AuditEvent.ATTACHMENT_UPLOADED,
                at=now,
                user_id=person.id,
                project_id=project.id,
                details={"m": "m-both"},
            ),
            _row(AuditEvent.ATTACHMENT_UPLOADED, at=now, user_id=person.id, details={"m": "m-user-only"}),
        ]
    )
    await db_session.commit()

    html = await _page(admin_client, login="aflt_chip_user", project="aflchip", event_type="attachment_uploaded")
    assert "m-both" in html and "m-user-only" not in html
    assert 'data-filter-chip="login"' in html and "Chip Person" in html
    assert 'data-filter-chip="project"' in html and "Chip project (AFLCHIP)" in html
    assert 'data-filter-chip="event_type"' in html
    # Clearing the user keeps the project and event type (and the 30-day default bound).
    assert 'href="/admin/audit-log/?event_type=attachment_uploaded&amp;project=aflchip&amp;date_from=' in html
    assert 'href="/admin/audit-log/?event_type=attachment_uploaded&amp;login=aflt_chip_user&amp;date_from=' in html
    assert "No user has this login" not in html


async def test_filter_by_login_nobody_has_any_more(admin_client: AsyncClient, db_session: AsyncSession) -> None:
    now = datetime.now(UTC)
    db_session.add_all(
        [
            _row(
                AuditEvent.MEMBER_CHANGE,
                at=now,
                details={"m": "m-target", "target_user_id": 99001, "target_login": "Aflt_Gone"},
            ),
            _row(AuditEvent.LOGIN_FAILURE, at=now, details={"m": "m-hint", "login_hint": "aflt_gone"}),
            _row(AuditEvent.LOGIN_FAILURE, at=now, details={"m": "m-other", "login_hint": "aflt_other"}),
            # What the account did itself while it had the login (its id outlives a rename).
            _row(AuditEvent.SSO_LOGOUT, at=now, user_id=99001, details={"m": "m-own"}),
            _row(AuditEvent.SSO_LOGOUT, at=now, user_id=99002, details={"m": "m-someone-else"}),
        ]
    )
    await db_session.commit()

    html = await _page(admin_client, login="aflt_gone")
    assert "No user has this login now" in html
    assert "No user has this login." not in html
    assert "m-target" in html and "m-hint" in html and "m-own" in html
    assert "m-other" not in html and "m-someone-else" not in html
    assert 'data-filter-chip="login"' in html

    # A login nothing names is a typo: an error under the field, the text kept, no rows.
    typo = await _page(admin_client, login="aflt_nobody_ever")
    assert "No user has this login." in typo
    assert 'value="aflt_nobody_ever"' in typo
    assert 'aria-describedby="sp-audit-login-nomatch"' in typo
    assert 'data-filter-chip="login"' not in typo
    assert "No events match these filters" not in typo


async def test_filter_by_key_of_a_deleted_or_renamed_project(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    now = datetime.now(UTC)
    renamed = ProjectFactory.build(key="AFLNEW", name="Renamed project", identifier="aflnew")
    db_session.add(renamed)
    await db_session.commit()
    db_session.add_all(
        [
            _row(
                AuditEvent.ATTACHMENT_UPLOADED,
                at=now - timedelta(hours=2),
                project_id=880011,
                details={"m": "m-gone-upload"},
            ),
            _row(
                AuditEvent.PROJECT_DELETED,
                at=now - timedelta(hours=1),
                project_id=880011,
                details={"project_key": "AFLGONE", "name": "Gone", "identifier": "aflgone"},
            ),
            _row(AuditEvent.ATTACHMENT_UPLOADED, at=now, project_id=880022, details={"m": "m-other-project"}),
            _row(AuditEvent.ATTACHMENT_UPLOADED, at=now, project_id=renamed.id, details={"m": "m-renamed-upload"}),
            _row(
                AuditEvent.PROJECT_KEY_RENAMED,
                at=now,
                project_id=renamed.id,
                details={"old_key": "AFLOLD", "new_key": "AFLNEW", "issues_rekeyed": 0},
            ),
        ]
    )
    await db_session.commit()

    deleted = await _page(admin_client, project="aflgone")
    assert "No project has this key now" in deleted
    assert "m-gone-upload" in deleted and "project_deleted" in deleted
    assert "m-other-project" not in deleted

    old_key = await _page(admin_client, project="AFLOLD")
    assert "m-renamed-upload" in old_key and "m-gone-upload" not in old_key

    unknown = await _page(admin_client, project="AFLNEVER")
    assert "No project has this key." in unknown
    assert 'value="AFLNEVER"' in unknown
    assert 'aria-describedby="sp-audit-project-nomatch"' in unknown


async def test_api_request_rows_show_in_their_category_with_the_route(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    admin = await _bangkok_admin(client, db_session, "api_rows_admin")
    now = datetime.now(UTC)
    db_session.add_all(
        [
            _row(
                AuditEvent.API_REQUEST,
                at=now,
                details={
                    "source": "rest",
                    "method": "PATCH",
                    "route": "/api/v1/issues/{issue_ref}/",
                    "status": 404,
                    "params": {"issue_ref": "ACME-1"},
                },
            ),
            _row(AuditEvent.API_KEY_USED, at=now, details={"source": "rest", "reads": 3, "routes": {}}),
            _row(AuditEvent.LOGIN_SUCCESS, at=now, details={}),
        ]
    )
    await db_session.commit()

    page = await _page(admin, category="api_requests")
    assert "PATCH /api/v1/issues/{issue_ref}/" in page
    assert "api_key_used" in page
    assert "login_success" not in page
    assert ">API requests<" in page

    only_writes = await _page(admin, event_type="api_request")
    assert "PATCH /api/v1/issues/{issue_ref}/" in only_writes
    assert "api_key_used" not in only_writes
