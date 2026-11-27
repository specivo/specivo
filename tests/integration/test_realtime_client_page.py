"""What the pages hand the browser realtime client (``frontend/js/lib/realtime.js``).

- A signed-in page carries ``<meta name="sp-realtime" content="1">`` and the
  user's id in ``<meta name="sp-user-id">``; the client connects only then.
- With ``REALTIME_ENABLED`` off the tag says ``0``: the client polls and never
  asks for a ticket.
- A page served to an anonymous visitor carries neither tag, so it opens no
  socket and makes no ticket request.
- The connection indicator partial is a ``role="status"`` line bound to the
  ``realtime`` store, with its text rendered on the server.
"""

from __future__ import annotations

import re

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.user import User
from specivo.services.anonymous_access_service import set_anonymous_access_enabled
from specivo.services.auth_service import _make_access_token
from specivo.web.deps import get_templates
from tests.factories.user import AdminUserFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_REALTIME_META = re.compile(r'<meta name="sp-realtime" content="([^"]*)">')
_USER_META = re.compile(r'<meta name="sp-user-id" content="([^"]*)">')


async def _user(db: AsyncSession, login: str) -> User:
    user = UserFactory.build(login=login, status="active")
    db.add(user)
    await db.commit()
    return user


def _cookies(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


async def test_a_signed_in_page_turns_the_client_on(client: AsyncClient, db_session: AsyncSession) -> None:
    user = await _user(db_session, "rtpage_member")

    resp = await client.get("/projects/", cookies=_cookies(user))

    assert resp.status_code == 200
    assert _REALTIME_META.findall(resp.text) == ["1"]
    assert _USER_META.findall(resp.text) == [str(user.id)]


async def test_switched_off_live_updates_tell_the_client_to_poll(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await _user(db_session, "rtpage_off")
    monkeypatch.setattr(get_settings(), "realtime_enabled", False)

    resp = await client.get("/projects/", cookies=_cookies(user))

    assert resp.status_code == 200
    assert _REALTIME_META.findall(resp.text) == ["0"]


async def test_an_anonymous_page_carries_no_realtime_tags(client: AsyncClient, db_session: AsyncSession) -> None:
    admin = AdminUserFactory.build(login="rtpage_admin", status="active")
    db_session.add(admin)
    await db_session.flush()
    await set_anonymous_access_enabled(db_session, True, admin, confirmed_projects=[])
    await db_session.commit()

    resp = await client.get("/projects/", follow_redirects=False)

    assert resp.status_code == 200
    assert 'name="sp-base"' in resp.text
    assert _REALTIME_META.findall(resp.text) == []
    assert _USER_META.findall(resp.text) == []


async def test_the_connection_indicator_is_a_status_line_bound_to_the_store() -> None:
    html = get_templates().env.get_template("components/_live_status.html").render()

    assert 'role="status"' in html
    assert 'x-show="$store.realtime.paused"' in html
    assert "x-cloak" in html
    assert "Live updates paused. Reconnecting…" in html
