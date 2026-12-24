"""A meeting recording upload checks the caller's credentials again before it stores the file.

The body of an upload can take many minutes to arrive. Whatever happened to
the credentials meanwhile is checked once the body is in, under the meeting's
lock, with the request start's own checks: a session revoked (or its refresh
rows gone), and for an API key a key revoked or expired, the account
deactivated, the key's IP allowlist no longer naming the client (the address
as the auth dependency derives it, trusted proxy included), and the SSO
policy that refuses the keys of SSO-only accounts. Each refusal has the
start's status and code (401; 403 for the allowlist and the SSO policy), is
audited as at the start, and leaves no ``.part`` or stored file, no media
row, and the upload slot released.

"During the upload" is simulated by changing the state right after the body
was received, before the service's recheck (the route's ``receive`` is
wrapped), never with sleeps.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import Request
from httpx import AsyncClient, Response
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.access_tokens import access_token_session
from specivo.core.config import get_settings
from specivo.core.redis import get_redis
from specivo.core.utils import utcnow
from specivo.models.attachment import MEETING_CONTAINER, Attachment
from specivo.models.auth import ApiKey, RefreshToken
from specivo.models.meeting import Meeting
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.sso import SsoProvider
from specivo.models.user import User
from specivo.schemas.sso import AuthSettingsUpdate
from specivo.services import attachment_service, request_credentials
from specivo.services.session_service import SessionService
from specivo.services.sso.auth_settings import update_auth_settings
from specivo.testing.conftest_base import only_own_audit_rows
from specivo.testing.sso import link_identity
from tests.factories.user import TEST_PASSWORD
from tests.fixtures import meeting_media as samples
from tests.integration.meeting_world import World, build_world, create_meeting, forget_audit_throttle

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

Change = Callable[[], Awaitable[None]]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MMR")


@pytest.fixture
def upload_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    target = tmp_path / "attachments"
    monkeypatch.setattr(attachment_service, "_upload_dir", target)
    return target


@pytest.fixture(autouse=True)
def slots(monkeypatch: pytest.MonkeyPatch) -> None:
    """Upload slots on (two per user), the other bounds off: each test checks its slot was released."""
    settings = get_settings()
    monkeypatch.setattr(settings, "meeting_media_max_concurrent_uploads", 2)
    monkeypatch.setattr(settings, "meeting_media_project_quota_gb", 0)
    monkeypatch.setattr(settings, "meeting_media_min_free_gb", 0)


@pytest.fixture
def audited(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int | None]]:
    """The ``auth_failure`` refusals the recheck records, as (reason, api key id); still written."""
    seen: list[tuple[str, int | None]] = []
    original = request_credentials.audit_refused_credential

    async def record(session: AsyncSession, reason: str, **kwargs: Any) -> None:
        seen.append((reason, kwargs.get("api_key_id")))
        await original(session, reason, **kwargs)

    monkeypatch.setattr(request_credentials, "audit_refused_credential", record)
    return seen


def _files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file()) if root.exists() else []


async def _meeting(client: AsyncClient, world: World) -> int:
    return int((await create_meeting(client, world, "author"))["number"])


def _during_upload(monkeypatch: pytest.MonkeyPatch, change: Change) -> list[Request]:
    """Run *change* once the body has arrived, before the recheck under the meeting's lock.

    Returns a list that holds the upload's request while *change* runs.
    """
    from specivo.api.v1 import meeting_media as route

    receive = route.receive
    requests: list[Request] = []

    async def receive_then_change(request: Request, upload_dir_arg: Path, **kwargs: Any) -> object:
        received = await receive(request, upload_dir_arg, **kwargs)
        requests.append(request)
        await change()
        return received

    monkeypatch.setattr(route, "receive", receive_then_change)
    return requests


async def _upload(
    client: AsyncClient, world: World, number: int, *, credential: str, headers: dict[str, str] | None = None
) -> Response:
    files = {"file": ("call.mp3", samples.mp3(), "audio/mpeg")}
    return await client.post(
        f"{world.base}{number}/media/",
        files=files,
        headers={"Authorization": f"Bearer {credential}", **(headers or {})},
    )


async def _key_of(db: AsyncSession, world: World, who: str) -> ApiKey:
    key = await db.scalar(select(ApiKey).where(ApiKey.user_id == world.user(who).id))
    assert key is not None
    return key


async def _login(client: AsyncClient, world: World, who: str) -> str:
    resp = await client.post("/api/v1/auth/login/", json={"login": world.user(who).login, "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    client.cookies.clear()  # the Bearer JWT alone, as an API client holds it
    return str(resp.json()["access_token"])


async def _assert_nothing_stored(db: AsyncSession, world: World, number: int, upload_dir: Path) -> None:
    assert _files(upload_dir) == []
    meeting = await db.scalar(
        select(Meeting)
        .where(Meeting.project_id == world.project.id, Meeting.number == number)
        .execution_options(populate_existing=True)
    )
    assert meeting is not None and meeting.media_attachment_id is None
    mine = (Attachment.container_type == MEETING_CONTAINER) & (Attachment.container_id == meeting.id)
    rows = await db.scalars(select(Attachment.id).where(mine))
    assert list(rows) == []
    leases = await (await get_redis()).zcard(f"meeting-media:uploads:{world.user('author').id}")
    assert leases == 0


def _refused(resp: Response, code: str, status: int = 401) -> None:
    assert resp.status_code == status, resp.text
    assert resp.json()["errors"][0]["code"] == code, resp.text


# ---------------------------------------------------------------------------
# API keys
# ---------------------------------------------------------------------------


async def test_nothing_changed_stores_the_recording(
    client: AsyncClient, world: World, upload_dir: Path, audited: list[tuple[str, int | None]]
) -> None:
    number = await _meeting(client, world)
    resp = await _upload(client, world, number, credential=world.keys["author"])
    assert resp.status_code == 201, resp.text
    assert len(_files(upload_dir)) == 1
    assert audited == []


@pytest.mark.parametrize(
    ("change", "code", "status"),
    [
        ({"is_active": False}, "api_key_inactive", 401),
        ({"expires_at": "past"}, "api_key_expired", 401),
        ({"ip_allowlist": ["10.0.0.0/8"]}, "api_key_ip_forbidden", 403),
    ],
    ids=["revoked", "expired", "allowlist"],
)
async def test_a_key_changed_during_the_upload_is_refused_and_stores_nothing(
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    audited: list[tuple[str, int | None]],
    change: dict[str, Any],
    code: str,
    status: int,
) -> None:
    number = await _meeting(client, world)
    key = await _key_of(db_session, world, "author")

    async def apply() -> None:
        for name, value in change.items():
            setattr(key, name, utcnow() - timedelta(minutes=1) if value == "past" else value)
        await db_session.commit()

    _during_upload(monkeypatch, apply)
    resp = await _upload(client, world, number, credential=world.keys["author"])
    _refused(resp, code, status)
    await _assert_nothing_stored(db_session, world, number, upload_dir)
    assert audited == [(code, key.id)]


async def test_an_account_deactivated_during_the_upload_is_401(
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    audited: list[tuple[str, int | None]],
) -> None:
    number = await _meeting(client, world)
    author = world.user("author")
    key = await _key_of(db_session, world, "author")

    async def deactivate() -> None:
        author.status = "deactivated"
        await db_session.commit()

    _during_upload(monkeypatch, deactivate)
    resp = await _upload(client, world, number, credential=world.keys["author"])
    _refused(resp, "api_key_invalid")
    await _assert_nothing_stored(db_session, world, number, upload_dir)
    assert audited == [("api_key_invalid", key.id)]


async def test_the_sso_key_policy_switched_on_during_the_upload_is_403(
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    sso_provider: SsoProvider,
    audited: list[tuple[str, int | None]],
) -> None:
    """The author signs in only through SSO; keys of such accounts are turned off meanwhile."""
    number = await _meeting(client, world)
    author = world.user("author")
    author.password_hash = None
    await link_identity(db_session, author, sso_provider, subject=f"mmr-{uuid.uuid4().hex}")
    await db_session.commit()
    key = await _key_of(db_session, world, "author")

    async def disallow() -> None:
        await update_auth_settings(db_session, AuthSettingsUpdate(allow_api_keys_for_sso_users=False))
        await db_session.commit()

    _during_upload(monkeypatch, disallow)
    resp = await _upload(client, world, number, credential=world.keys["author"])
    _refused(resp, "api_keys_not_allowed_for_sso_users", 403)
    await _assert_nothing_stored(db_session, world, number, upload_dir)
    assert audited == [("api_keys_not_allowed_for_sso_users", key.id)]


@pytest.fixture
def behind_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Trust the test client's peer, so ``X-Forwarded-For`` names the client (as compose trusts nginx)."""
    monkeypatch.setattr(get_settings(), "trusted_proxies", ["127.0.0.1/32"])


