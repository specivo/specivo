"""The WebSocket route and the ticket endpoint, through the in-process ASGI driver.

Every case of the security table in the testing design that this layer owns
has its own test here: hidden project, ``own`` visibility, private issue,
removal from a project, sign-out and deactivation, foreign origin, replayed and
expired ticket. Events go through the real publisher entry points
(``publish_now``, ``publish`` after commit) into the hub via the loopback
publisher of :mod:`specivo.testing.ws`; the Redis broker is covered by the
serial module next to this one.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
import pytest_asyncio
import redis.asyncio as aioredis
from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.access_tokens import access_token_session
from specivo.core.config import get_settings
from specivo.models.auth import RefreshToken
from specivo.models.member import Member, MemberRole
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.realtime.events import Audience, LiveEvent, issue_topic, project_topic
from specivo.realtime.publisher import publish_now
from specivo.realtime.tickets import TICKET_KEY_PREFIX, ticket_key
from specivo.services.permission_service import clear_role_cache
from specivo.services.project_service import Principal, ProjectService
from specivo.testing.conftest_base import _test_app, only_own_audit_rows
from specivo.testing.ws import TestWebSocket, WebSocketClosed, WebSocketRejected, realtime_runtime, ws_connect
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import TEST_PASSWORD, AdminUserFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

TICKET_URL = "/api/v1/realtime/ticket/"


# ---------------------------------------------------------------------------
# World
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def world(db_session: AsyncSession) -> dict[str, Any]:
    """Project RWS: a reader, a second reader, an "own" reader and an outsider; project RWX nobody is in.

    Issues: 1 public (admin), 2 private (admin), 3 private (by the reader),
    4 public (by the admin, assigned to the "own" reader).
    """
    project = ProjectFactory.build(key="RWS", name="Realtime WS", identifier="rws", is_public=False)
    other = ProjectFactory.build(key="RWX", name="Realtime WS other", identifier="rwx", is_public=False)
    reader = UserFactory.build(login="rws_reader", email="rws_reader@example.com")
    reader2 = UserFactory.build(login="rws_reader2", email="rws_reader2@example.com")
    own = UserFactory.build(login="rws_own", email="rws_own@example.com")
    outsider = UserFactory.build(login="rws_outsider", email="rws_outsider@example.com")
    admin = AdminUserFactory.build(login="rws_admin", email="rws_admin@example.com")
    status = StatusFactory.build(name="New", position=1, category="backlog")
    db_session.add_all([project, other, reader, reader2, own, outsider, admin, status])
    await db_session.flush()
    tracker = TrackerFactory.build(name="Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="Normal", is_default=True, position=1)
    db_session.add_all([tracker, priority])
    await db_session.flush()

    async def member(user: User, permissions: list[str], visibility: str = "default") -> None:
        role = Role(name=f"rws-{user.login}", permissions=permissions, builtin=0, issues_visibility=visibility)
        db_session.add(role)
        await db_session.flush()
        m = Member(user_id=user.id, project_id=project.id)
        db_session.add(m)
        await db_session.flush()
        db_session.add(MemberRole(member_id=m.id, role_id=role.id))

    await member(reader, ["view_issues"])
    await member(reader2, ["view_issues"])
    await member(own, ["view_issues"], "own")

    def issue(seq: int, author: User, *, private: bool = False, assignee: User | None = None) -> Any:
        return IssueFactory.build(
            project_id=project.id,
            project_key=project.key,
            sequence_number=seq,
            tracker_id=tracker.id,
            status_id=status.id,
            priority_id=priority.id,
            author_id=author.id,
            assigned_to_id=assignee.id if assignee else None,
            is_private=private,
        )

    issues = [
        issue(1, admin),
        issue(2, admin, private=True),
        issue(3, reader, private=True),
        issue(4, admin, assignee=own),
    ]
    db_session.add_all(issues)
    await db_session.commit()
    clear_role_cache(db_session)
    return {
        "project": project,
        "other": other,
        "reader": reader,
        "reader2": reader2,
        "own": own,
        "outsider": outsider,
        "admin": admin,
        "issues": issues,
    }


@pytest_asyncio.fixture
async def runtime(client: AsyncClient) -> AsyncIterator[Any]:
    async with realtime_runtime(_test_app) as rt:
        yield rt


@asynccontextmanager
async def limited_runtime(**limits: Any) -> AsyncIterator[Any]:
    async with realtime_runtime(_test_app, **limits) as rt:
        yield rt


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def sign_in(client: AsyncClient, user: User) -> str:
    resp = await client.post("/api/v1/auth/login/", json={"login": user.login, "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    client.cookies.clear()
    return str(resp.json()["access_token"])


async def get_ticket(client: AsyncClient, access: str) -> str:
    resp = await client.post(TICKET_URL, headers={"Authorization": f"Bearer {access}"})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["ticket"])


def auth_message(ticket: str, versions: list[int] | None = None) -> dict[str, Any]:
    return {"v": 1, "type": "auth", "payload": {"ticket": ticket, "versions": versions or [1]}}


def subscribe_message(topic: str) -> dict[str, Any]:
    return {"v": 1, "type": "subscribe", "payload": {"topic": topic}}


@asynccontextmanager
async def connected(client: AsyncClient, user: User, **scope: Any) -> AsyncIterator[tuple[TestWebSocket, str]]:
    """A socket of *user*, authenticated; yields it and the access token of its session."""
    access = await sign_in(client, user)
    ticket = await get_ticket(client, access)
    async with ws_connect(_test_app, **scope) as ws:
        await ws.send_json(auth_message(ticket))
        ready = await ws.receive_type("ready")
        assert ready["payload"]["user_id"] == user.id
        yield ws, access


async def subscribe(ws: TestWebSocket, topic: str) -> dict[str, Any]:
    await ws.send_json(subscribe_message(topic))
    return await ws.receive_type("subscribed")


def issue_event(issue: Any, *, private: bool | None = None, author_id: int | None = None) -> LiveEvent:
    """``issue.updated`` on the project and issue topics with the issue's audience."""
    return LiveEvent(
        "issue.updated",
        topics=(project_topic(issue.project_id), issue_topic(issue.id)),
        payload={"issue_id": issue.id, "project_id": issue.project_id, "fields": ["status_id"]},
        audience=Audience(
            project_id=issue.project_id,
            is_private=issue.is_private if private is None else private,
            user_ids=[author_id or issue.author_id, issue.assigned_to_id],
        ),
    )


