"""The admin API of the speech service connection, against the fake ``/v1`` service.

- Only global administrators: a member, a project manager, a project-limited
  administrator key and an administrator agent working for a non-administrator
  get 403 on every route (the agent with ``on_behalf_of_not_permitted``);
  anonymous callers 401. An administrator's key, an agent working for an
  administrator and an autonomous administrator agent may use it.
- Saving checks ``GET /v1/capabilities`` and stores the snapshot; a wrong key
  switched on is refused with the service's error and nothing is saved; left
  off it is saved with the error as the last check.
- The key and the webhook secret are never in an answer, a log line or an
  audit row, and the database holds only ``secret_box`` tokens of their own
  purposes.
- ``webhook`` mode registers the receiver; ``poll`` registers none and
  deletes one registered before; registering again rotates the secret.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import secret_box
from specivo.core.config import get_settings
from specivo.models.member import Member, MemberRole
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.speech_connection import (
    SPEECH_API_KEY_PURPOSE,
    SPEECH_WEBHOOK_SECRET_PURPOSE,
    SpeechConnection,
)
from specivo.models.user import User
from specivo.services.api_key_service import ApiKeyService
from specivo.testing.conftest_base import only_own_audit_rows
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, ServiceAccountFactory, UserFactory
from tests.fixtures.speech_service import BASE_URL, CAPABILITIES, FAKE_ADDRESS, VALID_KEY, FakeSpeechService
from tests.fixtures.speech_service import fake_speech as fake_speech  # the fixture, re-exported for pytest

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

API = "/api/v1/admin/speech/connection/"
PUBLIC_APP_URL = "https://specivo.example.org"
WRONG_KEY = "ssk_wrongkey-1111111111111111111111"


@dataclass
class World:
    keys: dict[str, str] = field(default_factory=dict)
    users: dict[str, User] = field(default_factory=dict)


async def _key(db: AsyncSession, user: User, name: str, scopes: dict | None = None) -> str:
    _row, raw = await ApiKeyService().create_key(db, user.id, name, scopes=scopes, check_scope_access=False)
    return raw


@pytest_asyncio.fixture
async def world(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    monkeypatch.setattr(get_settings(), "app_url", PUBLIC_APP_URL)
    admin = AdminUserFactory.build(login="spc_admin", status="active")
    member = UserFactory.build(login="spc_member", status="active")
    manager = UserFactory.build(login="spc_manager", status="active")
    db_session.add_all([admin, member, manager])
    await db_session.flush()
    for_admin = ServiceAccountFactory.build(login="spc_agent_admin", is_admin=True, works_for_id=admin.id)
    for_member = ServiceAccountFactory.build(login="spc_agent_member", is_admin=True, works_for_id=member.id)
    autonomous = ServiceAccountFactory.build(login="spc_agent_free", is_admin=True)
    db_session.add_all([for_admin, for_member, autonomous])
    await db_session.flush()
    w = World()
    people = {
        "admin": admin,
        "member": member,
        "manager": manager,
        "for_admin": for_admin,
        "for_member": for_member,
        "autonomous": autonomous,
    }
    for name, user in people.items():
        w.users[name] = user
        w.keys[name] = await _key(db_session, user, f"spc-{name}")
    role = Role(name="Spc Manager", permissions=["*"])
    project = ProjectFactory.build(key="SPCX", identifier="spcx", is_public=False)
    db_session.add_all([role, project])
    await db_session.flush()
    membership = Member(user_id=manager.id, project_id=project.id)
    db_session.add(membership)
    await db_session.flush()
    db_session.add(MemberRole(member_id=membership.id, role_id=role.id))
    w.keys["limited_admin"] = await _key(db_session, admin, "spc-limited", scopes={"projects": [project.key]})
    await db_session.commit()
    yield w


async def _as(client: AsyncClient, w: World, who: str, method: str, path: str = API, **kwargs: Any) -> Any:
    return await client.request(method, path, headers={"Authorization": f"Bearer {w.keys[who]}"}, **kwargs)


async def _row(db: AsyncSession) -> SpeechConnection | None:
    return await db.scalar(select(SpeechConnection).execution_options(populate_existing=True))


def _good(**extra: Any) -> dict[str, Any]:
    return {"base_url": BASE_URL, "api_key": VALID_KEY, "enabled": True, **extra}


# ---------------------------------------------------------------------------
# Who may use it
# ---------------------------------------------------------------------------


async def test_only_global_administrators_reach_the_connection(
    client: AsyncClient, db_session: AsyncSession, world: World, fake_speech: FakeSpeechService
) -> None:
    routes: list[tuple[str, str, dict[str, Any]]] = [
        ("GET", API, {}),
        ("PATCH", API, {"json": _good(receiver_mode="poll")}),
        ("POST", f"{API}check/", {}),
        ("POST", f"{API}webhook/", {}),
    ]
    for who in ("member", "manager", "for_member", "limited_admin"):
        for method, path, extra in routes:
            resp = await _as(client, world, who, method, path, **extra)
            assert resp.status_code == 403, (who, method, path, resp.text)
    refusal = await _as(client, world, "for_member", "PATCH", json=_good(receiver_mode="poll"))
    assert "on_behalf_of_not_permitted" in refusal.text
    for method, path, extra in routes:
        assert (await client.request(method, path, **extra)).status_code == 401, (method, path)
    assert await _row(db_session) is None
    assert fake_speech.calls == []


@pytest.mark.parametrize("who", ["admin", "for_admin", "autonomous"])
async def test_administrators_and_their_agents_may_save(
    client: AsyncClient, db_session: AsyncSession, world: World, fake_speech: FakeSpeechService, who: str
) -> None:
    resp = await _as(client, world, who, "PATCH", json=_good(receiver_mode="poll"))
    assert resp.status_code == 200, resp.text
    assert resp.json()["enabled"] is True
    rows = await db_session.execute(
        only_own_audit_rows(
            select(SecurityAuditLog.user_id, SecurityAuditLog.details).where(
                SecurityAuditLog.event_type == "speech_connection_changed"
            )
        )
    )
    [(user_id, details)] = rows.all()
    assert user_id == world.users[who].id
    assert details["action"] == "saved" and details["api_key_changed"] is True


# ---------------------------------------------------------------------------
# Saving and checking
# ---------------------------------------------------------------------------


async def test_before_the_first_save_the_connection_is_not_configured(
    admin_client: AsyncClient, fake_speech: FakeSpeechService, world: World
) -> None:
    resp = await admin_client.get(API)
    assert resp.status_code == 200
    body = resp.json()
    assert (body["configured"], body["enabled"], body["has_api_key"]) == (False, False, False)
    assert body["receiver_mode"] == "webhook"  # APP_URL is public in this world
    assert body["webhook"]["url"] == f"{PUBLIC_APP_URL}/api/v1/integrations/speech/webhook/"


async def test_saving_checks_capabilities_and_keeps_the_snapshot(
    admin_client: AsyncClient, db_session: AsyncSession, fake_speech: FakeSpeechService, world: World
) -> None:
    resp = await admin_client.patch(API, json=_good(receiver_mode="poll"))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["configured"] and body["enabled"] and body["has_api_key"]
    assert body["capabilities"] == CAPABILITIES
    assert body["capabilities_checked_at"] and body["last_check"]["ok"] is True
    assert ("GET", "/v1/capabilities") in [(c.method, c.path) for c in fake_speech.calls]
    row = await _row(db_session)
    assert row is not None and row.capabilities == CAPABILITIES


async def test_a_wrong_key_switched_on_shows_the_service_error_and_saves_nothing(
    admin_client: AsyncClient, db_session: AsyncSession, fake_speech: FakeSpeechService, world: World
) -> None:
    resp = await admin_client.patch(API, json={**_good(), "api_key": WRONG_KEY})
    assert resp.status_code == 422, resp.text
    [error] = resp.json()["errors"]
    assert error["code"] == "speech_check_failed"
    assert error["details"]["service"]["code"] == "unauthorized"
    assert error["details"]["service"]["status"] == 401
    assert WRONG_KEY not in resp.text
    assert await _row(db_session) is None
    assert fake_speech.endpoints == {}


async def test_a_wrong_key_left_off_is_saved_off_with_the_error(
    admin_client: AsyncClient, db_session: AsyncSession, fake_speech: FakeSpeechService, world: World
) -> None:
    resp = await admin_client.patch(API, json={"base_url": BASE_URL, "api_key": WRONG_KEY, "enabled": False})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["enabled"] is False and body["has_api_key"] is True
    assert body["last_check"]["ok"] is False and body["last_check"]["error"]["code"] == "unauthorized"
    assert body["capabilities"] is None
    # Switching on later with the same key is refused, and the row stays off.
    again = await admin_client.patch(API, json={"enabled": True})
    assert again.status_code == 422 and again.json()["errors"][0]["code"] == "speech_check_failed"
    row = await _row(db_session)
    assert row is not None and row.enabled is False


async def test_switching_on_without_a_key_is_refused(admin_client: AsyncClient, world: World) -> None:
    resp = await admin_client.patch(API, json={"base_url": BASE_URL, "enabled": True})
    assert resp.status_code == 422
    assert resp.json()["errors"][0]["field"] == "api_key"


@pytest.mark.parametrize(
    "url",
    [
        "http://8.8.8.8",
        "ftp://speech.example.test",
        "https://user:pass@speech.example.test",
        "https://@speech.example.test",
        "https://speech.example.test/?key=1",
        "https://speech.example.test?",
        "https://speech.example.test/#",
        "speech.example.test",
        # Never a speech service: link-local and cloud metadata, unspecified, loopback while not allowed.
        "http://169.254.169.254",
        "https://169.254.169.254",
        "https://[fd00:ec2::254]",
        "https://[::ffff:169.254.169.254]",
        "https://0.0.0.0",
        "http://127.0.0.1:8100",
        "http://[::1]:8100",
    ],
)
async def test_base_urls_outside_the_rules_are_refused(
    admin_client: AsyncClient, fake_speech: FakeSpeechService, world: World, url: str
) -> None:
    resp = await admin_client.patch(API, json={**_good(), "base_url": url})
    assert resp.status_code == 422, resp.text
    assert resp.json()["errors"][0]["field"] == "base_url"
    assert fake_speech.calls == []


@pytest.mark.parametrize(
    ("scheme", "addresses"),
    [
        ("https", ["169.254.169.254"]),
        ("https", ["10.0.0.5", "fd00:ec2::254"]),  # one bad answer is enough
        ("http", ["10.0.0.5", "93.184.215.14"]),  # plain http with a public answer
        ("http", []),  # plain http to a name that does not resolve
    ],
)
async def test_a_host_name_is_checked_by_what_it_resolves_to(
    admin_client: AsyncClient, fake_speech: FakeSpeechService, world: World, scheme: str, addresses: list[str]
) -> None:
    fake_speech.dns["speech.internal.example"] = addresses
    resp = await admin_client.patch(API, json={**_good(), "base_url": f"{scheme}://speech.internal.example"})
    assert resp.status_code == 422, resp.text
    assert resp.json()["errors"][0]["field"] == "base_url"
    assert fake_speech.calls == []


@pytest.mark.parametrize(
    ("url", "stored"),
    [
        ("http://10.0.0.5:8100", None),
        ("http://speech.internal.example:8100", None),
        (f"{BASE_URL}/v1/", BASE_URL),
        ("http://127.0.0.1:8100", None),
        ("http://[::1]:8100", None),
    ],
)
async def test_http_is_allowed_for_a_private_host_and_v1_is_dropped(
    admin_client: AsyncClient,
    fake_speech: FakeSpeechService,
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    stored: str | None,
) -> None:
    monkeypatch.setattr(get_settings(), "speech_allow_loopback", True)
    fake_speech.dns["speech.internal.example"] = ["10.0.0.5"]
    resp = await admin_client.patch(API, json={**_good(receiver_mode="poll"), "base_url": url})
    assert resp.status_code == 200, resp.text
    assert resp.json()["base_url"] == (stored or url)


async def test_requests_go_to_the_checked_address_with_the_host_name_kept(
    admin_client: AsyncClient, fake_speech: FakeSpeechService, world: World
) -> None:
    assert (await admin_client.patch(API, json=_good(receiver_mode="poll"))).status_code == 200
    assert fake_speech.targets == [(FAKE_ADDRESS, "speech.example.test")]


async def test_a_name_that_moves_to_a_metadata_address_later_is_not_contacted(
    admin_client: AsyncClient, fake_speech: FakeSpeechService, world: World
) -> None:
    assert (await admin_client.patch(API, json=_good(receiver_mode="poll"))).status_code == 200
    calls = len(fake_speech.calls)
    fake_speech.dns["speech.example.test"] = ["169.254.169.254"]
    resp = await admin_client.post(f"{API}check/")
    assert resp.status_code == 200
    assert resp.json()["last_check"]["error"]["code"] == "blocked_address"
    assert len(fake_speech.calls) == calls


async def test_plain_http_is_refused_at_request_time_when_the_name_turns_public(
    admin_client: AsyncClient, fake_speech: FakeSpeechService, world: World
) -> None:
    fake_speech.dns["speech.internal.example"] = ["10.0.0.5"]
    saved = await admin_client.patch(
        API, json={**_good(receiver_mode="poll"), "base_url": "http://speech.internal.example"}
    )
    assert saved.status_code == 200, saved.text
    calls = len(fake_speech.calls)
    fake_speech.dns["speech.internal.example"] = ["93.184.215.14"]
    resp = await admin_client.post(f"{API}check/")
    assert resp.json()["last_check"]["error"]["code"] == "blocked_address"
    assert len(fake_speech.calls) == calls


async def test_only_the_known_capability_fields_are_kept(
    admin_client: AsyncClient, db_session: AsyncSession, fake_speech: FakeSpeechService, world: World
) -> None:
    fake_speech.capabilities["operator_notes"] = {"anything": "x" * 1000}
    fake_speech.capabilities["models"][0]["capabilities"] = {"free": "form"}
    fake_speech.capabilities["models"][0]["devices"] = [{"kind": "cpu"}]
    resp = await admin_client.patch(API, json=_good(receiver_mode="poll"))
    assert resp.status_code == 200, resp.text
    assert resp.json()["capabilities"] == CAPABILITIES
    row = await _row(db_session)
    assert row is not None and row.capabilities == CAPABILITIES


@pytest.mark.parametrize(
    "spoil",
    [
        lambda c: c.pop("limits"),
        lambda c: c.update(tiers=["t"] * 101),
        lambda c: c["models"][0].update(id="m" * 201),
        lambda c: c.update(transcript_format_versions="1"),
    ],
)
async def test_capabilities_outside_the_contract_fail_the_check(
    admin_client: AsyncClient, db_session: AsyncSession, fake_speech: FakeSpeechService, world: World, spoil: Any
) -> None:
    spoil(fake_speech.capabilities)
    resp = await admin_client.patch(API, json=_good(receiver_mode="poll"))
    assert resp.status_code == 422, resp.text
    [error] = resp.json()["errors"]
    assert error["code"] == "speech_check_failed"
    assert error["details"]["service"]["code"] == "bad_response"
    assert "m" * 201 not in resp.text
    assert await _row(db_session) is None


async def test_a_key_is_never_sent_to_another_server(
    admin_client: AsyncClient, fake_speech: FakeSpeechService, world: World
) -> None:
    assert (await admin_client.patch(API, json=_good(receiver_mode="poll"))).status_code == 200
    calls = len(fake_speech.calls)
    moved = await admin_client.patch(API, json={"base_url": "https://speech-two.example.test"})
    assert moved.status_code == 422 and moved.json()["errors"][0]["field"] == "api_key"
    assert len(fake_speech.calls) == calls
    with_key = await admin_client.patch(API, json={"base_url": "https://speech-two.example.test", "api_key": VALID_KEY})
    assert with_key.status_code == 200, with_key.text


async def test_check_now_records_the_result(
    admin_client: AsyncClient, db_session: AsyncSession, fake_speech: FakeSpeechService, world: World
) -> None:
    assert (await admin_client.post(f"{API}check/")).status_code == 409
    assert (await admin_client.patch(API, json=_good(receiver_mode="poll"))).status_code == 200
    fake_speech.fail_next("/v1/capabilities", 403, "insufficient_scope", times=1)
    resp = await admin_client.post(f"{API}check/")
    assert resp.status_code == 200
    body = resp.json()
    assert body["last_check"]["ok"] is False and body["last_check"]["error"]["code"] == "insufficient_scope"
    assert body["capabilities"] == CAPABILITIES  # the last good snapshot stays
    assert body["enabled"] is True
    again = (await admin_client.post(f"{API}check/")).json()
    assert again["last_check"]["ok"] is True and again["last_check"]["error"] is None


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------


async def test_the_key_and_the_secret_are_only_ciphertext_and_never_shown(
    admin_client: AsyncClient,
    db_session: AsyncSession,
    fake_speech: FakeSpeechService,
    world: World,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    resp = await admin_client.patch(API, json=_good(receiver_mode="webhook"))
    assert resp.status_code == 200, resp.text
    [secret] = fake_speech.secrets_by_endpoint.values()
    answers = [resp.text, (await admin_client.get(API)).text, (await admin_client.post(f"{API}check/")).text]
    for answer in answers:
        assert VALID_KEY not in answer and secret not in answer
        assert secret.removeprefix("whsec_") not in answer
    assert VALID_KEY not in caplog.text and secret.removeprefix("whsec_") not in caplog.text

    raw = (await db_session.execute(text("SELECT row_to_json(s)::text FROM speech_connection s"))).scalar_one()
    assert VALID_KEY not in raw and secret.removeprefix("whsec_") not in raw
    row = await _row(db_session)
    assert row is not None and row.api_key_encrypted and row.webhook_secret_encrypted
    assert secret_box.decrypt(row.api_key_encrypted, SPEECH_API_KEY_PURPOSE) == VALID_KEY
    assert secret_box.decrypt(row.webhook_secret_encrypted, SPEECH_WEBHOOK_SECRET_PURPOSE) == secret
    with pytest.raises(secret_box.SecretUnreadableError):
        secret_box.decrypt(row.api_key_encrypted, SPEECH_WEBHOOK_SECRET_PURPOSE)

    audit = await db_session.execute(
        only_own_audit_rows(
            select(SecurityAuditLog.details).where(SecurityAuditLog.event_type == "speech_connection_changed")
        )
    )
    for (details,) in audit:
        flat = repr(details)
        assert VALID_KEY not in flat and secret.removeprefix("whsec_") not in flat


async def test_removing_the_key_switches_nothing_on(
    admin_client: AsyncClient, db_session: AsyncSession, fake_speech: FakeSpeechService, world: World
) -> None:
    assert (await admin_client.patch(API, json=_good(receiver_mode="poll"))).status_code == 200
    refused = await admin_client.patch(API, json={"api_key": ""})
    assert refused.status_code == 422  # still on: a key is needed
    resp = await admin_client.patch(API, json={"api_key": "", "enabled": False})
    assert resp.status_code == 200
    assert resp.json()["has_api_key"] is False
    row = await _row(db_session)
    assert row is not None and row.api_key_encrypted is None


async def test_removing_the_key_deletes_the_webhook_endpoint_too(
    admin_client: AsyncClient, db_session: AsyncSession, fake_speech: FakeSpeechService, world: World
) -> None:
    assert (await admin_client.patch(API, json=_good())).status_code == 200
    assert len(fake_speech.endpoints) == 1
    resp = await admin_client.patch(API, json={"api_key": "", "enabled": False})
    assert resp.status_code == 200, resp.text
    assert fake_speech.endpoints == {}
    assert resp.json()["webhook"]["registered"] is False and resp.json()["webhook"]["has_secret"] is False
    row = await _row(db_session)
    assert row is not None and row.webhook_secret_encrypted is None


async def test_a_key_is_never_echoed_by_a_validation_error(admin_client: AsyncClient, world: World) -> None:
    long_key = "ssk_" + "k" * 5000
    resp = await admin_client.patch(API, json={**_good(), "api_key": long_key, "unknown": 1})
    assert resp.status_code == 422
    assert "kkkkkkkk" not in resp.text


# ---------------------------------------------------------------------------
# Receiver mode and the webhook endpoint
# ---------------------------------------------------------------------------


async def test_webhook_mode_registers_the_receiver_for_the_job_events(
    admin_client: AsyncClient, fake_speech: FakeSpeechService, world: World
) -> None:
    resp = await admin_client.patch(API, json=_good())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["receiver_mode"] == "webhook"
    [endpoint] = fake_speech.endpoints.values()
    assert endpoint["url"] == f"{PUBLIC_APP_URL}/api/v1/integrations/speech/webhook/"
    assert endpoint["events"] == ["job.succeeded", "job.failed", "job.cancelled"]
    assert body["webhook"]["registered"] and body["webhook"]["has_secret"]
    assert body["webhook"]["endpoint_id"] == endpoint["id"]
    # Saving again does not register a second endpoint.
    assert (await admin_client.patch(API, json={"enabled": True})).status_code == 200
    assert len(fake_speech.endpoints) == 1


async def test_poll_mode_registers_nothing_and_drops_an_endpoint_registered_before(
    admin_client: AsyncClient, db_session: AsyncSession, fake_speech: FakeSpeechService, world: World
) -> None:
    assert (await admin_client.patch(API, json=_good(receiver_mode="poll"))).status_code == 200
    assert fake_speech.endpoints == {}
    assert (await admin_client.patch(API, json={"receiver_mode": "webhook"})).status_code == 200
    assert len(fake_speech.endpoints) == 1
    resp = await admin_client.patch(API, json={"receiver_mode": "poll"})
    assert resp.status_code == 200
    assert fake_speech.endpoints == {}
    assert resp.json()["webhook"]["registered"] is False
    row = await _row(db_session)
    assert row is not None and row.webhook_secret_encrypted is None and row.webhook_endpoint_id is None


async def test_a_key_without_the_webhooks_scope_saves_webhook_mode_unregistered_and_jobs_poll(
    admin_client: AsyncClient, db_session: AsyncSession, fake_speech: FakeSpeechService, world: World
) -> None:
    from specivo.services.speech.meeting_jobs import NOTE_WEBHOOK_UNAVAILABLE, delivery_of

    fake_speech.scopes = frozenset({"read", "batch"})
    resp = await admin_client.patch(API, json=_good(receiver_mode="webhook"))
    assert resp.status_code == 200, resp.text
    assert resp.json()["webhook"]["registered"] is False
    row = await _row(db_session)
    assert row is not None and row.receiver_mode == "webhook" and row.webhook_endpoint_id is None
    assert fake_speech.endpoints == {}
    # Meeting jobs then poll, and say why.
    assert delivery_of(row) == ("poll", NOTE_WEBHOOK_UNAVAILABLE)


async def test_registering_again_rotates_the_secret_and_deletes_the_old_endpoint(
    admin_client: AsyncClient, db_session: AsyncSession, fake_speech: FakeSpeechService, world: World
) -> None:
    assert (await admin_client.patch(API, json=_good())).status_code == 200
    [old_id] = fake_speech.endpoints
    old_secret = fake_speech.secrets_by_endpoint[old_id]
    resp = await admin_client.post(f"{API}webhook/")
    assert resp.status_code == 200, resp.text
    [new_id] = fake_speech.endpoints
    assert new_id != old_id and resp.json()["webhook"]["endpoint_id"] == new_id
    row = await _row(db_session)
    assert row is not None and row.webhook_secret_encrypted
    stored = secret_box.decrypt(row.webhook_secret_encrypted, SPEECH_WEBHOOK_SECRET_PURPOSE)
    assert stored == fake_speech.secrets_by_endpoint[new_id] != old_secret
    details = await db_session.scalar(
        only_own_audit_rows(
            select(SecurityAuditLog.details)
            .where(SecurityAuditLog.event_type == "speech_connection_changed")
            .order_by(SecurityAuditLog.id.desc())
        )
    )
    assert details is not None and details["action"] == "webhook_registered"


async def test_registering_again_needs_webhook_mode(
    admin_client: AsyncClient, fake_speech: FakeSpeechService, world: World
) -> None:
    assert (await admin_client.post(f"{API}webhook/")).status_code == 409
    assert (await admin_client.patch(API, json=_good(receiver_mode="poll"))).status_code == 200
    resp = await admin_client.post(f"{API}webhook/")
    assert resp.status_code == 409 and resp.json()["errors"][0]["code"] == "speech_not_webhook_mode"


async def test_a_new_key_moves_the_webhook_to_an_endpoint_of_that_key(
    admin_client: AsyncClient, db_session: AsyncSession, fake_speech: FakeSpeechService, world: World
) -> None:
    assert (await admin_client.patch(API, json=_good())).status_code == 200
    [old_id] = fake_speech.endpoints
    new_key = "ssk_otherkey-2222222222222222222222"
    fake_speech.api_key = new_key  # another tenant: only the new key is accepted from now on
    resp = await admin_client.patch(API, json={"api_key": new_key})
    assert resp.status_code == 200, resp.text
    new_id = resp.json()["webhook"]["endpoint_id"]
    assert new_id and new_id != old_id and new_id in fake_speech.endpoints
    assert ("DELETE", f"/v1/webhook-endpoints/{old_id}") in [(c.method, c.path) for c in fake_speech.calls]


async def test_a_save_that_fails_after_registering_deletes_the_new_endpoint(
    db_session: AsyncSession, fake_speech: FakeSpeechService, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.services.speech.connection import ConnectionPatch, SpeechConnectionService

    async def broken_audit(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("audit write failed")

    monkeypatch.setattr(SpeechConnectionService, "_audit_save", staticmethod(broken_audit))
    patch = ConnectionPatch(base_url=BASE_URL, api_key=VALID_KEY, receiver_mode="webhook", enabled=True)
    with pytest.raises(RuntimeError):
        await SpeechConnectionService().save(db_session, patch, world.users["admin"])
    assert fake_speech.endpoints == {}
    assert [c.method for c in fake_speech.calls if c.path.startswith("/v1/webhook-endpoints")] == ["POST", "DELETE"]


@pytest.mark.parametrize("app_url", ["http://localhost:8030", "http://10.0.0.5:8030", "https://192.168.1.20"])
async def test_the_default_mode_is_poll_when_app_url_is_not_reachable_by_others(
    admin_client: AsyncClient,
    fake_speech: FakeSpeechService,
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    app_url: str,
) -> None:
    monkeypatch.setattr(get_settings(), "app_url", app_url)
    resp = await admin_client.patch(API, json=_good())
    assert resp.status_code == 200, resp.text
    assert resp.json()["receiver_mode"] == "poll"
    assert fake_speech.endpoints == {}


async def _move_while_checking(db: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another save moves the connection to another server while this one asks the service."""
    from specivo.services.speech import connection as speech_connection

    real = speech_connection.run_check

    async def check_then_move(base_url: str, api_key: str) -> Any:
        result = await real(base_url, api_key)
        await db.execute(text("UPDATE speech_connection SET base_url = 'https://speech-two.example.test'"))
        return result

    monkeypatch.setattr(speech_connection, "run_check", check_then_move)


