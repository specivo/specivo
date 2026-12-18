"""The admin user page links "Last login" and "Last API call" to a pre-filtered audit log, and to the activity.

The audit link carries the account's login, the category of the event (sign-in for a person, API
requests for a service account) and a start an hour before the timestamp in the viewer's
timezone, built with the audit log's own query helper. No timestamp, no link. The activity link
opens the dashboard feed narrowed to the account (the feed of agents for a service account).
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.journal import Journal
from specivo.models.project import EnabledModule
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.dashboard_activity import activity_groups
from specivo.services.dashboard_service import load_scope
from specivo.services.security_audit_service import AuditEvent
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import TEST_PASSWORD, AdminUserFactory, ServiceAccountFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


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
    client.cookies.clear()
    client.cookies.set("access_token", resp.json()["access_token"])
    return client


async def _admin(client: AsyncClient, db: AsyncSession, login: str) -> AsyncClient:
    await _user(db, AdminUserFactory, login=login, timezone="Asia/Bangkok")
    return await _signed_in(client, login)


async def _target(client: AsyncClient, user_id: int) -> dict[str, Any]:
    """The ``targetUser`` object the admin user page hands to its Alpine component."""
    page = await client.get(f"/admin/users/{user_id}/")
    assert page.status_code == 200, page.text
    match = re.search(r"targetUser: (\{.*?\}), apiKeys", page.text, flags=re.DOTALL)
    assert match, "targetUser not found in the page"
    return json.loads(match.group(1))


def _query(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


async def test_last_login_links_to_the_sign_in_events_of_the_account(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    admin = await _admin(client, db_session, "link_admin")
    at = datetime(2026, 11, 28, 7, 5, 9, tzinfo=UTC)
    person = await _user(db_session, login="link_person", last_login_at=at)
    db_session.add(SecurityAuditLog(event_type=AuditEvent.LOGIN_SUCCESS.value, user_id=person.id, details={}))
    await db_session.commit()

    target = await _target(admin, person.id)
    url = target["last_login_url"]
    assert urlsplit(url).path == "/admin/audit-log/"
    # The viewer is in Bangkok (UTC+7): 07:05:09 UTC is 14:05:09 there, the link starts an hour earlier.
    assert _query(url) == {
        "login": "link_person",
        "date_from": "2026-11-28",
        "time_from": "13:05:09",
    }
    # Full time with the zone in the tooltip, not only the date.
    assert target["last_login_title"] == "2026-11-28 14:05:09 Asia/Bangkok (07:05:09 UTC)"

    # The link opens the log with the account's events in view.
    landed = await admin.get(url)
    assert landed.status_code == 200
    assert "login_success" in landed.text
    assert "link_person" in landed.text


async def test_last_api_call_of_a_service_account_links_to_its_api_requests(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    admin = await _admin(client, db_session, "link_admin2")
    at = utcnow() - timedelta(minutes=5)
    agent = await _user(db_session, ServiceAccountFactory, login="link_agent", last_login_at=at)
    db_session.add(
        SecurityAuditLog(
            event_type=AuditEvent.API_REQUEST.value,
            user_id=agent.id,
            details={"source": "rest", "method": "PATCH", "route": "/api/v1/issues/{issue_ref}/", "status": 200},
        )
    )
    await db_session.commit()

    target = await _target(admin, agent.id)
    query = _query(target["last_login_url"])
    assert query["login"] == "link_agent"
    assert query["category"] == "api_requests"
    assert {"date_from", "time_from"} <= set(query)

    landed = await admin.get(target["last_login_url"])
    assert landed.status_code == 200
    assert "PATCH /api/v1/issues/{issue_ref}/" in landed.text


async def test_no_timestamp_means_no_link(client: AsyncClient, db_session: AsyncSession) -> None:
    admin = await _admin(client, db_session, "link_admin3")
    never = await _user(db_session, login="link_never", last_login_at=None)
    target = await _target(admin, never.id)
    assert target["last_login_at"] is None
    assert target["last_login_url"] is None
    assert target["last_login_title"] is None
    # The account's activity is still one click away.
    assert _query(target["activity_url"]) == {"who": "all", "actor": "link_never"}


async def test_activity_link_of_a_service_account_opens_the_agents_feed(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    admin = await _admin(client, db_session, "link_admin4")
    agent = await _user(db_session, ServiceAccountFactory, login="link_agent2")
    target = await _target(admin, agent.id)
    assert urlsplit(target["activity_url"]).fragment == "sp-dash-activity"
    assert _query(target["activity_url"]) == {"who": "agents", "actor": "link_agent2"}
    page = await admin.get("/?who=agents&actor=link_agent2")
    assert page.status_code == 200
    assert 'data-testid="dash-activity-actor"' in page.text


async def test_only_an_administrator_reaches_the_page(client: AsyncClient, db_session: AsyncSession) -> None:
    target = await _user(db_session, login="link_target")
    await _user(db_session, login="link_member")
    member = await _signed_in(client, "link_member")
    page = await member.get(f"/admin/users/{target.id}/")
    assert page.status_code in (302, 303, 403)
    assert "last_login_url" not in page.text


async def test_the_feed_can_be_narrowed_to_one_account(db_session: AsyncSession) -> None:
    db = db_session
    tracker, status, priority = TrackerFactory.build(), StatusFactory.build(name="Nar Open"), PriorityFactory.build()
    admin = AdminUserFactory.build(login="nar_admin", display_name="Nar Admin", status="active")
    dev = UserFactory.build(login="nar_dev", display_name="Nar Dev", status="active")
    other = UserFactory.build(login="nar_other", display_name="Nar Other", status="active")
    project = ProjectFactory.build(key="NAR", identifier="nar", name="Nar")
    db.add_all([tracker, status, priority, admin, dev, other, project])
    await db.flush()
    db.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        sequence_number=1,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
        author_id=admin.id,
        subject="Narrow subject",
        created_at=utcnow() - timedelta(hours=3),
    )
    db.add(issue)
    await db.flush()
    for sequence, user in ((1, dev), (2, other)):
        db.add(
            Journal(
                issue_id=issue.id,
                project_id=project.id,
                user_id=user.id,
                notes=f"remark {sequence}",
                sequence=sequence,
                created_at=utcnow() - timedelta(hours=2 - sequence // 2),
            )
        )
    await db.flush()

    scope = await load_scope(db, admin)
    everyone = {g.actor for g in await activity_groups(db, scope)}
    assert {"Nar Dev", "Nar Other"} <= everyone
    only_dev = await activity_groups(db, scope, actor_id=dev.id)
    assert {g.actor for g in only_dev} == {"Nar Dev"}
    assert await activity_groups(db, scope, actor_id=-1) == []


async def test_the_hour_is_taken_in_utc_across_a_clock_change(client: AsyncClient, db_session: AsyncSession) -> None:
    await _user(db_session, AdminUserFactory, login="link_dst_admin", timezone="Europe/Prague")
    admin = await _signed_in(client, "link_dst_admin")
    # 01:30 UTC on 2026-03-29 is 03:30 in Prague, just after the clock moved forward.
    at = datetime(2026, 3, 29, 1, 30, 0, tzinfo=UTC)
    person = await _user(db_session, login="link_dst_person", last_login_at=at)
    query = _query((await _target(admin, person.id))["last_login_url"])
    # An hour before in UTC is 00:30 UTC, 01:30 in Prague.
    assert (query["date_from"], query["time_from"]) == ("2026-03-29", "01:30:00")


async def test_an_sso_or_key_login_of_a_person_still_lands_on_events(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    admin = await _admin(client, db_session, "link_admin5")
    at = utcnow() - timedelta(minutes=2)
    person = await _user(db_session, login="link_sso_person", last_login_at=at)
    db_session.add(SecurityAuditLog(event_type=AuditEvent.SSO_LOGIN_SUCCESS.value, user_id=person.id, details={}))
    await db_session.commit()
    landed = await admin.get((await _target(admin, person.id))["last_login_url"])
    assert "sso_login_success" in landed.text