async def redis_client() -> aioredis.Redis:
    import os

    return aioredis.from_url(os.environ["REDIS_URL"], decode_responses=True)


# ---------------------------------------------------------------------------
# Ticket endpoint
# ---------------------------------------------------------------------------


class TestTicketEndpoint:
    async def test_signed_in_user_gets_a_ticket_stored_only_as_a_hash(self, auth_client: AsyncClient):
        resp = await auth_client.post(TICKET_URL)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["expires_in"] == 30
        ticket = body["ticket"]
        assert len(ticket) >= 40
        r = await redis_client()
        try:
            keys = await r.keys(f"{TICKET_KEY_PREFIX}*")
            assert keys == [ticket_key(ticket)]
            assert ticket not in keys[0]
            assert 0 < await r.ttl(keys[0]) <= 30
            stored = await r.get(keys[0])
            assert ticket not in stored
        finally:
            await r.aclose()

    async def test_cookie_session_with_csrf_token_gets_a_ticket(self, client: AsyncClient, world):
        csrf = (await client.get("/api/v1/health/")).cookies["csrf_token"]
        access = await sign_in(client, world["reader"])
        resp = await client.post(
            TICKET_URL,
            cookies={"access_token": access, "csrf_token": csrf},
            headers={"X-CSRF-Token": csrf},
        )
        assert resp.status_code == 200, resp.text

    async def test_cookie_session_without_csrf_token_is_refused(self, client: AsyncClient, world):
        access = await sign_in(client, world["reader"])
        resp = await client.post(TICKET_URL, cookies={"access_token": access})
        assert resp.status_code == 403

    async def test_api_key_gets_403_browser_only(self, agent_client: AsyncClient):
        resp = await agent_client.post(TICKET_URL)
        assert resp.status_code == 403
        assert resp.json()["errors"][0]["code"] == "realtime_browser_only"

    async def test_anonymous_gets_401(self, client: AsyncClient):
        assert (await client.post(TICKET_URL)).status_code in (401, 403)

    async def test_404_when_live_updates_are_off(self, auth_client: AsyncClient, monkeypatch):
        monkeypatch.setattr(get_settings(), "realtime_enabled", False)
        assert (await auth_client.post(TICKET_URL)).status_code == 404

    async def test_rate_limited_per_user(self, auth_client: AsyncClient, monkeypatch):
        monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)
        monkeypatch.setattr(get_settings(), "realtime_ticket_rate_limit_per_minute", 3)
        statuses = [(await auth_client.post(TICKET_URL)).status_code for _ in range(4)]
        assert statuses == [200, 200, 200, 429]


