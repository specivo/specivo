"""Multipart page forms render their ``csrf_token`` field first, and a form-body token alone is accepted.

The CSRF middleware looks for the form token only at the start of the body, so
it must come before any file input. The avatar form is submitted by
``form.submit()``, which skips the client-side submit hook, so its rendered
hidden field is the only token it sends.
"""

from __future__ import annotations

import re

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.user import User
from specivo.services.auth_service import _make_access_token
from tests.factories.user import AdminUserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

# A 1x1 transparent PNG.
_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000001e221bc330000000049454e44ae426082"
)


@pytest_asyncio.fixture
async def admin(db_session: AsyncSession) -> User:
    user = AdminUserFactory.build(login="csrf_order_admin", status="active")
    db_session.add(user)
    await db_session.commit()
    return user


def _cookies(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


def _csrf_cookie(resp) -> str:
    for key, value in resp.headers.multi_items():
        if key.lower() == "set-cookie" and value.startswith("csrf_token="):
            return value.split("=", 1)[1].split(";")[0].strip()
    raise AssertionError("no csrf_token cookie")


def _form(html: str, action: str) -> str:
    match = re.search(r'<form[^>]*action="[^"]*' + re.escape(action) + r'"[^>]*>(.*?)</form>', html, re.S)
    assert match, f"no form posting to {action}"
    return match.group(1)


def _assert_token_before_file(form: str) -> None:
    token_at = form.find('name="csrf_token"')
    file_at = form.find('type="file"')
    assert token_at != -1, "form renders no csrf_token field"
    assert file_at != -1, "form has no file input"
    assert token_at < file_at, "csrf_token must come before the file input"


async def test_avatar_form_renders_token_before_file_input(client: AsyncClient, admin: User) -> None:
    resp = await client.get("/my/profile/", cookies=_cookies(admin))
    assert resp.status_code == 200
    _assert_token_before_file(_form(resp.text, "/my/profile/avatar/"))


async def test_exchange_rate_import_form_renders_token_before_file_input(client: AsyncClient, admin: User) -> None:
    resp = await client.get("/admin/exchange-rates/", cookies=_cookies(admin))
    assert resp.status_code == 200
    _assert_token_before_file(_form(resp.text, "/admin/exchange-rates/import/"))


async def test_avatar_upload_with_form_token_only_passes_csrf(client: AsyncClient, admin: User) -> None:
    page = await client.get("/my/profile/", cookies=_cookies(admin))
    csrf = _csrf_cookie(page)
    rendered = re.search(r'name="csrf_token" value="([^"]+)"', _form(page.text, "/my/profile/avatar/"))
    assert rendered and rendered.group(1) == csrf

    # What form.submit() sends: the rendered field, no header.
    resp = await client.post(
        "/my/profile/avatar/",
        data={"csrf_token": rendered.group(1)},
        files={"file": ("avatar.png", _PNG, "image/png")},
        cookies={**_cookies(admin), "csrf_token": csrf},
        follow_redirects=False,
    )

    assert resp.status_code == 303, resp.text


async def test_avatar_upload_without_any_token_is_refused(client: AsyncClient, admin: User) -> None:
    page = await client.get("/my/profile/", cookies=_cookies(admin))
    csrf = _csrf_cookie(page)

    resp = await client.post(
        "/my/profile/avatar/",
        files={"file": ("avatar.png", _PNG, "image/png")},
        cookies={**_cookies(admin), "csrf_token": csrf},
        follow_redirects=False,
    )

    assert resp.status_code == 403
