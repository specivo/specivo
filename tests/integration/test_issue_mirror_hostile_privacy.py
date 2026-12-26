"""A private mirrored issue, read by a member without ``view_private_issues``: through every read path.

The member (Alice) holds ``view_issues`` with visibility ``all`` in the
project, but not ``view_private_issues``. Bob gets a second role that holds
it, as the positive control: each path must show him what it hides from
Alice, so a path that finds nothing at all cannot pass by accident.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from specivo.core.config import get_settings
from specivo.core.exceptions import NotFoundError, PermissionDeniedError
from specivo.models.notification import Notification
from specivo.models.role import Role
from specivo.models.watcher import Watcher
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from specivo.services.search_service import SearchService
from tests.fixtures.forge_hooks import issues_payload
from tests.integration import issue_mirror_support as support
from tests.integration.issue_mirror_support import block, connect, deliver, mirrored_issues

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

mirror = support.mirror
queued = support.queued

MARKER = "quasarlattice"
TITLE = f"Leaked {MARKER} credentials in the export"
REPORTER = "casey-example"
REF = "example-org/widgets#8"


def _cookies(user) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


def _bearer(user) -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_access_token(user, get_settings())}"}


async def _private_issue(client, db, world, queued_ids):
    """A mirrored private issue in the world's project, and Bob holding ``view_private_issues`` there."""
    integration = await connect(client, db, world, mirror_block=block(world, notify_user_ids=[], private=True))
    await deliver(client, db, world, integration, issues_payload(title=TITLE, body=f"Body {MARKER}"), queued_ids)
    (issue,) = await mirrored_issues(db, world.project)
    assert issue.is_private
    private_reader = Role(
        name="Ghm Private reader", permissions=["view_issues", "view_private_issues"], issues_visibility="all"
    )
    db.add(private_reader)
    await db.flush()
    from specivo.models.member import Member, MemberRole

    member = (
        await db.execute(select(Member).where(Member.user_id == world.bob.id, Member.project_id == world.project.id))
    ).scalar_one()
    db.add(MemberRole(member_id=member.id, role_id=private_reader.id))
    await db.commit()
    clear_role_cache(db)
    return integration, issue