# ---------------------------------------------------------------------------
# Handshake
# ---------------------------------------------------------------------------


class TestHandshake:
    async def test_foreign_origin_is_refused_before_accept(self, runtime):
        with pytest.raises(WebSocketRejected) as exc:
            async with ws_connect(_test_app, origin="https://evil.example"):
                pass
        assert exc.value.status == 403
        assert runtime.hub.counters["refused_origin"] == 1

    async def test_missing_origin_is_refused(self, runtime):
        with pytest.raises(WebSocketRejected):
            async with ws_connect(_test_app, origin=None):
                pass

    async def test_same_host_other_port_is_refused(self, runtime):
        with pytest.raises(WebSocketRejected):
            async with ws_connect(_test_app, origin="http://test:8443"):
                pass

    async def test_app_url_origin_is_allowed(self, runtime, monkeypatch):
        monkeypatch.setattr(get_settings(), "app_url", "https://tracker.example.org/")
        async with ws_connect(_test_app, host="10.0.0.5:8030", origin="https://tracker.example.org") as ws:
            await ws.close()

    async def test_refused_while_live_updates_are_off(self, client: AsyncClient):
        # No runtime on app.state: REALTIME_ENABLED=false.
        with pytest.raises(WebSocketRejected):
            async with ws_connect(_test_app):
                pass

    async def test_unauthenticated_sockets_per_address_are_limited(self, client: AsyncClient, world):
        async with limited_runtime(max_unauthenticated_per_ip=2):
            async with ws_connect(_test_app), ws_connect(_test_app):
                with pytest.raises(WebSocketRejected):
                    async with ws_connect(_test_app):
                        pass
                async with ws_connect(_test_app, client=("198.51.100.7", 4000)):
                    pass
            # Once a socket authenticates it no longer counts.
            access = await sign_in(client, world["reader"])
            async with ws_connect(_test_app) as first, ws_connect(_test_app):
                await first.send_json(auth_message(await get_ticket(client, access)))
                await first.receive_type("ready")
                async with ws_connect(_test_app):
                    pass


class TestUnauthenticatedPerAddress:
    async def test_ipv6_addresses_of_one_slash_64_share_the_limit(self, client: AsyncClient):
        async with limited_runtime(max_unauthenticated_per_ip=1):
            async with ws_connect(_test_app, client=("2001:db8:0:1::1", 4000)):
                with pytest.raises(WebSocketRejected):
                    async with ws_connect(_test_app, client=("2001:db8:0:1::abcd", 4001)):
                        pass
                # Another /64 is another client.
                async with ws_connect(_test_app, client=("2001:db8:0:2::1", 4002)):
                    pass


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------