async def test_behind_a_proxy_the_allowlist_is_checked_against_the_forwarded_client(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession, behind_proxy: None
) -> None:
    """The recheck reads the client the way the auth dependency does: the peer would not be in the list."""
    number = await _meeting(client, world)
    key = await _key_of(db_session, world, "author")
    key.ip_allowlist = ["203.0.113.0/24"]
    await db_session.commit()
    forwarded = {"X-Forwarded-For": "203.0.113.7"}
    resp = await _upload(client, world, number, credential=world.keys["author"], headers=forwarded)
    assert resp.status_code == 201, resp.text


async def test_behind_a_proxy_an_allowlist_narrowed_during_the_upload_is_403(
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    behind_proxy: None,
) -> None:
    number = await _meeting(client, world)
    key = await _key_of(db_session, world, "author")
    key.ip_allowlist = ["203.0.113.0/24", "127.0.0.1/32"]
    await db_session.commit()

    async def narrow() -> None:
        key.ip_allowlist = ["127.0.0.1/32"]  # the proxy's address, not the client's
        await db_session.commit()

    _during_upload(monkeypatch, narrow)
    forwarded = {"X-Forwarded-For": "203.0.113.7"}
    resp = await _upload(client, world, number, credential=world.keys["author"], headers=forwarded)
    _refused(resp, "api_key_ip_forbidden", 403)
    await _assert_nothing_stored(db_session, world, number, upload_dir)


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------