async def test_a_save_whose_target_moved_during_the_check_is_refused(
    admin_client: AsyncClient,
    db_session: AsyncSession,
    fake_speech: FakeSpeechService,
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from specivo.core.exceptions import AppError
    from specivo.services.speech.connection import ConnectionPatch, SpeechConnectionService

    assert (await admin_client.patch(API, json=_good(receiver_mode="poll"))).status_code == 200
    await _move_while_checking(db_session, monkeypatch)
    with pytest.raises(AppError) as caught:
        await SpeechConnectionService().save(db_session, ConnectionPatch(api_key=VALID_KEY), world.users["admin"])
    assert (caught.value.status_code, caught.value.code) == (409, "speech_connection_changed")


async def test_a_check_whose_target_moved_meanwhile_is_not_recorded(
    admin_client: AsyncClient,
    db_session: AsyncSession,
    fake_speech: FakeSpeechService,
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from specivo.core.exceptions import AppError
    from specivo.services.speech.connection import SpeechConnectionService

    assert (await admin_client.patch(API, json=_good(receiver_mode="poll"))).status_code == 200
    checked_at = (await _row(db_session)).last_check_at  # type: ignore[union-attr]
    await _move_while_checking(db_session, monkeypatch)
    with pytest.raises(AppError) as caught:
        await SpeechConnectionService().check(db_session)
    assert (caught.value.status_code, caught.value.code) == (409, "speech_connection_changed")
    row = await _row(db_session)
    assert row is not None and row.last_check_at == checked_at