class TestAuthentication:
    async def test_ready_after_a_valid_ticket(self, client: AsyncClient, world, runtime):
        async with connected(client, world["reader"]) as (ws, _access):
            assert runtime.hub.connection_count == 1

    async def test_no_auth_within_the_deadline_closes_4401(self, client: AsyncClient):
        async with limited_runtime(auth_deadline_seconds=0.2), ws_connect(_test_app) as ws:
            assert await ws.wait_closed() == 4401

    async def test_other_message_before_auth_closes_4401(self, runtime):
        async with ws_connect(_test_app) as ws:
            await ws.send_json(subscribe_message("project:RWS"))
            assert await ws.wait_closed() == 4401

    async def test_ticket_works_once_and_replay_is_audited(
        self, client: AsyncClient, db_session: AsyncSession, world, runtime
    ):
        access = await sign_in(client, world["reader"])
        ticket = await get_ticket(client, access)
        async with ws_connect(_test_app) as ws:
            await ws.send_json(auth_message(ticket))
            await ws.receive_type("ready")
        async with ws_connect(_test_app) as ws:
            await ws.send_json(auth_message(ticket))
            assert await ws.wait_closed() == 4401
        async with ws_connect(_test_app) as ws:
            await ws.send_json(auth_message("not-a-ticket"))
            assert await ws.wait_closed() == 4401
        rows = (
            (
                await db_session.execute(
                    only_own_audit_rows(select(SecurityAuditLog)).where(SecurityAuditLog.event_type == "auth_failure")
                )
            )
            .scalars()
            .all()
        )
        # First failure per address and reason in the window only; the repeat is counted for the next row.
        assert [r.details for r in rows] == [{"reason": "realtime_ticket_invalid", "source": "realtime"}]
        r = await redis_client()
        try:
            pattern = "audit:throttle:auth_failure:*:realtime:realtime_ticket_invalid:suppressed"
            counts = [await r.get(name) async for name in r.scan_iter(match=pattern)]
        finally:
            await r.aclose()
        assert counts in ([b"1"], ["1"])
        assert runtime.hub.connection_count == 0

    async def test_expired_ticket_closes_4401(self, client: AsyncClient, world, runtime):
        access = await sign_in(client, world["reader"])
        ticket = await get_ticket(client, access)
        r = await redis_client()
        try:
            await r.pexpire(ticket_key(ticket), 1)
        finally:
            await r.aclose()
        await asyncio.sleep(0.05)
        async with ws_connect(_test_app) as ws:
            await ws.send_json(auth_message(ticket))
            assert await ws.wait_closed() == 4401

    async def test_a_ticket_that_cannot_be_redeemed_closes_4401(self, client: AsyncClient, world, runtime, monkeypatch):
        from specivo.realtime import tickets

        access = await sign_in(client, world["reader"])
        ticket = await get_ticket(client, access)

        async def broken() -> Any:
            raise RuntimeError("unexpected")

        monkeypatch.setattr(tickets, "get_redis", broken)
        async with ws_connect(_test_app) as ws:
            await ws.send_json(auth_message(ticket))
            assert await ws.wait_closed() == 4401
        assert runtime.hub.connection_count == 0

    async def test_a_session_that_cannot_be_checked_closes_4401(self, client: AsyncClient, world, runtime, monkeypatch):
        access = await sign_in(client, world["reader"])
        ticket = await get_ticket(client, access)

        async def broken(*_args: Any) -> Any:
            raise RuntimeError("unexpected")

        monkeypatch.setattr(runtime, "live_state", broken)
        async with ws_connect(_test_app) as ws:
            await ws.send_json(auth_message(ticket))
            assert await ws.wait_closed() == 4401
        assert runtime.hub.connection_count == 0

    async def test_ticket_of_a_signed_out_session_closes_4401(self, client: AsyncClient, world, runtime):
        access = await sign_in(client, world["reader"])
        ticket = await get_ticket(client, access)
        resp = await client.post("/api/v1/auth/logout/", headers={"Authorization": f"Bearer {access}"})
        assert resp.status_code == 200
        async with ws_connect(_test_app) as ws:
            await ws.send_json(auth_message(ticket))
            assert await ws.wait_closed() == 4401

    async def test_no_common_version_closes_4400(self, client: AsyncClient, world, runtime):
        access = await sign_in(client, world["reader"])
        async with ws_connect(_test_app) as ws:
            await ws.send_json(auth_message(await get_ticket(client, access), versions=[99]))
            error = await ws.receive_type("error")
            assert error["payload"]["code"] == "unsupported_version"
            assert await ws.wait_closed() == 4400


class TestRevocationDuringAuthentication:
    async def test_revoked_between_check_and_register_closes_4401_without_ready(
        self, client: AsyncClient, world, runtime, monkeypatch
    ):
        from specivo.core.security import mark_sessions_revoked
        from specivo.realtime import router as rt_router

        real_check = rt_router._session_usable
        calls = 0

        async def check_then_revoke(rt: Any, owner: Any) -> bool:
            nonlocal calls
            calls += 1
            usable = await real_check(rt, owner)
            if calls == 1:
                # The revocation lands after the first check and before register():
                # its control message finds no socket to close.
                await mark_sessions_revoked([owner.session_id])
                assert runtime.hub.connection_count == 0
            return usable

        monkeypatch.setattr(rt_router, "_session_usable", check_then_revoke)
        access = await sign_in(client, world["reader"])
        ticket = await get_ticket(client, access)
        async with ws_connect(_test_app) as ws:
            await ws.send_json(auth_message(ticket))
            with pytest.raises(WebSocketClosed) as closed:
                await ws.receive_type("ready", skip=())
        assert closed.value.code == 4401
        assert calls == 2
        assert runtime.hub.connection_count == 0


# ---------------------------------------------------------------------------
# Subscriptions and delivery
# ---------------------------------------------------------------------------


