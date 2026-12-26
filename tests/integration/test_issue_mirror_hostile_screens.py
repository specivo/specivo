"""Issue mirroring screens under hostile input: the sidebar link, the set-up panel, people names, the status line.

Unlike the screen tests that serve a ready ``MirrorLink``, these run the whole
path: a hostile GitHub delivery is mirrored, then the pages are read as each
kind of reader would read them.
"""

from __future__ import annotations

import html
import json
import re

import pytest
from sqlalchemy import select

from specivo.models.member import Member, MemberRole
from specivo.models.role import Role
from specivo.services.anonymous_access_service import set_anonymous_access_enabled, set_anonymous_permissions
from specivo.services.permission_service import clear_role_cache
from tests.factories.user import UserFactory
from tests.fixtures.forge_hooks import issues_payload
from tests.integration import issue_mirror_support as support
from tests.integration.issue_mirror_support import (
    block,
    connect,
    deliver,
    login_headers,
    mirrored_issues,
    repositories_path,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

mirror = support.mirror
queued = support.queued

HOSTILE_TITLE = '</title><script>alert(1)</script>"><img src=x onerror=alert(2)>'
HOSTILE_NAME = "</script><script>alert(3)</script><img src=x onerror=alert(4)>'\""
BUILT_URL = "https://forge.example.com/example-org/widgets/issues/8"


async def _page(client, user, url: str):
    """*url* read in the browser by *user*: the session cookie, not a bearer header."""
    token = (await login_headers(client, user.login))["Authorization"].removeprefix("Bearer ")
    return await client.get(url, cookies={"access_token": token})


def _script_json(page: str, element_id: str) -> dict:
    match = re.search(rf'<script type="application/json" id="{element_id}">(.*?)</script>', page, re.S)
    assert match, element_id
    return json.loads(match.group(1))


def _sidebar(page: str) -> str:
    match = re.search(r'<section class="sp-mirror-link".*?</section>', page, re.S)
    assert match, "no mirror row on the page"
    return match.group(0)


async def _give_private_reader(db, world, user) -> None:
    role = Role(name="Ghm Private reader", permissions=["view_issues", "view_private_issues"], issues_visibility="all")
    db.add(role)
    await db.flush()
    member = (
        await db.execute(select(Member).where(Member.user_id == user.id, Member.project_id == world.project.id))
    ).scalar_one()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.commit()
    clear_role_cache(db)


class TestSidebarLink:
    async def test_the_row_links_only_to_built_urls_and_escapes_the_title(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        payload = issues_payload(title=HOSTILE_TITLE, html_url="https://evil.example.net/example-org/widgets/issues/8")
        payload["issue"]["user"]["html_url"] = "https://evil.example.net/casey-example"
        await deliver(client, db_session, mirror, integration, payload, queued)
        (issue,) = await mirrored_issues(db_session, mirror.project)

        page = await _page(client, mirror.alice, f"/issue/{issue.display_key}/")
        assert page.status_code == 200
        text = page.text
        assert "evil.example.net" not in text
        assert "<script>alert(1)" not in text
        assert not re.search(r"<img[^>]*onerror", text)

        row = _sidebar(text)
        hrefs = re.findall(r'href="([^"]*)"', row)
        assert hrefs == [BUILT_URL, "https://forge.example.com/casey-example"]
        anchors = re.findall(r"<a [^>]*>", row)
        assert len(anchors) == 2
        for anchor in anchors:
            assert 'target="_blank"' in anchor and 'rel="noopener noreferrer"' in anchor
        assert "example-org/widgets#8" in row

    @pytest.mark.parametrize(
        "login", ['"><svg onload=alert(1)>', "javascript:alert(1)", "../../admin", "casey\u202eelpmaxe"]
    )
    async def test_a_hostile_login_shows_as_unknown_without_a_link(self, client, db_session, mirror, queued, login):
        integration = await connect(client, db_session, mirror)
        await deliver(client, db_session, mirror, integration, issues_payload(login=login), queued)
        page = await _page(client, mirror.alice, "/issue/GHMIR-1/")
        row = _sidebar(page.text)
        # The login fails the forge's own rule, so it is stored as "unknown": plain text, no profile link.
        assert re.findall(r'href="([^"]*)"', row) == [BUILT_URL]
        assert re.search(r'data-testid="issue-mirror-reporter".*?<span>unknown</span>', row, re.S)
        assert "<svg onload" not in row and "javascript:" not in row and "\u202e" not in row

    async def test_anonymous_readers_of_a_public_project_see_only_built_links(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        payload = issues_payload(html_url="https://evil.example.net/x")
        await deliver(client, db_session, mirror, integration, payload, queued)
        admin = UserFactory.build(login="ghm_admin", is_admin=True)
        db_session.add(admin)
        mirror.project.is_public = True
        await db_session.flush()
        await set_anonymous_permissions(db_session, mirror.project, ["view_issues"], admin)
        await set_anonymous_access_enabled(db_session, True, admin, confirmed_projects=[mirror.project.key])
        await db_session.commit()
        clear_role_cache(db_session)
        try:
            page = await client.get("/issue/GHMIR-1/")
            assert page.status_code == 200, page.status_code
            assert "evil.example.net" not in page.text
            assert re.findall(r'href="([^"]*)"', _sidebar(page.text))[0] == BUILT_URL
        finally:
            await set_anonymous_access_enabled(db_session, False, admin)
            await db_session.commit()

    async def test_a_private_issue_shows_no_row_to_a_reader_who_may_not_see_it(
        self, client, db_session, mirror, queued
    ):
        private_block = block(mirror, notify_user_ids=[], private=True)
        integration = await connect(client, db_session, mirror, mirror_block=private_block)
        await deliver(client, db_session, mirror, integration, issues_payload(title="hiddenmarker"), queued)
        (issue,) = await mirrored_issues(db_session, mirror.project)
        assert issue.is_private
        page = await _page(client, mirror.bob, f"/issue/{issue.display_key}/")
        assert page.status_code in (403, 404)
        assert "example-org/widgets#8" not in page.text and "hiddenmarker" not in page.text

        # Positive control: a reader who may see private issues gets the row.
        await _give_private_reader(db_session, mirror, mirror.bob)
        page = await _page(client, mirror.bob, f"/issue/{issue.display_key}/")
        assert page.status_code == 200
        assert "example-org/widgets#8" in _sidebar(page.text)


class TestSetupPanel:
    async def test_hostile_people_names_stay_data(self, client, db_session, mirror, queued):
        mirror.alice.display_name = HOSTILE_NAME
        await db_session.commit()
        await connect(client, db_session, mirror)  # Alice on the notify list
        page = await _page(client, mirror.manager, f"/projects/{mirror.project.key}/settings/")
        assert page.status_code == 200, page.text[:300]
        text = page.text
        # The name never closes the data block or opens markup of its own.
        assert "<script>alert(3)" not in text
        assert not re.search(r"<img[^>]*onerror=alert\(4\)", text)
        data = _script_json(text, "sp-issue-mirror-data")
        assert data["people"][str(mirror.alice.id)]["display_name"] == HOSTILE_NAME

    async def test_a_hostile_tracker_name_stays_data(self, client, db_session, mirror, queued):
        mirror.tracker.name = "Bug</script><script>alert(5)</script>"
        await db_session.commit()
        await connect(client, db_session, mirror)
        page = await _page(client, mirror.manager, f"/projects/{mirror.project.key}/settings/")
        assert page.status_code == 200
        assert "<script>alert(5)" not in page.text
        data = _script_json(page.text, "sp-issue-mirror-data")
        assert "Bug</script><script>alert(5)</script>" in {t["name"] for t in data["trackers"]}

    async def test_a_member_without_manage_project_gets_no_panel_or_its_data(self, client, db_session, mirror, queued):
        await connect(client, db_session, mirror)
        page = await _page(client, mirror.alice, f"/projects/{mirror.project.key}/settings/")
        assert page.status_code == 403
        assert 'id="sp-issue-mirror-data"' not in page.text
        listed = await client.get(repositories_path(mirror.project), headers=await login_headers(client, "ghm_alice"))
        assert listed.status_code == 403
        assert mirror.secrets and all(
            secret not in page.text and secret not in listed.text for secret in mirror.secrets.values()
        )

    async def test_the_settings_page_never_carries_the_secret(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        page = await _page(client, mirror.manager, f"/projects/{mirror.project.key}/settings/")
        assert page.status_code == 200
        assert mirror.secrets[integration.id] not in page.text
        assert "secret" not in _script_json(page.text, "sp-issue-mirror-data")


class TestStatusLine:
    async def test_the_latest_issue_shown_is_the_latest_the_reader_may_see(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror, mirror_block=block(mirror, notify_user_ids=[]))
        await deliver(client, db_session, mirror, integration, issues_payload(title="Public one"), queued)
        # Then the same repository's issues become private (the stored block changes, the older issue stays public).
        resp = await client.patch(
            f"{repositories_path(mirror.project)}{integration.id}/",
            json={"settings": {"issue_mirror": block(mirror, notify_user_ids=[], private=True)}},
            headers=mirror.headers,
        )
        assert resp.status_code == 200, resp.text
        await db_session.refresh(integration)
        await deliver(
            client, db_session, mirror, integration, issues_payload(number=9, issue_id=9, title="Private one"), queued
        )
        public, private = await mirrored_issues(db_session, mirror.project)
        assert (public.is_private, private.is_private) == (False, True)

        # The fixture's manager holds manage_project but not view_private_issues.
        listed = await client.get(repositories_path(mirror.project), headers=mirror.headers)
        (out,) = listed.json()
        assert out["issue_mirror_status"]["last_issue"]["key"] == public.display_key

        page = await _page(client, mirror.manager, f"/projects/{mirror.project.key}/settings/")
        assert page.status_code == 200
        assert public.display_key in html.unescape(page.text)
        assert private.display_key not in html.unescape(page.text)

        # A manager who may see private issues gets the newest one.
        await _give_private_reader(db_session, mirror, mirror.manager)
        listed = await client.get(repositories_path(mirror.project), headers=mirror.headers)
        (out,) = listed.json()
        assert out["issue_mirror_status"]["last_issue"]["key"] == private.display_key
        page = await _page(client, mirror.manager, f"/projects/{mirror.project.key}/settings/")
        assert private.display_key in html.unescape(page.text)

    async def test_the_status_line_carries_no_outsider_text(self, client, db_session, mirror, queued):
        integration = await connect(client, db_session, mirror)
        await deliver(
            client,
            db_session,
            mirror,
            integration,
            issues_payload(title="statusmarker title", body="statusmarker"),
            queued,
        )
        listed = await client.get(repositories_path(mirror.project), headers=mirror.headers)
        (out,) = listed.json()
        assert out["issue_mirror_status"]["last_issue"]["key"] == "GHMIR-1"
        assert "statusmarker" not in listed.text
        page = await _page(client, mirror.manager, f"/projects/{mirror.project.key}/settings/")
        assert page.status_code == 200
        assert "statusmarker" not in page.text