async def test_a_session_left_alone_stores_the_recording(
    client: AsyncClient, world: World, upload_dir: Path, audited: list[tuple[str, int | None]]
) -> None:
    number = await _meeting(client, world)
    token = await _login(client, world, "author")
    resp = await _upload(client, world, number, credential=token)
    assert resp.status_code == 201, resp.text
    assert len(_files(upload_dir)) == 1
    assert audited == []


async def test_a_session_revoked_during_the_upload_is_401(
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    audited: list[tuple[str, int | None]],
) -> None:
    """Signed out elsewhere (or revoked by an admin, or by a password change): the session's refresh rows go."""
    number = await _meeting(client, world)
    token = await _login(client, world, "author")
    found = access_token_session(token)
    assert found is not None

    async def revoke() -> None:
        await SessionService().revoke(db_session, [found.session_id], reason="logout")
        await db_session.commit()

    _during_upload(monkeypatch, revoke)
    resp = await _upload(client, world, number, credential=token)
    _refused(resp, "auth_token_revoked")
    await _assert_nothing_stored(db_session, world, number, upload_dir)
    assert audited == [("invalid_jwt", None)]


async def test_a_session_whose_refresh_rows_are_gone_is_401_without_the_redis_marker(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Redis marker lasts one access-token lifetime, which a long upload can outlast; the rows decide."""
    number = await _meeting(client, world)
    token = await _login(client, world, "author")
    found = access_token_session(token)
    assert found is not None

    async def drop_rows() -> None:
        await db_session.execute(delete(RefreshToken).where(RefreshToken.session_id == found.session_id))
        await db_session.commit()

    _during_upload(monkeypatch, drop_rows)
    resp = await _upload(client, world, number, credential=token)
    _refused(resp, "auth_token_revoked")
    await _assert_nothing_stored(db_session, world, number, upload_dir)


async def test_a_session_account_deactivated_during_the_upload_is_401(
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    audited: list[tuple[str, int | None]],
) -> None:
    number = await _meeting(client, world)
    token = await _login(client, world, "author")
    author: User = world.user("author")

    async def deactivate() -> None:
        author.status = "deactivated"
        await db_session.commit()

    _during_upload(monkeypatch, deactivate)
    resp = await _upload(client, world, number, credential=token)
    _refused(resp, "auth_account_deactivated")
    await _assert_nothing_stored(db_session, world, number, upload_dir)
    assert audited == [("invalid_jwt", None)]


async def test_a_token_without_a_session_is_checked_by_its_jti(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A token minted before the ``sid`` claim existed names no session: its blocklist entry decides."""
    from specivo.core.security import blocklist_access_token
    from specivo.services.auth_service import _make_access_token

    number = await _meeting(client, world)
    token = _make_access_token(world.user("author"), get_settings())
    assert access_token_session(token) is None
    left_alone = await _upload(client, world, number, credential=token)
    assert left_alone.status_code == 201, left_alone.text

    async def sign_out() -> None:
        await blocklist_access_token(token)

    _during_upload(monkeypatch, sign_out)
    resp = await _upload(client, world, number, credential=token)
    _refused(resp, "auth_token_revoked")
    assert len(_files(upload_dir)) == 1  # the first recording only


async def test_a_session_marked_revoked_in_redis_only_is_401(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Redis marker alone refuses, as at the start, even while the refresh rows are still there."""
    from specivo.core.security import mark_sessions_revoked

    number = await _meeting(client, world)
    token = await _login(client, world, "author")
    found = access_token_session(token)
    assert found is not None

    async def mark() -> None:
        await mark_sessions_revoked([found.session_id])

    _during_upload(monkeypatch, mark)
    resp = await _upload(client, world, number, credential=token)
    _refused(resp, "auth_token_revoked")
    await _assert_nothing_stored(db_session, world, number, upload_dir)


async def test_an_access_token_that_expires_during_the_upload_still_stores(
    client: AsyncClient, world: World, upload_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Valid at the start, its session live: running out meanwhile is not a revocation."""
    from specivo.core import access_tokens

    number = await _meeting(client, world)
    token = await _login(client, world, "author")
    later = utcnow() + timedelta(days=1)

    async def run_out() -> None:
        monkeypatch.setattr(access_tokens, "utcnow", lambda: later)

    _during_upload(monkeypatch, run_out)
    resp = await _upload(client, world, number, credential=token)
    assert resp.status_code == 201, resp.text
    assert len(_files(upload_dir)) == 1


async def _browser(client: AsyncClient, world: World, who: str) -> tuple[str, str, str]:
    """Sign in as a browser does: (access cookie, refresh cookie, CSRF token)."""
    csrf = (await client.get("/api/v1/health/")).cookies["csrf_token"]
    resp = await client.post("/api/v1/auth/login/", json={"login": world.user(who).login, "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    client.cookies.clear()
    return str(resp.json()["access_token"]), str(resp.json()["refresh_token"]), csrf


async def _browser_upload(client: AsyncClient, world: World, number: int, jar: dict[str, str], csrf: str) -> Response:
    files = {"file": ("call.mp3", samples.mp3(), "audio/mpeg")}
    return await client.post(
        f"{world.base}{number}/media/",
        files=files,
        cookies={**jar, "csrf_token": csrf},
        headers={"X-CSRF-Token": csrf},
    )


async def test_a_browser_session_revoked_during_the_upload_is_401_and_audited(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cookie session of the page that uploads; the refusal's audit row is written despite the rollback."""
    await forget_audit_throttle()
    number = await _meeting(client, world)
    access, refresh, csrf = await _browser(client, world, "author")
    found = access_token_session(access)
    assert found is not None

    async def revoke() -> None:
        await SessionService().revoke(db_session, [found.session_id], reason="logout")
        await db_session.commit()

    _during_upload(monkeypatch, revoke)
    resp = await _browser_upload(client, world, number, {"access_token": access, "refresh_token": refresh}, csrf)
    _refused(resp, "auth_token_revoked")
    await _assert_nothing_stored(db_session, world, number, upload_dir)
    rows = await db_session.scalars(
        only_own_audit_rows(select(SecurityAuditLog).where(SecurityAuditLog.event_type == "auth_failure"))
    )
    assert [row.details["reason"] for row in rows] == ["invalid_jwt"]


async def test_after_a_silent_refresh_the_recheck_reads_the_new_token(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An expired access cookie is refreshed at the start: the new token is the one checked again.

    Its ``jti`` alone is blocklisted meanwhile (the session stays live), so reading the expired
    cookie instead would let the upload through.
    """
    from specivo.core.security import blocklist_access_token
    from specivo.services.auth_service import _make_access_token

    number = await _meeting(client, world)
    _access, refresh, csrf = await _browser(client, world, "author")
    found = access_token_session(_access)
    assert found is not None
    settings = get_settings()
    with monkeypatch.context() as patch:
        patch.setattr(settings, "access_token_expire_minutes", -1)
        expired = _make_access_token(world.user("author"), settings, session_id=found.session_id)

    async def sign_out_refreshed() -> None:
        tokens = requests[0].state.refreshed_tokens
        await blocklist_access_token(tokens["access_token"])

    requests = _during_upload(monkeypatch, sign_out_refreshed)
    resp = await _browser_upload(client, world, number, {"access_token": expired, "refresh_token": refresh}, csrf)
    _refused(resp, "auth_token_revoked")
    await _assert_nothing_stored(db_session, world, number, upload_dir)


async def test_a_key_deleted_during_the_upload_is_401(
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    audited: list[tuple[str, int | None]],
) -> None:
    number = await _meeting(client, world)
    key = await _key_of(db_session, world, "author")

    async def remove() -> None:
        await db_session.delete(key)
        await db_session.commit()

    _during_upload(monkeypatch, remove)
    resp = await _upload(client, world, number, credential=world.keys["author"])
    _refused(resp, "api_key_invalid")
    await _assert_nothing_stored(db_session, world, number, upload_dir)
    assert audited == [("api_key_invalid", None)]


async def test_an_mcp_recheck_checks_the_allowlist_against_the_bound_address(
    client: AsyncClient, world: World, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No HTTP request (an MCP tool): the address is the request context's, the refusal audited as MCP's."""
    from specivo.core.exceptions import AppError
    from specivo.services import acting_principal, transcript_access
    from specivo.services.api_key_scope import end_scope_context, start_scope_context
    from specivo.services.security_audit_service import bind_audit_context, reset_audit_context

    number = await _meeting(client, world)
    author = world.user("author")
    key = await _key_of(db_session, world, "author")
    key.ip_allowlist = ["203.0.113.0/24"]
    await db_session.commit()
    seen: list[dict[str, Any]] = []

    async def record(_session: AsyncSession, reason: str, **kwargs: Any) -> None:
        seen.append({"reason": reason, **kwargs})

    monkeypatch.setattr(request_credentials, "audit_refused_credential", record)
    principal = acting_principal.ActingPrincipal(actor_id=author.id, api_key_id=key.id)
    audit = bind_audit_context([], ip_address="203.0.113.9")
    scope = start_scope_context()
    try:
        with acting_principal.bound(principal):
            project, _meeting_row = await transcript_access.authorize(db_session, world.project.key, number, author)
            key.ip_allowlist = ["198.51.100.0/24"]
            await db_session.flush()
            with pytest.raises(AppError) as refused:
                await transcript_access.recheck(db_session, project.id, number, author)
    finally:
        end_scope_context(scope)
        reset_audit_context(audit)
    assert (refused.value.status_code, refused.value.code) == (403, "api_key_ip_forbidden")
    assert seen == [{"reason": "api_key_ip_forbidden", "source": "mcp", "api_key_id": key.id}]