class TestSubscriptions:
    async def test_hidden_project_answers_like_a_missing_one(self, client: AsyncClient, world, runtime):
        async with connected(client, world["reader"]) as (ws, _):
            hidden = await subscribe(ws, "project:RWX")
            missing = await subscribe(ws, "project:NOSUCH")
            malformed = await subscribe(ws, "project:")
        assert hidden["payload"] == {"topic": "project:RWX", "reason": "not_found"}
        assert missing["payload"] == {"topic": "project:NOSUCH", "reason": "not_found"}
        assert malformed["payload"]["reason"] == "not_found"

    async def test_outsider_and_hidden_issue_are_not_found(self, client: AsyncClient, world, runtime):
        async with connected(client, world["outsider"]) as (ws, _):
            assert (await subscribe(ws, "project:RWS"))["payload"]["reason"] == "not_found"
        async with connected(client, world["reader2"]) as (ws, _):
            assert (await subscribe(ws, "issue:RWS-2"))["payload"]["reason"] == "not_found"
            assert (await subscribe(ws, "issue:RWS-99"))["payload"]["reason"] == "not_found"
            assert "reason" not in (await subscribe(ws, "issue:rws-1"))["payload"]

    async def test_event_reaches_a_subscriber_with_its_client_topic(self, client: AsyncClient, world, runtime):
        public = world["issues"][0]
        async with connected(client, world["reader"]) as (ws, _):
            assert "reason" not in (await subscribe(ws, "project:rws"))["payload"]
            event = issue_event(public)
            await publish_now(event)
            received = await ws.receive_type("issue.updated")
        assert received["id"] == event.id
        assert received["topic"] == "project:rws"
        assert received["payload"] == {"issue_id": public.id, "project_id": public.project_id, "fields": ["status_id"]}
        assert "audience" not in received and "topics" not in received

    async def test_private_issue_reaches_its_author_and_not_another_member(self, client: AsyncClient, world, runtime):
        readers_private = world["issues"][2]
        async with (
            connected(client, world["reader"]) as (author_ws, _),
            connected(client, world["reader2"]) as (
                other_ws,
                _,
            ),
        ):
            await subscribe(author_ws, "project:RWS")
            await subscribe(other_ws, "project:RWS")
            await publish_now(issue_event(readers_private))
            assert (await author_ws.receive_type("issue.updated"))["payload"]["issue_id"] == readers_private.id
            await other_ws.expect_nothing()

    async def test_own_visibility_gets_only_own_issues(self, client: AsyncClient, world, runtime):
        public, _private, _readers, assigned = world["issues"]
        async with connected(client, world["own"]) as (ws, _):
            await subscribe(ws, "project:RWS")
            await publish_now(issue_event(public))
            await publish_now(issue_event(assigned))
            received = await ws.receive_type("issue.updated")
            assert received["payload"]["issue_id"] == assigned.id
            await ws.expect_nothing()

    async def test_publish_after_commit_is_delivered(
        self, client: AsyncClient, db_session: AsyncSession, world, runtime
    ):
        from specivo.realtime.publisher import publish

        public = world["issues"][0]
        async with connected(client, world["reader"]) as (ws, _):
            await subscribe(ws, "issue:RWS-1")
            publish(db_session, issue_event(public))
            await ws.expect_nothing(0.1)
            await db_session.commit()
            received = await ws.receive_type("issue.updated")
        assert received["topic"] == "issue:RWS-1"

    async def test_unsubscribe_stops_delivery(self, client: AsyncClient, world, runtime):
        async with connected(client, world["reader"]) as (ws, _):
            await subscribe(ws, "project:RWS")
            await ws.send_json({"v": 1, "type": "unsubscribe", "payload": {"topic": "project:RWS"}})
            assert (await ws.receive_type("unsubscribed"))["payload"] == {"topic": "project:RWS"}
            await publish_now(issue_event(world["issues"][0]))
            await ws.expect_nothing()

    async def test_removed_from_the_project_stops_delivery(
        self, client: AsyncClient, db_session: AsyncSession, world, runtime
    ):
        async with connected(client, world["reader"]) as (ws, _):
            await subscribe(ws, "project:RWS")
            await ProjectService().remove_member(db_session, world["project"], Principal.user(world["reader"].id))
            await db_session.commit()
            removed = await ws.receive_type("unsubscribed")
            assert removed["payload"] == {"topic": "project:RWS", "reason": "forbidden"}
            await publish_now(issue_event(world["issues"][0]))
            await ws.expect_nothing()

    async def test_pong_unknown_type_and_second_auth(self, client: AsyncClient, world, runtime):
        async with connected(client, world["reader"]) as (ws, _):
            await ws.send_json({"v": 1, "type": "pong"})
            await ws.send_json({"v": 1, "type": "presence"})
            assert (await ws.receive_type("error"))["payload"]["code"] == "unknown_type"
            await ws.send_json(auth_message("again"))
            assert (await ws.receive_type("error"))["payload"]["code"] == "already_authenticated"


# ---------------------------------------------------------------------------
# Session binding
# ---------------------------------------------------------------------------


