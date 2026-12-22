"""A meeting recording upload checks the caller's credentials again before it stores the file.

The body of an upload can take many minutes to arrive. Whatever happened to
the credentials meanwhile is checked once the body is in, under the meeting's
lock, with the request start's own checks: a session revoked (or its refresh
rows gone), and for an API key a key revoked or expired, the account
deactivated, the key's IP allowlist no longer naming the client (the address
as the auth dependency derives it, trusted proxy included), and the SSO
policy that refuses the keys of SSO-only accounts. Each refusal is 401 with
the start's code, audited as at the start, and leaves no ``.part`` or stored
file, no media row, and the upload slot released.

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
from specivo.models.sso import SsoProvider
from specivo.models.user import User
from specivo.schemas.sso import AuthSettingsUpdate
from specivo.services import attachment_service, request_credentials
from specivo.services.session_service import SessionService
from specivo.services.sso.auth_settings import update_auth_settings
from specivo.testing.sso import link_identity
from tests.factories.user import TEST_PASSWORD
from tests.fixtures import meeting_media as samples
from tests.integration.meeting_world import World, build_world, create_meeting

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


def _during_upload(monkeypatch: pytest.MonkeyPatch, change: Change) -> None:
    """Run *change* once the body has arrived, before the recheck under the meeting's lock."""
    from specivo.api.v1 import meeting_media as route

    receive = route.receive

    async def receive_then_change(request: object, upload_dir_arg: Path, **kwargs: object) -> object:
        received = await receive(request, upload_dir_arg, **kwargs)  # type: ignore[arg-type]
        await change()
        return received

    monkeypatch.setattr(route, "receive", receive_then_change)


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


def _refused(resp: Response, code: str) -> None:
    assert resp.status_code == 401, resp.text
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
    ("change", "code"),
    [
        ({"is_active": False}, "api_key_inactive"),
        ({"expires_at": "past"}, "api_key_expired"),
        ({"ip_allowlist": ["10.0.0.0/8"]}, "api_key_ip_forbidden"),
    ],
    ids=["revoked", "expired", "allowlist"],
)
async def test_a_key_changed_during_the_upload_is_401_and_stores_nothing(
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    audited: list[tuple[str, int | None]],
    change: dict[str, Any],
    code: str,
) -> None:
    number = await _meeting(client, world)
    key = await _key_of(db_session, world, "author")

    async def apply() -> None:
        for name, value in change.items():
            setattr(key, name, utcnow() - timedelta(minutes=1) if value == "past" else value)
        await db_session.commit()

    _during_upload(monkeypatch, apply)
    resp = await _upload(client, world, number, credential=world.keys["author"])
    _refused(resp, code)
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


async def test_the_sso_key_policy_switched_on_during_the_upload_is_401(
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
    _refused(resp, "api_keys_not_allowed_for_sso_users")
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


async def test_behind_a_proxy_an_allowlist_narrowed_during_the_upload_is_401(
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
    _refused(resp, "api_key_ip_forbidden")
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
    assert resp.status_code == 401, resp.text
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
