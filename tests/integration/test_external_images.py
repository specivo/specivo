"""The external images setting: rendered pages, the CSP header, the admin form and API, the audit entry."""

from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.project import EnabledModule
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.setting import Setting
from specivo.services import external_images
from specivo.services.api_key_service import ApiKeyService
from specivo.services.security_audit_service import AuditEvent
from specivo.testing.conftest_base import only_own_audit_rows
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory

pytestmark = pytest.mark.integration

FORM_URL = "/admin/settings/external-images/"
API_URL = "/api/v1/admin/settings/external-images/"
SCREENSHOT = "https://images.example.com/shots/login.png"
OTHER = "https://other.example.net/pixel.gif"
DESCRIPTION = f"The login page:\n\n![Login screen]({SCREENSHOT})\n\n![tracker]({OTHER})"


@pytest_asyncio.fixture
async def issue(db_session: AsyncSession, admin_browser_client: AsyncClient) -> Issue:
    admin = admin_browser_client.state.user  # type: ignore[attr-defined]
    status = StatusFactory.build(name="ExtImgNew", position=1, category="backlog")
    db_session.add(status)
    await db_session.flush()
    tracker = TrackerFactory.build(name="ExtImgBug", default_status_id=status.id)
    priority = PriorityFactory.build(name="ExtImgNormal", is_default=True, position=1)
    project = ProjectFactory.build(key="EXTIMG", identifier="extimg")
    db_session.add_all([tracker, priority, project])
    await db_session.flush()
    db_session.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    row = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        sequence_number=1,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
        author_id=admin.id,
        subject="Login page screenshot",
        description=DESCRIPTION,
    )
    db_session.add(row)
    await db_session.commit()
    return row


def _img_src(response_csp: str) -> str:
    return next(part.strip() for part in response_csp.split(";") if part.strip().startswith("img-src"))


async def _audit_rows(db: AsyncSession) -> list[SecurityAuditLog]:
    stmt = select(SecurityAuditLog).where(SecurityAuditLog.event_type == AuditEvent.EXTERNAL_IMAGES_POLICY_CHANGED)
    return list((await db.execute(only_own_audit_rows(stmt.order_by(SecurityAuditLog.id)))).scalars().all())


async def test_by_default_an_external_image_is_a_link_and_the_csp_is_unchanged(
    admin_browser_client: AsyncClient, issue: Issue
) -> None:
    resp = await admin_browser_client.get(f"/issue/{issue.display_key}/")
    assert resp.status_code == 200
    assert f'<img alt="Login screen" src="{SCREENSHOT}"' not in resp.text
    assert f'href="{SCREENSHOT}" target="_blank" rel="noopener noreferrer nofollow"' in resp.text
    assert "External image from images.example.com, blocked by your administrator" in resp.text
    assert _img_src(resp.headers["content-security-policy"]) == "img-src 'self' data:"


async def test_saving_an_allowlist_shows_those_images_and_lists_exactly_those_sites(
    admin_browser_client: AsyncClient, issue: Issue, db_session: AsyncSession
) -> None:
    saved = await admin_browser_client.post(
        FORM_URL, data={"mode": "allowlist", "sites": "https://Images.Example.com/\nhttps://*.cdn.example.org"}
    )
    assert saved.status_code == 303
    assert saved.headers["location"].endswith("/admin/settings/#external-images")

    resp = await admin_browser_client.get(f"/issue/{issue.display_key}/")
    assert f'<img alt="Login screen" src="{SCREENSHOT}"' in resp.text
    assert f'href="{OTHER}"' in resp.text  # not on the list: still a link
    csp = _img_src(resp.headers["content-security-policy"])
    assert csp == "img-src 'self' data: https://images.example.com https://*.cdn.example.org"

    settings_page = await admin_browser_client.get("/admin/settings/")
    assert "Images load from 2 sites; images from any other site are blocked." in settings_page.text
    form = await admin_browser_client.get(FORM_URL)
    assert "https://images.example.com\nhttps://*.cdn.example.org</textarea>" in form.text

    (row,) = await _audit_rows(db_session)
    assert row.user_id == admin_browser_client.state.user.id  # type: ignore[attr-defined]
    assert row.details["old_mode"] == "blocked" and row.details["new_mode"] == "allowlist"
    assert row.details["new_sites"] == ["https://images.example.com", "https://*.cdn.example.org"]

    # Blocking again keeps the list, blocks the image and empties the CSP list.
    await admin_browser_client.post(FORM_URL, data={"mode": "blocked", "sites": "https://images.example.com"})
    resp = await admin_browser_client.get(f"/issue/{issue.display_key}/")
    assert f'href="{SCREENSHOT}"' in resp.text
    assert _img_src(resp.headers["content-security-policy"]) == "img-src 'self' data:"
    assert len(await _audit_rows(db_session)) == 2