class TestSessionBinding:
    async def test_signing_out_closes_4401(self, client: AsyncClient, world, runtime):
        async with connected(client, world["reader"]) as (ws, access):
            resp = await client.post("/api/v1/auth/logout/", headers={"Authorization": f"Bearer {access}"})
            assert resp.status_code == 200
            assert await ws.wait_closed() == 4401

    async def test_revoking_the_session_closes_only_that_socket(
        self, client: AsyncClient, db_session: AsyncSession, world, runtime
    ):
        async with (
            connected(client, world["reader"]) as (doomed, access),
            connected(client, world["reader"]) as (
                kept,
                _,
            ),
        ):
            found = access_token_session(access)
            assert found is not None
            row_id = await db_session.scalar(select(RefreshToken.id).where(RefreshToken.session_id == found.session_id))
            resp = await client.delete(
                f"/api/v1/auth/sessions/{row_id}/", headers={"Authorization": f"Bearer {access}"}
            )
            assert resp.status_code == 204
            assert await doomed.wait_closed() == 4401
            await kept.send_json({"v": 1, "type": "presence"})
            assert (await kept.receive_type("error"))["payload"]["code"] == "unknown_type"

    async def test_deactivating_the_user_closes_4401(self, client: AsyncClient, world, runtime):
        admin_access = await sign_in(client, world["admin"])
        async with connected(client, world["reader"]) as (ws, _):
            resp = await client.post(
                f"/api/v1/admin/users/{world['reader'].id}/deactivate/",
                headers={"Authorization": f"Bearer {admin_access}"},
            )
            assert resp.status_code == 200, resp.text
            assert await ws.wait_closed() == 4401

    async def test_locking_the_user_closes_4401(self, client: AsyncClient, world, runtime):
        admin_access = await sign_in(client, world["admin"])
        async with connected(client, world["reader"]) as (ws, _):
            resp = await client.post(
                f"/api/v1/admin/users/{world['reader'].id}/lock/",
                headers={"Authorization": f"Bearer {admin_access}"},
            )
            assert resp.status_code == 200, resp.text
            assert await ws.wait_closed() == 4401

    async def test_recheck_closes_a_session_that_ended_without_a_message(
        self, client: AsyncClient, db_session: AsyncSession, world, runtime
    ):
        async with (
            connected(client, world["reader"]) as (ended, _),
            connected(client, world["reader2"]) as (
                alive,
                _,
            ),
        ):
            assert await runtime.recheck_sessions() == 0
            await db_session.execute(delete(RefreshToken).where(RefreshToken.user_id == world["reader"].id))
            await db_session.commit()
            assert await runtime.recheck_sessions() == 1
            assert await ended.wait_closed() == 4401
            await alive.expect_nothing()

    async def test_recheck_still_uses_the_database_while_redis_is_down(
        self, client: AsyncClient, db_session: AsyncSession, world, runtime, monkeypatch
    ):
        import specivo.core.redis as redis_module

        async with (
            connected(client, world["reader"]) as (ended, _),
            connected(client, world["reader2"]) as (
                alive,
                _,
            ),
        ):
            await db_session.execute(delete(RefreshToken).where(RefreshToken.user_id == world["reader"].id))
            await db_session.commit()

            async def redis_down() -> Any:
                raise ConnectionError("redis is down")

            monkeypatch.setattr(redis_module, "get_redis", redis_down)
            assert await runtime.recheck_sessions() == 1
            assert await ended.wait_closed() == 4401
            await alive.expect_nothing()

    async def test_recheck_keeps_sockets_open_while_the_database_is_down(
        self, client: AsyncClient, world, runtime, monkeypatch
    ):
        """Fail-open on purpose: a database blip closes nothing (the control messages are the primary signal)."""
        from sqlalchemy.exc import OperationalError

        async with connected(client, world["reader"]) as (ws, _):

            async def down(*_args: Any) -> Any:
                raise OperationalError("SELECT 1", {}, ConnectionError("database is down"))

            monkeypatch.setattr(runtime, "live_state", down)
            assert await runtime.recheck_sessions() == 0
            await ws.expect_nothing()

    async def test_recheck_closes_redis_revoked_sessions_while_the_database_is_down(
        self, client: AsyncClient, world, runtime, monkeypatch
    ):
        """Redis's revoked-session answer needs no database: those sockets close, the others stay."""
        from sqlalchemy.exc import OperationalError

        from specivo.realtime import router as realtime_router

        async with (
            connected(client, world["reader"]) as (revoked, _),
            connected(client, world["reader2"]) as (alive, _),
        ):
            snapshot = runtime.hub.connection_sessions()
            reader_sids = {sid for _cid, uid, sid in snapshot if uid == world["reader"].id}

            async def marked(session_ids: list[str]) -> set[str]:
                return {sid for sid in session_ids if sid in reader_sids}

            async def down(*_args: Any) -> Any:
                raise OperationalError("SELECT 1", {}, ConnectionError("database is down"))

            monkeypatch.setattr(realtime_router, "_revoked_sessions", marked)
            monkeypatch.setattr(runtime, "live_state", down)
            assert await runtime.recheck_sessions() == 1
            assert await revoked.wait_closed() == 4401
            await alive.expect_nothing()

    async def test_recheck_lets_an_unexpected_database_error_propagate(
        self, client: AsyncClient, world, runtime, monkeypatch
    ):
        async with connected(client, world["reader"]):

            async def broken(*_args: Any) -> Any:
                raise RuntimeError("unexpected")

            monkeypatch.setattr(runtime, "live_state", broken)
            with pytest.raises(RuntimeError):
                await runtime.recheck_sessions()

    async def test_recheck_lets_an_unexpected_redis_error_propagate(
        self, client: AsyncClient, world, runtime, monkeypatch
    ):
        import specivo.core.redis as redis_module

        async with connected(client, world["reader"]):
            real = redis_module.get_redis

            async def broken() -> Any:
                raise RuntimeError("unexpected")

            monkeypatch.setattr(redis_module, "get_redis", broken)
            try:
                with pytest.raises(RuntimeError):
                    await runtime.recheck_sessions()
            finally:
                monkeypatch.setattr(redis_module, "get_redis", real)

    async def test_recheck_closes_a_user_who_is_no_longer_active(
        self, client: AsyncClient, db_session: AsyncSession, world, runtime
    ):
        async with connected(client, world["reader"]) as (ws, _):
            world["reader"].status = "locked"
            await db_session.commit()
            assert await runtime.recheck_sessions() == 1
            assert await ws.wait_closed() == 4401