class TestPrivateMirroredIssue:
    async def test_rest_detail(self, client, db_session, mirror, queued):
        _, issue = await _private_issue(client, db_session, mirror, queued)
        hidden = await client.get(f"/api/v1/issues/{issue.display_key}/", headers=_bearer(mirror.alice))
        assert hidden.status_code == 404
        for leaked in (MARKER, REPORTER, "widgets/issues/8"):
            assert leaked not in hidden.text

        shown = await client.get(f"/api/v1/issues/{issue.display_key}/", headers=_bearer(mirror.bob))
        assert shown.status_code == 200, shown.text
        assert shown.json()["mirror"]["reporter_login"] == REPORTER

    async def test_rest_list(self, client, db_session, mirror, queued):
        _, issue = await _private_issue(client, db_session, mirror, queued)
        path = f"/api/v1/projects/{mirror.project.key}/issues/"
        hidden = await client.get(path, params={"status": "all"}, headers=_bearer(mirror.alice))
        assert hidden.status_code == 200, hidden.text
        assert issue.display_key not in hidden.text and MARKER not in hidden.text
        shown = await client.get(path, params={"status": "all"}, headers=_bearer(mirror.bob))
        assert issue.display_key in shown.text

    async def test_rest_development_tab(self, client, db_session, mirror, queued):
        _, issue = await _private_issue(client, db_session, mirror, queued)
        hidden = await client.get(f"/api/v1/issues/{issue.display_key}/development/", headers=_bearer(mirror.alice))
        assert hidden.status_code in (403, 404)

    @pytest.mark.parametrize("query", ["GHMIR-1", REF, MARKER, REPORTER, "GitHub #8", "#8"])
    async def test_search(self, client, db_session, mirror, queued, query):
        _, issue = await _private_issue(client, db_session, mirror, queued)
        svc = SearchService()
        hidden, _total, _ = await svc.search(db_session, query, user=mirror.alice)
        assert all(r.title != issue.display_key and MARKER not in (r.snippet or "") for r in hidden)
        resp = await client.get(
            "/api/v1/search/", params={"q": query, "mode": "keyword"}, headers=_bearer(mirror.alice)
        )
        assert resp.status_code == 200, resp.text
        assert issue.display_key not in resp.text and MARKER not in resp.text
        if query == "GHMIR-1":
            # Positive control: the holder of the permission finds it by its key.
            shown, _total, _ = await svc.search(db_session, query, user=mirror.bob)
            assert issue.display_key in [r.title for r in shown]

    @pytest.mark.parametrize("query", [REF, "GitHub #8"])
    @pytest.mark.xfail(
        strict=True,
        reason="LOW finding (function, not privacy): the issue_source_refs row 'owner/repo#8' is never matched "
        "by search, neither as written nor as '<system> #<n>', so the GitHub number does not find the issue",
    )
    async def test_a_reader_who_may_see_it_finds_it_by_the_github_number(
        self, client, db_session, mirror, queued, query
    ):
        _, issue = await _private_issue(client, db_session, mirror, queued)
        shown, _total, _ = await SearchService().search(db_session, query, user=mirror.bob)
        assert issue.display_key in [r.title for r in shown]

    async def test_mcp(self, client, db_session, mirror, queued):
        from specivo.mcp.tools.issues import _list_issues, _show_issue
        from specivo.mcp.tools.search import _search

        _, issue = await _private_issue(client, db_session, mirror, queued)
        with pytest.raises((NotFoundError, PermissionDeniedError)):
            await _show_issue(db_session, mirror.alice, issue.display_key)
        listed = await _list_issues(db_session, mirror.alice, mirror.project.key, status="all")
        assert issue.display_key not in listed and MARKER not in listed
        found = await _search(db_session, mirror.alice, REF, mode="keyword")
        assert issue.display_key not in found and MARKER not in found and REPORTER not in found

        shown = await _show_issue(db_session, mirror.bob, issue.display_key)
        assert "Mirrored from: GitHub example-org/widgets#8" in shown

    async def test_mcp_context_pack(self, client, db_session, mirror, queued):
        from specivo.mcp.tools.context_pack import _context_pack

        _, issue = await _private_issue(client, db_session, mirror, queued)
        with pytest.raises((NotFoundError, PermissionDeniedError)):
            await _context_pack(db_session, mirror.alice, issue.display_key, 2000)

    async def test_pages(self, client, db_session, mirror, queued):
        _, issue = await _private_issue(client, db_session, mirror, queued)
        page = await client.get(f"/issue/{issue.display_key}/", cookies=_cookies(mirror.alice))
        assert page.status_code in (403, 404)
        assert MARKER not in page.text and REPORTER not in page.text
        listing = await client.get(f"/projects/{mirror.project.key}/issues/?status=all", cookies=_cookies(mirror.alice))
        assert listing.status_code == 200
        assert MARKER not in listing.text and issue.display_key not in listing.text

        shown = await client.get(f"/issue/{issue.display_key}/", cookies=_cookies(mirror.bob))
        assert shown.status_code == 200 and MARKER in shown.text

    @pytest.mark.xfail(
        strict=True,
        reason="LOW finding: the Repositories tab status line names the key of the last mirrored issue "
        "even when it is private and the manager may not see it",
    )
    async def test_the_status_line_does_not_name_a_private_issue_its_reader_cannot_see(
        self, client, db_session, mirror, queued
    ):
        _, issue = await _private_issue(client, db_session, mirror, queued)
        # The fixture's manager role has manage_project but not view_private_issues.
        resp = await client.get(f"/api/v1/projects/{mirror.project.key}/repositories/", headers=mirror.headers)
        assert resp.status_code == 200
        (out,) = resp.json()
        assert (out["issue_mirror_status"]["last_issue"] or {}).get("key") != issue.display_key


class TestForcedPrivate:
    async def test_people_who_cannot_see_a_forced_private_issue_hear_nothing(self, client, db_session, mirror, queued):
        """Mirroring saved while the repository looked public; GitHub then says it is private."""
        mirror.project.is_public = True
        await db_session.commit()
        integration = await connect(client, db_session, mirror)  # Alice on the notify list
        await deliver(client, db_session, mirror, integration, issues_payload(title=TITLE, private=True), queued)
        (issue,) = await mirrored_issues(db_session, mirror.project)
        assert issue.is_private
        rows = (await db_session.execute(select(Notification).where(Notification.user_id == mirror.alice.id))).all()
        assert rows == []
        watchers = (await db_session.execute(select(Watcher.user_id).where(Watcher.issue_id == issue.id))).all()
        assert (mirror.alice.id,) not in watchers

        # Anonymous readers of the public project do not see it either.
        anonymous = await client.get(f"/api/v1/issues/{issue.display_key}/")
        assert anonymous.status_code in (401, 403, 404)
        assert MARKER not in anonymous.text
