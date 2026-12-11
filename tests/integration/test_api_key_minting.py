"""A key creating or re-enabling keys of its own account (``/api/v1/my/api-keys/``).

- A key with an expiry or an IP allowlist mints keys bounded by them: left
  out, the new key takes them; a later expiry or a wider allowlist is 422.
- An unbounded key, and a person signed in, mint as before.
- A service account's key mints no key for itself (403 ``api_key_not_allowed``).
- A key cannot switch a deactivated key back on (403 ``api_key_not_allowed``);
  it can switch keys off, and the person signed in can switch them back on.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.utils import utcnow
from specivo.models.auth import ApiKey
from specivo.models.user import User
from specivo.services.api_key_service import ApiKeyService
from specivo.services.auth_service import _make_access_token
from tests.factories.user import ServiceAccountFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

ROUTE = "/api/v1/my/api-keys/"
#: The test client's address is 127.0.0.1, so this allowlist lets the calling key in.
LOOPBACK = ["127.0.0.0/8"]


async def _user(db: AsyncSession, factory=UserFactory, **fields) -> User:
    user = factory.build(status="active", **fields)
    db.add(user)
    await db.flush()
    return user


async def _key(db: AsyncSession, user: User, **fields) -> tuple[ApiKey, dict[str, str]]:
    key, raw = await ApiKeyService().create_key(db, user_id=user.id, name="calling", **fields)
    await db.commit()
    return key, {"Authorization": f"Bearer {raw}"}


def _session(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_access_token(user, get_settings())}"}


async def _stored(db: AsyncSession, key_id: int) -> ApiKey:
    stmt = select(ApiKey).where(ApiKey.id == key_id).execution_options(populate_existing=True)
    return (await db.execute(stmt)).scalar_one()


def _refused(resp, code: str = "api_key_not_allowed") -> None:
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == code


async def test_a_bounded_key_mints_a_key_with_its_bounds(client: AsyncClient, db_session: AsyncSession) -> None:
    user = await _user(db_session, login="akm_alex")
    expires = utcnow() + timedelta(days=3)
    _caller, headers = await _key(db_session, user, expires_at=expires, ip_allowlist=LOOPBACK)

    resp = await client.post(ROUTE, json={"name": "minted"}, headers=headers)
    assert resp.status_code == 201, resp.text
    minted = await _stored(db_session, resp.json()["id"])
    assert minted.expires_at == expires
    assert minted.ip_allowlist == LOOPBACK

    # Narrower is fine.
    sooner = (utcnow() + timedelta(days=1)).isoformat()
    body = {"name": "narrow", "expires_at": sooner, "ip_allowlist": ["127.0.0.1/32"]}
    resp = await client.post(ROUTE, json=body, headers=headers)
    assert resp.status_code == 201, resp.text
    assert (await _stored(db_session, resp.json()["id"])).ip_allowlist == ["127.0.0.1/32"]


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"expires_at": "2099-01-01T00:00:00Z"}, "expires_at"),
        ({"ip_allowlist": ["0.0.0.0/0"]}, "ip_allowlist"),
        ({"ip_allowlist": ["127.0.0.1/32", "10.0.0.0/8"]}, "ip_allowlist"),
        ({"ip_allowlist": ["::/0"]}, "ip_allowlist"),
        ({"ip_allowlist": ["not-a-network"]}, "ip_allowlist"),
    ],
)
async def test_a_bounded_key_cannot_mint_a_wider_key(
    client: AsyncClient, db_session: AsyncSession, body: dict, field: str
) -> None:
    user = await _user(db_session)
    _caller, headers = await _key(db_session, user, expires_at=utcnow() + timedelta(days=3), ip_allowlist=LOOPBACK)
    before = len((await db_session.execute(select(ApiKey).where(ApiKey.user_id == user.id))).scalars().all())

    resp = await client.post(ROUTE, json={"name": "wider", **body}, headers=headers)
    assert resp.status_code == 422, resp.text
    assert resp.json()["errors"][0]["field"] == field
    after = (await db_session.execute(select(ApiKey).where(ApiKey.user_id == user.id))).scalars().all()
    assert len(after) == before


async def test_an_unbounded_key_and_a_session_mint_as_asked(client: AsyncClient, db_session: AsyncSession) -> None:
    user = await _user(db_session, login="akm_free")
    _caller, headers = await _key(db_session, user)
    resp = await client.post(ROUTE, json={"name": "free"}, headers=headers)
    assert resp.status_code == 201, resp.text
    minted = await _stored(db_session, resp.json()["id"])
    assert minted.expires_at is None and minted.ip_allowlist is None

    # A person signed in is not bounded by any key, whatever keys the account holds.
    await _key(db_session, user, expires_at=utcnow() + timedelta(days=1), ip_allowlist=LOOPBACK)
    resp = await client.post(ROUTE, json={"name": "by-session"}, headers=_session(user))
    assert resp.status_code == 201, resp.text
    minted = await _stored(db_session, resp.json()["id"])
    assert minted.expires_at is None and minted.ip_allowlist is None


async def test_a_service_account_key_mints_no_key_for_itself(client: AsyncClient, db_session: AsyncSession) -> None:
    person = await _user(db_session, login="akm_person")
    agent = await _user(db_session, ServiceAccountFactory, login="akm_agent", works_for_id=person.id)
    _caller, headers = await _key(db_session, agent)
    resp = await client.post(ROUTE, json={"name": "self-minted"}, headers=headers)
    _refused(resp)
    keys = (await db_session.execute(select(ApiKey).where(ApiKey.user_id == agent.id))).scalars().all()
    assert [k.name for k in keys] == ["calling"]


async def test_a_key_cannot_switch_a_key_back_on(client: AsyncClient, db_session: AsyncSession) -> None:
    user = await _user(db_session, login="akm_switch")
    _caller, headers = await _key(db_session, user)
    other, _ = await ApiKeyService().create_key(db_session, user_id=user.id, name="other")
    await db_session.commit()

    # Switching off works with a key.
    resp = await client.patch(f"{ROUTE}{other.id}/", json={"is_active": False}, headers=headers)
    assert resp.status_code == 200, resp.text
    assert (await _stored(db_session, other.id)).is_active is False

    resp = await client.patch(f"{ROUTE}{other.id}/", json={"is_active": True}, headers=headers)
    _refused(resp)
    assert (await _stored(db_session, other.id)).is_active is False

    resp = await client.patch(f"{ROUTE}{other.id}/", json={"is_active": True}, headers=_session(user))
    assert resp.status_code == 200, resp.text
    assert (await _stored(db_session, other.id)).is_active is True