class TestStalledDatabase:
    async def test_a_subscribe_whose_grant_read_stalls_closes_1013(self, client: AsyncClient, world):
        async with limited_runtime(grant_read_timeout_seconds=0.05) as rt:

            async def stalled(user_id: int, ref: Any) -> Any:
                await asyncio.Event().wait()

            rt.hub.authoriser.authorise = stalled
            async with connected(client, world["reader"]) as (ws, _):
                await ws.send_json(subscribe_message("project:RWS"))
                assert await ws.wait_closed() == 1013


class TestBrokerReconnect:
    """Control messages published while the broker was away are lost; a reconnect makes up for them."""

    async def test_reconnect_closes_a_session_revoked_meanwhile(
        self, client: AsyncClient, db_session: AsyncSession, world, runtime
    ):
        async with (
            connected(client, world["reader"]) as (ended, _),
            connected(client, world["reader2"]) as (alive, _),
        ):
            # The revocation's control message never arrived: only the database knows.
            await db_session.execute(delete(RefreshToken).where(RefreshToken.user_id == world["reader"].id))
            await db_session.commit()
            runtime.on_broker_reconnect()
            assert await ended.wait_closed() == 4401
            await alive.receive_type("resync")

    async def test_reconnect_reads_every_grant_again_before_delivery(
        self, client: AsyncClient, db_session: AsyncSession, world, runtime
    ):
        async with (
            connected(client, world["reader"]) as (removed, _),
            connected(client, world["reader2"]) as (kept, _),
        ):
            await subscribe(removed, "project:RWS")
            await subscribe(kept, "project:RWS")
            # The member removal's access_changed never arrived.
            member_id = await db_session.scalar(
                select(Member.id).where(Member.user_id == world["reader"].id, Member.project_id == world["project"].id)
            )
            await db_session.execute(delete(MemberRole).where(MemberRole.member_id == member_id))
            await db_session.execute(delete(Member).where(Member.id == member_id))
            await db_session.commit()
            clear_role_cache(db_session)
            runtime.on_broker_reconnect()
            await removed.receive_type("resync")
            await kept.receive_type("resync")
            await publish_now(issue_event(world["issues"][0]))
            await kept.receive_type("issue.updated")
            lost = await removed.receive_type("unsubscribed")  # read again before delivery
            assert lost["payload"] == {"topic": "project:RWS", "reason": "forbidden"}
            await removed.expect_nothing()


# ---------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------