async def test_a_save_that_changes_nothing_writes_no_audit_entry(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    await admin_browser_client.post(FORM_URL, data={"mode": "blocked", "sites": ""})
    assert await _audit_rows(db_session) == []


@pytest.mark.parametrize(
    ("mode", "sites"),
    [("allowlist", ""), ("allowlist", "*"), ("allowlist", "https://*.com"), ("proxy", ""), ("blocked", "github.com")],
)
async def test_refused_input_comes_back_with_the_reason_and_saves_nothing(
    admin_browser_client: AsyncClient, db_session: AsyncSession, mode: str, sites: str
) -> None:
    resp = await admin_browser_client.post(FORM_URL, data={"mode": mode, "sites": sites})
    assert resp.status_code == 422
    assert 'data-testid="external-images-errors"' in resp.text
    assert await db_session.scalar(select(Setting.value).where(Setting.key == external_images.SETTING_KEY)) is None
    assert await _audit_rows(db_session) == []


async def test_plain_http_sites_get_a_warning(admin_browser_client: AsyncClient) -> None:
    await admin_browser_client.post(FORM_URL, data={"mode": "allowlist", "sites": "http://intranet.example.com"})
    form = await admin_browser_client.get(FORM_URL)
    assert 'data-testid="external-images-warnings"' in form.text


async def test_the_api_reads_and_writes_the_policy(admin_browser_client: AsyncClient, db_session: AsyncSession) -> None:
    assert (await admin_browser_client.get(API_URL)).json() == {"mode": "blocked", "sites": []}
    resp = await admin_browser_client.put(
        API_URL, json={"mode": "allowlist", "sites": ["https://Images.example.com:443"]}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"mode": "allowlist", "sites": ["https://images.example.com"]}
    assert len(await _audit_rows(db_session)) == 1

    refused = await admin_browser_client.put(API_URL, json={"mode": "allowlist", "sites": ["*"]})
    assert refused.status_code == 422
    assert (await admin_browser_client.put(API_URL, json={"mode": "proxy", "sites": []})).status_code == 422
    # The generic key/value API cannot set the policy around the audit entry.
    patch = await admin_browser_client.patch(
        "/api/v1/admin/settings/", json={external_images.SETTING_KEY: '{"mode": "allowlist", "sites": ["*"]}'}
    )
    assert patch.status_code == 422


async def test_only_administrators_see_or_change_it(auth_client: AsyncClient) -> None:
    assert (await auth_client.get(API_URL)).status_code == 403
    assert (await auth_client.put(API_URL, json={"mode": "blocked", "sites": []})).status_code == 403
    assert (await auth_client.get(FORM_URL)).status_code in (302, 303, 403)


async def test_the_preview_follows_the_policy(admin_browser_client: AsyncClient) -> None:
    preview = "/api/v1/markdown/preview/"
    text = f"![Login screen]({SCREENSHOT})"
    blocked = (await admin_browser_client.post(preview, json={"text": text, "context": "issue"})).json()["html"]
    assert "external-image-blocked" in blocked
    await admin_browser_client.put(API_URL, json={"mode": "allowlist", "sites": ["https://images.example.com"]})
    allowed = (await admin_browser_client.post(preview, json={"text": text, "context": "issue"})).json()["html"]
    assert f'src="{SCREENSHOT}"' in allowed


async def test_a_worker_without_a_copy_reads_the_stored_policy_for_page_and_header(
    admin_browser_client: AsyncClient, issue: Issue, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The middleware reads with a session of its own, which a test transaction hides
    # from it; the stored value is stood in for here, the path to page and header is real.
    stored = external_images.ExternalImagesPolicy(
        external_images.ExternalImagesMode.ALLOWLIST, (external_images.parse_site("https://images.example.com"),)
    )
    reads: list[int] = []

    async def read(_session: AsyncSession) -> external_images.ExternalImagesPolicy:
        reads.append(1)
        return stored

    monkeypatch.setattr(external_images, "read_policy", read)
    external_images.invalidate_policy()
    for _ in range(2):
        resp = await admin_browser_client.get(f"/issue/{issue.display_key}/")
        assert f'<img alt="Login screen" src="{SCREENSHOT}"' in resp.text
        assert _img_src(resp.headers["content-security-policy"]) == "img-src 'self' data: https://images.example.com"
    assert len(reads) == 1  # the second request used the worker's copy


async def test_a_failed_read_blocks_and_is_not_retried_on_every_request(
    admin_browser_client: AsyncClient, issue: Issue, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[int] = []

    async def read(_session: AsyncSession) -> external_images.ExternalImagesPolicy:
        reads.append(1)
        raise ConnectionError("database away")

    monkeypatch.setattr(external_images, "read_policy", read)
    external_images.invalidate_policy()
    for _ in range(2):
        resp = await admin_browser_client.get(f"/issue/{issue.display_key}/")
        assert resp.status_code == 200
        assert f'href="{SCREENSHOT}"' in resp.text
        assert _img_src(resp.headers["content-security-policy"]) == "img-src 'self' data:"
    assert len(reads) == 1


async def _admin_key_headers(db: AsyncSession, login: str) -> dict[str, str]:
    admin = AdminUserFactory.build(login=login, status="active")
    db.add(admin)
    await db.flush()
    _key, raw = await ApiKeyService().create_key(db, admin.id, "incident-bot")
    await db.commit()
    return {"Authorization": f"Bearer {raw}"}


async def test_an_admin_key_may_tighten_the_policy_but_not_widen_it(
    client: AsyncClient, admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    headers = await _admin_key_headers(db_session, "extimg_key_admin")
    widen = {"mode": "allowlist", "sites": ["https://images.example.com"]}
    refused = await client.put(API_URL, json=widen, headers=headers)
    assert refused.status_code == 403, refused.text
    assert refused.json()["errors"][0]["code"] == "api_key_not_allowed"
    assert (await external_images.read_policy(db_session)).csp_sources() == ()

    # In a browser session the same change is fine.
    two = {"mode": "allowlist", "sites": ["https://images.example.com", "https://cdn.example.org"]}
    assert (await admin_browser_client.put(API_URL, json=two)).status_code == 200

    # Adding a site with a key is widening too; removing one, or blocking, is not.
    more = {"mode": "allowlist", "sites": [*two["sites"], "https://more.example.net"]}
    assert (await client.put(API_URL, json=more, headers=headers)).status_code == 403
    fewer = await client.put(API_URL, json=widen, headers=headers)
    assert fewer.status_code == 200, fewer.text
    blocked = await client.put(API_URL, json={"mode": "blocked", "sites": widen["sites"]}, headers=headers)
    assert blocked.status_code == 200, blocked.text
    assert (await external_images.read_policy(db_session)).csp_sources() == ()
    # Turning the kept list back on with a key would widen it again.
    assert (await client.put(API_URL, json=widen, headers=headers)).status_code == 403


async def test_a_login_token_cannot_widen_the_policy(admin_client: AsyncClient) -> None:
    resp = await admin_client.put(API_URL, json={"mode": "allowlist", "sites": ["https://images.example.com"]})
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == "api_key_not_allowed"


async def test_an_admin_key_cannot_plant_sites_in_the_kept_list(
    client: AsyncClient, admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    """While images are blocked the list is kept; a key adding to it would arm a later switch to the allowlist."""
    headers = await _admin_key_headers(db_session, "extimg_plant_admin")
    kept = ["https://images.example.com", "https://cdn.example.org"]
    assert (await admin_browser_client.put(API_URL, json={"mode": "blocked", "sites": kept})).status_code == 200

    planted = await client.put(
        API_URL, json={"mode": "blocked", "sites": [*kept, "https://pixel.example.net"]}, headers=headers
    )
    assert planted.status_code == 403, planted.text
    assert planted.json()["errors"][0]["code"] == "api_key_not_allowed"
    swapped = await client.put(
        API_URL, json={"mode": "blocked", "sites": ["https://pixel.example.net"]}, headers=headers
    )
    assert swapped.status_code == 403, swapped.text

    removed = await client.put(API_URL, json={"mode": "blocked", "sites": kept[:1]}, headers=headers)
    assert removed.status_code == 200, removed.text
    assert [site.source for site in (await external_images.read_policy(db_session)).sites] == kept[:1]