class TestLimits:
    async def test_message_over_the_size_limit_closes_4400(self, client: AsyncClient, world, runtime):
        async with connected(client, world["reader"]) as (ws, _):
            await ws.send_json({"v": 1, "type": "pong", "payload": {"pad": "x" * 5000}})
            assert await ws.wait_closed() == 4400

    async def test_oversized_message_before_auth_closes_4400(self, runtime):
        async with ws_connect(_test_app) as ws:
            await ws.send_text("x" * 5000)
            assert await ws.wait_closed() == 4400

    async def test_malformed_json_closes_4400(self, client: AsyncClient, world, runtime):
        async with connected(client, world["reader"]) as (ws, _):
            await ws.send_text("{not json")
            assert await ws.wait_closed() == 4400

    async def test_too_many_messages_close_4429(self, client: AsyncClient, world):
        async with limited_runtime(inbound_messages=5), connected(client, world["reader"]) as (ws, _):
            # The auth message counted as the first.
            for _ in range(4):
                await ws.send_json({"v": 1, "type": "pong"})
            await ws.expect_nothing(0.1)
            await ws.send_json({"v": 1, "type": "pong"})
            assert await ws.wait_closed() == 4429

    async def test_subscription_limit(self, client: AsyncClient, world):
        async with limited_runtime(max_subscriptions=1), connected(client, world["reader"]) as (ws, _):
            assert "reason" not in (await subscribe(ws, "project:RWS"))["payload"]
            assert (await subscribe(ws, "issue:RWS-1"))["payload"]["reason"] == "limit"

    async def test_oldest_connection_is_replaced_at_the_per_user_limit(self, client: AsyncClient, world):
        async with limited_runtime(max_connections_per_user=1), connected(client, world["reader"]) as (old, _):
            async with connected(client, world["reader"]) as (new, _):
                assert await old.wait_closed() == 4409
                await new.send_json({"v": 1, "type": "presence"})
                assert (await new.receive_type("error"))["payload"]["code"] == "unknown_type"

    async def test_process_at_capacity_closes_1013(self, client: AsyncClient, world):
        async with limited_runtime(max_connections=1), connected(client, world["reader"]):
            access = await sign_in(client, world["reader2"])
            async with ws_connect(_test_app) as ws:
                await ws.send_json(auth_message(await get_ticket(client, access)))
                assert await ws.wait_closed() == 1013


class TestHeartbeat:
    async def test_pong_keeps_the_socket_and_silence_closes_it_4408(self, client: AsyncClient, world):
        async with limited_runtime(heartbeat_seconds=0.1), connected(client, world["reader"]) as (ws, _):
            for _ in range(4):
                await ws.receive_type("ping", skip=())
                await ws.send_json({"v": 1, "type": "pong"})
            assert await ws.wait_closed() == 4408


# ---------------------------------------------------------------------------
# Lifecycle and prefix
# ---------------------------------------------------------------------------


async def test_shutdown_closes_every_socket_with_1001(client: AsyncClient, world):
    async with limited_runtime() as rt, connected(client, world["reader"]) as (ws, _):
        await rt.stop()
        assert await ws.wait_closed() == 1001


async def test_route_lives_under_the_stealth_prefix(
    monkeypatch: pytest.MonkeyPatch, db_engine, _test_connection, db_session: AsyncSession, world
):
    from httpx import ASGITransport

    from specivo.core.database import get_db
    from specivo.testing.conftest_base import _create_test_app, _make_test_get_db, global_engine_on

    prefix = "/hidden-rt"
    monkeypatch.setenv("STEALTH_PREFIX", prefix)
    get_settings.cache_clear()
    try:
        app = _create_test_app()
        app.dependency_overrides[get_db] = _make_test_get_db(_test_connection)
        with global_engine_on(db_engine):
            async with (
                AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as hidden,
                realtime_runtime(app),
            ):
                resp = await hidden.post(
                    f"{prefix}/api/v1/auth/login/", json={"login": world["reader"].login, "password": TEST_PASSWORD}
                )
                access = resp.json()["access_token"]
                hidden.cookies.clear()
                resp = await hidden.post(
                    f"{prefix}/api/v1/realtime/ticket/", headers={"Authorization": f"Bearer {access}"}
                )
                assert resp.status_code == 200, resp.text
                with pytest.raises(WebSocketRejected):
                    async with ws_connect(app, "/ws/"):
                        pass
                async with ws_connect(app, f"{prefix}/ws/") as ws:
                    await ws.send_json(auth_message(resp.json()["ticket"]))
                    await ws.receive_type("ready")
    finally:
        monkeypatch.delenv("STEALTH_PREFIX")
        get_settings.cache_clear()
